"""End-to-end tests covering protocol, resumable download, 7-day retention, HDD power control, auth, and Web API."""

from __future__ import annotations

import hashlib
import json
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from datetime import date
from pathlib import Path
from unittest.mock import patch

from insta_sync.config import ConfigStore, SyncConfig
from insta_sync.drive_power import DrivePowerManager
from insta_sync.server import create_server
from insta_sync.storage import initialize_mount_anchor
from insta_sync.sync_engine import SyncEngine
from tests.mock_camera import MockGoUltraCamera


class EndToEndSyncTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.target_dir = self.root / "usb_drive" / "Insta360"
        self.config_path = self.root / "config.json"

        self.sample_files = {
            "/DCIM/Camera01/VID_20261215_100000_00_001.mp4": b"OLD_MP4_" * 4096,
            "/DCIM/Camera01/LRV_20261215_100000_01_001.lrv": b"OLD_LRV_" * 1024,
            "/DCIM/Camera01/VID_20261226_153000_00_002.mp4": b"NEW_MP4_" * 4096,
            "/DCIM/Camera01/LRV_20261226_153000_01_002.lrv": b"NEW_LRV_" * 1024,
            "/DCIM/Camera01/IMG_20261228_090000_00_003.jpg": b"NEW_JPG_" * 512,
        }

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _make_store(self, cam: MockGoUltraCamera, **overrides) -> ConfigStore:
        store = ConfigStore(self.config_path)
        params = dict(
            camera_host="127.0.0.1",
            camera_tcp_port=cam.tcp_port,
            camera_http_port=cam.http_port,
            auto_switch_wifi=False,
            target_dir=str(self.target_dir),
            require_mount_anchor=True,
            min_free_gb=0.01,
            backup_lrv=True,
            retention_days=7,
            delete_after_backup=True,
            notify_macos=False,
            state_db_path=str(self.root / "internal_ssd" / "sync_state.db"),
        )
        params.update(overrides)
        store.save(SyncConfig(**params))
        return store

    def test_anchor_guard_blocks_unmounted_drive(self) -> None:
        with MockGoUltraCamera(self.sample_files) as cam:
            store = self._make_store(cam)
            engine = SyncEngine(store, today_fn=lambda: date(2026, 12, 29))
            res = engine.run_blocking()
            self.assertEqual(res.state, "failed")
            self.assertEqual(len(cam.deleted_uris), 0)

    def test_full_sync_lrv_backup_7_day_retention_and_active_lock(self) -> None:
        with MockGoUltraCamera(self.sample_files) as cam:
            store = self._make_store(cam, sleep_after_sync=True)
            initialize_mount_anchor(store.load())
            dp = DrivePowerManager(store)

            observed_active_ops: list[int] = []
            orig_list_files = __import__("insta_sync.protocol", fromlist=["GoUltraClient"]).GoUltraClient.list_files

            def spying_list_files(client_self, *args, **kwargs):
                observed_active_ops.append(dp._active_ops)
                return orig_list_files(client_self, *args, **kwargs)

            with patch("insta_sync.protocol.GoUltraClient.list_files", spying_list_files):
                engine = SyncEngine(store, drive_power=dp, today_fn=lambda: date(2026, 12, 29))
                res = engine.run_blocking()

            self.assertEqual(res.state, "completed", res.error_message)
            # Ensure active_session() was held during sync so watchdog could never unmount mid-sync
            self.assertTrue(observed_active_ops and observed_active_ops[0] >= 1)
            self.assertEqual(dp._active_ops, 0)
            # sleep_after_sync=True must put drive to sleep right after sync
            self.assertEqual(dp.get_status(probe=False)["power_state"], "sleeping")

            self.assertEqual(res.files_total, 5)
            self.assertEqual(res.files_downloaded, 5)
            self.assertEqual(res.files_skipped, 0)
            self.assertEqual(res.files_deleted, 2)
            self.assertEqual(res.files_kept_recent, 3)

            old_mp4 = self.target_dir / "2026" / "2026-12-15" / "VID_20261215_100000_00_001.mp4"
            old_lrv = self.target_dir / "2026" / "2026-12-15" / "LRV_20261215_100000_01_001.lrv"
            new_mp4 = self.target_dir / "2026" / "2026-12-26" / "VID_20261226_153000_00_002.mp4"
            new_lrv = self.target_dir / "2026" / "2026-12-26" / "LRV_20261226_153000_01_002.lrv"
            new_jpg = self.target_dir / "2026" / "2026-12-28" / "IMG_20261228_090000_00_003.jpg"

            self.assertEqual(old_mp4.read_bytes(), self.sample_files["/DCIM/Camera01/VID_20261215_100000_00_001.mp4"])
            self.assertEqual(old_lrv.read_bytes(), self.sample_files["/DCIM/Camera01/LRV_20261215_100000_01_001.lrv"])
            self.assertEqual(new_mp4.read_bytes(), self.sample_files["/DCIM/Camera01/VID_20261226_153000_00_002.mp4"])
            self.assertEqual(new_lrv.read_bytes(), self.sample_files["/DCIM/Camera01/LRV_20261226_153000_01_002.lrv"])
            self.assertEqual(new_jpg.read_bytes(), self.sample_files["/DCIM/Camera01/IMG_20261228_090000_00_003.jpg"])

            self.assertEqual(len(cam.files), 3)
            self.assertNotIn("/DCIM/Camera01/VID_20261215_100000_00_001.mp4", cam.files)
            self.assertNotIn("/DCIM/Camera01/LRV_20261215_100000_01_001.lrv", cam.files)

            # Re-running skips all 3 remaining recent files
            res2 = engine.run_blocking()
            self.assertEqual(res2.state, "completed")
            self.assertEqual(res2.files_downloaded, 0)
            self.assertEqual(res2.files_skipped, 3)
            self.assertEqual(res2.files_deleted, 0)

    def test_resumable_part_file_download(self) -> None:
        with MockGoUltraCamera(self.sample_files) as cam:
            store = self._make_store(cam, delete_after_backup=False)
            initialize_mount_anchor(store.load())

            part_dir = self.target_dir / "2026" / "2026-12-26"
            part_dir.mkdir(parents=True, exist_ok=True)
            full_bytes = self.sample_files["/DCIM/Camera01/VID_20261226_153000_00_002.mp4"]
            part_file = part_dir / "VID_20261226_153000_00_002.mp4.part"
            part_file.write_bytes(full_bytes[:4096])

            engine = SyncEngine(store, today_fn=lambda: date(2026, 12, 29))
            res = engine.run_blocking()
            self.assertEqual(res.state, "completed")
            final_file = part_dir / "VID_20261226_153000_00_002.mp4"
            self.assertEqual(final_file.read_bytes(), full_bytes)
            self.assertFalse(part_file.exists())

    def test_web_api_resumable_upload_sha256_range_and_lazy_endpoints(self) -> None:
        with MockGoUltraCamera(self.sample_files) as cam:
            store = self._make_store(cam)
            dp = DrivePowerManager(store)
            engine = SyncEngine(store, drive_power=dp, today_fn=lambda: date(2026, 12, 29))
            httpd, app = create_server(store, host="127.0.0.1", port=0, engine=engine)
            port = httpd.server_address[1]
            t = threading.Thread(target=httpd.serve_forever, daemon=True)
            t.start()
            try:
                # 1. GET / returns redesigned Studio UI
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/") as r:
                    html = r.read().decode("utf-8")
                    self.assertIn("Insta360 GO Ultra", html)
                    self.assertIn("driveSleepGate", html)

                # 2. Lazy endpoints do NOT wake sleeping/unknown drive
                with patch("insta_sync.drive_power.check_storage_health") as mock_check:
                    with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/status") as r:
                        self.assertEqual(r.status, 200)
                    with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/drive/status") as r:
                        self.assertEqual(r.status, 200)
                    with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/backed-up-uris") as r:
                        bu = json.loads(r.read().decode("utf-8"))
                        self.assertEqual(bu["count"], 0)
                    mock_check.assert_not_called()

                # 3. Init anchor
                req = urllib.request.Request(
                    f"http://127.0.0.1:{port}/api/storage/init-anchor",
                    data=b"{}",
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(req) as r:
                    body = json.loads(r.read().decode("utf-8"))
                    self.assertTrue(body["ok"])
                    self.assertTrue(body["storage"]["ready"])

                # 4. Corrupted SHA-256 upload must fail AND remove .part file
                bad_payload = b"BAD_UPLOAD_" * 300
                bad_req = urllib.request.Request(
                    f"http://127.0.0.1:{port}/api/drive/upload",
                    data=bad_payload,
                    headers={
                        "X-Filename": "VID_20261228_110000_00_088.mp4",
                        "X-Offset": "0",
                        "X-Total-Size": str(len(bad_payload)),
                        "X-Expected-Sha256": "0" * 64,
                    },
                    method="POST",
                )
                with self.assertRaises(urllib.error.HTTPError) as ctx:
                    urllib.request.urlopen(bad_req)
                self.assertEqual(ctx.exception.code, 400)
                bad_part = self.target_dir / "2026" / "2026-12-28" / "VID_20261228_110000_00_088.mp4.part"
                self.assertFalse(bad_part.exists())

                # 5. Resumable chunked upload with /api/drive/upload-status + valid SHA-256
                payload = b"MOBILE_UPLOAD_DATA_" * 512
                expected_sha = hashlib.sha256(payload).hexdigest()
                half = len(payload) // 2
                # Send first chunk
                up1 = urllib.request.Request(
                    f"http://127.0.0.1:{port}/api/drive/upload",
                    data=payload[:half],
                    headers={
                        "X-Filename": "VID_20261228_120000_00_099.mp4",
                        "X-Offset": "0",
                        "X-Total-Size": str(len(payload)),
                    },
                    method="POST",
                )
                with urllib.request.urlopen(up1) as r:
                    self.assertFalse(json.loads(r.read().decode("utf-8"))["completed"])

                # Query upload-status to discover resume offset
                with urllib.request.urlopen(
                    f"http://127.0.0.1:{port}/api/drive/upload-status?filename=VID_20261228_120000_00_099.mp4"
                ) as r:
                    ust = json.loads(r.read().decode("utf-8"))
                    self.assertFalse(ust["exists_final"])
                    self.assertEqual(ust["part_size"], half)

                # Resume remaining bytes with SHA-256 verification
                up2 = urllib.request.Request(
                    f"http://127.0.0.1:{port}/api/drive/upload",
                    data=payload[half:],
                    headers={
                        "X-Filename": "VID_20261228_120000_00_099.mp4",
                        "X-Offset": str(ust["part_size"]),
                        "X-Total-Size": str(len(payload)),
                        "X-Expected-Sha256": expected_sha,
                    },
                    method="POST",
                )
                with urllib.request.urlopen(up2) as r:
                    up_res = json.loads(r.read().decode("utf-8"))
                    self.assertTrue(up_res["completed"])
                    self.assertEqual(up_res["sha256"], expected_sha)
                    self.assertIn("drive_power", up_res)

                # 6. HTTP Range streaming on /api/drive/download
                dl_req = urllib.request.Request(
                    f"http://127.0.0.1:{port}/api/drive/download?path=2026/2026-12-28/VID_20261228_120000_00_099.mp4",
                    headers={"Range": "bytes=0-18"},
                )
                with urllib.request.urlopen(dl_req) as r:
                    self.assertEqual(r.status, 206)
                    self.assertEqual(r.read(), payload[:19])

                # 7. Path traversal blocked on browse & download
                for bad_url in (
                    f"http://127.0.0.1:{port}/api/drive/files?path=../../etc",
                    f"http://127.0.0.1:{port}/api/drive/download?path=../config.json",
                ):
                    with self.assertRaises(urllib.error.HTTPError) as ctx:
                        urllib.request.urlopen(bad_url)
                    self.assertEqual(ctx.exception.code, 400)

                # 8. Sleep drive and confirm lazy /api/backed-up-uris still returns uploaded URI without waking HDD
                sleep_req = urllib.request.Request(
                    f"http://127.0.0.1:{port}/api/drive/sleep",
                    data=b"{}",
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(sleep_req) as r:
                    self.assertEqual(json.loads(r.read().decode("utf-8"))["drive"]["power_state"], "sleeping")

                with patch("insta_sync.drive_power.check_storage_health") as mock_check:
                    with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/backed-up-uris") as r:
                        bu = json.loads(r.read().decode("utf-8"))
                        self.assertIn("/DCIM/Camera01/VID_20261228_120000_00_099.mp4", bu["uris"])
                    mock_check.assert_not_called()

                # 9. Delete uploaded file remotely
                del_req = urllib.request.Request(
                    f"http://127.0.0.1:{port}/api/drive/files?path=2026/2026-12-28/VID_20261228_120000_00_099.mp4",
                    method="DELETE",
                )
                with urllib.request.urlopen(del_req) as r:
                    self.assertTrue(json.loads(r.read().decode("utf-8"))["ok"])
            finally:
                app.drive_power.stop_watchdog()
                httpd.shutdown()
                httpd.server_close()

    def test_api_token_auth_and_system_info(self) -> None:
        with MockGoUltraCamera(self.sample_files) as cam:
            store = self._make_store(cam, api_token="secret-xyz-123")
            initialize_mount_anchor(store.load())
            httpd, app = create_server(store, host="127.0.0.1", port=0)
            port = httpd.server_address[1]
            t = threading.Thread(target=httpd.serve_forever, daemon=True)
            t.start()
            try:
                # /api/system/info is unauthenticated and reports auth_required=True
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/system/info") as r:
                    info = json.loads(r.read().decode("utf-8"))
                    self.assertTrue(info["auth_required"])
                    self.assertIsInstance(info["local_ips"], list)

                # Protected endpoint fails without token
                with self.assertRaises(urllib.error.HTTPError) as ctx:
                    urllib.request.urlopen(f"http://127.0.0.1:{port}/api/drive/status")
                self.assertEqual(ctx.exception.code, 401)

                # Protected endpoint succeeds with X-API-Token
                req = urllib.request.Request(
                    f"http://127.0.0.1:{port}/api/drive/status",
                    headers={"X-API-Token": "secret-xyz-123"},
                )
                with urllib.request.urlopen(req) as r:
                    self.assertEqual(r.status, 200)

                # Query token works for media download preview
                sample_file = self.target_dir / "2026" / "2026-12-28" / "demo.jpg"
                sample_file.parent.mkdir(parents=True, exist_ok=True)
                sample_file.write_bytes(b"JPGDATA")
                with urllib.request.urlopen(
                    f"http://127.0.0.1:{port}/api/drive/download?path=2026/2026-12-28/demo.jpg&token=secret-xyz-123"
                ) as r:
                    self.assertEqual(r.read(), b"JPGDATA")
            finally:
                app.drive_power.stop_watchdog()
                httpd.shutdown()
                httpd.server_close()


if __name__ == "__main__":
    unittest.main()
