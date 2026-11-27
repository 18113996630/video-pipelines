from __future__ import annotations

import hashlib
import os
import tempfile
from pathlib import Path

from app.core.errors import NotFoundError


class BlobStore:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.root.mkdir(parents=True, exist_ok=True)

    def put(self, payload: bytes) -> str:
        digest = hashlib.sha256(payload).hexdigest()
        target = self.path_for(digest)
        if target.exists():
            return digest
        target.parent.mkdir(parents=True, exist_ok=True)
        handle_fd, tmp_path = tempfile.mkstemp(dir=target.parent)
        try:
            with os.fdopen(handle_fd, "wb") as handle:
                handle.write(payload)
            os.replace(tmp_path, target)
        except BaseException:
            Path(tmp_path).unlink(missing_ok=True)
            raise
        return digest

    def put_file(self, source: Path) -> str:
        return self.put(source.read_bytes())

    def path_for(self, digest: str) -> Path:
        return self.root / digest[:2] / digest

    def exists(self, digest: str) -> bool:
        return self.path_for(digest).exists()

    def get_path(self, digest: str) -> Path:
        path = self.path_for(digest)
        if not path.exists():
            raise NotFoundError(f"blob missing: {digest}")
        return path
