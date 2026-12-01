"""Import private provider receipts emitted by an isolated recipe attempt."""
from __future__ import annotations

import json
from pathlib import Path, PurePosixPath
import re

from providers import PROVIDER_RECEIPT
from .private_files import open_private_file
from .store import Store


JOB_ID = re.compile(r"job-[0-9a-f]{32}")
RECEIPT_LIMIT = 4096


def receipt_path(job: str, fence: int) -> PurePosixPath:
    if not JOB_ID.fullmatch(job) or type(fence) is not int or fence <= 0:
        raise ValueError("Invalid inference attempt path")
    return PurePosixPath(job, f"attempt-{fence}", "proposal", PROVIDER_RECEIPT)


def import_receipt(store: Store, root: Path, job: str, fence: int) -> bool:
    try:
        stream = open_private_file(root, receipt_path(job, fence))
    except FileNotFoundError:
        return False
    with stream:
        content = stream.read(RECEIPT_LIMIT + 1)
    if len(content) > RECEIPT_LIMIT:
        raise ValueError("Provider receipt exceeds its size limit")
    return store.record_inference_receipt(job, fence, json.loads(content))


def recover_receipts(store: Store, root: Path, *, job: str | None = None, running_only: bool = False) -> dict:
    recovered = 0
    invalid = []
    attempts = store.unrecorded_inference(job=job, running_only=running_only)
    for attempt in attempts:
        try:
            recovered += import_receipt(store, root, attempt["job"], attempt["fence"])
        except (OSError, TypeError, ValueError):
            invalid.append(attempt["job"])
    return {"scanned": len(attempts), "recovered": recovered, "invalid_jobs": invalid}
