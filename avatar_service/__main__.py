"""Operate the paid avatar checkout API, reconciler, or renderer."""
from __future__ import annotations

import argparse
from concurrent.futures import FIRST_EXCEPTION, ThreadPoolExecutor, wait
from dataclasses import replace
from datetime import date
import json
import logging
import os
from pathlib import Path
import sqlite3
import sys
from threading import Event
import time

from .backup import DATABASE, create_backup, restore_backup, verify_backup
from .economics import paid_economics
from .inference_cost import add_costs
from .inference_receipts import recover_receipts
from .market_rates import CURRENCY, FEED, CoinGeckoRates, RatesUnavailable
from .networks import ENVIRONMENTS, NETWORKS, PROBE_INTERVAL, endpoint_key
from .pricing import INVOICE_WINDOW, RATE_MAX_AGE, RateSnapshot
from .rails import EvmRail, JsonRpc, RpcPool, SolanaRail, SolanaRpcPool, Unavailable, base58_decode, reconcile
from .refunds import reconcile_refunds, verify_refund, verify_replacement
from .retention import purge_deliveries
from .storage import MIB
from .store import MAX_TERMS_BYTES, Offer, Store
from .uploads import stage_upload
from .worker import Worker, renderer_lock


def arguments():
    root = argparse.ArgumentParser(description=__doc__)
    root.add_argument("--data", type=Path, required=True, help="Data directory, or backup directory for backup-verify")
    root.add_argument("--environment", choices=ENVIRONMENTS, default="pilot",
                      help="Payment environment tied to the order database (default: pilot)")
    sub = root.add_subparsers(dest="command", required=True)
    backup = sub.add_parser("backup", help="Snapshot the order database and private files")
    backup.add_argument("--output", type=Path, required=True)
    sub.add_parser("backup-verify", help="Verify a backup directory")
    restore = sub.add_parser("restore", help="Restore into a new data directory")
    restore.add_argument("--source", type=Path, required=True)
    recovery = sub.add_parser("recovery", help="Review and resume a restored service")
    recovery_actions = recovery.add_subparsers(dest="recovery_action", required=True)
    recovery_actions.add_parser("status")
    resume = recovery_actions.add_parser("resume")
    resume.add_argument("--note", required=True)
    controls = sub.add_parser("controls", help="Manage checkout, rendering and inference budget")
    control_actions = controls.add_subparsers(dest="control_action", required=True)
    control_actions.add_parser("status")
    adjust = control_actions.add_parser("set")
    adjust.add_argument("--checkout", choices=("open", "paused"))
    adjust.add_argument("--renderer", choices=("open", "paused"))
    adjust.add_argument("--daily-limit-micros", type=int, help="Daily inference limit in USD millionths")
    adjust.add_argument("--per-call-micros", type=int, help="Estimated maximum cost per sketch in USD millionths")
    usage = control_actions.add_parser("usage", help="Show provider receipts and measured inference usage")
    control_actions.add_parser("delivery", help="Show observed generation and paid-to-ready times")
    control_actions.add_parser("deposits", help="Show remaining EVM receiving addresses by network")
    economics = control_actions.add_parser("economics", help="Report verified paid cohorts and reconciled costs")
    economics.add_argument("--from", dest="first", type=date.fromisoformat, required=True, help="First UTC date")
    economics.add_argument("--through", type=date.fromisoformat, required=True, help="Last UTC date, inclusive")
    economics.add_argument("--costs", type=Path, help="JSON costs for the same paid cohorts and date range")
    control_actions.add_parser("renderer-health", help="Check whether the worker is reporting a live heartbeat")
    reconciliation = control_actions.add_parser("reconciliation-health", help="Check reconciliation on each mainnet rail")
    reconciliation.add_argument("--config", type=Path, required=True)
    storage = control_actions.add_parser("storage", help="Inspect or change data-volume reservations")
    storage.add_argument("--minimum-free-mib", type=int, help="Free-space floor to preserve")
    storage.add_argument("--per-job-mib", type=int, help="Estimated workspace per queued character")
    usage.add_argument("--prices", type=Path, help="USD inference rate card for measured usage")
    selector = usage.add_mutually_exclusive_group()
    selector.add_argument("--date", type=date.fromisoformat, help="UTC date in YYYY-MM-DD format")
    selector.add_argument("--job", help="Show a single job instead of a UTC day")
    ingest = control_actions.add_parser("recover-receipts", help="Import receipts from earlier local attempts")
    ingest.add_argument("--job", help="Limit recovery to this job")
    terms = sub.add_parser("terms", help="Publish and inspect immutable checkout terms")
    term_actions = terms.add_subparsers(dest="terms_action", required=True)
    publish = term_actions.add_parser("publish")
    publish.add_argument("--revision", required=True)
    publish.add_argument("--file", type=Path, required=True)
    show = term_actions.add_parser("show")
    show.add_argument("--revision", help="Show this archived revision instead of the active terms")
    retention = sub.add_parser("retention", help="Manage download windows and expire published files")
    retention_actions = retention.add_subparsers(dest="retention_action", required=True)
    retention_actions.add_parser("status", help="Show the download window for new orders")
    delivery_policy = retention_actions.add_parser("set", help="Set the download window for new orders")
    duration = delivery_policy.add_mutually_exclusive_group(required=True)
    duration.add_argument("--days", type=int)
    duration.add_argument("--unlimited", action="store_true")
    purge = retention_actions.add_parser("purge", help="Preview or remove expired delivery files")
    purge.add_argument("--job", help="Limit cleanup to one job")
    purge.add_argument("--apply", action="store_true", help="Remove the listed files")
    api = sub.add_parser("api", help="Serve the paid Studio checkout API")
    api.add_argument("--config", type=Path, required=True)
    api.add_argument("--host", default="127.0.0.1")
    api.add_argument("--port", type=int, default=8790)
    deposits = sub.add_parser("import-deposits", help="Import public addresses from a JSON array")
    deposits.add_argument("--network", choices=[name for name, profile in NETWORKS.items() if profile.kind == "evm"],
                          required=True)
    deposits.add_argument("--addresses", type=Path, required=True)
    upload = sub.add_parser("upload")
    upload.add_argument("--owner", required=True)
    upload.add_argument("--image", type=Path, required=True)
    checkout = sub.add_parser("checkout")
    checkout.add_argument("--owner", required=True)
    checkout.add_argument("--key", required=True)
    checkout.add_argument("--lines", type=Path, required=True)
    checkout.add_argument("--config", type=Path, required=True)
    checkout.add_argument("--network", choices=NETWORKS, required=True)
    checkout.add_argument("--terms-revision", help="Revision accepted by the account")
    checkout.add_argument("--terms-sha256", help="Digest of the accepted order terms")
    checkout.add_argument("--download-days", type=int, help="Download window accepted by the account")
    proof = sub.add_parser("proof")
    proof.add_argument("--owner", required=True)
    proof.add_argument("--invoice", required=True)
    proof.add_argument("--tx-id", required=True)
    payment = sub.add_parser("payment-review", help="Review finalized transfers that did not settle an invoice")
    review_actions = payment.add_subparsers(dest="payment_action", required=True)
    review_actions.add_parser("list", help="List open payment exceptions")
    for name in ("status", "resolve", "recheck"):
        action = review_actions.add_parser(name)
        action.add_argument("--invoice", required=True)
        if name != "status":
            action.add_argument("--tx-id", required=True)
        if name == "resolve":
            action.add_argument("--note", required=True)
    for name in ("checkout-status", "job-status", "cancel"):
        status = sub.add_parser(name)
        status.add_argument("--owner", required=True)
        status.add_argument("--id", required=True)
    reconciler = sub.add_parser("reconcile")
    reconciler.add_argument("--config", type=Path, required=True)
    reconciler.add_argument("--once", action="store_true")
    health = sub.add_parser("rail-health", help="Check RPC chain identity and finality for the selected environment")
    health.add_argument("--config", type=Path, required=True)
    health.add_argument("--once", action="store_true")
    rates = sub.add_parser("rates", help="Refresh timestamped fiat exchange rates")
    rates.add_argument("--config", type=Path, required=True)
    rates.add_argument("--once", action="store_true")
    rates.add_argument("--interval", type=int, default=60, help="Seconds between refreshes")
    worker = sub.add_parser("worker")
    worker.add_argument("--once", action="store_true")
    worker.add_argument("--blender", type=Path)
    worker.add_argument("--runtime-validator", type=Path)
    worker.add_argument("--provider", choices=("openai", "anthropic", "compatible"))
    worker.add_argument("--model")
    worker.add_argument("--compatible-url")
    worker.add_argument("--compatible-structured-output", action="store_true",
                        help="Require JSON Schema responses from a compatible vision endpoint")
    retry = sub.add_parser("retry", help="Operator retry of a job that needs attention")
    retry.add_argument("--id", required=True)
    refund = sub.add_parser("refund", help="Review or verify merchant refunds")
    actions = refund.add_subparsers(dest="refund_action", required=True)
    actions.add_parser("list", help="List open refund reviews")
    for name in ("status", "review", "approve", "verify"):
        action = actions.add_parser(name)
        action.add_argument("--job", required=True)
        if name == "approve":
            action.add_argument("--sender", required=True)
            action.add_argument("--recipient", required=True)
        if name == "verify":
            action.add_argument("--config", type=Path, required=True)
            action.add_argument("--tx-id", required=True)
            action.add_argument("--replace", help="Current pending reference to correct using a finalized transfer")
    return root.parse_args()


