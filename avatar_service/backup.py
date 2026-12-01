"""Snapshot paid order state and the private files needed to recover it."""
from __future__ import annotations

from contextlib import closing, contextmanager
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import sqlite3
from tempfile import TemporaryDirectory
import time

from .inference_receipts import receipt_path
from .private_files import open_private_file
from .store import Store
from .worker import durable, renderer_lock


DATABASE = "orders.sqlite3"
MANIFEST = "backup.json"
DIGEST = re.compile(r"[0-9a-f]{64}")
JOB_ID = re.compile(r"job-[0-9a-f]{32}")
ACTIVE = ("awaiting_payment", "queued", "running", "verifying", "retry_wait", "needs_attention")


def _new_file(path: Path):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    return os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb")


@contextmanager
def _staged_tree(destination: Path):
    destination = destination.expanduser().absolute()
    if os.path.lexists(destination):
        raise FileExistsError("The destination directory already exists")
    with TemporaryDirectory(prefix=".avatar-staging-", dir=destination.parent) as temporary:
        staged = Path(temporary) / "data"
        staged.mkdir(mode=0o700)
        yield staged
        for directory, _, _ in os.walk(staged, topdown=False):
            durable(Path(directory))
        # Reserve the name first. No pre-existing target, even an empty one, is replaced.
        destination.mkdir(mode=0o700)
        try:
            staged.rename(destination)
        except OSError:
            try:
                destination.rmdir()
            except OSError:
                pass
            raise
        durable(destination.parent)


def open_order_database(path: Path, *, immutable: bool = False):
    with open_private_file(path.parent, PurePosixPath(path.name)):
        pass
    uri = path.as_uri() + ("?mode=ro&immutable=1" if immutable else "?mode=ro")
    connection = sqlite3.connect(uri, uri=True, timeout=5)
    connection.row_factory = sqlite3.Row
    return connection


def _snapshot(source: Path, target: Path) -> None:
    with _new_file(target):
        pass
    deadline = time.monotonic() + 30

    def progress(_status, remaining, _total):
        if remaining and time.monotonic() >= deadline:
            raise RuntimeError("SQLite backup timed out")

    with closing(open_order_database(source)) as existing, closing(sqlite3.connect(target, timeout=5)) as snapshot:
        existing.backup(snapshot, pages=128, progress=progress, sleep=0.05)
        if snapshot.execute("PRAGMA journal_mode=DELETE").fetchone()[0] != "delete":
            raise RuntimeError("SQLite snapshot could not be made standalone")
    durable(target)


def _file_record(size, digest) -> dict:
    if type(size) is not int or size < 0 or not isinstance(digest, str) or not DIGEST.fullmatch(digest):
        raise ValueError("Invalid file record")
    return {"bytes": size, "sha256": digest}


