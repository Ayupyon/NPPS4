"""Direct coverage of the shared PNG validator and Admin API compatibility."""

import base64
import struct
import unittest
import zlib

import fastapi

import npps4.admin_api.item_validation
import npps4.static_assets.png_validation
import tests.item_png_fixtures

admin_validation = npps4.admin_api.item_validation
png_validation = npps4.static_assets.png_validation
fixtures = tests.item_png_fixtures


class PngValidationTests(unittest.TestCase):
    def test_shared_validator_and_upload_wrapper(self) -> None:
        image = fixtures.rgba_png(5, 3)
        self.assertIs(admin_validation.validate_png, png_validation.validate_png)
        self.assertEqual(png_validation.decode_png(base64.b64encode(image).decode()), image)
        self.assertEqual(admin_validation.decode_png(base64.b64encode(image).decode()), image)
        with self.assertRaises(fastapi.HTTPException) as error:
            admin_validation.decode_png("not base64!")
        self.assertEqual(error.exception.status_code, 422)
        with self.assertRaises(fastapi.HTTPException) as error:
            admin_validation.decode_png("A" * (28 * 1024**2 + 1))
        self.assertEqual(error.exception.status_code, 413)

    def test_indexed_chunks_and_ordering(self) -> None:
        valid, invalid = fixtures.indexed_cases()
        for name, image in valid.items():
            with self.subTest(name=name):
                png_validation.validate_png(image)
        for name, image in invalid.items():
            with self.subTest(name=name), self.assertRaises(ValueError):
                png_validation.validate_png(image)

    def test_crc_filter_zlib_and_iend_validation(self) -> None:
        valid = fixtures.rgba_png(1, 1)
        corrupted_crc = bytearray(valid)
        corrupted_crc[20] ^= 1
        for image in (bytes(corrupted_crc), fixtures.rgba_png(1, 1, last_filter=5), valid[:-1], valid + b"extra"):
            with self.subTest(image=image[:24]), self.assertRaises(ValueError):
                png_validation.validate_png(image)
        signature = b"\x89PNG\r\n\x1a\n"
        header = fixtures.chunk(b"IHDR", struct.pack(">IIBBBBB", 1, 1, 8, 6, 0, 0, 0))
        for stream in (b"invalid zlib", zlib.compress(b"\x00\x00"), zlib.compress(b"\x00" * 5) + b"extra"):
            with self.subTest(stream=stream), self.assertRaises(ValueError):
                png_validation.validate_png(
                    signature + header + fixtures.chunk(b"IDAT", stream) + fixtures.chunk(b"IEND", b"")
                )

    def test_dimensions_decoded_size_crop_and_adam7(self) -> None:
        oversized_width = fixtures.rgba_png(9000, 2)
        with self.assertRaises(ValueError):
            png_validation.validate_png(oversized_width)
        png_validation.validate_png(oversized_width, crop_source=True)
        png_validation.validate_png(fixtures.rgba_png(8192, 1))
        signature = b"\x89PNG\r\n\x1a\n"
        header = fixtures.chunk(b"IHDR", struct.pack(">IIBBBBB", 8192, 2048, 8, 6, 0, 0, 0))
        image = signature + header + fixtures.chunk(b"IDAT", zlib.compress(b"")) + fixtures.chunk(b"IEND", b"")
        with self.assertRaisesRegex(ValueError, "64 MiB"):
            png_validation.validate_png(image)
        adam7_header = fixtures.chunk(b"IHDR", struct.pack(">IIBBBBB", 1, 1, 8, 6, 0, 0, 1))
        png_validation.validate_png(
            signature
            + adam7_header
            + fixtures.chunk(b"IDAT", zlib.compress(b"\x00" * 5))
            + fixtures.chunk(b"IEND", b"")
        )
        with self.assertRaises(ValueError):
            png_validation.validate_png(
                signature
                + adam7_header
                + fixtures.chunk(b"IDAT", zlib.compress(b"\x05" + b"\x00" * 4))
                + fixtures.chunk(b"IEND", b"")
            )
