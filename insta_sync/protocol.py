"""Insta360 GO Ultra TCP:6666 control protocol client (zero external dependencies).

Protocol overview:
- Framing: [u32 LE total_len (len(payload) + 4)][payload]
- Sync handshake: b"\\x06\\x00\\x00syNceNdinS" (echoed by camera)
- Keepalive: b"\\x05\\x00\\x00" sent every 2 seconds (HTTP:80 only responds while alive)
- Command packet:
    b"\\x04\\x00\\x00" | cmd_id (u16 LE) | b"\\x02" | seq (3-byte LE) | b"\\x80\\x00\\x00" | protobuf
- Response packet:
    bytes 0..3: b"\\x04\\x00\\x00"
    bytes 3..5: status code (u16 LE, 200 = OK)
    bytes 6..9: seq (3-byte LE)
    bytes 12..: protobuf payload

Commands used:
- CMD_DELETE_FILES = 12
    Request  DeleteFiles     { repeated string uri = 1; }
    Response DeleteFilesResp { repeated string fail_uri = 1; }
- CMD_GET_FILE_LIST = 13
    Request  GetFileList     { uint32 media_type = 1; uint32 start = 2; uint32 limit = 3; }
    Response GetFileListResp { repeated string uri = 1; uint32 total_count = 2; }
"""

from __future__ import annotations

import logging
import socket
import struct
import threading
import time
from typing import Iterable

log = logging.getLogger("insta_sync.protocol")

PKT_SYNC = b"\x06\x00\x00syNceNdinS"
PKT_KEEPALIVE = b"\x05\x00\x00"
TYPE_COMMAND = b"\x04\x00\x00"

CMD_DELETE_FILES = 12
CMD_GET_FILE_LIST = 13

MEDIA_VIDEO_AND_PHOTO = 2

KEEPALIVE_INTERVAL = 2.0
DEFAULT_RESPONSE_TIMEOUT = 10.0


class ProtocolError(RuntimeError):
    """Raised when camera TCP:6666 communication fails."""


def encode_varint(value: int) -> bytes:
    if value < 0:
        raise ValueError("varint must be non-negative")
    out = bytearray()
    while True:
        byte = value & 0x7F
        value >>= 7
        if value:
            out.append(byte | 0x80)
        else:
            out.append(byte)
            return bytes(out)


def encode_field_varint(field_num: int, value: int) -> bytes:
    return encode_varint((field_num << 3) | 0) + encode_varint(value)


def encode_field_bytes(field_num: int, data: bytes) -> bytes:
    return encode_varint((field_num << 3) | 2) + encode_varint(len(data)) + data


def encode_field_string(field_num: int, text: str) -> bytes:
    return encode_field_bytes(field_num, text.encode("utf-8"))


def decode_fields(body: bytes) -> list[tuple[int, int, int | bytes]]:
    fields: list[tuple[int, int, int | bytes]] = []
    i = 0
    n = len(body)
    while i < n:
        tag = 0
        shift = 0
        while i < n:
            b = body[i]
            i += 1
            tag |= (b & 0x7F) << shift
            shift += 7
            if not (b & 0x80):
                break
        field_num, wire = tag >> 3, tag & 7
        if wire == 0:
            val = 0
            shift = 0
            while i < n:
                b = body[i]
                i += 1
                val |= (b & 0x7F) << shift
                shift += 7
                if not (b & 0x80):
                    break
            fields.append((field_num, wire, val))
        elif wire == 2:
            length = 0
            shift = 0
            while i < n:
                b = body[i]
                i += 1
                length |= (b & 0x7F) << shift
                shift += 7
                if not (b & 0x80):
                    break
            fields.append((field_num, wire, body[i : i + length]))
            i += length
        elif wire == 1:
            fields.append((field_num, wire, body[i : i + 8]))
            i += 8
        elif wire == 5:
            fields.append((field_num, wire, body[i : i + 4]))
            i += 4
        else:
            break
    return fields


def pack_packet(payload: bytes) -> bytes:
    return struct.pack("<I", len(payload) + 4) + payload


