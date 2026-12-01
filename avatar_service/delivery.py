"""Estimate delivery from measured work and the single renderer's queue."""
from __future__ import annotations

from collections import deque
from itertools import islice
import json
from math import ceil
from pathlib import Path
from statistics import median


SAMPLE_DAYS = 14
SAMPLES_PER_MODE = 60
MIN_SAMPLES = 5
MAX_PROJECTED_JOBS = 256
WORKER_RECENT_SECONDS = 20


def recipe_checkpoint(root: Path, job_id: str) -> str | None:
    job = root / job_id
    if (job / "recipe.json").is_file():
        return "recipe"
    if (job / "recipe-requested").exists():
        return "attempted"
    return None


def queued_jobs(db):
    return db.execute(
        """SELECT j.id,j.payload,j.fence,d.job AS dispatched,i.owner,i.settled_at,
                  i.rowid AS invoice_sequence,j.ordinal,COALESCE((
                      SELECT MAX(previous.claimed_at) FROM jobs AS previous
                      JOIN invoices AS old ON previous.invoice=old.id WHERE old.owner=i.owner
                  ),0) AS owner_turn
           FROM jobs j JOIN invoices i ON i.id=j.invoice
           LEFT JOIN inference_dispatches d ON d.job=j.id
           WHERE j.state='queued' AND i.settled_at IS NOT NULL
           ORDER BY owner_turn,i.settled_at,i.rowid,j.ordinal""",
    )


def duration_stats(seconds: list[int]) -> dict | None:
    if not seconds:
        return None
    ordered = sorted(seconds)
    return {"median_seconds": median(ordered), "p95_seconds": ordered[ceil(len(ordered) * 0.95) - 1]}


def delivery_report(db, now: int) -> dict:
    cutoff = now - SAMPLE_DAYS * 86400
    report = {"window_days": SAMPLE_DAYS, "sample_limit_per_mode": SAMPLES_PER_MODE, "modes": {}}
    for mode in ("recipe", "sketch"):
        rows = list(db.execute(
            """SELECT started_at,paid_at,ready_at FROM delivery_samples
               WHERE mode=? AND ready_at BETWEEN ? AND ? ORDER BY ready_at DESC,job LIMIT ?""",
            (mode, cutoff, now, SAMPLES_PER_MODE),
        ))
        report["modes"][mode] = {
            "samples": len(rows),
            "claim_to_ready": duration_stats([row["ready_at"] - row["started_at"] for row in rows]),
            "paid_to_ready": duration_stats([row["ready_at"] - row["paid_at"] for row in rows]),
        }
    return report


def _queued_mode(root: Path, row) -> str:
    if "upload" not in json.loads(row["payload"]):
        return "recipe"
    checkpoint = recipe_checkpoint(root, row["id"])
    if checkpoint == "recipe":
        return checkpoint
    return "attempted" if checkpoint == "attempted" or row["dispatched"] else "sketch"


def estimate_delivery(db, root: Path, targets: set[str], now: int, remaining_sketches: int | None) -> dict:
    presence = db.execute("SELECT provider_configured,last_seen_at FROM worker_presence WHERE singleton=1").fetchone()
    if presence is None:
        return {}
    running = db.execute(
        """SELECT j.claimed_at,j.lease_until,
                  CASE WHEN d.fence=j.fence THEN 'sketch' ELSE 'recipe' END AS mode
           FROM jobs j LEFT JOIN inference_dispatches d ON d.job=j.id WHERE j.state='running'""",
    ).fetchone()
    if running is None and not 0 <= now - presence["last_seen_at"] <= WORKER_RECENT_SECONDS:
        return {}

    durations = {
        mode: (max(1, ceil(stats["claim_to_ready"]["median_seconds"])),
               max(1, stats["claim_to_ready"]["p95_seconds"]))
        for mode, stats in delivery_report(db, now)["modes"].items() if stats["samples"] >= MIN_SAMPLES
    }
    sooner = later = 0
    if running is not None:
        if running["claimed_at"] is None or running["lease_until"] is None:
            return {}
        elapsed = now - running["claimed_at"]
        bounds = durations.get(running["mode"])
        if bounds is None or running["lease_until"] <= now or not 0 <= elapsed < bounds[1]:
            return {}
        sooner, later = max(0, bounds[0] - elapsed), bounds[1] - elapsed

    queued = list(islice(queued_jobs(db), MAX_PROJECTED_JOBS + 1))
    if len(queued) > MAX_PROJECTED_JOBS:
        return {}
    accounts = {}
    turns = {}
    for row in queued:
        accounts.setdefault(row["owner"], deque()).append((row, _queued_mode(root, row)))
        turns[row["owner"]] = row["owner_turn"]
    next_turn = max(now, *turns.values()) if turns else now
    estimates = {}
    pending_targets = set(targets)

    def priority(owner):
        row, _ = accounts[owner][0]
        return turns[owner], row["settled_at"], row["invoice_sequence"], row["ordinal"]

    while pending_targets and accounts:
        owner = min(accounts, key=priority)
        row, mode = accounts[owner].popleft()
        if not accounts[owner]:
            del accounts[owner]
        pending_targets.discard(row["id"])
        if mode == "sketch" and (not presence["provider_configured"] or remaining_sketches == 0):
            continue
        next_turn += 1
        turns[owner] = next_turn
        if mode == "attempted":
            continue
        bounds = durations.get(mode)
        if bounds is None:
            break
        if mode == "sketch" and remaining_sketches is not None:
            remaining_sketches -= 1
        sooner += bounds[0]
        later += bounds[1]
        if row["id"] in targets:
            estimates[row["id"]] = {"ready_min_seconds": sooner, "ready_max_seconds": later}
    return estimates
