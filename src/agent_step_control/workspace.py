"""Workspaces: the repository a session's tools act on.

``DiskWorkspace`` is a directory on disk. ``MemoryWorkspace`` is a dict with the
same interface, used by the dataset generator and by replay. Both record every
write and delete in ``journal`` so the tool executor can report the exact file
delta of a step; that delta is what gets logged and later replayed.
"""

from __future__ import annotations

import hashlib
import shutil
from pathlib import Path, PurePosixPath


class PathError(ValueError):
    pass


def validate_relpath(path: str) -> str:
    """Return a normalised workspace-relative path or raise PathError."""
    if not isinstance(path, str) or not path or "\x00" in path:
        raise PathError("path must be a non-empty string")
    if path.startswith(("/", "~")) or "\\" in path:
        raise PathError(f"path must be relative to the workspace: {path!r}")
    parts = PurePosixPath(path).parts
    if any(p in ("..", ".") for p in parts) or not parts:
        raise PathError(f"path may not contain '.' or '..' segments: {path!r}")
    return "/".join(parts)


def digest_files(files: dict[str, str]) -> str:
    h = hashlib.sha256()
    for path in sorted(files):
        h.update(path.encode())
        h.update(b"\x00")
        h.update(hashlib.sha256(files[path].encode()).digest())
    return h.hexdigest()


def apply_delta(files: dict[str, str], delta: dict[str, str | None]) -> None:
    for path, content in delta.items():
        if content is None:
            files.pop(path, None)
        else:
            files[path] = content


class MemoryWorkspace:
    def __init__(self, files: dict[str, str] | None = None) -> None:
        self.files: dict[str, str] = dict(files or {})
        self.journal: dict[str, str | None] = {}

    def read(self, path: str) -> str:
        path = validate_relpath(path)
        if path not in self.files:
            raise FileNotFoundError(path)
        return self.files[path]

    def exists(self, path: str) -> bool:
        return validate_relpath(path) in self.files

    def list_files(self, prefix: str = "") -> list[str]:
        if not prefix:
            return sorted(self.files)
        prefix = validate_relpath(prefix)
        return sorted(p for p in self.files if p == prefix or p.startswith(prefix + "/"))

    def write(self, path: str, text: str) -> None:
        path = validate_relpath(path)
        self.files[path] = text
        self.journal[path] = text

    def delete(self, path: str) -> None:
        path = validate_relpath(path)
        self.files.pop(path, None)
        self.journal[path] = None

    def snapshot(self) -> dict[str, str]:
        return dict(self.files)

    def materialize(self, files: dict[str, str]) -> None:
        self.files = dict(files)
        self.journal = {}

    def digest(self) -> str:
        return digest_files(self.snapshot())


class DiskWorkspace:
    def __init__(self, root: Path) -> None:
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        self.journal: dict[str, str | None] = {}

    def _p(self, path: str) -> Path:
        full = (self.root / validate_relpath(path)).resolve()
        if not full.is_relative_to(self.root.resolve()):
            raise PathError(f"path escapes the workspace: {path!r}")
        return full

    def read(self, path: str) -> str:
        p = self._p(path)
        if not p.is_file():
            raise FileNotFoundError(path)
        return p.read_text()

    def exists(self, path: str) -> bool:
        return self._p(path).is_file()

    def list_files(self, prefix: str = "") -> list[str]:
        base = self._p(prefix) if prefix else self.root
        if base.is_file():
            return [validate_relpath(prefix)]
        if not base.is_dir():
            return []
        return sorted(str(p.relative_to(self.root)) for p in base.rglob("*") if p.is_file())

    def write(self, path: str, text: str) -> None:
        p = self._p(path)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text)
        self.journal[validate_relpath(path)] = text

    def delete(self, path: str) -> None:
        p = self._p(path)
        if p.is_file():
            p.unlink()
        self.journal[validate_relpath(path)] = None

    def snapshot(self) -> dict[str, str]:
        return {p: (self.root / p).read_text() for p in self.list_files()}

    def materialize(self, files: dict[str, str]) -> None:
        """Replace the directory content with exactly ``files``."""
        if self.root.exists():
            shutil.rmtree(self.root)
        self.root.mkdir(parents=True)
        for path, text in files.items():
            p = self._p(path)
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(text)
        self.journal = {}

    def digest(self) -> str:
        return digest_files(self.snapshot())


Workspace = MemoryWorkspace | DiskWorkspace
