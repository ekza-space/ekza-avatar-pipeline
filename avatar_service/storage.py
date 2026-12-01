"""Estimate data-volume headroom for paid render work."""
from __future__ import annotations

from dataclasses import dataclass
import errno
from pathlib import Path
from shutil import disk_usage
import sqlite3


MIB = 1024 * 1024
DEFAULT_MIN_FREE_BYTES = 512 * MIB
DEFAULT_JOB_RESERVE_BYTES = 64 * MIB


@dataclass(frozen=True)
class StorageCapacity:
    free_bytes: int | None
    minimum_free_bytes: int
    bytes_per_job: int

    def admits_bytes(self, requested: int) -> bool:
        return self.free_bytes is not None and self.free_bytes >= self.minimum_free_bytes + requested

    def available_jobs(self, reserved_jobs: int) -> int:
        if self.free_bytes is None:
            return 0
        return max(0, (self.free_bytes - self.minimum_free_bytes) // self.bytes_per_job - reserved_jobs)

    def can_render(self) -> bool:
        return self.admits_bytes(self.bytes_per_job)


def storage_capacity(data: Path, minimum_free_bytes: int, bytes_per_job: int) -> StorageCapacity:
    try:
        available = disk_usage(data).free
    except OSError:
        available = None
    return StorageCapacity(available, minimum_free_bytes, bytes_per_job)


def is_disk_full(error: BaseException) -> bool:
    if isinstance(error, OSError):
        return error.errno in (errno.ENOSPC, errno.EDQUOT)
    if isinstance(error, sqlite3.Error):
        return (getattr(error, "sqlite_errorcode", None) == getattr(sqlite3, "SQLITE_FULL", 13)
                or str(error) == "database or disk is full")
    return False