def _inventory(database: Path, environment: str, captured_at: int) -> tuple[dict, set[str]]:
    required = {}
    checkpoints = set()

    def add(path: str, size: int, digest: str):
        record = _file_record(size, digest)
        if path in required and required[path] != record:
            raise ValueError(f"Conflicting file records for {path}")
        required[path] = record

    def add_input(upload):
        digest = upload["sha256"]
        add(f"inputs/{digest}", upload["bytes"], digest)

    with closing(open_order_database(database, immutable=True)) as db:
        if db.execute("PRAGMA quick_check").fetchone()[0] != "ok" or db.execute("PRAGMA foreign_key_check").fetchone():
            raise ValueError("SQLite snapshot failed integrity checks")
        tables = {row["name"] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if not {"invoices", "jobs", "uploads"} <= tables:
            raise ValueError("Backup is missing order tables")
        recorded = "pilot"
        if "service_environment" in tables:
            row = db.execute("SELECT environment FROM service_environment WHERE singleton=1").fetchone()
            recorded = row["environment"] if row else None
        if recorded != environment:
            raise ValueError("The snapshot belongs to a different payment environment")
        for upload in db.execute("SELECT sha256,bytes FROM uploads WHERE expires>?", (captured_at,)):
            add_input(upload)
        expired = set()
        if "artifact_deliveries" in tables:
            expired = {row["job"] for row in db.execute(
                "SELECT job FROM artifact_deliveries WHERE expires_at<=? OR purged_at IS NOT NULL", (captured_at,),
            )}
        for job in db.execute("SELECT id,payload,state,manifest FROM jobs"):
            if not JOB_ID.fullmatch(job["id"]):
                raise ValueError("Invalid job ID in the snapshot")
            if job["state"] in ACTIVE:
                payload = json.loads(job["payload"])
                if "upload" in payload:
                    add_input(payload["upload"])
                    checkpoints.update(f"{job['id']}/{name}" for name in ("recipe.json", "recipe-requested"))
            if job["state"] != "succeeded" or job["id"] in expired:
                continue
            for artifact in json.loads(job["manifest"]):
                name = artifact["path"]
                path = PurePosixPath(name)
                if (path.is_absolute() or name != path.as_posix() or ".." in path.parts or len(path.parts) < 4
                        or path.parts[0] != job["id"] or path.name != artifact["filename"]):
                    raise ValueError("Invalid published artifact path")
                add(name, artifact["bytes"], artifact["sha256"])
        if {"inference_dispatches", "inference_receipts"} <= tables:
            attempts = db.execute(
                """SELECT d.job,d.fence FROM inference_dispatches d
                   LEFT JOIN inference_receipts r ON r.job=d.job WHERE r.job IS NULL""",
            )
            checkpoints.update(receipt_path(row["job"], row["fence"]).as_posix() for row in attempts)
    return required, checkpoints


def _copy_file(source: Path, name: str, destination: Path | None, expected: dict | None = None) -> dict:
    digest = hashlib.sha256()
    size = 0
    path = PurePosixPath(name)
    with open_private_file(source, path, size=expected["bytes"] if expected else None) as stream:
        sink = _new_file(destination / path) if destination is not None else None
        try:
            while chunk := stream.read(1024 * 1024):
                digest.update(chunk)
                size += len(chunk)
                if sink is not None:
                    sink.write(chunk)
            if sink is not None:
                sink.flush()
                os.fsync(sink.fileno())
        finally:
            if sink is not None:
                sink.close()
    record = _file_record(size, digest.hexdigest())
    if expected is not None and record != expected:
        raise ValueError(f"Backup file failed verification: {name}")
    return record


def create_backup(data: Path, destination: Path, environment: str) -> dict:
    data = data.resolve(strict=True)
    with open_private_file(data, PurePosixPath(DATABASE)):
        pass
    with _staged_tree(destination) as staged, renderer_lock(data):
        captured_at = int(time.time())
        snapshot = staged / DATABASE
        _snapshot(data / DATABASE, snapshot)
        required, checkpoints = _inventory(snapshot, environment, captured_at)
        records = {DATABASE: _copy_file(staged, DATABASE, None)}
        for name, expected in required.items():
            records[name] = _copy_file(data, name, staged, expected)
        for name in checkpoints:
            try:
                records[name] = _copy_file(data, name, staged)
            except FileNotFoundError:
                continue
        manifest = {"version": 1, "environment": environment, "captured_at": captured_at, "files": records}
        with _new_file(staged / MANIFEST) as stream:
            stream.write(json.dumps(manifest, sort_keys=True, indent=2).encode() + b"\n")
            stream.flush()
            os.fsync(stream.fileno())
    return _summary(manifest)


def _read_bundle(bundle: Path, environment: str, destination: Path | None = None) -> dict:
    with open_private_file(bundle, PurePosixPath(MANIFEST)) as stream:
        manifest = json.load(stream)
    stamp = manifest["captured_at"]
    records = manifest["files"]
    if (manifest["version"] != 1 or manifest["environment"] != environment
            or type(stamp) is not int or not 0 <= stamp < 2**63
            or not isinstance(records, dict) or DATABASE not in records):
        raise ValueError("Backup format or payment environment does not match")

    def verify_file(name: str):
        path = PurePosixPath(name)
        if path.is_absolute() or name != path.as_posix() or ".." in path.parts:
            raise ValueError("Invalid path in the backup manifest")
        entry = records[name]
        _copy_file(bundle, name, destination, _file_record(entry["bytes"], entry["sha256"]))

    verify_file(DATABASE)
    verified_root = bundle if destination is None else destination
    required, checkpoints = _inventory(verified_root / DATABASE, environment, stamp)
    if not required.keys() <= records.keys() or records.keys() - {DATABASE} - required.keys() - checkpoints:
        raise ValueError("Backup file list does not match the SQLite snapshot")
    for name in records:
        if name == DATABASE:
            continue
        if name in required and records[name] != required[name]:
            raise ValueError(f"Backup file metadata does not match the order record: {name}")
        verify_file(name)
    return manifest


def _summary(manifest: dict) -> dict:
    return {
        "environment": manifest["environment"],
        "captured_at": manifest["captured_at"],
        "files": len(manifest["files"]),
    }


def verify_backup(bundle: Path, environment: str) -> dict:
    return _summary(_read_bundle(bundle.resolve(strict=True), environment))


def restore_backup(bundle: Path, destination: Path, environment: str) -> dict:
    bundle = bundle.resolve(strict=True)
    if destination.resolve().is_relative_to(bundle):
        raise ValueError("Restore to a data directory outside the backup")
    with _staged_tree(destination) as staged:
        manifest = _read_bundle(bundle, environment, staged)
        store = Store(staged / DATABASE, environment=environment)
        store.begin_recovery(manifest["captured_at"])
        recovery = store.recovery_status()
        durable(staged / DATABASE)
    return {**_summary(manifest), "recovery": recovery}
