"""Preview or remove the published files for expired deliveries."""
from __future__ import annotations

from pathlib import Path, PurePosixPath
import re

from .private_files import remove_private_file
from .store import Store


def published_path(job: str, artifact: dict) -> PurePosixPath:
    name = artifact["path"]
    path = PurePosixPath(name)
    if (
        not re.fullmatch(r"job-[a-f0-9]{32}", job) or path.is_absolute() or path.as_posix() != name
        or len(path.parts) not in (4, 5) or path.parts[0] != job or ".." in path.parts
        or not re.fullmatch(r"attempt-[1-9][0-9]*", path.parts[1]) or path.parts[2] != "published"
        or (len(path.parts) == 5 and path.parts[3] != job)
        or path.name != artifact["filename"] or not re.fullmatch(r"[a-f0-9]{64}", artifact["sha256"])
        or type(artifact["bytes"]) is not int or artifact["bytes"] < 0
    ):
        raise ValueError("Invalid published artifact record")
    return path


def purge_deliveries(store: Store, root: Path, *, job: str | None = None, apply: bool = False) -> dict:
    result = {"applied": apply, "expected_bytes": 0, "removed_bytes": 0, "jobs": []}
    for delivery in store.expired_deliveries(job):
        job_id = delivery["job"]
        entry = {"job": job_id, "expires_at": delivery["expires_at"], "artifacts": [], "errors": []}
        result["jobs"].append(entry)
        paths = {}
        for artifact in delivery["manifest"]:
            try:
                path = published_path(job_id, artifact)
                if path in paths:
                    raise ValueError("Duplicate published artifact record")
                paths[path] = artifact
            except (KeyError, TypeError, ValueError) as exc:
                entry["errors"].append(str(exc))
        for path, artifact in paths.items():
            size = artifact["bytes"]
            record = {"path": path.as_posix(), "bytes": size}
            result["expected_bytes"] += size
            entry["artifacts"].append(record)
            if apply and not entry["errors"]:
                try:
                    removed = remove_private_file(root, path, size=size, sha256=artifact["sha256"])
                    record["status"] = "removed" if removed else "missing"
                    if removed:
                        result["removed_bytes"] += size
                except (OSError, ValueError) as exc:
                    entry["errors"].append(f"{path}: {exc}")
        if apply and not entry["errors"]:
            store.mark_delivery_purged(job_id)
    return result
