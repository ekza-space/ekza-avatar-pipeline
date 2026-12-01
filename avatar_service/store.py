"""SQLite is the authority for checkout, settlement, and job ownership."""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date, timedelta
import hashlib
import json
from pathlib import Path
import re
import secrets
import sqlite3
import time
from typing import Callable, Iterable
from urllib.parse import urlencode

from avatar_harness import CLASSES, SKETCH_OUTFITS, validate_recipe
from providers import validate_provider_receipt
from .delivery import WORKER_RECENT_SECONDS, delivery_report, estimate_delivery, queued_jobs, recipe_checkpoint
from .networks import ENVIRONMENTS, HEALTH_TTL, NETWORKS, RECONCILER_TTL
from .pricing import INVOICE_WINDOW, RateSnapshot
from .rails import Evidence, InvalidProof, SignaturePage, base58_decode, base58_encode, canonical_tx_id
from .storage import DEFAULT_JOB_RESERVE_BYTES, DEFAULT_MIN_FREE_BYTES, storage_capacity


_AVAILABLE_DEPOSITS = """
    FROM deposits WHERE network=? AND invoice IS NULL AND address NOT IN (SELECT address FROM retired_deposits)
"""


class Conflict(ValueError):
    pass


class CapacityExceeded(Conflict):
    pass


class RailUnavailable(CapacityExceeded):
    pass


class PaymentBelowMinimum(ValueError):
    pass


class CheckoutPaused(CapacityExceeded):
    pass


class PriceChanged(Conflict):
    pass


class TermsChanged(Conflict):
    pass


class DeliveryWindowChanged(Conflict):
    pass


class InferenceCapacityExceeded(CapacityExceeded):
    pass


class StorageUnavailable(CapacityExceeded):
    pass


class RendererUnavailable(CapacityExceeded):
    pass


class ReconcilerUnavailable(CapacityExceeded):
    pass


KEY = re.compile(r"[A-Za-z0-9._:-]{8,128}")
ADDRESS = re.compile(r"0x[0-9a-f]{40}")
PERMISSIONS = ("onlyAuthor", "onlySeparatelyLicensedPerson", "everyone")
COMMERCIAL = ("personalNonProfit", "personalProfit", "corporation")
ATTEMPT_LIMIT = 3
MAX_BATCH_LINES = 8
MAX_NATIVE_ATOMIC = 10**30 - 1
MAX_SOL_ATOMIC = 2**64 - 1
SECONDS_PER_DAY = 86400
MAX_BUDGET_MICROS = 10**12
MAX_TERMS_BYTES = 64 * 1024
MAX_DOWNLOAD_DAYS = 3650
TERMS_REVISION = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")

SCHEMA = """
CREATE TABLE IF NOT EXISTS service_environment (
    singleton INTEGER PRIMARY KEY CHECK (singleton=1),
    environment TEXT NOT NULL CHECK (environment IN ('pilot','mainnet'))
);
INSERT OR IGNORE INTO service_environment
SELECT 1, 'pilot' WHERE EXISTS(
    SELECT 1 FROM sqlite_master WHERE type='table' AND name='invoices'
);
CREATE TABLE IF NOT EXISTS rail_health (
    network TEXT PRIMARY KEY,
    endpoint_key TEXT NOT NULL,
    checked_at INTEGER NOT NULL,
    finalized_at INTEGER
);
CREATE TABLE IF NOT EXISTS reconciliation_presence (
    network TEXT NOT NULL,
    endpoint_key TEXT NOT NULL,
    completed_at INTEGER NOT NULL,
    PRIMARY KEY (network,endpoint_key)
);
CREATE TABLE IF NOT EXISTS deposits (
    address TEXT PRIMARY KEY,
    network TEXT NOT NULL,
    invoice TEXT UNIQUE
);
CREATE TABLE IF NOT EXISTS retired_deposits (
    address TEXT PRIMARY KEY REFERENCES deposits(address)
);
CREATE TABLE IF NOT EXISTS recovery_events (
    id INTEGER PRIMARY KEY,
    snapshot_at INTEGER NOT NULL,
    restored_at INTEGER NOT NULL,
    resumed_at INTEGER,
    note TEXT
);
CREATE TABLE IF NOT EXISTS operating_controls (
    singleton INTEGER PRIMARY KEY CHECK (singleton=1),
    checkout_paused INTEGER NOT NULL DEFAULT 0,
    renderer_paused INTEGER NOT NULL DEFAULT 0,
    daily_limit_micros INTEGER,
    per_call_micros INTEGER,
    updated_at INTEGER
);
INSERT OR IGNORE INTO operating_controls(singleton) VALUES (1);
CREATE TABLE IF NOT EXISTS storage_controls (
    singleton INTEGER PRIMARY KEY CHECK (singleton=1),
    minimum_free_bytes INTEGER NOT NULL CHECK (minimum_free_bytes > 0),
    bytes_per_job INTEGER NOT NULL CHECK (bytes_per_job > 0)
);
CREATE TABLE IF NOT EXISTS uploads (
    id TEXT PRIMARY KEY,
    owner TEXT NOT NULL,
    sha256 TEXT NOT NULL,
    media_type TEXT NOT NULL,
    bytes INTEGER NOT NULL,
    expires INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS invoices (
    id TEXT PRIMARY KEY,
    owner TEXT NOT NULL,
    request_key TEXT NOT NULL,
    request_hash TEXT NOT NULL,
    network TEXT NOT NULL,
    kind TEXT NOT NULL,
    asset TEXT NOT NULL,
    decimals INTEGER NOT NULL,
    amount TEXT NOT NULL,
    currency TEXT NOT NULL,
    minor_amount INTEGER NOT NULL,
    price_revision TEXT NOT NULL,
    recipient TEXT NOT NULL,
    reference TEXT UNIQUE,
    opened INTEGER NOT NULL,
    expires INTEGER NOT NULL,
    release_after INTEGER NOT NULL,
    settled_at INTEGER,
    UNIQUE (owner, request_key)
);
CREATE TABLE IF NOT EXISTS checkout_terms (
    revision TEXT PRIMARY KEY,
    sha256 TEXT NOT NULL,
    text TEXT NOT NULL,
    published_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS active_checkout_terms (
    singleton INTEGER PRIMARY KEY CHECK (singleton=1),
    revision TEXT NOT NULL REFERENCES checkout_terms(revision)
);
CREATE TABLE IF NOT EXISTS invoice_terms (
    invoice TEXT PRIMARY KEY REFERENCES invoices(id),
    revision TEXT NOT NULL REFERENCES checkout_terms(revision),
    accepted_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS delivery_retention (
    singleton INTEGER PRIMARY KEY CHECK (singleton=1),
    download_days INTEGER CHECK (download_days > 0)
);
INSERT OR IGNORE INTO delivery_retention(singleton) VALUES (1);
CREATE TABLE IF NOT EXISTS invoice_delivery_windows (
    invoice TEXT PRIMARY KEY REFERENCES invoices(id),
    download_days INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS invoice_rates (
    invoice TEXT PRIMARY KEY REFERENCES invoices(id),
    source TEXT NOT NULL,
    fiat_per_coin TEXT NOT NULL,
    observed_at INTEGER NOT NULL,
    fiat_decimals INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS market_rates (
    source TEXT NOT NULL,
    asset TEXT NOT NULL,
    currency TEXT NOT NULL,
    fiat_per_coin TEXT NOT NULL,
    observed_at INTEGER NOT NULL,
    PRIMARY KEY (source, asset, currency)
);
CREATE TABLE IF NOT EXISTS jobs (
    id TEXT PRIMARY KEY,
    invoice TEXT NOT NULL REFERENCES invoices(id),
    ordinal INTEGER NOT NULL,
    payload TEXT NOT NULL,
    atomic_amount TEXT NOT NULL,
    minor_amount INTEGER NOT NULL,
    state TEXT NOT NULL,
    fence INTEGER NOT NULL DEFAULT 0,
    lease_until INTEGER,
    claimed_at INTEGER,
    manifest TEXT,
    error TEXT,
    UNIQUE(invoice, ordinal)
);
CREATE INDEX IF NOT EXISTS job_state ON jobs(state, lease_until);
CREATE TABLE IF NOT EXISTS artifact_deliveries (
    job TEXT PRIMARY KEY REFERENCES jobs(id),
    ready_at INTEGER NOT NULL,
    expires_at INTEGER,
    purged_at INTEGER
);
CREATE INDEX IF NOT EXISTS expired_artifact_deliveries ON artifact_deliveries(expires_at)
WHERE purged_at IS NULL;
CREATE TABLE IF NOT EXISTS delivery_samples (
    job TEXT PRIMARY KEY REFERENCES jobs(id),
    mode TEXT NOT NULL CHECK (mode IN ('recipe','sketch')),
    started_at INTEGER NOT NULL,
    paid_at INTEGER NOT NULL,
    ready_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS delivery_recent ON delivery_samples(mode,ready_at);
CREATE TABLE IF NOT EXISTS worker_presence (
    singleton INTEGER PRIMARY KEY CHECK (singleton=1),
    provider_configured INTEGER NOT NULL,
    last_seen_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS inference_dispatches (
    job TEXT PRIMARY KEY REFERENCES jobs(id),
    fence INTEGER NOT NULL,
    provider TEXT NOT NULL,
    model TEXT NOT NULL,
    reserved_micros INTEGER,
    utc_day INTEGER NOT NULL,
    reserved_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS inference_dispatch_day ON inference_dispatches(utc_day);
CREATE TABLE IF NOT EXISTS inference_receipts (
    job TEXT PRIMARY KEY REFERENCES inference_dispatches(job),
    imported_at INTEGER NOT NULL,
    receipt TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS proofs (
    invoice TEXT NOT NULL REFERENCES invoices(id),
    tx_id TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',
    check_after INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (invoice, tx_id)
);
CREATE TABLE IF NOT EXISTS payment_reviews (
    invoice TEXT NOT NULL,
    network TEXT NOT NULL,
    tx_id TEXT NOT NULL,
    reason TEXT NOT NULL,
    amount TEXT NOT NULL,
    evidence TEXT NOT NULL,
    observed_at INTEGER NOT NULL,
    resolved_at INTEGER,
    resolution TEXT,
    PRIMARY KEY (invoice, tx_id),
    UNIQUE (network, tx_id),
    FOREIGN KEY (invoice, tx_id) REFERENCES proofs(invoice, tx_id)
);
CREATE TABLE IF NOT EXISTS solana_scans (
    invoice TEXT PRIMARY KEY REFERENCES invoices(id),
    scan_before TEXT,
    scan_after TEXT,
    scan_head TEXT,
    scan_provider TEXT,
    scan_revision INTEGER NOT NULL DEFAULT 0,
    scan_at INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS discovered_proofs (
    invoice TEXT NOT NULL,
    tx_id TEXT NOT NULL,
    PRIMARY KEY(invoice, tx_id),
    FOREIGN KEY(invoice, tx_id) REFERENCES proofs(invoice, tx_id)
);
CREATE TABLE IF NOT EXISTS settlements (
    invoice TEXT PRIMARY KEY REFERENCES invoices(id),
    network TEXT NOT NULL,
    tx_id TEXT NOT NULL,
    evidence TEXT NOT NULL,
    observed_at INTEGER NOT NULL,
    UNIQUE (network, tx_id)
);
CREATE TABLE IF NOT EXISTS refunds (
    job TEXT PRIMARY KEY REFERENCES jobs(id),
    reason TEXT NOT NULL,
    opened INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS refund_transfers (
    job TEXT PRIMARY KEY REFERENCES refunds(job),
    sender TEXT NOT NULL,
    recipient TEXT NOT NULL,
    approved_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS refund_attempts (
    job TEXT NOT NULL REFERENCES refund_transfers(job),
    network TEXT NOT NULL,
    tx_id TEXT NOT NULL,
    state TEXT NOT NULL CHECK (state IN ('submitted','rejected','superseded','confirmed')),
    submitted_at INTEGER NOT NULL,
    checked_at INTEGER,
    error TEXT,
    evidence TEXT,
    PRIMARY KEY (job, tx_id)
);
CREATE UNIQUE INDEX IF NOT EXISTS one_active_refund_attempt ON refund_attempts(job)
WHERE state IN ('submitted','confirmed');
CREATE UNIQUE INDEX IF NOT EXISTS one_confirmed_refund_per_transfer ON refund_attempts(network,tx_id)
WHERE state='confirmed';
"""


