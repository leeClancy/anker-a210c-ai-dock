#!/usr/bin/env python3
"""
Anker A210C (Desktop USB-C Hub) USB CDC 串口屏保协议库
- 零第三方串口依赖：原生 termios + select，支持 macOS (/dev/cu.usbmodem*) 与 Linux (/dev/ttyACM*)
- 屏幕规格：320x240 Baseline JPEG (<= 65520 bytes)，8 个 Flash 槽位，CRC-16/CCITT-FALSE 索引
"""

import glob
import io
import math
import os
import select
import struct
import termios
import time
import tty
from typing import Optional, Tuple

from PIL import Image


def crc16_ccitt_false(data: bytes) -> int:
    crc = 0xFFFF
    for b in data:
        crc ^= (b & 0xFF) << 8
        for _ in range(8):
            if crc & 0x8000:
                crc = ((crc << 1) ^ 0x1021) & 0xFFFF
            else:
                crc = (crc << 1) & 0xFFFF
    return crc & 0xFFFF


def find_a210c_port() -> str:
    """自动发现 Anker A210C USB CDC 串口"""
    candidates = sorted(glob.glob("/dev/cu.usbmodem*")) + sorted(glob.glob("/dev/ttyACM*"))
    if not candidates:
        raise FileNotFoundError("未找到 Anker A210C 串口 (/dev/cu.usbmodem* 或 /dev/ttyACM*)")
    for p in candidates:
        if "13401" in p:
            return p
    return candidates[0]


def encode_baseline_jpeg(img: Image.Image, max_bytes: int = 65520, quality: int = 94) -> bytes:
    """编码为 MCU 兼容的 320x240 4:4:4 Baseline JPEG"""
    if img.size != (320, 240):
        img = img.resize((320, 240), Image.Resampling.LANCZOS)
    q = quality
    while q >= 40:
        buf = io.BytesIO()
        img.convert("RGB").save(
            buf,
            format="JPEG",
            quality=q,
            subsampling=0,
            progressive=False,
            optimize=False,
        )
        data = buf.getvalue()
        if len(data) <= max_bytes:
            return data
        q -= 6
    raise RuntimeError("无法将 JPEG 压缩至 65520 字节以内")


