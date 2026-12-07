"""XTH / XTCH binary encoder and decoder for Xteink X3/X4 & CrossPoint Reader."""

from __future__ import annotations

import hashlib
import struct
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable, List, Optional, Sequence, Tuple

import numpy as np
from PIL import Image

XTC_MAGIC = b"XTC\x00"
XTCH_MAGIC = b"XTCH"
XTG_MAGIC = b"XTG\x00"
XTH_MAGIC = b"XTH\x00"

# Xteink e-paper 2-bit LUT mapping:
#   value 0 (00, bit1=0, bit2=0) -> White
#   value 1 (01, bit1=0, bit2=1) -> Dark Grey
#   value 2 (10, bit1=1, bit2=0) -> Light Grey
#   value 3 (11, bit1=1, bit2=1) -> Black
LUT_TO_GRAY = np.array([255, 85, 170, 0], dtype=np.uint8)


@dataclass
class Chapter:
    name: str
    start_page: int  # 0-based
    end_page: int    # 0-based inclusive


@dataclass
class BookMetadata:
    title: str
    author: str = ""
    publisher: str = ""
    language: str = "en-US"
    cover_page: int = 0


def _pad_utf8(text: str, size: int) -> bytes:
    raw = text.encode("utf-8", errors="ignore")[: size - 1]
    return raw + b"\x00" * (size - len(raw))


def quantize_4level(gray: np.ndarray, dither: bool = False) -> np.ndarray:
    """Map 8-bit grayscale (0=black, 255=white) to XTH LUT codes {0,1,2,3}."""
    if not dither:
        q = np.zeros_like(gray, dtype=np.uint8)
        q[(gray >= 150) & (gray < 224)] = 2  # Light Grey
        q[(gray >= 75) & (gray < 150)] = 1   # Dark Grey
        q[gray < 75] = 3                     # Black
        return q

    # Floyd-Steinberg 4-level dithering onto [0, 85, 170, 255]
    img = gray.astype(np.float32).copy()
    h, w = img.shape
    levels = np.array([0.0, 85.0, 170.0, 255.0], dtype=np.float32)
    lut_codes = np.array([3, 1, 2, 0], dtype=np.uint8)
    out = np.zeros((h, w), dtype=np.uint8)

    for y in range(h):
        row = img[y]
        next_row = img[y + 1] if y + 1 < h else None
        for x in range(w):
            old = row[x]
            if old < 42.5:
                idx = 0
            elif old < 127.5:
                idx = 1
            elif old < 212.5:
                idx = 2
            else:
                idx = 3
            new_val = levels[idx]
            out[y, x] = lut_codes[idx]
            err = old - new_val
            if x + 1 < w:
                row[x + 1] += err * (7.0 / 16.0)
            if next_row is not None:
                if x > 0:
                    next_row[x - 1] += err * (3.0 / 16.0)
                next_row[x] += err * (5.0 / 16.0)
                if x + 1 < w:
                    next_row[x + 1] += err * (1.0 / 16.0)
    return out


def encode_xth_page(image: Image.Image, dither: bool = False) -> bytes:
    """Encode a PIL Image into a single XTH (22-byte header + 2 vertical bitplanes) block."""
    gray_img = image.convert("L")
    w, h = gray_img.size
    arr = np.asarray(gray_img, dtype=np.uint8)
    q = quantize_4level(arr, dither=dither)

    pad_h = (8 - (h % 8)) % 8
    if pad_h:
        q = np.pad(q, ((0, pad_h), (0, 0)), mode="constant", constant_values=0)

    b1 = (q >> 1) & 1
    b2 = q & 1

    # Vertical scan order (column-major), right-to-left (x = w-1 down to 0),
    # MSB = topmost pixel in each 8-pixel vertical byte.
    plane1 = np.packbits(b1[:, ::-1].T, axis=1, bitorder="big").tobytes()
    plane2 = np.packbits(b2[:, ::-1].T, axis=1, bitorder="big").tobytes()
    payload = plane1 + plane2

    md5_8 = hashlib.md5(payload).digest()[:8]
    header = struct.pack(
        "<4sHHBBI8s",
        XTH_MAGIC,
        w,
        h,
        0,  # colorMode
        0,  # compression
        len(payload),
        md5_8,
    )
    assert len(header) == 22
    return header + payload


