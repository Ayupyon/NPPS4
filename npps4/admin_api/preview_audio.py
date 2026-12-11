"""Bounded on-disk storage for verified official audio previews."""

import asyncio
import collections.abc
import contextlib
import dataclasses
import hashlib
import os
import pathlib
import re
import stat
import tempfile
import threading
import weakref

import fastapi.responses
import starlette.types

_CACHE_FILE = re.compile(r"[0-9a-f]{64}(?:\.[a-z0-9]{1,12})?")
_TEMP_FILE = re.compile(r"\.preview-[a-z0-9_]+\.tmp")


@dataclasses.dataclass
class PendingAudio:
    """Share a recently extracted body with requests waiting on the same lock."""

    lock: asyncio.Lock = dataclasses.field(default_factory=asyncio.Lock)
    content: bytes | None = None


class CachedAudioResponse(fastapi.responses.FileResponse):
    """Keep an audio file eligible for seeking throughout the response."""

    def __init__(self, cache: "AudioCache", path: pathlib.Path, media_type: str, headers: dict[str, str]):
        super().__init__(path, media_type=media_type, headers=headers)
        self.cache = cache
        self.cache_path = path

    async def __call__(
        self, scope: starlette.types.Scope, receive: starlette.types.Receive, send: starlette.types.Send
    ) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            await asyncio.to_thread(self.cache.release, self.cache_path)


class AudioCache:
    """Manage cache files and in-flight fetches for the admin process."""

    def __init__(self) -> None:
        self._pending: weakref.WeakValueDictionary[pathlib.Path, PendingAudio] = weakref.WeakValueDictionary()
        self._readers: dict[pathlib.Path, int] = {}
        self._lock = threading.Lock()

    def path(self, directory: pathlib.Path, virtual_path: str, crc32: int, size: int) -> pathlib.Path:
        suffix = pathlib.PurePosixPath(virtual_path).suffix.lower()
        if not re.fullmatch(r"\.[a-z0-9]{1,12}", suffix):
            suffix = ""
        digest = hashlib.sha256(f"{virtual_path}:{crc32}:{size}".encode()).hexdigest()
        return directory / f"{digest}{suffix}"

    def pending(self, path: pathlib.Path) -> PendingAudio:
        pending = self._pending.get(path)
        if pending is None:
            pending = self._pending[path] = PendingAudio()
        return pending

    def _pin(self, path: pathlib.Path) -> None:
        self._readers[path] = self._readers.get(path, 0) + 1

    def release(self, path: pathlib.Path) -> None:
        with self._lock:
            readers = self._readers[path] - 1
            if readers:
                self._readers[path] = readers
            else:
                del self._readers[path]

    async def file_response(
        self, path: pathlib.Path, media_type: str, headers: dict[str, str], acquire: collections.abc.Callable[[], bool]
    ) -> CachedAudioResponse | None:
        """Run the disk operation and reserve the file before eviction can race it."""
        worker = asyncio.create_task(asyncio.to_thread(acquire))
        try:
            if await asyncio.shield(worker):
                return CachedAudioResponse(self, path, media_type, headers)
        except asyncio.CancelledError:
            loop = asyncio.get_running_loop()

            def abandon(result: asyncio.Task[bool]) -> None:
                if not result.cancelled() and result.result():
                    loop.run_in_executor(None, self.release, path)

            worker.add_done_callback(abandon)
            raise
        return None

    def _make_room(self, directory: pathlib.Path, free_space: int, protected: pathlib.Path | None = None) -> bool:
        files: list[tuple[int, pathlib.Path, int]] = []
        total = 0
        for path in directory.iterdir():
            metadata = path.lstat()
            if not stat.S_ISREG(metadata.st_mode):
                continue
            total += metadata.st_size
            owned = _CACHE_FILE.fullmatch(path.name) or _TEMP_FILE.fullmatch(path.name)
            if owned and path != protected and path not in self._readers:
                files.append((metadata.st_mtime_ns, path, metadata.st_size))
        for _, path, size in sorted(files):
            if total <= free_space:
                break
            path.unlink()
            total -= size
        return total <= free_space

    def hit(self, path: pathlib.Path, size: int | collections.abc.Container[int], cap: int) -> bool:
        if not cap:
            return False
        sizes = (size,) if isinstance(size, int) else size
        with self._lock:
            try:
                metadata = path.lstat()
                if (
                    not stat.S_ISREG(metadata.st_mode)
                    or not 0 < metadata.st_size <= cap
                    or metadata.st_size not in sizes
                ):
                    return False
                self._make_room(path.parent, cap, path)
                os.utime(path, None, follow_symlinks=False)
                self._pin(path)
                return True
            except OSError:
                return False

    def store(self, path: pathlib.Path, content: bytes, cap: int) -> bool:
        with self._lock:
            if not cap or len(content) > cap or path in self._readers:
                return False
            temporary = None
            try:
                path.parent.mkdir(parents=True, exist_ok=True)
                if not self._make_room(path.parent, cap - len(content)):
                    return False
                with tempfile.NamedTemporaryFile(
                    dir=path.parent, prefix=".preview-", suffix=".tmp", delete=False
                ) as output:
                    temporary = pathlib.Path(output.name)
                    output.write(content)
                os.replace(temporary, path)
                self._pin(path)
                return True
            except OSError:
                return False
            finally:
                if temporary is not None:
                    with contextlib.suppress(OSError):
                        temporary.unlink(missing_ok=True)


CACHE = AudioCache()
