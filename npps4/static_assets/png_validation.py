"""Validate canonical PNG source images without external dependencies."""

import base64
import binascii
import collections.abc
import struct
import zlib


def _require_png(condition: object, message: str) -> None:
    if not condition:
        raise ValueError(message)


def validate_png(content: bytes, *, crop_source: bool = False) -> None:
    """Validate the PNG. Only free-crop originals may exceed the item pixel limits."""
    _require_png(
        content.startswith(b"\x89PNG\r\n\x1a\n") and len(content) <= 20 * 1024**2,
        "Expected a PNG image under 20 MiB",
    )
    position = 8
    kinds = []
    compressed = bytearray()
    header = b""
    while position + 12 <= len(content):
        length, kind = struct.unpack_from(">I4s", content, position)
        end = position + 12 + length
        _require_png(end <= len(content), "Truncated PNG chunk")
        payload = content[position + 8 : end - 4]
        _require_png(
            zlib.crc32(kind + payload) == struct.unpack_from(">I", content, end - 4)[0],
            "Invalid PNG CRC",
        )
        if not kinds:
            _require_png(kind == b"IHDR" and length == 13, "Missing PNG IHDR")
            header = payload
            width, height = struct.unpack_from(">II", payload)
            _require_png(0 < width < 2**31 and 0 < height < 2**31, "Invalid PNG dimensions")
            if not crop_source:
                _require_png(max(width, height) <= 8192, "Invalid PNG dimensions")
        validate_png_chunk(kind, payload, kinds, header)
        if kind == b"IDAT":
            compressed.extend(payload)
        _require_png(kind != b"IHDR" or not kinds, "Duplicate PNG IHDR")
        kinds.append(kind)
        position = end
        if kind == b"IEND":
            _require_png(
                length == 0 and position == len(content) and b"IDAT" in kinds,
                "Invalid PNG IEND or missing IDAT",
            )
            validate_png_pixels(header, bytes(compressed), crop_source=crop_source)
            return
    raise ValueError("Missing PNG IEND")


def validate_png_chunk(kind: bytes, payload: bytes, previous: list[bytes], header: bytes) -> None:
    """Check PNG critical chunks, palette bounds and image-data ordering."""
    _require_png(
        all(65 <= character <= 90 or 97 <= character <= 122 for character in kind) and not kind[2] & 32,
        "Invalid PNG chunk type",
    )
    _require_png(kind[0] & 32 or kind in (b"IHDR", b"PLTE", b"IDAT", b"IEND"), "Unknown PNG critical chunk")
    depth, color = header[8:10]
    if kind == b"PLTE":
        _require_png(b"PLTE" not in previous and b"IDAT" not in previous, "Invalid PNG palette ordering")
        _require_png(
            color not in (0, 4) and 0 < len(payload) <= 768 and len(payload) % 3 == 0, "Invalid PNG palette length"
        )
        _require_png(color != 3 or len(payload) // 3 <= 2**depth, "PNG palette exceeds indexed bit depth")
    if kind == b"IDAT":
        _require_png(color != 3 or b"PLTE" in previous, "Indexed PNG requires PLTE before IDAT")
        _require_png(b"IDAT" not in previous or previous[-1] == b"IDAT", "Nonconsecutive PNG IDAT chunks")
    if kind in (b"cHRM", b"gAMA", b"iCCP", b"sBIT", b"sRGB"):
        _require_png(b"PLTE" not in previous and b"IDAT" not in previous, "Invalid PNG color chunk ordering")
    if kind in (b"bKGD", b"hIST", b"tRNS", b"pHYs", b"sPLT"):
        _require_png(b"IDAT" not in previous, "Invalid PNG ancillary chunk ordering")
    if kind == b"hIST" or (color == 3 and kind in (b"bKGD", b"tRNS")):
        _require_png(b"PLTE" in previous, "PNG palette must precede dependent chunks")


def _png_blocks(compressed: bytes) -> collections.abc.Iterator[bytes]:
    """Limit both the inflater output and the unconsumed input copied per call."""
    decoder = zlib.decompressobj()
    try:
        for offset in range(0, len(compressed), 65536):
            pending = compressed[offset : offset + 65536]
            while pending:
                block = decoder.decompress(pending, 256 * 1024)
                _require_png(not decoder.unused_data, "Invalid PNG pixel stream size")
                pending = decoder.unconsumed_tail
                if block:
                    yield block
    except zlib.error as error:
        raise ValueError("Invalid PNG compressed pixels") from error
    _require_png(decoder.eof, "Invalid PNG pixel stream size")


def validate_png_pixels(header: bytes, compressed: bytes, *, crop_source: bool = False) -> None:
    """Check scanline lengths and filters across block and Adam7 pass boundaries."""
    width, height, depth, color, compression, filtering, interlace = struct.unpack(">IIBBBBB", header)
    depths = {0: (1, 2, 4, 8, 16), 2: (8, 16), 3: (1, 2, 4, 8), 4: (8, 16), 6: (8, 16)}
    _require_png(
        color in depths and depth in depths[color] and compression == 0 and filtering == 0 and interlace in (0, 1),
        "Invalid PNG IHDR format",
    )
    channels = {0: 1, 2: 3, 3: 1, 4: 2, 6: 4}[color]
    passes = (
        [(0, 0, 1, 1)]
        if interlace == 0
        else [
            (0, 0, 8, 8),
            (4, 0, 8, 8),
            (0, 4, 4, 8),
            (2, 0, 4, 4),
            (0, 2, 2, 4),
            (1, 0, 2, 2),
            (0, 1, 1, 2),
        ]
    )
    rows = []
    for start_x, start_y, step_x, step_y in passes:
        columns = max(0, (width - start_x + step_x - 1) // step_x)
        count = max(0, (height - start_y + step_y - 1) // step_y)
        if columns and count:
            rows.append((1 + (columns * channels * depth + 7) // 8, count))
    if not crop_source:
        expected = sum(size * count for size, count in rows)
        _require_png(expected <= 64 * 1024**2, "PNG decoded image exceeds 64 MiB")
    blocks = _png_blocks(compressed)
    block = b""
    for size, count in rows:
        remaining = size * count
        while remaining:
            if not block:
                block = next(blocks, b"")
                _require_png(block, "Invalid PNG pixel stream size")
            length = min(len(block), remaining)
            # Each pass ends on a row boundary, so the remainder locates the next filter byte.
            filters = block[remaining % size : length : size]
            _require_png(max(filters, default=0) <= 4, "Invalid PNG scanline filter")
            remaining -= length
            block = block[length:]
    _require_png(not block and not next(blocks, None), "Invalid PNG pixel stream size")


def decode_png(value: str, *, crop_source: bool = False) -> bytes:
    """Decode a bounded base64 upload and validate its PNG structure and pixels."""
    if len(value) > 28 * 1024**2:
        raise ValueError("PNG exceeds 20 MiB")
    try:
        content = base64.b64decode(value, validate=True)
        if len(content) > 20 * 1024**2:
            raise ValueError("PNG exceeds 20 MiB")
        validate_png(content, crop_source=crop_source)
        return content
    except (binascii.Error, struct.error) as error:
        raise ValueError(str(error)) from error
