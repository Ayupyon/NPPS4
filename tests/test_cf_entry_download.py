import hashlib
import pathlib
import tempfile
import types
import unittest
import unittest.mock

from npps4.system.events import resources
from npps4.system.events import schedule


class EntryDownloadTests(unittest.IsolatedAsyncioTestCase):
    async def test_window_revision_download_exclusions_and_integrity(self):
        with tempfile.TemporaryDirectory() as root, unittest.mock.patch.object(resources.config, "ROOT_DIR", root):
            path = pathlib.Path(root) / "static/challenge/entry.zip"
            path.parent.mkdir(parents=True)
            path.write_bytes(b"example")
            window = dict(start_at=100, end_at=200, close_at=300, revision="test")
            pkg = dict(
                **window,
                zip_size=7,
                zip_path="challenge/entry.zip",
                package_id=1,
                zip_sha256=hashlib.sha256(path.read_bytes()).hexdigest()
            )
            rules = types.SimpleNamespace(**window)
            event = schedule.Event(
                schedule.EventType.CHALLENGE_FESTIVAL,
                69,
                "cf",
                schedule.Window(100, 100, 200, 200, 300),
                rules,
                dict(entry_download=pkg),
            )
            ctx = types.SimpleNamespace(request=types.SimpleNamespace(url_for=lambda route, path: "/" + path))
            with unittest.mock.patch.object(resources, "visible", return_value=[event]), unittest.mock.patch.object(
                resources.challenge_entry, "visible", return_value=[rules]
            ) as permitted:
                self.assertEqual(await resources.downloads(ctx, "iOS", []), [("/challenge/entry.zip", 7)])
                self.assertEqual(await resources.downloads(ctx, "Android", [1]), [])
                permitted.return_value = []
                self.assertEqual(await resources.downloads(ctx, "Android", []), [])
            rules.end_at += 1
            self.assertIsNone(resources.challenge_download(event, []))
            rules.end_at -= 1
            path.write_bytes(b"corrupt")
            with self.assertRaises(ValueError):
                resources.challenge_download(event, [])