def read_config(path, environment="pilot"):
    config = json.loads(path.read_text(encoding="utf-8"))
    supported = {name for name, profile in NETWORKS.items() if profile.environment == environment}
    if not isinstance(config, dict) or not config.keys() <= supported:
        raise ValueError(f"Rail configuration must use only {environment} payment networks")
    if any(not isinstance(row, dict) for row in config.values()):
        raise ValueError("Rail configuration entries must be objects")
    return config


def rpc_urls(row: dict) -> tuple[str, ...]:
    fallbacks = row.get("rpc_fallback_urls", [])
    if not isinstance(fallbacks, list) or len(fallbacks) > 2:
        raise ValueError("Configure up to two fallback RPC endpoints per network")
    urls = (row["rpc_url"], *fallbacks)
    if any(not isinstance(url, str) for url in urls) or len(set(urls)) != len(urls):
        raise ValueError("RPC endpoints must be distinct URL strings")
    return urls


def load_rails(config):
    rails = {}
    for network, row in config.items():
        profile = NETWORKS[network]
        providers = [JsonRpc(url) for url in rpc_urls(row)]
        if profile.kind == "evm":
            rails[network] = RpcPool(EvmRail(network, profile.identity, rpc) for rpc in providers)
        else:
            recipient = base58_decode(row["recipient"])
            if len(recipient) != 32 or not any(recipient):
                raise ValueError("Solana requires a public receiving address")
            if row.get("genesis_hash", profile.identity) != profile.identity:
                cluster = "Devnet" if profile.environment == "pilot" else "Mainnet"
                raise ValueError(f"Rail configuration requires the known Solana {cluster} genesis hash")
            rails[network] = SolanaRpcPool(SolanaRail(network, profile.identity, rpc) for rpc in providers)
    return rails


