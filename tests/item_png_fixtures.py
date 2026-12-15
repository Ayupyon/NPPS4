"""Identical stdlib PNG chunk fixtures for runtime and authoring validation."""

import struct
import zlib


def chunk(kind: bytes, payload: bytes) -> bytes:
    return struct.pack(">I", len(payload)) + kind + payload + struct.pack(">I", zlib.crc32(kind + payload))


def rgba_png(width: int, height: int, last_filter: int = 0) -> bytes:
    """Generate scanlines without allocating a full high-resolution raster."""
    header = struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0)
    row = bytes(4 * width + 1)
    encoder = zlib.compressobj(level=1)
    pixels = b"".join(encoder.compress(row) for _ in range(height - 1))
    pixels += encoder.compress(bytes([last_filter]) + row[1:]) + encoder.flush()
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header) + chunk(b"IDAT", pixels) + chunk(b"IEND", b"")


def indexed_cases() -> tuple[dict[str, bytes], dict[str, bytes]]:
    signature = b"\x89PNG\r\n\x1a\n"
    header = chunk(b"IHDR", struct.pack(">IIBBBBB", 1, 1, 8, 3, 0, 0, 0))
    palette = chunk(b"PLTE", b"\x00\x00\x00")
    compressed = zlib.compress(b"\x00\x00")
    pixels = chunk(b"IDAT", compressed)
    end = chunk(b"IEND", b"")
    first = chunk(b"IDAT", compressed[:3])
    last = chunk(b"IDAT", compressed[3:])
    valid = {
        "indexed": signature + header + palette + pixels + end,
        "consecutive IDAT": signature + header + palette + first + last + end,
    }
    invalid = {
        "missing palette": signature + header + pixels + end,
        "empty palette": signature + header + chunk(b"PLTE", b"") + pixels + end,
        "incomplete palette entry": signature + header + chunk(b"PLTE", b"xx") + pixels + end,
        "oversized palette": signature + header + chunk(b"PLTE", b"x" * 771) + pixels + end,
        "palette exceeds bit depth": signature
        + chunk(b"IHDR", struct.pack(">IIBBBBB", 1, 1, 1, 3, 0, 0, 0))
        + chunk(b"PLTE", b"x" * 9)
        + pixels
        + end,
        "late palette": signature + header + pixels + palette + end,
        "duplicate palette": signature + header + palette + palette + pixels + end,
        "unknown critical": signature + header + chunk(b"ABCD", b"") + palette + pixels + end,
        "nonconsecutive IDAT": signature + header + palette + first + chunk(b"tEXt", b"key\x00value") + last + end,
        "late color metadata": signature + header + palette + chunk(b"gAMA", b"\x00" * 4) + pixels + end,
        "invalid chunk type": signature + header + chunk(b"ab1d", b"") + palette + pixels + end,
    }
    return valid, invalid