def decode_xth_page(blob: bytes) -> Image.Image:
    """Decode an XTH page block back into an 8-bit grayscale PIL Image (for verification)."""
    magic, w, h, color_mode, comp, data_size, _ = struct.unpack("<4sHHBBI8s", blob[:22])
    if magic != XTH_MAGIC:
        raise ValueError(f"Invalid XTH magic: {magic!r}")
    if comp != 0:
        raise ValueError(f"Unsupported XTH compression: {comp}")
    payload = blob[22 : 22 + data_size]
    col_bytes = (h + 7) // 8
    plane_size = w * col_bytes
    if len(payload) != plane_size * 2:
        raise ValueError(f"Unexpected XTH payload size: {len(payload)} != {plane_size * 2}")

    p1 = np.frombuffer(payload[:plane_size], dtype=np.uint8).reshape(w, col_bytes)
    p2 = np.frombuffer(payload[plane_size:], dtype=np.uint8).reshape(w, col_bytes)

    b1 = np.unpackbits(p1, axis=1, bitorder="big")[:, :h].T[:, ::-1]
    b2 = np.unpackbits(p2, axis=1, bitorder="big")[:, :h].T[:, ::-1]
    q = (b1 << 1) | b2
    gray = LUT_TO_GRAY[q]
    return Image.fromarray(gray, mode="L")


def write_xtch(
    output_path: Path,
    pages: Sequence[Image.Image],
    metadata: BookMetadata,
    chapters: Optional[Sequence[Chapter]] = None,
    dither: bool = False,
) -> Path:
    """Pack PIL Images into an XTCH (2-bit grayscale) container file."""
    if not pages:
        raise ValueError("Cannot build XTCH with 0 pages")

    chapters_list: List[Chapter] = list(chapters or [])
    xth_blobs: List[Tuple[int, int, bytes]] = []
    for img in pages:
        w, h = img.size
        blob = encode_xth_page(img, dither=dither)
        xth_blobs.append((w, h, blob))

    header_size = 56
    metadata_offset = header_size
    metadata_size = 256

    has_chapters = 1 if chapters_list else 0
    chapter_offset = metadata_offset + metadata_size if has_chapters else 0
    chapter_table_size = len(chapters_list) * 96

    page_table_offset = metadata_offset + metadata_size + chapter_table_size
    page_table_size = len(xth_blobs) * 16
    data_offset = page_table_offset + page_table_size

    header = struct.pack(
        "<4sBBHBBBBIQQQQII",
        XTCH_MAGIC,
        1,  # versionMajor
        0,  # versionMinor
        len(xth_blobs),
        0,  # readDirection: 0 = LTR
        1,  # hasMetadata
        0,  # hasThumbnails
        has_chapters,
        0,  # currentPage
        metadata_offset,
        page_table_offset,
        data_offset,
        0,  # thumbOffset
        chapter_offset,
        0,  # padding
    )
    assert len(header) == 56

    meta_block = struct.pack(
        "<128s64s32s16sIHH8s",
        _pad_utf8(metadata.title, 128),
        _pad_utf8(metadata.author, 64),
        _pad_utf8(metadata.publisher, 32),
        _pad_utf8(metadata.language, 16),
        int(time.time()),
        metadata.cover_page,
        len(chapters_list),
        b"\x00" * 8,
    )
    assert len(meta_block) == 256

    chapter_blocks = bytearray()
    for ch in chapters_list:
        entry = struct.pack(
            "<80sHHIII",
            _pad_utf8(ch.name, 80),
            ch.start_page,
            ch.end_page,
            0,
            0,
            0,
        )
        assert len(entry) == 96
        chapter_blocks.extend(entry)

    page_table = bytearray()
    cur_offset = data_offset
    for w, h, blob in xth_blobs:
        entry = struct.pack("<QIHH", cur_offset, len(blob), w, h)
        assert len(entry) == 16
        page_table.extend(entry)
        cur_offset += len(blob)

    output_path.parent.mkdir(parents=True, exist_ok=True)
    with output_path.open("wb") as f:
        f.write(header)
        f.write(meta_block)
        if chapter_blocks:
            f.write(chapter_blocks)
        f.write(page_table)
        for _, _, blob in xth_blobs:
            f.write(blob)

    return output_path


def verify_xtch(xtch_path: Path, sample_out_dir: Optional[Path] = None) -> int:
    """Parse an XTCH file back to verify headers, offsets, and XTH page decoding."""
    data = xtch_path.read_bytes()
    (
        magic,
        v_maj,
        v_min,
        page_count,
        _dir,
        _has_meta,
        _has_thumb,
        _has_ch,
        _cur,
        _meta_off,
        pt_off,
        _data_off,
        _thumb_off,
        _ch_off,
        _pad,
    ) = struct.unpack("<4sBBHBBBBIQQQQII", data[:56])

    if magic != XTCH_MAGIC:
        raise ValueError(f"Expected XTCH magic, got {magic!r}")

    for i in range(page_count):
        off, size, w, h = struct.unpack("<QIHH", data[pt_off + i * 16 : pt_off + (i + 1) * 16])
        img = decode_xth_page(data[off : off + size])
        if img.size != (w, h):
            raise ValueError(f"Page {i} decoded size {img.size} != ({w}, {h})")
        if sample_out_dir is not None:
            sample_out_dir.mkdir(parents=True, exist_ok=True)
            img.save(sample_out_dir / f"decoded_{i + 1:03d}.png")

    return page_count
