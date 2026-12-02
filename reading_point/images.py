"""本地小图片代号。

按题意，服务不需要真实扫描大图，只使用“本地小图片代号 + 形状数据”。
这里用标准库生成确定性的 16x16 小 PNG：

* 同一 ``seed`` 生成的字节完全一致 -> 同一 ``image_code``；
  因此不同手稿中扫描内容完全相同的页会得到相同代号（跨稿碰撞），
  而库内仍以各自的 ``page_id`` 区分页实例。
* ``image_code = img_<sha256(png) 前16位>`` 是内容寻址代号，
  小图文件保存在 ``<data>/images/<code>.png``。
"""

from __future__ import annotations

import hashlib
import struct
import zlib
from pathlib import Path

CODE_PREFIX = "img_"


def _png_chunk(tag: bytes, data: bytes) -> bytes:
    chunk = tag + data
    return (
        struct.pack(">I", len(data))
        + chunk
        + struct.pack(">I", zlib.crc32(chunk) & 0xFFFFFFFF)
    )


def tiny_png(seed: bytes | str, size: int = 16) -> bytes:
    """由种子确定性生成一张 RGB 小 PNG（无外部依赖）。"""
    if isinstance(seed, str):
        seed = seed.encode("utf-8")
    digest = hashlib.sha256(seed).digest()
    rows = bytearray()
    for y in range(size):
        rows.append(0)  # filter type 0 (None)
        for x in range(size):
            v = digest[(x * 7 + y * 13) % len(digest)]
            block = digest[((x // 4) + (y // 4)) % len(digest)]
            motif_bit = (block >> (((x // 2) + (y // 2)) % 8)) & 1
            r = (v + x * 12) & 0xFF
            g = (v + y * 17) & 0xFF
            b = (digest[(x + y) % len(digest)] + (x ^ y) * 9) & 0xFF
            if motif_bit:  # 画一个确定性的“扫描块”纹样
                r = (r // 2 + 60) & 0xFF
                g = (g // 2 + 120) & 0xFF
                b = (b // 2 + 90) & 0xFF
            rows.extend((r, g, b))
    ihdr = struct.pack(">IIBBBBB", size, size, 8, 2, 0, 0, 0)  # 8-bit RGB
    return (
        b"\x89PNG\r\n\x1a\n"
        + _png_chunk(b"IHDR", ihdr)
        + _png_chunk(b"IDAT", zlib.compress(bytes(rows), 9))
        + _png_chunk(b"IEND", b"")
    )


def code_for_png(png_bytes: bytes) -> str:
    return CODE_PREFIX + hashlib.sha256(png_bytes).hexdigest()[:16]


def code_for_seed(seed: bytes | str, size: int = 16) -> str:
    return code_for_png(tiny_png(seed, size))


class ImageStore:
    def __init__(self, root: str | Path):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)

    def put(self, seed: bytes | str, size: int = 16) -> tuple[str, bytes, Path]:
        """生成（或命中已存在的）小图，返回 ``(code, png_bytes, path)``。"""
        png = tiny_png(seed, size)
        code = code_for_png(png)
        path = self.root / f"{code}.png"
        if not path.exists():
            path.write_bytes(png)
        return code, png, path

    def path_for_code(self, code: str) -> Path | None:
        if not code or not code.startswith(CODE_PREFIX):
            return None
        path = self.root / f"{code}.png"
        return path if path.is_file() else None