def configured_endpoint_keys(config: dict) -> dict[str, str]:
    return {network: endpoint_key(network, *rpc_urls(row)) for network, row in config.items()}


def live_rate_pairs(config):
    pairs = {}
    for network, row in config.items():
        if "rate_feed" not in row:
            continue
        currency, decimals = row.get("currency"), row.get("fiat_decimals", 2)
        expiry = row.get("quote_valid_until", 0)
        if (row["rate_feed"] != FEED or row.get("unit_atomic") is not None or "rate" in row
                or not isinstance(currency, str) or not CURRENCY.fullmatch(currency)
                or type(decimals) is not int or not 0 <= decimals <= 4
                or type(expiry) is not int or expiry < 0):
            raise ValueError(f"Invalid live pricing configuration for {network}")
        pairs[network] = NETWORKS[network].asset, currency
    return pairs


def load_config(path, store: Store | None = None):
    environment = "pilot" if store is None else store.environment
    config = read_config(path, environment)
    rails = load_rails(config)
    live = live_rate_pairs(config)
    quotes = store.market_rates(FEED) if live and store is not None else {}
    now = int(store.clock()) if store is not None else 0
    offers = {}
    for network, row in config.items():
        if network in live:
            snapshot = quotes.get(live[network])
            if snapshot is None or not snapshot.fresh(now):
                continue
            rate = replace(snapshot, fiat_decimals=row.get("fiat_decimals", 2))
            valid_until = row.get("quote_valid_until", rate.observed_at + RATE_MAX_AGE + INVOICE_WINDOW)
        else:
            rate = RateSnapshot(**row["rate"]) if "rate" in row else None
            valid_until = row["quote_valid_until"]
        profile = NETWORKS[network]
        key = endpoint_key(network, *rpc_urls(row)) if environment == "mainnet" else None
        offer = Offer(
            network, profile.kind, profile.asset, row.get("unit_atomic"), row["currency"], row["unit_minor"],
            row["revision"], valid_until, row.get("recipient") if profile.kind == "solana" else None, rate, key,
            minimum_atomic=row.get("minimum_atomic"),
        )
        if key is None or store.rail_is_healthy(network, key):
            offers[network] = offer
    return offers, rails