@dataclass(frozen=True)
class Offer:
    network: str
    kind: str
    asset: str
    unit_atomic: int | None
    currency: str
    unit_minor: int
    revision: str
    valid_until: int
    recipient: str | None = None
    rate: RateSnapshot | None = None
    endpoint_key: str | None = None
    minimum_atomic: int | None = None

    def __post_init__(self):
        maximum = MAX_SOL_ATOMIC if self.kind == "solana" else MAX_NATIVE_ATOMIC
        if self.minimum_atomic is not None and (
            type(self.minimum_atomic) is not int or not 1 <= self.minimum_atomic <= maximum
        ):
            raise ValueError("Invalid minimum native payment amount")

    @property
    def decimals(self) -> int:
        return 9 if self.kind == "solana" else 18

    @property
    def fiat_decimals(self) -> int:
        return self.rate.fiat_decimals if self.rate else 2

    @property
    def price_quote(self) -> str:
        price = [self.network, self.revision, self.currency, self.unit_minor, self.fiat_decimals]
        return hashlib.sha256(canonical(price).encode()).hexdigest()

    def allocations(self, count: int) -> list[int]:
        if (type(self.unit_minor) is not int or not 0 < self.unit_minor < 10**12
                or not isinstance(self.currency, str) or not re.fullmatch(r"[A-Z]{3}", self.currency)):
            raise ValueError("Invalid fiat price")
        if self.rate is not None:
            if self.unit_atomic is not None:
                raise ValueError("Choose fixed native pricing or a rate snapshot")
            amounts = self.rate.allocations(self.unit_minor, count, self.decimals)
        else:
            if type(self.unit_atomic) is not int or not 1 <= self.unit_atomic <= MAX_NATIVE_ATOMIC:
                raise ValueError("Invalid native price")
            amounts = [self.unit_atomic] * count
        total = sum(amounts)
        if min(amounts) <= 0 or total > MAX_NATIVE_ATOMIC:
            raise ValueError("Native quote is outside the supported range")
        if self.kind == "solana" and total > MAX_SOL_ATOMIC:
            raise ValueError("SOL quote exceeds the transfer amount limit")
        return amounts

    def minimum_batch_lines(self) -> int | None:
        if self.minimum_atomic is None:
            return 1
        for count in range(1, MAX_BATCH_LINES + 1):
            try:
                total = sum(self.allocations(count))
            except ValueError:
                return None
            if total >= self.minimum_atomic:
                return count
        return None


@dataclass(frozen=True)
class Claim:
    job_id: str
    payload: dict
    fence: int
    inference_reserved: bool = False


@dataclass(frozen=True)
class InferencePlan:
    provider: str | None
    model: str | None
    has_checkpoint: Callable[[str], bool]


def canonical(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, allow_nan=False, sort_keys=True, separators=(",", ":"))


def clean_line(line: dict) -> dict:
    allowed = {"recipe", "input_id", "brief", "class", "author", "avatar_permission", "commercial_usage",
               "allow_redistribution", "outfit"}
    if not isinstance(line, dict) or not {"class", "author"} <= line.keys() or line.keys() - allowed:
        raise ValueError("Invalid recipe checkout line")
    if line["class"] not in CLASSES or ("recipe" in line) == ("input_id" in line):
        raise ValueError("Supply a supported class and exactly one input")
    if "outfit" in line and ("recipe" in line or not isinstance(line["outfit"], str)
                             or line["outfit"] not in SKETCH_OUTFITS):
        raise ValueError("Choose a supported outfit for a sketch")
    if "recipe" in line:
        recipe = line["recipe"]
        if not isinstance(recipe, dict) or recipe.get("class") != line["class"]:
            raise ValueError("Recipe class must match the checkout class")
        if len(canonical(recipe).encode()) > 32768:
            raise ValueError("Recipe exceeds the 32 KiB limit")
        content = {"recipe": validate_recipe(recipe)}
    else:
        input_id = line["input_id"]
        brief = line.get("brief", "")
        if not isinstance(input_id, str) or not re.fullmatch(r"upl-[0-9a-f]{32}", input_id):
            raise ValueError("Invalid upload ID")
        if not isinstance(brief, str) or len(brief) > 1500:
            raise ValueError("Brief exceeds the character limit")
        content = {"input_id": input_id, "brief": brief}
        if "outfit" in line:
            content["outfit"] = line["outfit"]
    author = line["author"]
    if not isinstance(author, str) or not 0 < len(author) <= 120 or author != author.strip() or not author.isprintable():
        raise ValueError("An author name is required")
    avatar_permission = line.get("avatar_permission", "onlyAuthor")
    commercial_usage = line.get("commercial_usage", "personalNonProfit")
    redistribute = line.get("allow_redistribution", False)
    if avatar_permission not in PERMISSIONS or commercial_usage not in COMMERCIAL or type(redistribute) is not bool:
        raise ValueError("Invalid avatar usage terms")
    return {
        **content, "class": line["class"], "author": author,
        "avatar_permission": avatar_permission, "commercial_usage": commercial_usage,
        "allow_redistribution": redistribute,
    }


def checkout_request(owner: str, key: str, network: str, lines: list[dict], *,
                     terms_acceptance: dict | None = None, download_days: int | None = None,
                     price_quote: str | None = None) -> tuple[list[dict], str]:
    if (not owner or not isinstance(key, str) or not KEY.fullmatch(key)
            or not isinstance(lines, list) or not 1 <= len(lines) <= MAX_BATCH_LINES):
        raise ValueError("Invalid owner, idempotency key, or batch size")
    canonical_lines = [clean_line(line) for line in lines]
    request = {"network": network, "lines": canonical_lines}
    if terms_acceptance is not None:
        if (not isinstance(terms_acceptance, dict) or set(terms_acceptance) != {"revision", "sha256"}
                or not isinstance(terms_acceptance["revision"], str)
                or not TERMS_REVISION.fullmatch(terms_acceptance["revision"])
                or not isinstance(terms_acceptance["sha256"], str)
                or not re.fullmatch(r"[0-9a-f]{64}", terms_acceptance["sha256"])):
            raise ValueError("Invalid order terms acceptance")
        request["terms_acceptance"] = terms_acceptance
    if download_days is not None:
        validate_download_days(download_days)
        request["download_days"] = download_days
    if price_quote is not None:
        if not isinstance(price_quote, str) or not re.fullmatch(r"[a-f0-9]{64}", price_quote):
            raise ValueError("Invalid price quote")
        request["price_quote"] = price_quote
    digest = hashlib.sha256(canonical(request).encode()).hexdigest()
    return canonical_lines, digest


def validate_download_days(days: int | None) -> None:
    if days is not None and (type(days) is not int or not 1 <= days <= MAX_DOWNLOAD_DAYS):
        raise ValueError("Download window must be between 1 and 3650 days")


def artifact_delivery(row, now: int) -> dict | None:
    ready, expiry = row["delivery_ready_at"], row["delivery_expires_at"]
    if ready is None:
        return None
    expired = row["delivery_purged_at"] is not None or (expiry is not None and expiry <= now)
    return {"ready_at": ready, "expires_at": expiry, "expired": expired}


def refund_address(kind: str, value: str) -> str:
    if not isinstance(value, str):
        raise ValueError("Invalid native refund address")
    if kind == "evm":
        normalized = value.lower()
        if ADDRESS.fullmatch(normalized) and int(normalized, 16) != 0:
            return normalized
    elif kind == "solana":
        raw = base58_decode(value, limit=44)
        if len(raw) == 32 and any(raw):
            return value
    raise ValueError("Invalid native refund address")