class A210CClient:
    """Anker A210C CDC 串口通信客户端"""

    def __init__(self, port: str, baudrate: int = termios.B115200):
        self.port = port
        self.baudrate = baudrate
        self.fd: Optional[int] = None
        self._rx_buf = bytearray()

    def open(self) -> None:
        fd = os.open(self.port, os.O_RDWR | os.O_NOCTTY | os.O_NONBLOCK)
        tty.setraw(fd)
        attrs = termios.tcgetattr(fd)
        attrs[4] = self.baudrate
        attrs[5] = self.baudrate
        attrs[2] |= termios.CLOCAL | termios.CREAD
        attrs[2] &= ~(termios.PARENB | termios.CSTOPB | termios.CSIZE)
        attrs[2] |= termios.CS8
        termios.tcsetattr(fd, termios.TCSANOW, attrs)
        termios.tcflush(fd, termios.TCIOFLUSH)
        self.fd = fd

    def close(self) -> None:
        if self.fd is not None:
            try:
                self.write_all(bytes([0x02, 0x38, 0x00]))
            except Exception:
                pass
            os.close(self.fd)
            self.fd = None

    def __enter__(self) -> "A210CClient":
        self.open()
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()

    def flush_rx(self) -> None:
        self._rx_buf.clear()
        if self.fd is not None:
            termios.tcflush(self.fd, termios.TCIFLUSH)

    def write_all(self, data: bytes, drain: bool = False) -> None:
        assert self.fd is not None
        view = memoryview(data)
        sent = 0
        while sent < len(view):
            _, w, _ = select.select([], [self.fd], [], 2.0)
            if not w:
                raise TimeoutError("CDC 串口写入超时")
            try:
                n = os.write(self.fd, view[sent:])
                sent += n
            except BlockingIOError:
                continue
        if drain:
            termios.tcdrain(self.fd)

    def read_frame(self, prefix: bytes, length: int, timeout: float = 3.0) -> Optional[bytes]:
        assert self.fd is not None
        deadline = time.monotonic() + timeout
        while True:
            idx = self._rx_buf.find(prefix)
            if idx != -1:
                if idx > 0:
                    del self._rx_buf[:idx]
                if len(self._rx_buf) >= length:
                    frame = bytes(self._rx_buf[:length])
                    del self._rx_buf[:length]
                    return frame
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return None
            r, _, _ = select.select([self.fd], [], [], min(remaining, 0.05))
            if r:
                try:
                    chunk = os.read(self.fd, 4096)
                    if chunk:
                        self._rx_buf.extend(chunk)
                except BlockingIOError:
                    pass

    def send_heartbeat(self) -> Optional[bytes]:
        self.flush_rx()
        self.write_all(bytes([0x02, 0x38, 0x02]), drain=True)
        return self.read_frame(bytes([0x0A, 0x38]), 3, timeout=1.5)

    def read_screen_settings(self) -> Optional[dict]:
        self.flush_rx()
        self.write_all(bytes([0x02, 0x16]), drain=True)
        resp = self.read_frame(bytes([0x0A, 0x16]), 7, timeout=2.0)
        if not resp:
            return None
        return {
            "brightness": resp[2],
            "lockTime": resp[3],
            "language": resp[4],
            "screensaverOn": resp[5] == 1,
        }

    def query_current_screensaver(self) -> Optional[dict]:
        self.flush_rx()
        self.write_all(bytes([0x02, 0x18]), drain=True)
        resp = self.read_frame(bytes([0x0A, 0x18]), 5, timeout=2.5)
        if not resp:
            return None
        return {"slot": resp[2], "crc16": struct.unpack(">H", resp[3:5])[0]}

    def get_carousel_state(self) -> Optional[dict]:
        self.flush_rx()
        self.write_all(bytes([0x02, 0x1C]), drain=True)
        resp = self.read_frame(bytes([0x0A, 0x1C]), 8, timeout=2.5)
        if not resp:
            return None
        return {
            "enabled": resp[2] == 1,
            "count": resp[3],
            "slot": resp[4],
            "bitmap": resp[5],
            "intervalSeconds": struct.unpack(">H", resp[6:8])[0],
        }

    def set_screensaver_switch(self, enabled: bool) -> None:
        self.write_all(bytes([0x02, 0x1F, 1 if enabled else 0]), drain=True)
        time.sleep(0.03)

    def set_lock_screen_time(self, level: int) -> None:
        """设置硬件息屏时间档位：0=30s, 1=1min, 2=5min, 3=10min, 4=30min, 5=3h"""
        val = max(0, min(5, int(level)))
        self.write_all(bytes([0x02, 0x11, val]), drain=True)
        time.sleep(0.03)

    def set_brightness(self, level: int) -> None:
        val = max(10, min(100, int(level)))
        self.write_all(bytes([0x02, 0x12, val]), drain=True)
        time.sleep(0.02)

    def set_screensaver_by_crc(self, crc16: int) -> None:
        pkt = struct.pack(">BBH", 0x02, 0x19, crc16 & 0xFFFF)
        self.write_all(pkt, drain=True)

    def delete_screensaver_by_crc(self, crc16: int) -> Optional[int]:
        self.flush_rx()
        pkt = struct.pack(">BBH", 0x02, 0x1A, crc16 & 0xFFFF)
        self.write_all(pkt, drain=True)
        resp = self.read_frame(bytes([0x0A, 0x1A]), 3, timeout=5.0)
        return resp[2] if resp else None

    def push_screensaver(self, jpeg_bytes: bytes) -> Tuple[bool, int, float]:
        size = len(jpeg_bytes)
        if size == 0 or size > 65520:
            raise ValueError(f"JPEG 大小无效: {size} bytes (上限 65520)")

        crc16 = crc16_ccitt_false(jpeg_bytes)
        chunk_size = 55
        total_pkts = math.ceil(size / chunk_size)

        header = bytearray(32)
        header[0] = 0x02
        header[1] = 0x20
        header[2:5] = bytes([0xA1, 0x01, 0xFF])
        header[5:8] = bytes([0xA2, 0x05, 0x03])
        struct.pack_into(">I", header, 8, size)
        header[12:16] = bytes([0xA3, 0x02, 0x01, 0x00])
        header[16:19] = bytes([0xA4, 0x03, 0x02])
        struct.pack_into(">H", header, 19, chunk_size)
        header[21:24] = bytes([0xA5, 0x05, 0x03])
        struct.pack_into(">I", header, 24, total_pkts)
        header[28:30] = bytes([0xA6, 0x02])
        struct.pack_into(">H", header, 30, crc16)

        t0 = time.perf_counter()
        self.flush_rx()
        ok_header = False
        for attempt in range(4):
            if attempt > 0:
                time.sleep(0.35)
            self.write_all(bytes(header), drain=True)
            resp = self.read_frame(bytes([0x0A, 0x20]), 3, timeout=8.0)
            if resp and resp[2] == 0x00:
                ok_header = True
                break
            elif resp and resp[2] == 0x01:
                continue
            else:
                break

        if not ok_header:
            return False, crc16, time.perf_counter() - t0

        for seq in range(total_pkts):
            chunk = jpeg_bytes[seq * chunk_size : (seq + 1) * chunk_size]
            pkt = struct.pack(">BBI", 0x02, 0x21, seq) + chunk
            self.write_all(pkt, drain=(seq % 16 == 15 or seq == total_pkts - 1))

        deadline = time.monotonic() + 25.0
        while time.monotonic() < deadline:
            resp = self.read_frame(bytes([0x0A, 0x21]), 13, timeout=2.0)
            if not resp:
                continue
            status = resp[2]
            if status == 0x10:
                return True, crc16, time.perf_counter() - t0
            if status == 0x11:
                return False, crc16, time.perf_counter() - t0

        return False, crc16, time.perf_counter() - t0
