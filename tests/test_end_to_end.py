"""End-to-end tests covering protocol, resumable download, 7-day retention, LRV backup, and Web API."""

from __future__ import annotations

import json
import tempfile
import threading
import unittest
import urllib.request
from datetime import date
from pathlib import Path

from insta_sync.config import ConfigStore, SyncConfig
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

        # Simulated today = 2026-12-29; cutoff for 7-day retention = 2026-12-22
        # Files <= 2026-12-22 should be deleted after verified backup;
        # Files > 2026-12-22 (last 7 days) should be backed up AND kept on camera.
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

    def test_full_sync_lrv_backup_and_7_day_retention(self) -> None:
        with MockGoUltraCamera(self.sample_files) as cam:
            store = self._make_store(cam)
            initialize_mount_anchor(store.load())

            engine = SyncEngine(store, today_fn=lambda: date(2026, 12, 29))
            res = engine.run_blocking()

            self.assertEqual(res.state, "completed", res.error_message)
            self.assertEqual(res.files_total, 5)
            self.assertEqual(res.files_downloaded, 5)
            self.assertEqual(res.files_skipped, 0)
            self.assertEqual(res.files_deleted, 2)  # Both old MP4 and old LRV deleted
            self.assertEqual(res.files_kept_recent, 3)

            # Verify all 5 files (including .lrv) exist on USB drive with exact content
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

            # Verify camera still holds the 3 recent files and removed the 2 old ones
            self.assertEqual(len(cam.files), 3)
            self.assertNotIn("/DCIM/Camera01/VID_20261215_100000_00_001.mp4", cam.files)
            self.assertNotIn("/DCIM/Camera01/LRV_20261215_100000_01_001.lrv", cam.files)

            # Re-running sync immediately should skip all 3 remaining recent files
            res2 = engine.run_blocking()
            self.assertEqual(res2.state, "completed")
            self.assertEqual(res2.files_downloaded, 0)
            self.assertEqual(res2.files_skipped, 3)
            self.assertEqual(res2.files_deleted, 0)

    def test_resumable_part_file_download(self) -> None:
        with MockGoUltraCamera(self.sample_files) as cam:
            store = self._make_store(cam, delete_after_backup=False)
            initialize_mount_anchor(store.load())

            # Seed a partial .part file for one video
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

    def test_web_api_endpoints(self) -> None:
        with MockGoUltraCamera(self.sample_files) as cam:
            store = self._make_store(cam)
            engine = SyncEngine(store, today_fn=lambda: date(2026, 12, 29))
            httpd, _ = create_server(store, host="127.0.0.1", port=0, engine=engine)
            port = httpd.server_address[1]
            t = threading.Thread(target=httpd.serve_forever, daemon=True)
            t.start()
            try:
                # 1. GET / returns HTML
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/") as r:
                    html = r.read().decode("utf-8")
                    self.assertIn("Insta360 GO Ultra", html)

                # 2. POST /api/storage/init-anchor initializes anchor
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

                # 3. POST /api/sync/start triggers dry-run
                req = urllib.request.Request(
                    f"http://127.0.0.1:{port}/api/sync/start",
                    data=json.dumps({"dry_run": True}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(req) as r:
                    self.assertTrue(json.loads(r.read().decode("utf-8"))["ok"])

            # Test 4: Wait for job to finish
                assert engine._worker_thread is not None
                engine._worker_thread.join(timeout=10)

                with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/history") as r:
                    hist = json.loads(r.read().decode("utf-8"))
                    self.assertEqual(len(hist["runs"]), 1)
                    self.assertEqual(hist["runs"][0]["status"], "completed")

                # 4. Test HDD power status (lazy), wake, chunked upload, browse, delete, sleep
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/drive/status") as r:
                    dstat = json.loads(r.read().decode("utf-8"))
                    self.assertIn("power_state", dstat)

                # Chunked upload (2 chunks)
                payload = b"MOBILE_UPLOAD_DATA_" * 512
                half = len(payload) // 2
                for offset, chunk in [(0, payload[:half]), (half, payload[half:])]:
                    up_req = urllib.request.Request(
                        f"http://127.0.0.1:{port}/api/drive/upload",
                        data=chunk,
                        headers={
                            "X-Filename": "VID_20261228_120000_00_099.mp4",
                            "X-Offset": str(offset),
                            "X-Total-Size": str(len(payload)),
                        },
                        method="POST",
                    )
                    with urllib.request.urlopen(up_req) as r:
                        up_res = json.loads(r.read().decode("utf-8"))
                        self.assertTrue(up_res["ok"])
                self.assertTrue(up_res["completed"])
                self.assertEqual(up_res["size_bytes"], len(payload))

                # Browse uploaded file
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/drive/files?path=2026/2026-12-28") as r:
                    listing = json.loads(r.read().decode("utf-8"))
                    names = [e["name"] for e in listing["entries"]]
                    self.assertIn("VID_20261228_120000_00_099.mp4", names)

                # Delete uploaded file remotely
                del_req = urllib.request.Request(
                    f"http://127.0.0.1:{port}/api/drive/files?path=2026/2026-12-28/VID_20261228_120000_00_099.mp4",
                    method="DELETE",
                )
                with urllib.request.urlopen(del_req) as r:
                    del_res = json.loads(r.read().decode("utf-8"))
                    self.assertTrue(del_res["ok"])

                # Put drive to sleep
                sleep_req = urllib.request.Request(
                    f"http://127.0.0.1:{port}/api/drive/sleep",
                    data=b"{}",
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(sleep_req) as r:
                    s_res = json.loads(r.read().decode("utf-8"))
                    self.assertTrue(s_res["ok"])
                    self.assertEqual(s_res["drive"]["power_state"], "sleeping")
            finally:
                httpd.shutdown()
                httpd.server_close()


if __name__ == "__main__":
    unittest.main()