def probe_rails(path, store: Store) -> dict[str, bool]:
    config = read_config(path, store.environment)
    rails = load_rails(config)
    if not rails:
        return {}

    def probe(network):
        started = int(store.clock())
        profile = NETWORKS[network]
        key = endpoint_key(network, *rpc_urls(config[network]))

        def fresh(stamp):
            first, last = profile.finality_window(int(store.clock()))
            return first <= stamp <= last

        try:
            finalized_at = rails[network].finalized_at(accept=fresh)
        except Unavailable:
            finalized_at = None
        store.record_rail_probe(network, key, checked_at=started, finalized_at=finalized_at)
        return store.rail_is_healthy(network, key)

    with ThreadPoolExecutor(max_workers=len(rails)) as workers:
        return dict(zip(rails, workers.map(probe, rails)))


def watch_rail_health(args, store):
    logger = logging.getLogger(__name__)
    while True:
        try:
            results = probe_rails(args.config, store)
            if args.once:
                return {"ready": results}
            unavailable = [network for network, healthy in results.items() if not healthy]
            if unavailable:
                logger.warning("%s payment RPCs unavailable on %s", store.environment.capitalize(), ", ".join(unavailable))
        except (OSError, KeyError, TypeError, ValueError, sqlite3.Error):
            if args.once:
                raise RuntimeError("Could not read rail settings or persist health checks") from None
            logger.warning("Could not read rail settings or persist health checks")
        time.sleep(PROBE_INTERVAL)


def refresh_rates(args, store):
    if args.interval <= 0:
        raise ValueError("Refresh interval must be positive")
    provider = CoinGeckoRates(demo_key=os.environ.get("AVATAR_COINGECKO_DEMO_KEY"),
                              pro_key=os.environ.get("AVATAR_COINGECKO_PRO_KEY"), clock=store.clock)
    logger = logging.getLogger(__name__)
    while True:
        delay = args.interval
        try:
            targets = set(live_rate_pairs(read_config(args.config, store.environment)).values())
            if not targets:
                raise RatesUnavailable("No rails are configured for live pricing")
            quotes = provider.quotes(targets)
            recorded = store.save_market_rates(quotes)
            missing = sorted("/".join(pair) for pair in targets - quotes.keys())
            if args.once:
                return {"received": sorted("/".join(pair) for pair in quotes), "recorded": recorded, "missing": missing}
            if missing:
                logger.warning("No fresh market quote for %s", ", ".join(missing))
        except RatesUnavailable as exc:
            if args.once:
                raise
            logger.warning("%s", exc)
            delay = max(delay, exc.retry_after)
        except (OSError, ValueError, sqlite3.Error):
            if args.once:
                raise RuntimeError("Could not read rate settings or persist exchange rates") from None
            logger.warning("Could not read rate settings or persist exchange rates")
        time.sleep(delay)


def serve(args, data, store):
    try:
        import uvicorn
        from .http import create_app, studio_keys
    except ModuleNotFoundError as exc:
        raise RuntimeError("Install requirements-service.txt to run the checkout API") from exc
    from .checkout import CheckoutService
    from .studio_auth import StudioAssertions

    assertions = StudioAssertions(studio_keys(os.environ.get("AVATAR_STUDIO_ASSERTION_KEYS", "")))
    try:
        load_config(args.config, store)
    except (OSError, KeyError, TypeError, ValueError) as exc:
        raise ValueError("Checkout pricing configuration is unavailable or invalid") from exc

    def current_offers():
        try:
            return load_config(args.config, store)[0]
        except (OSError, KeyError, TypeError, ValueError, sqlite3.Error):
            # Keep account history and checkout replay available during a pricing pause.
            logging.getLogger(__name__).warning("Checkout pricing configuration is unavailable")
            return {}

    def ready():
        with store.transaction() as db:
            db.execute("SELECT id FROM invoices LIMIT 1").fetchone()

    app = create_app(CheckoutService(store, data, current_offers), assertions, ready=ready)
    config = uvicorn.Config(app, host=args.host, port=args.port, proxy_headers=False, access_log=False,
                            limit_concurrency=32, timeout_keep_alive=5, timeout_graceful_shutdown=20)
    server = uvicorn.Server(config)
    server.run()
    if not server.started:
        raise RuntimeError("Checkout API failed to start")


