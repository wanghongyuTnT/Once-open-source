"""项目密钥存放于独立的本地文件。"""

import os
from pathlib import Path
import secrets
import stat

from once.domain.events import valid_identifier, valid_project_key
from once.store.database import StoreUnavailable


class ProjectKeys:
    def __init__(self, root: Path, *, create: bool):
        self.root = root / "keys"
        try:
            if create:
                self.root.mkdir(mode=0o700, exist_ok=True)
            if self.root.is_symlink() or not self.root.is_dir() or self.root.stat().st_mode & 0o077:
                raise StoreUnavailable()
        except OSError:
            raise StoreUnavailable() from None

    def _path(self, key_ref: str) -> Path:
        if not valid_identifier(key_ref):
            raise StoreUnavailable()
        return self.root / key_ref

    def create(self, key_ref: str) -> None:
        path = self._path(key_ref)
        created = False
        try:
            descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            created = True
            with os.fdopen(descriptor, "wb") as stream:
                stream.write(secrets.token_bytes(32))
                stream.flush()
                os.fsync(stream.fileno())
        except OSError:
            if created:
                try:
                    path.unlink()
                except OSError:
                    pass
            raise StoreUnavailable() from None

    def read(self, key_ref: str) -> bytes:
        try:
            descriptor = os.open(self._path(key_ref), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            with os.fdopen(descriptor, "rb") as stream:
                mode = os.fstat(stream.fileno()).st_mode
                if not stat.S_ISREG(mode) or mode & 0o077:
                    raise StoreUnavailable()
                key = stream.read(33)
            if not valid_project_key(key):
                raise StoreUnavailable()
            return key
        except OSError:
            raise StoreUnavailable() from None

    def remove(self, key_ref: str) -> None:
        try:
            self._path(key_ref).unlink(missing_ok=True)
        except OSError:
            raise StoreUnavailable() from None
