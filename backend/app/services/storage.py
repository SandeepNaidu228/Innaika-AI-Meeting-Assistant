from pathlib import Path
from typing import BinaryIO

import aiofiles
import aiofiles.os

from app.config import get_settings


class StorageAdapter:
    def __init__(self, base_dir: Path | None = None) -> None:
        settings = get_settings()
        self.base_dir = (base_dir or settings.storage_path).resolve()
        self.recordings_dir = self.base_dir / "recordings"
        self.processed_dir = self.base_dir / "processed"
        self.emails_dir = self.base_dir / "emails"

    def _ensure(self, directory: Path) -> Path:
        directory.mkdir(parents=True, exist_ok=True)
        return directory

    async def init(self) -> None:
        self._ensure(self.recordings_dir)
        self._ensure(self.processed_dir)
        self._ensure(self.emails_dir)

    async def save_bytes(self, data: bytes, key: str, subdir: str = "recordings") -> str:
        target_dir = self._ensure(self.base_dir / subdir)
        path = target_dir / key
        async with aiofiles.open(path, "wb") as f:
            await f.write(data)
        return str(path.relative_to(self.base_dir))

    async def save_stream(self, source: BinaryIO, key: str, subdir: str = "recordings") -> str:
        target_dir = self._ensure(self.base_dir / subdir)
        path = target_dir / key
        async with aiofiles.open(path, "wb") as f:
            while True:
                chunk = source.read(1024 * 1024)
                if not chunk:
                    break
                await f.write(chunk)
        return str(path.relative_to(self.base_dir))

    def open_read(self, relative_path: str):
        path = self.base_dir / relative_path
        return aiofiles.open(path, "rb")

    def absolute_path(self, relative_path: str) -> Path:
        return self.base_dir / relative_path

    def exists(self, relative_path: str) -> bool:
        return (self.base_dir / relative_path).exists()

    async def delete(self, relative_path: str) -> bool:
        """Remove a stored file. Returns True if a file was deleted."""
        path = self.base_dir / relative_path
        try:
            await aiofiles.os.remove(path)
            return True
        except FileNotFoundError:
            return False


_storage: StorageAdapter | None = None


def get_storage() -> StorageAdapter:
    global _storage
    if _storage is None:
        _storage = StorageAdapter()
    return _storage
