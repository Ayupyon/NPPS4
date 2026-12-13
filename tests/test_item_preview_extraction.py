"""Exercise offline item preview extraction and runtime resolution together."""

import base64
import io
import json
import pathlib
import re
import subprocess
import sys
import tempfile
import threading
import unittest
import unittest.mock
import zipfile
import http.server

from npps4.config import config
from npps4.system import item_catalog

PNG = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAQAAAACCAIAAADwyuo0AAAAC0lEQVR4nGNgwAUAABoAAbw84EEAAAAASUVORK5CYII=")
WEBP_BASE64 = "UklGRiQAAABXRUJQVlA4IBgAAAAwAQCdASoEAAIAAUAmJaQAA3AA/v02aAA="
STATIC_SCRIPTS = pathlib.Path(__file__).resolve().parents[2] / "static-resources/scripts"


@unittest.skipUnless(STATIC_SCRIPTS.is_dir(), "Cross-repository preview test requires static-resources checkout")
class ItemPreviewExtractionTests(unittest.TestCase):
    def test_offline_extractor_output_resolves_general_localized_and_recovery_icons(self):
        root = pathlib.Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        (root / "previews/images").mkdir(parents=True)
        (root / "songs/global").mkdir(parents=True)
        virtual_paths = (
            "assets/image/item/icon/fixture.png",
            "en/assets/image/item/icon/fixture.png",
            "assets/image/recovery_item/fixture.png",
        )
        for kind, fields in (
            ("general", {"image_asset": virtual_paths[0], "image_asset_en": virtual_paths[1]}),
            ("recovery", {"small_asset": virtual_paths[2]}),
        ):
            directory = root / "items" / kind / "1"
            directory.mkdir(parents=True)
            (directory / "item.json").write_text(json.dumps({"origin": "official", "item": fields}))
        output = io.BytesIO()
        with zipfile.ZipFile(output, "w", compression=zipfile.ZIP_DEFLATED) as archive:
            for name in virtual_paths:
                archive.writestr(name, PNG)
        payload = output.getvalue()

        class Provider(http.server.BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: object) -> None:
                pass

            def reply(self, body: bytes) -> None:
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_POST(self) -> None:
                self.rfile.read(int(self.headers["Content-Length"]))
                self.reply(b'[{"url":"/icons.zip","version":"59.4"}]')

            def do_GET(self) -> None:
                if self.path == "/api/publicinfo":
                    self.reply(b'{"gameVersion":"59.4"}')
                    return
                match = re.fullmatch(r"bytes=(\d*)-(\d+)", self.headers.get("Range", ""))
                if self.path != "/icons.zip" or match is None:
                    self.send_error(404)
                    return
                first, last = match.groups()
                start, end = (int(first), int(last)) if first else (max(0, len(payload) - int(last)), len(payload) - 1)
                body = payload[start : end + 1]
                self.send_response(206)
                self.send_header("Content-Range", f"bytes {start}-{end}/{len(payload)}")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        provider = self.enterContext(http.server.ThreadingHTTPServer(("127.0.0.1", 0), Provider))
        thread = threading.Thread(target=provider.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(provider.shutdown)
        program = """
import base64
import pathlib
import sys
sys.path.insert(0, sys.argv[1])
from previews import extract_official_previews
extract_official_previews.extract(pathlib.Path(sys.argv[2]), sys.argv[3], '', 2, 128, 800, 80,
    lambda *args: base64.b64decode(sys.argv[4]))
"""
        result = subprocess.run(
            [
                sys.executable,
                "-B",
                "-c",
                program,
                str(STATIC_SCRIPTS),
                str(root),
                f"http://127.0.0.1:{provider.server_port}",
                WEBP_BASE64,
            ],
            check=False,
            capture_output=True,
            text=True,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        with unittest.mock.patch.object(config, "get_static_assets_directory", return_value=root):
            for name in virtual_paths:
                preview = item_catalog.get_official_preview(name)
                self.assertIsNotNone(preview, name)
                assert preview is not None
                self.assertEqual(preview.path.read_bytes(), base64.b64decode(WEBP_BASE64))
                self.assertEqual(preview.content_type, "image/webp")