def run_refund(args, store):
    if args.refund_action == "list":
        return {"refunds": store.refunds_to_review()}
    if args.refund_action == "status":
        return store.refund(args.job)
    if args.refund_action == "review":
        return store.open_refund_review(args.job)
    if args.refund_action == "approve":
        return store.approve_refund(args.job, args.sender, args.recipient)
    rails = load_rails(read_config(args.config, store.environment))
    review = store.refund(args.job)
    if review["network"] not in rails:
        raise ValueError("The refund rail is not configured")
    if args.replace:
        verify_replacement(store, review, rails, args.replace, args.tx_id)
    else:
        verify_refund(store, store.submit_refund_proof(args.job, args.tx_id), rails)
    return store.refund(args.job)


def run_reconciliation(args, store):
    config = read_config(args.config, store.environment)
    rails = load_rails(config)
    if args.once or store.environment == "pilot":
        while True:
            count = reconcile(store, rails)
            refunded = reconcile_refunds(store, rails)
            if args.once:
                return {"settled": count, "confirmed_refunds": refunded}
            time.sleep(5)

    if not rails:
        raise ValueError("Configure at least one mainnet rail to run reconciliation")
    keys = configured_endpoint_keys(config)
    stop = Event()

    def watch_network(network, rail):
        provider = {network: rail}
        while not stop.is_set():
            reconcile(store, provider, network=network, stop=stop)
            reconcile_refunds(store, provider, network=network, stop=stop)
            if not stop.is_set():
                store.record_reconciliation_cycle(network, keys[network], completed_at=int(store.clock()))
                stop.wait(5)

    with ThreadPoolExecutor(max_workers=len(rails)) as workers:
        tasks = [workers.submit(watch_network, network, rail) for network, rail in rails.items()]
        try:
            completed, _ = wait(tasks, return_when=FIRST_EXCEPTION)
            for task in completed:
                task.result()
        finally:
            stop.set()


