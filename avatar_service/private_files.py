"""Access private service files without following symlinks."""
from __future__ import annotations

from contextlib import contextmanager
import hashlib
import os
from pathlib import Path, PurePosixPath
import stat
from typing import BinaryIO


@contextmanager
def _parent_directory(root: Path, path: PurePosixPath):
    if path.is_absolute() or not path.parts or ".." in path.parts:
        raise ValueError("Invalid private file path")
    directory_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    directory = os.open(root, directory_flags)
    try:
        for part in path.parts[:-1]:
            child = os.open(part, directory_flags, dir_fd=directory)
            os.close(directory)
            directory = child
        yield directory
    finally:
        os.close(directory)


def _open_regular(directory: int, name: str, size: int | None) -> BinaryIO:
    fd = os.open(name, os.O_NONBLOCK | os.O_RDONLY | os.O_NOFOLLOW, dir_fd=directory)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or (size is not None and info.st_size != size):
            raise ValueError("Private file does not match its record")
        return os.fdopen(fd, "rb")
    except BaseException:
        os.close(fd)
        raise


def open_private_file(root: Path, path: PurePosixPath, *, size: int | None = None) -> BinaryIO:
    with _parent_directory(root, path) as directory:
        return _open_regular(directory, path.name, size)


def remove_private_file(root: Path, path: PurePosixPath, *, size: int, sha256: str) -> bool:
    """Remove a recorded regular file, returning False if it is already absent."""
    try:
        with _parent_directory(root, path) as directory:
            with _open_regular(directory, path.name, size) as stream:
                digest = hashlib.sha256()
                for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                    digest.update(chunk)
                if digest.hexdigest() != sha256:
                    raise ValueError("Private file digest does not match its record")
                opened = os.fstat(stream.fileno())
                current = os.stat(path.name, dir_fd=directory, follow_symlinks=False)
                if not stat.S_ISREG(current.st_mode) or not os.path.samestat(opened, current):
                    raise ValueError("Private file changed during removal")
                os.unlink(path.name, dir_fd=directory)
                os.fsync(directory)
    except FileNotFoundError:
        return False
    return True
