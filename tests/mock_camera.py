"""Mock Insta360 GO Ultra camera server (TCP:6666 protobuf + HTTP:80 with Range)."""

from __future__ import annotations

import socket
import struct
import threading
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from insta_sync.protocol import (
    CMD_DELETE_FILES,
    CMD_GET_FILE_LIST,
    PKT_KEEPALIVE,
    PKT_SYNC,
    TYPE_COMMAND,
    decode_fields,
    encode_field_string,
    encode_field_varint,
    pack_packet,
)


def _recv_exact(sock: socket.socket, n: int) -> bytes:
    buf = bytearray()
    while len(buf) < n:
        chunk = sock.recv(n - len(buf))
        if not chunk:
            raise EOFError()
        buf.extend(chunk)
    return bytes(buf)


class MockGoUltraCamera:
    """In-process mock camera that gates HTTP media downloads on an active TCP:6666 session."""

    def __init__(self, files: dict[str, bytes]):
        self.files: dict[str, bytes] = dict(files)
        self.deleted_uris: list[str] = []
        self._lock = threading.Lock()
        self._active_sessions = 0
        self._stop = threading.Event()

        # Bind ephemeral TCP port
        self._tcp_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._tcp_sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._tcp_sock.bind(("127.0.0.1", 0))
        self._tcp_sock.listen(5)
        self._tcp_sock.settimeout(0.5)
        self.tcp_port = self._tcp_sock.getsockname()[1]

        # Bind ephemeral HTTP port
        self._httpd = ThreadingHTTPServer(("127.0.0.1", 0), self._make_http_handler())
        self._httpd.daemon_threads = True
        self.http_port = self._httpd.server_address[1]

        self._tcp_thread = threading.Thread(target=self._tcp_accept_loop, daemon=True)
        self._http_thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)

    def start(self) -> "MockGoUltraCamera":
        self._tcp_thread.start()
        self._http_thread.start()
        return self

    def stop(self) -> None:
        self._stop.set()
        try:
            self._tcp_sock.close()
        except OSError:
            pass
        self._httpd.shutdown()
        self._httpd.server_close()

    def __enter__(self) -> "MockGoUltraCamera":
        return self.start()

    def __exit__(self, exc_type, exc, tb) -> None:
        self.stop()

    def _tcp_accept_loop(self) -> None:
        while not self._stop.is_set():
            try:
                conn, _ = self._tcp_sock.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            threading.Thread(target=self._handle_tcp_client, args=(conn,), daemon=True).start()

    def _handle_tcp_client(self, conn: socket.socket) -> None:
        conn.settimeout(5.0)
        session_open = False
        try:
            while not self._stop.is_set():
                try:
                    hdr = _recv_exact(conn, 4)
                except socket.timeout:
                    continue
                total_len = struct.unpack("<I", hdr)[0]
                payload = _recv_exact(conn, total_len - 4)

                if payload == PKT_SYNC:
                    if not session_open:
                        session_open = True
                        with self._lock:
                            self._active_sessions += 1
                    conn.sendall(pack_packet(PKT_SYNC))
                    continue

                if payload == PKT_KEEPALIVE:
                    conn.sendall(pack_packet(PKT_KEEPALIVE))
                    continue

                if payload.startswith(TYPE_COMMAND) and len(payload) >= 12:
                    cmd_id = struct.unpack("<H", payload[3:5])[0]
                    seq_bytes = payload[6:9]
                    proto = payload[12:]
                    resp_proto = self._dispatch_command(cmd_id, proto)
                    resp_pkt = (
                        TYPE_COMMAND
                        + struct.pack("<H", 200)
                        + b"\x02"
                        + seq_bytes
                        + b"\x80\x00\x00"
                        + resp_proto
                    )
                    conn.sendall(pack_packet(resp_pkt))
        except (EOFError, OSError):
            pass
        finally:
            if session_open:
                with self._lock:
                    self._active_sessions = max(0, self._active_sessions - 1)
            try:
                conn.close()
            except OSError:
                pass

    def _dispatch_command(self, cmd_id: int, proto: bytes) -> bytes:
        fields = decode_fields(proto)
        if cmd_id == CMD_GET_FILE_LIST:
            start = 0
            limit = 100
            for fnum, wire, val in fields:
                if fnum == 2 and wire == 0 and isinstance(val, int):
                    start = val
                elif fnum == 3 and wire == 0 and isinstance(val, int):
                    limit = val
            with self._lock:
                all_uris = sorted(self.files.keys())
            page = all_uris[start : start + limit]
            out = b"".join(encode_field_string(1, u) for u in page)
            out += encode_field_varint(2, len(all_uris))
            return out

        if cmd_id == CMD_DELETE_FILES:
            failed: list[str] = []
            with self._lock:
                for fnum, wire, val in fields:
                    if fnum == 1 and wire == 2 and isinstance(val, bytes):
                        uri = val.decode("utf-8")
                        if uri in self.files:
                            del self.files[uri]
                            self.deleted_uris.append(uri)
                        else:
                            failed.append(uri)
            return b"".join(encode_field_string(1, u) for u in failed)

        return b""

    def _make_http_handler(self):
        cam = self

        class MediaHandler(BaseHTTPRequestHandler):
            def log_message(self, fmt, *args):
                pass

            def _check_session(self) -> bool:
                with cam._lock:
                    if cam._active_sessions <= 0:
                        self.send_error(HTTPStatus.SERVICE_UNAVAILABLE, "TCP session required")
                        return False
                return True

            def do_HEAD(self) -> None:
                if not self._check_session():
                    return
                with cam._lock:
                    data = cam.files.get(self.path)
                if data is None:
                    self.send_error(HTTPStatus.NOT_FOUND)
                    return
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Length", str(len(data)))
                self.send_header("Accept-Ranges", "bytes")
                self.end_headers()

            def do_GET(self) -> None:
                if not self._check_session():
                    return
                with cam._lock:
                    data = cam.files.get(self.path)
                if data is None:
                    self.send_error(HTTPStatus.NOT_FOUND)
                    return

                rng = self.headers.get("Range")
                if rng and rng.startswith("bytes="):
                    spec = rng[len("bytes=") :].split("-", 1)
                    start = int(spec[0]) if spec[0] else 0
                    end = int(spec[1]) if len(spec) > 1 and spec[1] else len(data) - 1
                    end = min(end, len(data) - 1)
                    slice_data = data[start : end + 1]
                    self.send_response(HTTPStatus.PARTIAL_CONTENT)
                    self.send_header("Content-Range", f"bytes {start}-{end}/{len(data)}")
                    self.send_header("Content-Length", str(len(slice_data)))
                    self.end_headers()
                    self.wfile.write(slice_data)
                    return

                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Length", str(len(data)))
                self.send_header("Accept-Ranges", "bytes")
                self.end_headers()
                self.wfile.write(data)

        return MediaHandler