def run(args):
    data = args.data.expanduser().resolve()
    if args.command == "backup":
        return create_backup(data, args.output, args.environment)
    if args.command == "backup-verify":
        return verify_backup(data, args.environment)
    if args.command == "restore":
        return restore_backup(args.source.expanduser(), args.data.expanduser(), args.environment)
    if args.command == "controls" and args.control_action == "economics":
        return paid_economics(data / DATABASE, args.environment, args.first, args.through, costs_file=args.costs)
    inspect_existing = args.command == "recovery" or (
        args.command == "controls" and args.control_action in (
            "usage", "recover-receipts", "delivery", "renderer-health", "reconciliation-health", "deposits",
        )
    ) or (args.command == "terms" and args.terms_action == "show") or args.command == "retention"
    if inspect_existing and not (data / DATABASE).is_file():
        raise ValueError("The data directory has no order database")
    data.mkdir(mode=0o700, exist_ok=True, parents=True)
    store = Store(data / DATABASE, environment=args.environment)
    if args.command == "recovery":
        if args.recovery_action == "resume":
            store.resume_after_recovery(args.note)
        return store.recovery_status()
    elif args.command == "controls":
        if args.control_action == "renderer-health":
            return store.renderer_health()
        if args.control_action == "reconciliation-health":
            if store.environment != "mainnet":
                raise ValueError("Reconciliation health checks are for the mainnet payment environment")
            keys = configured_endpoint_keys(read_config(args.config, store.environment))
            return {"rails": store.reconciliation_health(keys)}
        if args.control_action == "storage":
            minimum, workspace = args.minimum_free_mib, args.per_job_mib
            if minimum is not None or workspace is not None:
                store.set_storage_limits(
                    minimum_free_bytes=None if minimum is None else minimum * MIB,
                    bytes_per_job=None if workspace is None else workspace * MIB,
                )
            return store.storage_status()
        if args.control_action == "deposits":
            networks = (network for network, profile in NETWORKS.items()
                        if profile.environment == store.environment and profile.kind == "evm")
            return {"available_addresses": store.available_deposit_counts(networks)}
        if args.control_action == "delivery":
            return store.delivery_status()
        if args.control_action == "usage":
            day = None if args.date is None else (args.date - date(1970, 1, 1)).days
            report = store.inference_usage(utc_day=day, job=args.job)
            return report if args.prices is None else add_costs(report, args.prices)
        if args.control_action == "recover-receipts":
            with renderer_lock(data):
                return recover_receipts(store, data, job=args.job)
        if args.control_action == "set":
            store.set_operating_controls(
                checkout_paused=None if args.checkout is None else args.checkout == "paused",
                renderer_paused=None if args.renderer is None else args.renderer == "paused",
                daily_limit_micros=args.daily_limit_micros, per_call_micros=args.per_call_micros,
            )
        return store.operating_status()
    elif args.command == "terms":
        if args.terms_action == "show":
            return {"terms": store.checkout_terms(args.revision)}
        with args.file.expanduser().open("rb") as stream:
            text = stream.read(MAX_TERMS_BYTES + 1)
        if len(text) > MAX_TERMS_BYTES:
            raise ValueError("Order terms exceed the 64 KiB limit")
        return {"terms": store.publish_checkout_terms(args.revision, text.decode("utf-8"))}
    elif args.command == "retention":
        if args.retention_action == "purge":
            if args.apply:
                with renderer_lock(data):
                    return purge_deliveries(store, data, job=args.job, apply=True)
            return purge_deliveries(store, data, job=args.job)
        if args.retention_action == "set":
            store.set_download_days(args.days)
        return {"download_days": store.download_days()}
    elif args.command == "api":
        return serve(args, data, store)
    elif args.command == "import-deposits":
        store.import_deposits(args.network, json.loads(args.addresses.read_text(encoding="utf-8")))
    elif args.command == "upload":
        with args.image.open("rb") as stream:
            return stage_upload(store, data, args.owner, stream)
    elif args.command == "checkout":
        if (args.terms_revision is None) != (args.terms_sha256 is None):
            raise ValueError("Supply both the accepted terms revision and its SHA-256 digest")
        terms = None if args.terms_revision is None else {"revision": args.terms_revision, "sha256": args.terms_sha256}
        offers, _ = load_config(args.config, store)
        lines = json.loads(args.lines.read_text(encoding="utf-8"))
        offer = offers.get(args.network)
        quote = {"terms_acceptance": terms, "download_days": args.download_days}
        if offer is not None:
            return store.create_checkout(args.owner, args.key, offer, lines, **quote)
        previous = store.replay_checkout(args.owner, args.key, args.network, lines, **quote)
        if previous is None:
            raise RuntimeError("Payment rail is unavailable for new checkouts")
        return previous
    elif args.command == "checkout-status":
        return store.checkout(args.owner, args.id)
    elif args.command == "job-status":
        return store.job(args.owner, args.id)
    elif args.command == "proof":
        store.add_proof(args.owner, args.invoice, args.tx_id)
    elif args.command == "payment-review":
        if args.payment_action == "list":
            return {"reviews": store.payment_reviews()}
        if args.payment_action == "recheck":
            store.recheck_payment_proof(args.invoice, args.tx_id)
            return {"status": "pending"}
        if args.payment_action == "resolve":
            store.resolve_payment_review(args.invoice, args.tx_id, args.note)
        return {"reviews": store.payment_reviews(args.invoice)}
    elif args.command == "cancel":
        store.cancel(args.owner, args.id)
    elif args.command == "retry":
        store.retry(args.id)
    elif args.command == "worker":
        worker = Worker(store, data, blender=args.blender, runtime_validator=args.runtime_validator,
                        provider=args.provider, model=args.model, compatible_url=args.compatible_url,
                        compatible_structured_output=args.compatible_structured_output)
        while True:
            ran = worker.run_once()
            if args.once:
                return {"processed": ran}
            if not ran:
                time.sleep(2)
    elif args.command == "rates":
        return refresh_rates(args, store)
    elif args.command == "rail-health":
        return watch_rail_health(args, store)
    elif args.command == "refund":
        return run_refund(args, store)
    elif args.command == "reconcile":
        return run_reconciliation(args, store)
    return {"status": "ok"}


def main():
    args = arguments()
    try:
        result = run(args)
        if result is not None:
            print(json.dumps(result, ensure_ascii=False, indent=2))
        if args.command == "rail-health" and args.once:
            return 0 if result["ready"] and all(result["ready"].values()) else 1
        if args.command == "controls" and args.control_action == "renderer-health":
            return 0 if result["status"] == "ready" else 1
        if args.command == "controls" and args.control_action == "reconciliation-health":
            return 0 if result["rails"] and all(rail["ready"] for rail in result["rails"].values()) else 1
        if args.command == "retention" and args.retention_action == "purge":
            return 1 if any(job["errors"] for job in result["jobs"]) else 0
    except (OSError, TypeError, KeyError, ValueError, RuntimeError, sqlite3.Error) as error:
        print(f"Avatar service: {error}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130
    return 0


if __name__ == "__main__":
    sys.exit(main())
