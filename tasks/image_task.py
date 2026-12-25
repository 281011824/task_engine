"""任务 8 — 图像处理任务（纯 stdlib 手动构造 PNG + base64）。

演示场景：
  ① 生成一张 100×100 的"波形图"PNG（像素数据直接用 struct + zlib 压缩）
  ② 不用 Pillow / OpenCV — 零外部依赖
  ③ 把生成的 base64 存在 last_result 里，监控端点可以直接看到

零外部依赖（只用 struct / zlib / base64）。
"""

from __future__ import annotations

import base64
import struct
import time
import zlib

from task_engine import ThreadService


class _PngWriter:
    """最小 PNG 编码器：生成 8-bit RGBA 位图。"""

    def __init__(self, width: int, height: int, pixels: bytes):
        self.w = width
        self.h = height
        self.pixels = pixels  # RGBA 原始字节，长度 = w * h * 4

    def _chunk(self, tag: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(tag + data) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", crc)

    def encode(self) -> bytes:
        sig = b"\x89PNG\r\n\x1a\n"
        ihdr = struct.pack(">IIBBBBB", self.w, self.h, 8, 6, 0, 0, 0)  # 8bit RGBA
        # 每行前加一个 filter byte (0 = None)
        raw = b"".join(
            b"\x00" + self.pixels[i * self.w * 4 : (i + 1) * self.w * 4]
            for i in range(self.h)
        )
        idat = zlib.compress(raw, 9)
        return (
            sig
            + self._chunk(b"IHDR", ihdr)
            + self._chunk(b"IDAT", idat)
            + self._chunk(b"IEND", b"")
        )


def _generate_wave(width: int, height: int, phase: float) -> bytes:
    """用正弦波生成 RGB 像素字节。"""
    import math

    buf = bytearray(width * height * 4)
    cx, cy = width / 2.0, height / 2.0
    idx = 0
    for y in range(height):
        for x in range(width):
            dx, dy = x - cx, y - cy
            dist = math.sqrt(dx * dx + dy * dy)
            wave = math.sin(dist * 0.2 + phase)  # 距离衰减 + 相位
            r = int(128 + 127 * wave)
            g = int(128 + 127 * math.cos(wave + phase))
            b = int(128 + 127 * math.sin(x * 0.1 + y * 0.1 + phase))
            buf[idx] = r
            buf[idx + 1] = g
            buf[idx + 2] = b
            buf[idx + 3] = 255  # alpha fully opaque
            idx += 4
    return bytes(buf)


class ImageTask(ThreadService):
    """每 10 秒生成一张带旋转相位的波形 PNG，保存 base64。"""

    name = "image"
    remote_invocable = True

    def __init__(self, *, width: int = 100, height: int = 100, **kwargs):
        super().__init__(**kwargs)
        self._w = width
        self._h = height
        self._phase = 0.0  # 每次 run_once 递增，让图"动"起来

    def run_once(self):
        t0 = time.time()
        self._phase += 0.3
        pixels = _generate_wave(self._w, self._h, self._phase)
        png_bytes = _PngWriter(self._w, self._h, pixels).encode()
        b64 = base64.b64encode(png_bytes).decode("ascii")

        self.last_result = {
            "width": self._w,
            "height": self._h,
            "phase": round(self._phase, 3),
            "png_bytes": len(png_bytes),
            "base64_len": len(b64),
            "elapsed_ms": round((time.time() - t0) * 1000, 2),
            "base64": b64,  # 监控端点可以直接拿到
        }
        self.logger.info(
            "image: %dx%d PNG, %dB (%.1fms)",
            self._w,
            self._h,
            len(png_bytes),
            self.last_result["elapsed_ms"],
        )

    def idle_seconds(self) -> float:
        return 10.0