def make_command(cmd_id: int, seq: int, proto: bytes = b"") -> bytes:
    return (
        TYPE_COMMAND
        + struct.pack("<H", cmd_id)
        + b"\x02"
        + struct.pack("<I", seq)[:3]
        + b"\x80\x00\x00"
        + proto
    )


def _recv_exact(sock: socket.socket, size: int) -> bytes:
    buf = bytearray()
    while len(buf) < size:
        chunk = sock.recv(size - len(buf))
        if not chunk:
            raise ConnectionError("Camera closed TCP connection")
        buf.extend(chunk)
    return bytes(buf)


class GoUltraClient:
    """Maintains an active TCP:6666 control session with an Insta360 GO Ultra."""

    def __init__(
        self,
        host: str = "192.168.42.1",
        port: int = 6666,
        connect_timeout: float = 8.0,
        response_timeout: float = DEFAULT_RESPONSE_TIMEOUT,
    ):
        self.host = host
        self.port = port
        self.connect_timeout = connect_timeout
        self.response_timeout = response_timeout

        self._sock: socket.socket | None = None
        self._send_lock = threading.Lock()
        self._pending_lock = threading.Lock()
        self._pending: dict[int, tuple[threading.Event, list[tuple[int, bytes]]]] = {}
        self._sync_event = threading.Event()
        self._stop_event = threading.Event()
        self._seq = 0
        self._reader_thread: threading.Thread | None = None
        self._keepalive_thread: threading.Thread | None = None
        self._last_error: str | None = None

    @property
    def is_connected(self) -> bool:
        return self._sock is not None and not self._stop_event.is_set() and self._sync_event.is_set()

    def __enter__(self) -> "GoUltraClient":
        self.connect()
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()

    def connect(self) -> None:
        self.close()
        self._stop_event.clear()
        self._sync_event.clear()
        self._last_error = None

        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.settimeout(self.connect_timeout)
        try:
            sock.connect((self.host, self.port))
            sock.settimeout(3.0)
        except OSError as exc:
            sock.close()
            raise ProtocolError(f"无法连接相机控制端口 {self.host}:{self.port}: {exc}") from exc

        self._sock = sock
        self._reader_thread = threading.Thread(target=self._reader_loop, name="insta-reader", daemon=True)
        self._reader_thread.start()

        self._send_raw(PKT_SYNC)
        if not self._sync_event.wait(timeout=self.connect_timeout):
            err = self._last_error or "等待相机同步握手超时"
            self.close()
            raise ProtocolError(err)

        self._keepalive_thread = threading.Thread(
            target=self._keepalive_loop, name="insta-keepalive", daemon=True
        )
        self._keepalive_thread.start()
        log.info("Connected to Insta360 GO Ultra at %s:%d", self.host, self.port)

    def close(self) -> None:
        self._stop_event.set()
        sock = self._sock
        self._sock = None
        if sock is not None:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            try:
                sock.close()
            except OSError:
                pass
        with self._pending_lock:
            for ev, _ in self._pending.values():
                ev.set()
            self._pending.clear()

    def _send_raw(self, payload: bytes) -> None:
        sock = self._sock
        if sock is None or self._stop_event.is_set():
            raise ProtocolError("相机 TCP 会话未连接")
        packet = pack_packet(payload)
        with self._send_lock:
            try:
                sock.sendall(packet)
            except OSError as exc:
                self._last_error = str(exc)
                self._stop_event.set()
                raise ProtocolError(f"发送数据到相机失败: {exc}") from exc

    def _reader_loop(self) -> None:
        sock = self._sock
        if sock is None:
            return
        while not self._stop_event.is_set():
            try:
                hdr = _recv_exact(sock, 4)
                total_len = struct.unpack("<I", hdr)[0]
                if total_len < 4 or total_len > 64 * 1024 * 1024:
                    raise ProtocolError(f"异常数据包长度: {total_len}")
                payload = _recv_exact(sock, total_len - 4)
            except socket.timeout:
                continue
            except Exception as exc:
                if not self._stop_event.is_set():
                    self._last_error = str(exc)
                    log.debug("Reader loop ended: %s", exc)
                    self._stop_event.set()
                break

            self._handle_packet(payload)

        # Wake up any waiters on disconnect
        with self._pending_lock:
            for ev, _ in self._pending.values():
                ev.set()

    def _handle_packet(self, payload: bytes) -> None:
        if payload.startswith(b"\x06\x00\x00"):
            self._sync_event.set()
            return
        if payload.startswith(PKT_KEEPALIVE):
            return
        if payload.startswith(TYPE_COMMAND) and len(payload) >= 12:
            code = struct.unpack("<H", payload[3:5])[0]
            seq = struct.unpack("<I", payload[6:9] + b"\x00")[0]
            body = payload[12:]
            with self._pending_lock:
                entry = self._pending.get(seq)
                if entry is not None:
                    ev, box = entry
                    box.append((code, body))
                    ev.set()

    def _keepalive_loop(self) -> None:
        while not self._stop_event.wait(KEEPALIVE_INTERVAL):
            try:
                self._send_raw(PKT_KEEPALIVE)
            except ProtocolError:
                break

    def send_command(self, cmd_id: int, proto: bytes = b"", timeout: float | None = None) -> bytes:
        if not self.is_connected:
            raise ProtocolError("相机控制会话已断开")

        with self._pending_lock:
            self._seq = (self._seq + 1) & 0xFFFFFF
            if self._seq == 0:
                self._seq = 1
            seq = self._seq
            ev = threading.Event()
            box: list[tuple[int, bytes]] = []
            self._pending[seq] = (ev, box)

        try:
            self._send_raw(make_command(cmd_id, seq, proto))
            wait_sec = timeout if timeout is not None else self.response_timeout
            if not ev.wait(timeout=wait_sec):
                raise ProtocolError(f"相机命令 {cmd_id} 响应超时 ({wait_sec}s)")
            if not box:
                raise ProtocolError(f"等待命令 {cmd_id} 响应时连接断开: {self._last_error or 'unknown'}")
            code, body = box[0]
            if code != 200:
                raise ProtocolError(f"相机命令 {cmd_id} 返回错误码 {code}")
            return body
        finally:
            with self._pending_lock:
                self._pending.pop(seq, None)

    def list_files(self, media_type: int = MEDIA_VIDEO_AND_PHOTO, page_size: int = 100) -> list[str]:
        """Return all media URIs on the camera (paginated)."""
        uris: list[str] = []
        seen: set[str] = set()
        start = 0

        while True:
            req = (
                encode_field_varint(1, media_type)
                + encode_field_varint(2, start)
                + encode_field_varint(3, page_size)
            )
            resp = self.send_command(CMD_GET_FILE_LIST, req)
            page_uris: list[str] = []
            total_count: int | None = None
            for fnum, wire, val in decode_fields(resp):
                if fnum == 1 and wire == 2 and isinstance(val, bytes):
                    uri = val.decode("utf-8", errors="replace")
                    page_uris.append(uri)
                elif fnum == 2 and wire == 0 and isinstance(val, int):
                    total_count = val

            for uri in page_uris:
                if uri not in seen:
                    seen.add(uri)
                    uris.append(uri)

            if not page_uris:
                break
            start += len(page_uris)
            if total_count is not None and start >= total_count:
                break
            if len(page_uris) < page_size:
                break

        return uris

    def delete_files(self, uris: Iterable[str], batch_size: int = 20) -> tuple[list[str], list[str]]:
        """Delete files on camera via CMD_DELETE_FILES (12).

        Returns (deleted_uris, failed_uris).
        """
        uri_list = list(uris)
        deleted: list[str] = []
        failed: list[str] = []

        for idx in range(0, len(uri_list), batch_size):
            batch = uri_list[idx : idx + batch_size]
            proto = b"".join(encode_field_string(1, u) for u in batch)
            resp = self.send_command(CMD_DELETE_FILES, proto, timeout=20.0)
            batch_failed: set[str] = set()
            for fnum, wire, val in decode_fields(resp):
                if fnum == 1 and wire == 2 and isinstance(val, bytes):
                    batch_failed.add(val.decode("utf-8", errors="replace"))
            for u in batch:
                if u in batch_failed:
                    failed.append(u)
                else:
                    deleted.append(u)

        return deleted, failed