class Store:
    def __init__(self, path: Path, *, environment="pilot", clock=time.time, global_capacity=64, account_capacity=16):
        if environment not in ENVIRONMENTS:
            raise ValueError("Unsupported payment environment")
        self.path = path
        self.environment = environment
        self.clock = clock
        self.global_capacity = global_capacity
        self.account_capacity = account_capacity
        path.parent.mkdir(parents=True, exist_ok=True)
        with self.transaction() as db:
            # executescript commits a pending transaction. Start an immediate one inside the script.
            db.executescript("BEGIN IMMEDIATE;\n" + SCHEMA)
            db.execute("INSERT OR IGNORE INTO service_environment VALUES (1,?)", (environment,))
            if db.execute("SELECT environment FROM service_environment").fetchone()[0] != environment:
                raise Conflict("The order database belongs to a different payment environment")
            db.execute("INSERT OR IGNORE INTO storage_controls VALUES(1,?,?)",
                       (DEFAULT_MIN_FREE_BYTES, DEFAULT_JOB_RESERVE_BYTES))
            if "scan_provider" not in {row["name"] for row in db.execute("PRAGMA table_info(solana_scans)")}:
                db.execute("ALTER TABLE solana_scans ADD COLUMN scan_provider TEXT")
            if "stage" not in {row["name"] for row in db.execute("PRAGMA table_info(jobs)")}:
                db.execute(
                    """ALTER TABLE jobs ADD COLUMN stage TEXT
                       CHECK (stage IN ('generating_recipe','rendering','validating'))""",
                )
            db.execute(
                """INSERT OR IGNORE INTO solana_scans(invoice)
                   SELECT id FROM invoices WHERE kind='solana' AND settled_at IS NULL""",
            )
            db.execute(
                """INSERT OR IGNORE INTO refunds(job,reason,opened)
                   SELECT j.id, CASE WHEN j.state='canceled' THEN 'canceled_before_claim' ELSE 'service_failure' END, ?
                   FROM jobs j JOIN invoices i ON j.invoice=i.id
                   WHERE i.settled_at IS NOT NULL
                     AND (j.state='canceled' OR (j.state='needs_attention' AND j.fence>=?))""",
                (int(self.clock()), ATTEMPT_LIMIT),
            )

    @contextmanager
    def transaction(self, *, write=False):
        db = sqlite3.connect(self.path, timeout=5, isolation_level=None)
        db.row_factory = sqlite3.Row
        try:
            # SQLite can return SQLITE_BUSY immediately when two processes first enable WAL.
            deadline = time.monotonic() + 5
            while True:
                try:
                    db.execute("PRAGMA journal_mode=WAL")
                    break
                except sqlite3.OperationalError as exc:
                    if str(exc) != "database is locked" or time.monotonic() >= deadline:
                        raise
                    time.sleep(0.01)
            db.execute("PRAGMA synchronous=FULL")
            db.execute("PRAGMA foreign_keys=ON")
            db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            yield db
            db.commit()
        except BaseException:
            db.rollback()
            raise
        finally:
            db.close()

    def save_market_rates(self, quotes: dict[tuple[str, str], RateSnapshot]) -> int:
        rows = [(quote.source, asset, currency, quote.fiat_per_coin, quote.observed_at)
                for (asset, currency), quote in quotes.items()]
        with self.transaction(write=True) as db:
            cursor = db.executemany(
                """INSERT INTO market_rates(source,asset,currency,fiat_per_coin,observed_at) VALUES(?,?,?,?,?)
                   ON CONFLICT(source,asset,currency) DO UPDATE SET
                     fiat_per_coin=excluded.fiat_per_coin, observed_at=excluded.observed_at
                   WHERE excluded.observed_at > market_rates.observed_at""",
                rows,
            )
            return cursor.rowcount

    def market_rates(self, source: str) -> dict[tuple[str, str], RateSnapshot]:
        with self.transaction() as db:
            rows = db.execute(
                "SELECT asset,currency,fiat_per_coin,observed_at FROM market_rates WHERE source=?", (source,),
            )
            return {(row["asset"], row["currency"]): RateSnapshot(source, row["fiat_per_coin"], row["observed_at"])
                    for row in rows}

    def record_rail_probe(self, network: str, key: str, *, checked_at: int, finalized_at: int | None) -> None:
        with self.transaction(write=True) as db:
            db.execute(
                """INSERT INTO rail_health(network,endpoint_key,checked_at,finalized_at) VALUES (?,?,?,?)
                   ON CONFLICT(network) DO UPDATE SET endpoint_key=excluded.endpoint_key,
                     checked_at=excluded.checked_at, finalized_at=excluded.finalized_at
                   WHERE excluded.checked_at >= rail_health.checked_at""",
                (network, key, checked_at, finalized_at),
            )

    @staticmethod
    def _rail_is_healthy(db, network: str, key: str, now: int) -> bool:
        profile = NETWORKS[network]
        row = db.execute(
            """SELECT 1 FROM rail_health WHERE network=? AND endpoint_key=?
               AND checked_at BETWEEN ? AND ? AND finalized_at BETWEEN ? AND ?""",
            (network, key, now - HEALTH_TTL, now, *profile.finality_window(now)),
        ).fetchone()
        return row is not None

    def rail_is_healthy(self, network: str, key: str) -> bool:
        with self.transaction() as db:
            return self._rail_is_healthy(db, network, key, int(self.clock()))

    def record_reconciliation_cycle(self, network: str, key: str, *, completed_at: int) -> None:
        with self.transaction(write=True) as db:
            db.execute(
                """INSERT INTO reconciliation_presence(network,endpoint_key,completed_at) VALUES (?,?,?)
                   ON CONFLICT(network,endpoint_key) DO UPDATE SET
                     completed_at=MAX(reconciliation_presence.completed_at,excluded.completed_at)""",
                (network, key, completed_at),
            )

    @staticmethod
    def _reconciliation_status(db, network: str, key: str | None, now: int) -> dict:
        row = db.execute(
            "SELECT completed_at FROM reconciliation_presence WHERE network=? AND endpoint_key=?", (network, key),
        ).fetchone()
        stamp = row["completed_at"] if row is not None else None
        return {"ready": stamp is not None and 0 <= now - stamp <= RECONCILER_TTL, "last_completed_at": stamp}

    def reconciliation_health(self, keys: dict[str, str | None]) -> dict[str, dict]:
        with self.transaction() as db:
            now = int(self.clock())
            return {network: self._reconciliation_status(db, network, key, now) for network, key in keys.items()}

    def available_deposit_counts(self, networks: Iterable[str]) -> dict[str, int]:
        with self.transaction() as db:
            return {network: db.execute("SELECT COUNT(*) " + _AVAILABLE_DEPOSITS, (network,)).fetchone()[0]
                    for network in networks}

    def import_deposits(self, network: str, addresses: list[str]) -> None:
        profile = NETWORKS.get(network)
        if ((profile is None and self.environment == "mainnet")
                or (profile is not None and (profile.environment != self.environment or profile.kind != "evm"))):
            raise ValueError("Deposit network is outside the configured EVM payment environment")
        with self.transaction(write=True) as db:
            for address in addresses:
                address = address.lower()
                if not ADDRESS.fullmatch(address) or int(address, 16) == 0:
                    raise ValueError("Invalid EVM deposit address")
                db.execute("INSERT OR IGNORE INTO deposits(address, network) VALUES(?, ?)", (address, network))
                row = db.execute("SELECT network FROM deposits WHERE address=?", (address,)).fetchone()
                if row["network"] != network:
                    raise Conflict("A deposit address is already assigned to another network")
                if db.execute("SELECT 1 FROM retired_deposits WHERE address=?", (address,)).fetchone():
                    raise Conflict("A deposit address was retired during recovery")

    @staticmethod
    def _latest_recovery(db):
        return db.execute("SELECT * FROM recovery_events ORDER BY id DESC LIMIT 1").fetchone()

    def recovery_pending(self) -> bool:
        with self.transaction() as db:
            recovery = self._latest_recovery(db)
            return recovery is not None and recovery["resumed_at"] is None

    def recovery_status(self) -> dict:
        with self.transaction() as db:
            event = self._latest_recovery(db)
            retired = db.execute("SELECT COUNT(*) FROM retired_deposits").fetchone()[0]
            return {
                "pending": event is not None and event["resumed_at"] is None,
                "event": dict(event) if event else None,
                "retired_deposit_addresses": retired,
            }

    def begin_recovery(self, snapshot_at: int) -> None:
        with self.transaction(write=True) as db:
            db.execute("INSERT INTO recovery_events(snapshot_at,restored_at) VALUES (?,?)",
                       (snapshot_at, int(self.clock())))
            db.execute("INSERT OR IGNORE INTO retired_deposits(address) SELECT address FROM deposits WHERE invoice IS NULL")
            db.execute("DELETE FROM rail_health")
            db.execute("DELETE FROM reconciliation_presence")
            db.execute("DELETE FROM worker_presence")
            if self.environment == "mainnet":
                db.execute("DELETE FROM active_checkout_terms")

    def resume_after_recovery(self, note: str) -> None:
        note = note.strip()
        if not note or len(note) > 1000:
            raise ValueError("Supply a reconciliation note of up to 1000 characters")
        with self.transaction(write=True) as db:
            event = self._latest_recovery(db)
            if event is None or (event["resumed_at"] is not None and event["note"] != note):
                raise Conflict("No pending recovery")
            if event["resumed_at"] is None:
                db.execute("UPDATE recovery_events SET resumed_at=?,note=? WHERE id=?",
                           (int(self.clock()), note, event["id"]))

    @staticmethod
    def _controls(db):
        return db.execute("SELECT * FROM operating_controls WHERE singleton=1").fetchone()

    @staticmethod
    def _active_jobs(db, now: int) -> dict[str, int]:
        return {row["owner"]: row["n"] for row in db.execute(
            """SELECT owner,COUNT(*) AS n FROM jobs JOIN invoices ON jobs.invoice=invoices.id
               WHERE jobs.state IN ('queued','running')
                  OR (jobs.state='needs_attention' AND NOT EXISTS (SELECT 1 FROM refunds WHERE job=jobs.id))
                  OR (jobs.state='awaiting_payment' AND release_after>?)
               GROUP BY owner""", (now,),
        )}

    def _storage(self, db):
        limits = db.execute("SELECT minimum_free_bytes,bytes_per_job FROM storage_controls WHERE singleton=1").fetchone()
        return storage_capacity(self.path.parent, limits["minimum_free_bytes"], limits["bytes_per_job"])

    def storage_status(self) -> dict:
        with self.transaction() as db:
            disk = self._storage(db)
            reserved = sum(self._active_jobs(db, int(self.clock())).values())
            return {
                "free_bytes": disk.free_bytes, "minimum_free_bytes": disk.minimum_free_bytes,
                "bytes_per_job": disk.bytes_per_job, "reserved_jobs": reserved,
                "available_jobs": disk.available_jobs(reserved), "renderer_blocked": not disk.can_render(),
            }

    def set_storage_limits(self, *, minimum_free_bytes: int | None = None, bytes_per_job: int | None = None) -> None:
        limits = (minimum_free_bytes, bytes_per_job)
        if all(limit is None for limit in limits) or any(
            limit is not None and (type(limit) is not int or not 0 < limit < 2**63) for limit in limits
        ):
            raise ValueError("Supply a positive free-space floor or a positive reservation per job")
        with self.transaction(write=True) as db:
            db.execute(
                """UPDATE storage_controls SET minimum_free_bytes=COALESCE(?,minimum_free_bytes),
                   bytes_per_job=COALESCE(?,bytes_per_job) WHERE singleton=1""", limits,
            )

    def _check_upload_space(self, db, pending_bytes: int, now: int) -> None:
        disk = self._storage(db)
        reserved = sum(self._active_jobs(db, now).values()) * disk.bytes_per_job
        if not disk.admits_bytes(reserved + pending_bytes):
            raise StorageUnavailable("Insufficient space to stage another sketch")

    def check_upload_space(self, size: int) -> None:
        with self.transaction() as db:
            self._check_upload_space(db, size, int(self.clock()))

    def _inference_quota(self, db, controls, now: int) -> tuple[int, int, int | None]:
        cost = controls["per_call_micros"]
        count, reserved = db.execute(
            """SELECT COUNT(*), COALESCE(SUM(COALESCE(reserved_micros,?)),0)
               FROM inference_dispatches WHERE utc_day=?""", (cost or 0, now // SECONDS_PER_DAY),
        ).fetchone()
        daily_limit = controls["daily_limit_micros"]
        if daily_limit is None:
            return count, reserved, 0 if self.environment == "mainnet" else None
        return count, reserved, max(0, (daily_limit - reserved) // cost)

    @staticmethod
    def _pending_sketches(db, now: int) -> int:
        rows = db.execute(
            """SELECT j.payload FROM jobs j JOIN invoices i ON i.id=j.invoice
               WHERE (j.state IN ('queued','running','needs_attention') OR
                      (j.state='awaiting_payment' AND i.release_after>?))
               AND NOT EXISTS (SELECT 1 FROM inference_dispatches d WHERE d.job=j.id)
               AND NOT EXISTS (SELECT 1 FROM refunds r WHERE r.job=j.id)""", (now,),
        )
        return sum("upload" in json.loads(row["payload"]) for row in rows)

    def _recovery_held(self, db) -> bool:
        event = self._latest_recovery(db)
        return event is not None and event["resumed_at"] is None

    @staticmethod
    def _renderer_health(db, now: int) -> dict:
        presence = db.execute("SELECT provider_configured,last_seen_at FROM worker_presence WHERE singleton=1").fetchone()
        active = db.execute("SELECT lease_until FROM jobs WHERE state='running' LIMIT 1").fetchone()
        last_seen = presence["last_seen_at"] if presence else None
        lease_until = active["lease_until"] if active else None
        if active is not None and (lease_until is None or lease_until <= now):
            status = "stalled"
        elif last_seen is None or not 0 <= now - last_seen <= WORKER_RECENT_SECONDS:
            status = "offline"
        else:
            status = "ready"
        return {
            "status": status, "last_seen_at": last_seen, "active_lease_until": lease_until,
            "sketch_provider_configured": bool(presence and presence["provider_configured"]),
        }

    def renderer_health(self) -> dict:
        with self.transaction() as db:
            return {
                **self._renderer_health(db, int(self.clock())),
                "claims_paused": bool(self._controls(db)["renderer_paused"]) or self._recovery_held(db),
            }

    def checkout_policy(self) -> tuple[bool, bool]:
        with self.transaction() as db:
            controls = self._controls(db)
            now = int(self.clock())
            _, _, remaining = self._inference_quota(db, controls, now)
            can_sell_sketch = remaining is None or remaining > self._pending_sketches(db, now)
            if self.environment == "mainnet" and can_sell_sketch:
                worker = self._renderer_health(db, now)
                can_sell_sketch = worker["status"] == "ready" and worker["sketch_provider_configured"]
            return bool(controls["checkout_paused"]) or self._recovery_held(db), can_sell_sketch

    @staticmethod
    def _active_terms(db):
        return db.execute(
            """SELECT t.* FROM checkout_terms t JOIN active_checkout_terms a ON a.revision=t.revision
               WHERE a.singleton=1""",
        ).fetchone()

    def checkout_terms(self, revision: str | None = None) -> dict | None:
        with self.transaction() as db:
            if revision is None:
                row = self._active_terms(db)
            else:
                row = db.execute("SELECT * FROM checkout_terms WHERE revision=?", (revision,)).fetchone()
                if row is None:
                    raise KeyError(revision)
            return dict(row) if row else None

    def publish_checkout_terms(self, revision: str, text: str) -> dict:
        if not isinstance(revision, str) or not TERMS_REVISION.fullmatch(revision):
            raise ValueError("Invalid terms revision")
        if not isinstance(text, str) or not text.strip():
            raise ValueError("Supply nonempty UTF-8 order terms up to 64 KiB")
        content = text.encode("utf-8")
        if (len(content) > MAX_TERMS_BYTES
                or any((ord(char) < 32 and char not in "\n\r\t") or ord(char) == 127 for char in text)):
            raise ValueError("Supply nonempty UTF-8 order terms up to 64 KiB")
        digest = hashlib.sha256(content).hexdigest()
        with self.transaction(write=True) as db:
            existing = db.execute("SELECT * FROM checkout_terms WHERE revision=?", (revision,)).fetchone()
            active = self._active_terms(db)
            if existing is not None:
                if existing["sha256"] != digest:
                    raise Conflict("Order terms already exist under this revision")
                if active is not None and active["revision"] != revision:
                    raise Conflict("Publish a new revision to replace the active order terms")
                stamp = existing["published_at"]
            else:
                stamp = int(self.clock())
                db.execute("INSERT INTO checkout_terms VALUES(?,?,?,?)", (revision, digest, text, stamp))
            db.execute("INSERT OR REPLACE INTO active_checkout_terms(singleton,revision) VALUES(1,?)", (revision,))
        return {"revision": revision, "sha256": digest, "published_at": stamp}

    @staticmethod
    def _download_days(db) -> int | None:
        return db.execute("SELECT download_days FROM delivery_retention WHERE singleton=1").fetchone()[0]

    def download_days(self) -> int | None:
        with self.transaction() as db:
            return self._download_days(db)

    def set_download_days(self, days: int | None) -> None:
        validate_download_days(days)
        with self.transaction(write=True) as db:
            db.execute("UPDATE delivery_retention SET download_days=? WHERE singleton=1", (days,))

    def expired_deliveries(self, job: str | None = None) -> list[dict]:
        with self.transaction() as db:
            return [{**dict(row), "manifest": json.loads(row["manifest"])} for row in db.execute(
                """SELECT a.job,a.expires_at,j.manifest FROM artifact_deliveries a JOIN jobs j ON j.id=a.job
                   WHERE a.expires_at<=? AND a.purged_at IS NULL AND j.state='succeeded'
                     AND (? IS NULL OR a.job=?) ORDER BY a.expires_at,a.job""",
                (int(self.clock()), job, job),
            )]

    def mark_delivery_purged(self, job: str) -> None:
        with self.transaction(write=True) as db:
            now = int(self.clock())
            db.execute(
                "UPDATE artifact_deliveries SET purged_at=? WHERE job=? AND expires_at<=? AND purged_at IS NULL",
                (now, job, now),
            )

    def operating_status(self) -> dict:
        with self.transaction() as db:
            controls = dict(self._controls(db))
            del controls["singleton"]
            now = int(self.clock())
            count, reserved, remaining = self._inference_quota(db, controls, now)
            return {
                **controls, "recovery_pending": self._recovery_held(db), "utc_day": now // SECONDS_PER_DAY,
                "dispatches_today": count, "reserved_today_micros": reserved,
                "remaining_dispatches": remaining, "undispatched_sketches": self._pending_sketches(db, now),
            }

    def delivery_status(self) -> dict:
        with self.transaction() as db:
            return delivery_report(db, int(self.clock()))

    def unrecorded_inference(self, *, job: str | None = None, running_only: bool = False) -> list[dict]:
        with self.transaction() as db:
            return [dict(row) for row in db.execute(
                """SELECT d.job,d.fence FROM inference_dispatches d JOIN jobs j ON d.job=j.id
                   LEFT JOIN inference_receipts r ON r.job=d.job
                   WHERE r.job IS NULL AND (? IS NULL OR d.job=?) AND (?=0 OR j.state='running')
                   ORDER BY d.reserved_at,d.job""", (job, job, running_only),
            )]

    def record_inference_receipt(self, job: str, fence: int, receipt: dict) -> bool:
        checked = canonical(validate_provider_receipt(receipt))
        with self.transaction(write=True) as db:
            dispatch = db.execute(
                """SELECT d.fence,r.receipt FROM inference_dispatches d
                   LEFT JOIN inference_receipts r ON r.job=d.job WHERE d.job=?""", (job,),
            ).fetchone()
            if dispatch is None or dispatch["fence"] != fence:
                raise Conflict("Receipt does not match the reserved inference attempt")
            if dispatch["receipt"] is not None:
                if dispatch["receipt"] != checked:
                    raise Conflict("An immutable receipt already exists for this inference attempt")
                return False
            db.execute("INSERT INTO inference_receipts(job,imported_at,receipt) VALUES(?,?,?)",
                       (job, int(self.clock()), checked))
            return True

    def inference_usage(self, *, utc_day: int | None = None, job: str | None = None) -> dict:
        day = int(self.clock()) // SECONDS_PER_DAY if utc_day is None else utc_day
        with self.transaction() as db:
            dispatches = [dict(row) for row in db.execute(
                """SELECT d.*,r.imported_at,r.receipt FROM inference_dispatches d
                   LEFT JOIN inference_receipts r ON r.job=d.job
                   WHERE ((? IS NULL AND d.utc_day=?) OR d.job=?) ORDER BY d.reserved_at,d.job""",
                (job, day, job),
            )]
        metered = []
        for dispatch in dispatches:
            stored = dispatch["receipt"]
            receipt = json.loads(stored) if stored else None
            dispatch["receipt"] = receipt
            if receipt is None:
                dispatch["outcome"] = "unknown"
            elif receipt["http_status"] >= 400:
                dispatch["outcome"] = "http_error"
            elif receipt["usage"] is None:
                dispatch["outcome"] = "response_without_usage"
            else:
                dispatch["outcome"] = "metered"
                metered.append(receipt["usage"])
        return {
            "utc_date": None if job is not None else str(date(1970, 1, 1) + timedelta(days=day)),
            "job": job,
            "dispatches": dispatches,
            "totals": {
                "dispatches": len(dispatches), "metered_dispatches": len(metered),
                "input_tokens": sum(row["input_tokens"] for row in metered),
                "output_tokens": sum(row["output_tokens"] for row in metered),
                "reserved_micros": sum(row["reserved_micros"] or 0 for row in dispatches),
            },
        }

    def set_operating_controls(self, *, checkout_paused: bool | None = None, renderer_paused: bool | None = None,
                               daily_limit_micros: int | None = None, per_call_micros: int | None = None) -> None:
        if ((daily_limit_micros is None) != (per_call_micros is None)
                or (daily_limit_micros is not None and (
                    type(daily_limit_micros) is not int or type(per_call_micros) is not int
                    or not 0 <= daily_limit_micros <= MAX_BUDGET_MICROS
                    or not 0 < per_call_micros <= MAX_BUDGET_MICROS
                ))):
            raise ValueError("Set both a nonnegative daily inference limit and a positive per-call reservation")
        if checkout_paused is None and renderer_paused is None and daily_limit_micros is None:
            raise ValueError("Supply at least one operating control")
        with self.transaction(write=True) as db:
            db.execute(
                """UPDATE operating_controls SET checkout_paused=COALESCE(?,checkout_paused),
                   renderer_paused=COALESCE(?,renderer_paused), daily_limit_micros=COALESCE(?,daily_limit_micros),
                   per_call_micros=COALESCE(?,per_call_micros), updated_at=? WHERE singleton=1""",
                (checkout_paused, renderer_paused, daily_limit_micros, per_call_micros, int(self.clock())),
            )

    def register_upload(self, owner: str, digest: str, media_type: str, size: int, publish) -> str:
        now = int(self.clock())
        with self.transaction(write=True) as db:
            self._check_upload_space(db, 0, now)
            if db.execute("SELECT COUNT(*) FROM uploads WHERE owner=? AND expires>?", (owner, now)).fetchone()[0] >= 16:
                raise CapacityExceeded("Upload limit reached")
            if db.execute("SELECT COUNT(*) FROM uploads WHERE expires>?", (now,)).fetchone()[0] >= 256:
                raise CapacityExceeded("Host upload limit reached")
            publish()
            upload_id = "upl-" + secrets.token_hex(16)
            db.execute("INSERT INTO uploads VALUES(?,?,?,?,?,?)",
                       (upload_id, owner, digest, media_type, size, now + 3600))
            return upload_id

    def create_checkout(self, owner: str, key: str, offer: Offer, lines: list[dict], *,
                        terms_acceptance: dict | None = None, download_days: int | None = None,
                        price_quote: str | None = None) -> dict:
        lines, digest = checkout_request(owner, key, offer.network, lines, terms_acceptance=terms_acceptance,
                                         download_days=download_days, price_quote=price_quote)
        with self.transaction(write=True) as db:
            now = int(self.clock())
            previous = self._replayed_invoice(db, owner, key, digest)
            if previous is not None:
                return self._summary(db, previous, now)

            controls = self._controls(db)
            if self._recovery_held(db):
                raise RailUnavailable("Checkout is paused during recovery review")
            if controls["checkout_paused"]:
                raise CheckoutPaused("New checkout is paused")
            terms = self._active_terms(db)
            if terms is None and self.environment == "mainnet":
                raise CheckoutPaused("Publish order terms before opening mainnet checkout")
            expected = {"revision": terms["revision"], "sha256": terms["sha256"]} if terms else None
            if terms_acceptance != expected:
                raise TermsChanged("Accept the current order terms before creating an invoice")
            if download_days != self._download_days(db):
                raise DeliveryWindowChanged("Review the current download window before creating an invoice")
            if price_quote is not None and price_quote != offer.price_quote:
                raise PriceChanged("Review the current price before creating an invoice")
            sketch_count = sum("input_id" in line for line in lines)
            if sketch_count:
                _, _, remaining = self._inference_quota(db, controls, now)
                if remaining is not None and self._pending_sketches(db, now) + sketch_count > remaining:
                    raise InferenceCapacityExceeded("Sketch generation capacity is reserved")
            profile = NETWORKS.get(offer.network)
            if ((profile is not None and profile.environment != self.environment)
                    or (self.environment == "mainnet" and (
                        profile is None or (offer.kind, offer.asset) != (profile.kind, profile.asset)
                        or offer.endpoint_key is None
                        or not self._rail_is_healthy(db, offer.network, offer.endpoint_key, now)
                    ))):
                raise RailUnavailable("Payment network is unavailable")
            if self.environment == "mainnet":
                worker = self._renderer_health(db, now)
                if worker["status"] != "ready":
                    raise RendererUnavailable("The renderer is offline or its active lease has expired")
                if sketch_count and not worker["sketch_provider_configured"]:
                    raise InferenceCapacityExceeded("The renderer has no configured sketch provider")
                if not self._reconciliation_status(db, offer.network, offer.endpoint_key, now)["ready"]:
                    raise ReconcilerUnavailable("Payment verification is not ready on this network")
            if offer.kind not in ("evm", "solana", "fake") or offer.valid_until < now + INVOICE_WINDOW:
                raise CapacityExceeded("Payment offer is unavailable")
            if offer.rate is not None and not offer.rate.fresh(now):
                raise CapacityExceeded("The exchange rate snapshot is stale")
            allocations = offer.allocations(len(lines))
            total = sum(allocations)
            if offer.minimum_atomic is not None and total < offer.minimum_atomic:
                raise PaymentBelowMinimum("The batch quote is below the payment network minimum")
            active = self._active_jobs(db, now)
            reserved = sum(active.values())
            if reserved + len(lines) > self.global_capacity or active.get(owner, 0) + len(lines) > self.account_capacity:
                raise CapacityExceeded("Queue capacity is reserved")
            if len(lines) > self._storage(db).available_jobs(reserved):
                raise StorageUnavailable("Insufficient storage to reserve this batch")

            invoice = "inv-" + secrets.token_hex(16)
            recipient = offer.recipient
            reference = None
            if offer.kind == "evm":
                deposit = db.execute(
                    "SELECT address " + _AVAILABLE_DEPOSITS + " ORDER BY address LIMIT 1", (offer.network,),
                ).fetchone()
                if deposit is None:
                    raise RailUnavailable("No deposit addresses remain")
                recipient = deposit["address"]
                db.execute("UPDATE deposits SET invoice=? WHERE address=?", (invoice, recipient))
            else:
                reference = base58_encode(secrets.token_bytes(32))
            if not recipient:
                raise ValueError("The offer requires a receiving address")

            db.execute(
                """INSERT INTO invoices(id,owner,request_key,request_hash,network,kind,asset,decimals,amount,
                   currency,minor_amount,price_revision,recipient,reference,opened,expires,release_after)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (invoice, owner, key, digest, offer.network, offer.kind, offer.asset, offer.decimals,
                 str(total), offer.currency, offer.unit_minor * len(lines), offer.revision,
                 recipient, reference, now, now + INVOICE_WINDOW, now + 2700),
            )
            if offer.rate is not None:
                db.execute("INSERT INTO invoice_rates VALUES(?,?,?,?,?)",
                           (invoice, offer.rate.source, offer.rate.fiat_per_coin,
                            offer.rate.observed_at, offer.rate.fiat_decimals))
            if terms is not None:
                db.execute("INSERT INTO invoice_terms VALUES(?,?,?)", (invoice, terms["revision"], now))
            if download_days is not None:
                db.execute("INSERT INTO invoice_delivery_windows VALUES(?,?)", (invoice, download_days))
            if offer.kind == "solana":
                db.execute("INSERT INTO solana_scans(invoice) VALUES(?)", (invoice,))
            for ordinal, line in enumerate(lines):
                job = "job-" + secrets.token_hex(16)
                if "recipe" in line:
                    line["recipe"]["id"] = job
                else:
                    upload = db.execute("SELECT sha256,media_type,bytes FROM uploads WHERE id=? AND owner=? AND expires>?",
                                        (line["input_id"], owner, now)).fetchone()
                    if upload is None:
                        raise KeyError(line["input_id"])
                    line["upload"] = dict(upload)
                db.execute(
                    """INSERT INTO jobs(id,invoice,ordinal,payload,atomic_amount,minor_amount,state)
                       VALUES(?,?,?,?,?,?,'awaiting_payment')""",
                    (job, invoice, ordinal, canonical(line), str(allocations[ordinal]), offer.unit_minor),
                )
            row = db.execute("SELECT * FROM invoices WHERE id=?", (invoice,)).fetchone()
            return self._summary(db, row, now)

    def _summary(self, db, invoice, now, *, include_order_details=True):
        checks = db.execute(
            """SELECT MAX(p.status IN ('pending','confirming')) AS pending,
                      MAX(p.status='confirming') AS confirming,
                      MAX(p.status IN ('invalid','review') AND d.tx_id IS NULL AND r.tx_id IS NULL) AS unmatched
               FROM proofs p LEFT JOIN discovered_proofs d ON p.invoice=d.invoice AND p.tx_id=d.tx_id
               LEFT JOIN payment_reviews r ON p.invoice=r.invoice AND p.tx_id=r.tx_id WHERE p.invoice=?""",
            (invoice["id"],),
        ).fetchone()
        reviews = [
            {"transaction_id": row["tx_id"], "reason": row["reason"], "amount_atomic": row["amount"],
             "status": "open" if row["resolved_at"] is None else "resolved"}
            for row in db.execute(
                """SELECT tx_id,reason,amount,resolved_at FROM payment_reviews WHERE invoice=?
                   ORDER BY resolved_at IS NOT NULL, rowid DESC LIMIT 8""", (invoice["id"],),
            )
        ]
        state = "open"
        if invoice["settled_at"] is not None:
            state = "settled"
        elif checks["confirming"]:
            state = "confirming"
        elif now >= invoice["expires"]:
            state = "expired"
        jobs = db.execute(
            """SELECT j.id,j.state,j.atomic_amount,j.minor_amount,j.payload,d.job AS dispatched,
                      json_extract(j.payload,'$.outfit') AS outfit,
                      CASE WHEN j.state='running' AND j.lease_until>? THEN j.stage END AS stage,
                      COALESCE(a.ready_at,s.ready_at) AS delivery_ready_at,a.expires_at AS delivery_expires_at,
                      a.purged_at AS delivery_purged_at
               FROM jobs j LEFT JOIN inference_dispatches d ON j.id=d.job
               LEFT JOIN artifact_deliveries a ON a.job=j.id LEFT JOIN delivery_samples s ON s.job=j.id
               WHERE j.invoice=? ORDER BY j.ordinal""",
            (now, invoice["id"]),
        ).fetchall()
        refunds = {row["job"]: self._public_refund(row)
                   for row in self._refund_rows(db, "j.invoice=?", (invoice["id"],))}
        public_jobs = []
        controls = self._controls(db) if any(job["state"] == "queued" for job in jobs) else None
        renderer_held = controls is not None and (controls["renderer_paused"] or self._recovery_held(db))
        storage_held = controls is not None and not renderer_held and not self._storage(db).can_render()
        worker = self._renderer_health(db, now) if controls is not None and self.environment == "mainnet" else None
        renderer_unavailable = worker is not None and worker["status"] != "ready"
        remaining = None if controls is None or renderer_held else self._inference_quota(db, controls, now)[2]
        estimates = {}
        if include_order_details and controls is not None and not (renderer_held or storage_held or renderer_unavailable):
            targets = {job["id"] for job in jobs if job["state"] == "queued"}
            estimates = estimate_delivery(db, self.path.parent, targets, now, remaining)
        for job in jobs:
            public = {key: job[key] for key in ("id", "state", "atomic_amount", "minor_amount")}
            if job["outfit"] is not None:
                public["outfit"] = job["outfit"]
            if job["stage"] is not None:
                public["stage"] = job["stage"]
            if job["id"] in refunds:
                public["refund"] = refunds[job["id"]]
            delivery = artifact_delivery(job, now)
            if delivery is not None:
                public["delivery"] = delivery
            if job["state"] == "queued":
                if renderer_held:
                    public["wait_reason"] = "renderer_paused"
                elif storage_held:
                    public["wait_reason"] = "storage_capacity"
                elif renderer_unavailable:
                    public["wait_reason"] = "renderer_unavailable"
                elif ((remaining == 0 or (worker is not None and not worker["sketch_provider_configured"]))
                      and job["dispatched"] is None and "upload" in json.loads(job["payload"])
                      and recipe_checkpoint(self.path.parent, job["id"]) is None):
                    public["wait_reason"] = "inference_capacity"
                if job["id"] in estimates:
                    public["delivery_estimate"] = estimates[job["id"]]
            public_jobs.append(public)
        saved_rate = db.execute(
            "SELECT source,fiat_per_coin,observed_at,fiat_decimals FROM invoice_rates WHERE invoice=?",
            (invoice["id"],),
        ).fetchone()
        terms = db.execute(
            """SELECT t.revision,t.sha256,t.text,a.accepted_at FROM invoice_terms a
               JOIN checkout_terms t ON t.revision=a.revision WHERE a.invoice=?""", (invoice["id"],),
        ).fetchone()
        accepted_terms = dict(terms) if terms else None
        if accepted_terms is not None and not include_order_details:
            del accepted_terms["text"]
        window = db.execute("SELECT download_days FROM invoice_delivery_windows WHERE invoice=?",
                            (invoice["id"],)).fetchone()
        payment_url = None
        if invoice["kind"] == "solana":
            whole, remainder = divmod(int(invoice["amount"]), 10**9)
            amount = f"{whole}.{remainder:09d}".rstrip("0").rstrip(".")
            query = urlencode({"amount": amount, "reference": invoice["reference"], "label": "Ekza Avatar Pipeline"})
            payment_url = f"solana:{invoice['recipient']}?{query}"
        return {
            "checkout_id": invoice["id"],
            "invoice": {
                "id": invoice["id"], "state": state, "network_id": invoice["network"],
                "asset": invoice["asset"], "decimals": invoice["decimals"], "amount_atomic": invoice["amount"],
                "recipient": invoice["recipient"], "reference": invoice["reference"], "expires_at": invoice["expires"],
                "payment_url": payment_url, "rate": dict(saved_rate) if saved_rate else None,
                "proof_pending": bool(checks["pending"]), "proof_unmatched": bool(checks["unmatched"]),
                "payment_reviews": reviews,
                **({"terms": accepted_terms} if accepted_terms else {}),
                **({"download_days": window[0]} if window else {}),
                "fiat_reference": {"currency": invoice["currency"], "minor_units": invoice["minor_amount"]},
            },
            "jobs": public_jobs,
        }

    @staticmethod
    def _replayed_invoice(db, owner, key, digest):
        previous = db.execute("SELECT * FROM invoices WHERE owner=? AND request_key=?", (owner, key)).fetchone()
        if previous is not None and previous["request_hash"] != digest:
            raise Conflict("Idempotency key already used for another request")
        return previous

    def replay_checkout(self, owner: str, key: str, network: str, lines: list[dict], *,
                        terms_acceptance: dict | None = None, download_days: int | None = None,
                        price_quote: str | None = None) -> dict | None:
        _, digest = checkout_request(owner, key, network, lines, terms_acceptance=terms_acceptance,
                                     download_days=download_days, price_quote=price_quote)
        with self.transaction() as db:
            previous = self._replayed_invoice(db, owner, key, digest)
            return self._summary(db, previous, int(self.clock())) if previous is not None else None

    def list_checkouts(self, owner: str) -> list[dict]:
        now = int(self.clock())
        with self.transaction() as db:
            recent = db.execute(
                "SELECT * FROM invoices WHERE owner=? ORDER BY opened DESC, rowid DESC LIMIT 20", (owner,),
            ).fetchall()
            return [self._summary(db, invoice, now, include_order_details=False) for invoice in recent]

    def checkout(self, owner, invoice):
        with self.transaction() as db:
            row = db.execute("SELECT * FROM invoices WHERE owner=? AND id=?", (owner, invoice)).fetchone()
            if row is None:
                raise KeyError(invoice)
            return self._summary(db, row, int(self.clock()))

    def add_proof(self, owner: str, invoice: str, tx_id: str) -> None:
        with self.transaction(write=True) as db:
            row = db.execute("SELECT kind FROM invoices WHERE owner=? AND id=?", (owner, invoice)).fetchone()
            if row is None:
                raise KeyError(invoice)
            tx_id = canonical_tx_id(row["kind"], tx_id)
            if db.execute("SELECT 1 FROM proofs WHERE invoice=? AND tx_id=?", (invoice, tx_id)).fetchone():
                return
            manual = db.execute(
                """SELECT COUNT(*) FROM proofs AS p WHERE p.invoice=? AND NOT EXISTS (
                   SELECT 1 FROM discovered_proofs AS d WHERE d.invoice=p.invoice AND d.tx_id=p.tx_id
                   )""", (invoice,),
            ).fetchone()[0]
            if manual >= 16:
                raise CapacityExceeded("Too many proofs for one invoice")
            db.execute("INSERT INTO proofs(invoice,tx_id) VALUES(?,?)", (invoice, tx_id))

    def pending_solana_scans(self, *, network: str | None = None) -> list[dict]:
        now = int(self.clock())
        with self.transaction() as db:
            rows = db.execute(
                """SELECT invoices.*, scan_before,scan_after,scan_head,scan_provider,scan_revision
                   FROM solana_scans JOIN invoices ON invoices.id=solana_scans.invoice
                   WHERE settled_at IS NULL AND release_after>? AND scan_at<=? AND (? IS NULL OR invoices.network=?)
                   ORDER BY scan_at, invoices.rowid LIMIT 8""", (now, now, network, network),
            ).fetchall()
            return [dict(row) for row in rows]

    def defer_solana_scan(self, invoice: dict, delay: int) -> None:
        with self.transaction(write=True) as db:
            db.execute(
                """UPDATE solana_scans SET scan_at=?,scan_revision=scan_revision+1
                   WHERE invoice=? AND scan_revision=?""",
                (int(self.clock()) + delay, invoice["id"], invoice["scan_revision"]),
            )

    def record_solana_page(self, invoice: dict, page: SignaturePage) -> None:
        now = int(self.clock())
        head = page.first
        if invoice.get("scan_provider") == page.provider_key:
            head = invoice["scan_head"] or head
        next_after = invoice["scan_after"]
        if page.next_before is None and head is not None:
            next_after = head
        with self.transaction(write=True) as db:
            updated = db.execute(
                """UPDATE solana_scans SET scan_before=?,scan_after=?,scan_head=?,scan_provider=?,scan_at=?,
                   scan_revision=scan_revision+1 WHERE invoice=? AND scan_revision=? AND EXISTS (
                   SELECT 1 FROM invoices WHERE id=solana_scans.invoice AND release_after>? AND settled_at IS NULL
                   )""",
                (page.next_before, next_after, head if page.next_before else None,
                 page.provider_key if page.next_before else None,
                 now + (5 if page.next_before else 20), invoice["id"], invoice["scan_revision"], now),
            )
            if updated.rowcount != 1:
                return
            known = db.execute("SELECT COUNT(*) FROM discovered_proofs WHERE invoice=?", (invoice["id"],)).fetchone()[0]
            for signature in page.candidates:
                if known >= 128:
                    break
                insert = db.execute("INSERT OR IGNORE INTO proofs(invoice,tx_id) VALUES(?,?)",
                                    (invoice["id"], signature))
                if insert.rowcount:
                    db.execute("INSERT INTO discovered_proofs(invoice,tx_id) VALUES(?,?)",
                               (invoice["id"], signature))
                    known += 1

    def pending_proofs(self, *, network: str | None = None):
        with self.transaction() as db:
            rows = db.execute(
                """SELECT invoices.*, proofs.tx_id FROM proofs JOIN invoices ON invoices.id=proofs.invoice
                   WHERE check_after<=? AND status IN ('pending','confirming') AND (? IS NULL OR invoices.network=?)
                   ORDER BY check_after, proofs.rowid LIMIT 32""",
                (int(self.clock()), network, network),
            ).fetchall()
            return [dict(row) for row in rows]

    def observe(self, invoice: str, tx_id: str, status: str, delay=30) -> None:
        with self.transaction(write=True) as db:
            db.execute(
                """UPDATE proofs SET status=?,check_after=? WHERE invoice=? AND tx_id=?
                   AND status IN ('pending','confirming')""", (status, int(self.clock()) + delay, invoice, tx_id),
            )

    def settle(self, invoice: str, evidence: Evidence, *, review_mismatch: bool = False) -> bool:
        now = int(self.clock())
        with self.transaction(write=True) as db:
            row = db.execute("SELECT * FROM invoices WHERE id=?", (invoice,)).fetchone()
            if row is None:
                raise KeyError(invoice)
            previous = db.execute("SELECT tx_id FROM settlements WHERE invoice=?", (invoice,)).fetchone()
            if (
                evidence.network != row["network"] or evidence.amount_atomic <= 0
                or evidence.recipient != row["recipient"] or evidence.reference != row["reference"]
            ):
                raise Conflict("Finalized proof does not match the invoice")
            if previous is not None and previous["tx_id"] == evidence.tx_id:
                return False
            prior_use = self._transfer_use(db, evidence)
            if prior_use is not None:
                raise Conflict(f"Proof was already {prior_use}")

            reason = self._payment_mismatch(row, evidence, already_paid=previous is not None)
            if reason is not None:
                if not review_mismatch:
                    raise Conflict("Finalized proof does not match the invoice")
                updated = db.execute(
                    """UPDATE proofs SET status='review' WHERE invoice=? AND tx_id=?
                       AND status IN ('pending','confirming')""", (invoice, evidence.tx_id),
                )
                if updated.rowcount:
                    db.execute(
                        """INSERT INTO payment_reviews(invoice,network,tx_id,reason,amount,evidence,observed_at)
                           VALUES(?,?,?,?,?,?,?)""",
                        (invoice, evidence.network, evidence.tx_id, reason, str(evidence.amount_atomic),
                         canonical(vars(evidence)), now),
                    )
                return False
            db.execute(
                "INSERT INTO settlements(invoice,network,tx_id,evidence,observed_at) VALUES(?,?,?,?,?)",
                (invoice, evidence.network, evidence.tx_id, canonical(vars(evidence)), now),
            )
            db.execute("UPDATE invoices SET settled_at=? WHERE id=?", (now, invoice))
            db.execute("UPDATE proofs SET status='settled' WHERE invoice=? AND tx_id=?", (invoice, evidence.tx_id))
            db.execute("UPDATE jobs SET state='queued' WHERE invoice=? AND state='awaiting_payment'", (invoice,))
            return True

    @staticmethod
    def _payment_mismatch(invoice, evidence: Evidence, *, already_paid: bool) -> str | None:
        if already_paid:
            return "additional_payment"
        if evidence.included_at >= invoice["expires"]:
            return "late_payment"
        if evidence.included_at < invoice["opened"]:
            return "before_invoice"
        amount = int(invoice["amount"])
        if evidence.amount_atomic < amount:
            return "short_payment"
        if evidence.amount_atomic > amount:
            return "excess_payment"
        return None

    @staticmethod
    def _transfer_use(db, evidence: Evidence) -> str | None:
        row = db.execute(
            """SELECT 'used to settle another invoice' FROM settlements WHERE (network,tx_id)=(?,?) UNION ALL
               SELECT 'recorded in a payment review' FROM payment_reviews WHERE (network,tx_id)=(?,?) UNION ALL
               SELECT 'recorded as a refund' FROM refund_attempts
               WHERE (network,tx_id)=(?,?) AND state='confirmed' LIMIT 1""",
            (evidence.network, evidence.tx_id) * 3,
        ).fetchone()
        return row[0] if row else None

    def payment_reviews(self, invoice: str | None = None) -> list[dict]:
        with self.transaction() as db:
            if invoice is not None and not db.execute("SELECT 1 FROM invoices WHERE id=?", (invoice,)).fetchone():
                raise KeyError(invoice)
            rows = db.execute(
                """SELECT r.*, i.asset, i.amount AS invoice_amount, i.opened AS invoice_opened,
                          i.expires AS invoice_expires FROM payment_reviews r JOIN invoices i ON r.invoice=i.id
                   WHERE (r.invoice=? OR (? IS NULL AND r.resolved_at IS NULL))
                   ORDER BY r.observed_at, r.rowid LIMIT 150""", (invoice, invoice),
            )
            return [{**dict(row), "evidence": json.loads(row["evidence"])} for row in rows]

    def resolve_payment_review(self, invoice: str, tx_id: str, note: str) -> None:
        note = note.strip()
        if not note or len(note) > 1000:
            raise ValueError("Supply a resolution note of up to 1000 characters")
        with self.transaction(write=True) as db:
            row = db.execute("SELECT kind FROM invoices WHERE id=?", (invoice,)).fetchone()
            if row is None:
                raise KeyError(invoice)
            tx_id = canonical_tx_id(row["kind"], tx_id)
            updated = db.execute(
                """UPDATE payment_reviews SET resolved_at=?,resolution=?
                   WHERE invoice=? AND tx_id=? AND resolved_at IS NULL""",
                (int(self.clock()), note, invoice, tx_id),
            )
            if updated.rowcount != 1:
                existing = db.execute(
                    "SELECT resolution FROM payment_reviews WHERE invoice=? AND tx_id=?", (invoice, tx_id),
                ).fetchone()
                if existing is None or existing["resolution"] != note:
                    raise Conflict("No open payment review for this transfer")

    def recheck_payment_proof(self, invoice: str, tx_id: str) -> None:
        with self.transaction(write=True) as db:
            row = db.execute("SELECT kind FROM invoices WHERE id=?", (invoice,)).fetchone()
            if row is None:
                raise KeyError(invoice)
            tx_id = canonical_tx_id(row["kind"], tx_id)
            updated = db.execute(
                """UPDATE proofs SET status='pending',check_after=0 WHERE invoice=? AND tx_id=?
                   AND status IN ('invalid','review') AND NOT EXISTS (
                       SELECT 1 FROM payment_reviews r WHERE r.invoice=proofs.invoice AND r.tx_id=proofs.tx_id
                   )""", (invoice, tx_id),
            )
            if updated.rowcount != 1:
                raise Conflict("No unmatched proof for this transfer")

    def claim(self, lease_seconds=60, *, inference: InferencePlan | None = None) -> Claim | None:
        with self.transaction(write=True) as db:
            now = int(self.clock())
            if inference is not None:
                db.execute("INSERT OR REPLACE INTO worker_presence VALUES(1,?,?)",
                           (bool(inference.provider and inference.model), now))
            disk = self._storage(db)
            if not disk.admits_bytes(0):
                return None
            controls = self._controls(db)
            if controls["renderer_paused"] or self._recovery_held(db):
                return None
            # Confirm that any prior child has stopped before calling claim again.
            db.execute(
                """INSERT OR IGNORE INTO refunds(job,reason,opened)
                   SELECT j.id,'service_failure',? FROM jobs j JOIN invoices i ON j.invoice=i.id
                   WHERE j.state='running' AND j.lease_until<=? AND j.fence>=? AND i.settled_at IS NOT NULL""",
                (now, now, ATTEMPT_LIMIT),
            )
            db.execute("UPDATE jobs SET state='needs_attention', stage=NULL, error='lease_expired' "
                       "WHERE state='running' AND lease_until<=?", (now,))
            if not disk.can_render() or db.execute("SELECT 1 FROM jobs WHERE state='running'").fetchone():
                return None
            _, _, remaining = self._inference_quota(db, controls, now)
            for row in queued_jobs(db):
                payload = json.loads(row["payload"])
                needs_inference = (inference is not None and "upload" in payload and row["dispatched"] is None
                                   and not inference.has_checkpoint(row["id"]))
                if needs_inference and (not inference.provider or not inference.model or remaining == 0):
                    continue
                token = row["fence"] + 1
                db.execute("UPDATE jobs SET state='running',fence=?,lease_until=?,claimed_at=?,stage=? WHERE id=?",
                           (token, now + lease_seconds, now, "generating_recipe" if needs_inference else None, row["id"]))
                if needs_inference:
                    db.execute(
                        """INSERT INTO inference_dispatches(job,fence,provider,model,reserved_micros,utc_day,reserved_at)
                           VALUES(?,?,?,?,?,?,?)""",
                        (row["id"], token, inference.provider, inference.model, controls["per_call_micros"],
                         now // SECONDS_PER_DAY, now),
                    )
                return Claim(row["id"], payload, token, needs_inference)
            return None

    def heartbeat(self, claim: Claim, lease_seconds=60) -> bool:
        with self.transaction(write=True) as db:
            now = int(self.clock())
            renewed = db.execute(
                """UPDATE jobs SET lease_until=? WHERE id=? AND fence=? AND state='running' AND lease_until>?""",
                (now + lease_seconds, claim.job_id, claim.fence, now),
            ).rowcount == 1
            if renewed:
                db.execute("UPDATE worker_presence SET last_seen_at=? WHERE singleton=1", (now,))
            return renewed

    def advance_job_stage(self, claim: Claim, stage: str) -> bool:
        previous = {"rendering": "generating_recipe", "validating": "rendering"}.get(stage)
        if previous is None:
            raise ValueError("Invalid render stage transition")
        with self.transaction(write=True) as db:
            return db.execute(
                """UPDATE jobs SET stage=? WHERE id=? AND fence=? AND state='running' AND lease_until>?
                   AND (stage IN (?, ?) OR (stage IS NULL AND ?='rendering'))""",
                (stage, claim.job_id, claim.fence, int(self.clock()), previous, stage, stage),
            ).rowcount == 1

    def finish(self, claim: Claim, manifest: list[dict] | None, error: str | None = None) -> bool:
        if (manifest is None) == (error is None):
            raise ValueError("Finish must record a manifest or a failure")
        with self.transaction(write=True) as db:
            now = int(self.clock())
            changed = db.execute(
                """UPDATE jobs SET state=?,manifest=?,error=?,lease_until=NULL,stage=NULL
                   WHERE id=? AND fence=? AND state='running' AND lease_until>?""",
                ("succeeded" if manifest is not None else "needs_attention",
                 canonical(manifest) if manifest is not None else None, error, claim.job_id, claim.fence, now),
            ).rowcount == 1
            if changed and error is not None and claim.fence >= ATTEMPT_LIMIT:
                db.execute("INSERT OR IGNORE INTO refunds(job,reason,opened) VALUES(?,?,?)",
                           (claim.job_id, "service_failure", now))
            if changed and manifest:
                db.execute(
                    """INSERT INTO artifact_deliveries(job,ready_at,expires_at)
                       SELECT j.id,?,? + w.download_days * ?
                       FROM jobs j LEFT JOIN invoice_delivery_windows w ON w.invoice=j.invoice WHERE j.id=?""",
                    (now, now, SECONDS_PER_DAY, claim.job_id),
                )
            if changed and manifest and any(artifact.get("kind") == "vrm" for artifact in manifest):
                db.execute(
                    """INSERT INTO delivery_samples(job,mode,started_at,paid_at,ready_at)
                       SELECT j.id,CASE WHEN d.fence=j.fence THEN 'sketch' ELSE 'recipe' END,
                              j.claimed_at,i.settled_at,?
                       FROM jobs j JOIN invoices i ON i.id=j.invoice
                       LEFT JOIN inference_dispatches d ON d.job=j.id
                       WHERE j.id=? AND j.claimed_at BETWEEN i.settled_at AND ?""",
                    (now, claim.job_id, now),
                )
            return changed

    def retry(self, job_id: str) -> None:
        with self.transaction(write=True) as db:
            changed = db.execute(
                """UPDATE jobs SET state='queued',error=NULL WHERE id=? AND state='needs_attention' AND fence<?
                   AND NOT EXISTS (SELECT 1 FROM refunds WHERE job=jobs.id)""",
                (job_id, ATTEMPT_LIMIT),
            ).rowcount
            if changed != 1:
                raise Conflict("Job is not eligible for another attempt")

    def job(self, owner: str, job_id: str) -> dict:
        with self.transaction() as db:
            now = int(self.clock())
            row = db.execute(
                """SELECT j.id,j.invoice AS checkout_id,j.state,j.manifest,j.error,
                          json_extract(j.payload,'$.outfit') AS outfit,
                          CASE WHEN j.state='running' AND j.lease_until>? THEN j.stage END AS stage,
                          COALESCE(a.ready_at,s.ready_at) AS delivery_ready_at,a.expires_at AS delivery_expires_at,
                          a.purged_at AS delivery_purged_at
                   FROM jobs j JOIN invoices i ON j.invoice=i.id
                   LEFT JOIN artifact_deliveries a ON a.job=j.id LEFT JOIN delivery_samples s ON s.job=j.id
                   WHERE i.owner=? AND j.id=?""", (now, owner, job_id),
            ).fetchone()
            if row is None:
                raise KeyError(job_id)
            result = dict(row)
            delivery = artifact_delivery(row, now)
            del result["delivery_ready_at"], result["delivery_expires_at"], result["delivery_purged_at"]
            if result["stage"] is None:
                del result["stage"]
            if result["outfit"] is None:
                del result["outfit"]
            if delivery is not None:
                result["delivery"] = delivery
            result["artifacts"] = json.loads(result.pop("manifest") or "[]")
            refunds = self._refund_rows(db, "j.id=?", (job_id,))
            if refunds:
                result["refund"] = self._public_refund(refunds[0])
            return result

    def cancel(self, owner: str, job_id: str) -> None:
        with self.transaction(write=True) as db:
            row = db.execute(
                """SELECT jobs.state FROM jobs JOIN invoices ON invoices.id=jobs.invoice
                   WHERE owner=? AND jobs.id=?""", (owner, job_id),
            ).fetchone()
            if row is None:
                raise KeyError(job_id)
            if row["state"] == "canceled":
                return
            if row["state"] != "queued":
                raise Conflict("Only an unclaimed paid job can be canceled")
            db.execute("UPDATE jobs SET state='canceled' WHERE id=?", (job_id,))
            db.execute("INSERT INTO refunds(job,reason,opened) VALUES(?,?,?)",
                       (job_id, "canceled_before_claim", int(self.clock())))

    @staticmethod
    def _refund_rows(db, where: str, values=()):
        rows = db.execute(
            f"""SELECT r.job, r.reason, r.opened, i.id AS checkout_id, i.network, i.kind,
                       i.asset, i.decimals, j.atomic_amount AS amount, j.minor_amount,
                       transfer.sender, transfer.recipient, transfer.approved_at,
                       attempt.tx_id, attempt.checked_at, attempt.error,
                       COALESCE(attempt.state, CASE WHEN transfer.job IS NULL THEN 'review' ELSE 'approved' END)
                         AS status
                FROM refunds r JOIN jobs j ON r.job=j.id JOIN invoices i ON j.invoice=i.id
                LEFT JOIN refund_transfers transfer ON transfer.job=j.id
                LEFT JOIN refund_attempts attempt ON attempt.rowid=(
                    SELECT rowid FROM refund_attempts WHERE job=j.id ORDER BY rowid DESC LIMIT 1)
                WHERE {where} ORDER BY r.opened DESC, r.job""",
            values,
        )
        return [dict(row) for row in rows]

    @classmethod
    def _refund_row(cls, db, job_id: str) -> dict:
        rows = cls._refund_rows(db, "j.id=?", (job_id,))
        if not rows:
            raise KeyError(job_id)
        return rows[0]

    @staticmethod
    def _public_refund(row: dict) -> dict:
        status = "needs_review" if row["status"] == "rejected" else row["status"]
        result = {"status": status, "amount_atomic": row["amount"], "reason": row["reason"]}
        if status == "confirmed":
            result.update(transaction_id=row["tx_id"], confirmed_at=row["checked_at"])
        return result

    def refunds_to_review(self) -> list[dict]:
        with self.transaction() as db:
            return self._refund_rows(db, "(attempt.state IS NULL OR attempt.state<>'confirmed')")

    def refund(self, job_id: str) -> dict:
        with self.transaction() as db:
            return self._refund_row(db, job_id)

    def pending_refunds(self, *, network: str | None = None) -> list[dict]:
        with self.transaction() as db:
            rows = db.execute(
                """SELECT job FROM refund_attempts WHERE state='submitted'
                   AND (checked_at IS NULL OR checked_at<=?) AND (? IS NULL OR network=?)
                   ORDER BY checked_at,submitted_at,job LIMIT 4""",
                (int(self.clock()) - 30, network, network),
            ).fetchall()
            return [self._refund_row(db, row["job"]) for row in rows]

    def defer_refund_proof(self, job_id: str, tx_id: str) -> None:
        with self.transaction(write=True) as db:
            db.execute(
                "UPDATE refund_attempts SET checked_at=? WHERE job=? AND tx_id=? AND state='submitted'",
                (int(self.clock()), job_id, tx_id),
            )

    def open_refund_review(self, job_id: str) -> dict:
        with self.transaction(write=True) as db:
            if db.execute("SELECT 1 FROM refunds WHERE job=?", (job_id,)).fetchone() is None:
                changed = db.execute(
                    """INSERT INTO refunds(job,reason,opened)
                       SELECT j.id,'service_failure',? FROM jobs j JOIN invoices i ON j.invoice=i.id
                       WHERE j.id=? AND j.state='needs_attention' AND i.settled_at IS NOT NULL""",
                    (int(self.clock()), job_id),
                ).rowcount
                if changed != 1:
                    raise Conflict("Only a paid job requiring attention is eligible for operator review")
            return self._refund_row(db, job_id)

    def approve_refund(self, job_id: str, sender: str, recipient: str) -> dict:
        with self.transaction(write=True) as db:
            review = self._refund_row(db, job_id)
            sender, recipient = (refund_address(review["kind"], item) for item in (sender, recipient))
            if sender == recipient:
                raise ValueError("Refund source and destination must differ")
            if review["approved_at"] is not None:
                if review["sender"] != sender or review["recipient"] != recipient:
                    raise Conflict("This refund already has an approved destination or source")
                return review
            db.execute(
                "INSERT INTO refund_transfers(job,sender,recipient,approved_at) VALUES(?,?,?,?)",
                (job_id, sender, recipient, int(self.clock())),
            )
            return self._refund_row(db, job_id)

    def submit_refund_proof(self, job_id: str, tx_id: str) -> dict:
        with self.transaction(write=True) as db:
            review = self._refund_row(db, job_id)
            canonical_id = canonical_tx_id(review["kind"], tx_id)
            if review["approved_at"] is None:
                raise Conflict("Approve the refund before submitting a transfer")
            if review["status"] in ("submitted", "confirmed"):
                if review["tx_id"] != canonical_id:
                    raise Conflict("The refund already has a pending or confirmed transfer reference")
                return review
            if db.execute("SELECT 1 FROM refund_attempts WHERE job=? AND tx_id=?", (job_id, canonical_id)).fetchone():
                raise Conflict("This transfer reference has already been rejected")
            db.execute(
                """INSERT INTO refund_attempts(job,network,tx_id,state,submitted_at)
                   VALUES(?,?,?,'submitted',?)""",
                (job_id, review["network"], canonical_id, int(self.clock())),
            )
            return self._refund_row(db, job_id)

    def reject_refund_proof(self, job_id: str, tx_id: str) -> None:
        with self.transaction(write=True) as db:
            db.execute(
                """UPDATE refund_attempts SET state='rejected',error='transfer_mismatch',checked_at=?
                   WHERE job=? AND tx_id=? AND state='submitted'""",
                (int(self.clock()), job_id, tx_id),
            )

    def confirm_refund(self, job_id: str, evidence: Evidence, *, replaces: str | None = None) -> bool:
        with self.transaction(write=True) as db:
            review = self._refund_row(db, job_id)
            if review["status"] == "confirmed" and review["tx_id"] == evidence.tx_id:
                return False
            expected = evidence.tx_id if replaces is None else replaces
            if review["status"] != "submitted" or review["tx_id"] != expected:
                raise Conflict("The expected refund attempt is no longer active")
            if (
                evidence.network != review["network"] or evidence.sender != review["sender"]
                or evidence.recipient != review["recipient"] or evidence.amount_atomic != int(review["amount"])
                or evidence.reference is not None or evidence.included_at < review["approved_at"]
            ):
                raise InvalidProof("Finalized transfer does not match the approved refund")
            if self._transfer_use(db, evidence) is not None:
                raise InvalidProof("The transaction is already recorded elsewhere")
            now = int(self.clock())
            if replaces is not None:
                if db.execute("SELECT 1 FROM refund_attempts WHERE job=? AND tx_id=?",
                              (job_id, evidence.tx_id)).fetchone():
                    raise Conflict("The replacement transfer was already submitted for this refund")
                db.execute(
                    "UPDATE refund_attempts SET state='superseded',checked_at=? WHERE job=? AND tx_id=?",
                    (now, job_id, replaces),
                )
                db.execute(
                    """INSERT INTO refund_attempts(job,network,tx_id,state,submitted_at,checked_at,evidence)
                       VALUES(?,?,?,'confirmed',?,?,?)""",
                    (job_id, evidence.network, evidence.tx_id, now, now, canonical(vars(evidence))),
                )
            else:
                db.execute(
                    "UPDATE refund_attempts SET state='confirmed',checked_at=?,evidence=? WHERE job=? AND tx_id=?",
                    (now, canonical(vars(evidence)), job_id, evidence.tx_id),
                )
            return True
