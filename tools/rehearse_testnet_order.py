"""Issue and verify a two-character order using an operator-funded testnet wallet."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys
from tempfile import NamedTemporaryFile
import time
from urllib.parse import urlsplit
from uuid import UUID

from avatar_service.__main__ import load_config, load_rails, read_config, rpc_urls
from avatar_service.backup import DATABASE
from avatar_service.checkout import ARTIFACT_TYPES, SKU, CheckoutService
from avatar_service.networks import NETWORKS
from avatar_service.rails import EVM_ADDRESS, canonical_tx_id, reconcile
from avatar_service.store import Store
from avatar_service.worker import Worker

from .rehearse_paid_pilot import (
    BUYER, EXAMPLE, OTHER_ACCOUNT, PILOT_RAILS, check_downloads, checkout_api, executable, require,
)


PLAN = "rehearsal.json"
CHECKOUT_KEY = "wallet-rehearsal-v1"
DOWNLOAD_DAYS = 2


def saved_order(client):
    orders = client.request("GET", "/v1/checkouts")["items"]
    require(len(orders) <= 1, "The rehearsal database contains more than one order")
    return client.request("GET", f"/v1/checkouts/{orders[0]['checkout_id']}") if orders else None


def order_jobs(order):
    ids = [job["id"] for job in order["jobs"]]
    require(len(ids) == 2 and len(set(ids)) == 2, "Expected two distinct job IDs for this checkout")
    return ids


def prepare(output, config, network, buyer, evm_recipient):
    profile = NETWORKS[network]
    require(profile.environment == "pilot", "Use a pilot payment network")
    require((evm_recipient is not None) == (profile.kind == "evm"),
            "Pass the testnet receiving address with --evm-recipient on EVM networks only")
    if evm_recipient is not None:
        require(EVM_ADDRESS.fullmatch(evm_recipient) and int(evm_recipient, 16) != 0,
                "Expected a nonzero EVM receiving address")
        evm_recipient = evm_recipient.lower()

    plan_path = output / PLAN
    if output.exists():
        require(plan_path.is_file(), "Choose a new output directory or resume an existing rehearsal")
        plan = json.loads(plan_path.read_text(encoding="utf-8"))
        require((buyer, network, evm_recipient) == (plan["buyer"], plan["request"]["rail"], plan["evm_recipient"]),
                "Resume with the original network, buyer, and EVM receiving address")
    else:
        recipe = json.loads(EXAMPLE.read_text(encoding="utf-8"))
        lines = [{"class": "warrior", "author": "Ekza Wallet Rehearsal",
                  "recipe": {**recipe, "name": f"Testnet Warrior {number}"}} for number in (1, 2)]
        plan = {
            "buyer": buyer, "evm_recipient": evm_recipient,
            "request": {"sku": SKU, "rail": network, "lines": lines, "download_days": DOWNLOAD_DAYS},
        }
        output.mkdir(mode=0o700)
        with plan_path.open("x", encoding="utf-8") as stream:
            json.dump(plan, stream, indent=2)
            stream.write("\n")

    data = output / "data"
    store = Store(data / DATABASE)
    offers, rails = load_config(config, store)
    service = CheckoutService(store, data, lambda: offers)
    with checkout_api(service, store.clock, buyer) as client:
        previous = saved_order(client)
        if previous is None:
            require(network in offers, "The selected rail has no usable pilot offer")
            oldest, newest = profile.finality_window(int(store.clock()))
            head = rails[network].finalized_at(accept=lambda stamp: oldest <= stamp <= newest)
            require(head is not None, "The configured RPC returned a stale or future finalized head")
            store.set_download_days(DOWNLOAD_DAYS)
            if evm_recipient is not None:
                store.import_deposits(network, [evm_recipient])
        order = client.request("POST", "/v1/checkouts", 201, data=plan["request"], key=CHECKOUT_KEY)
        order_jobs(order)
        if previous is None:
            require(order["invoice"]["state"] == "open"
                    and all(job["state"] == "awaiting_payment" for job in order["jobs"]),
                    "The new order must wait for payment")
        else:
            require(order["checkout_id"] == previous["checkout_id"], "Replayed checkout returned a different invoice")
    invoice = order["invoice"]
    amount = invoice["amount_atomic"].rjust(invoice["decimals"] + 1, "0")
    places = invoice["decimals"]
    return {**order, "wallet_amount": f"{amount[:-places]}.{amount[-places:]}".rstrip("0").rstrip(".")}


def wait_for_settlement(client, store, rails, network, path, ids, wait_seconds):
    deadline = time.monotonic() + wait_seconds
    observed = None
    while True:
        reconcile(store, rails, network=network)
        order = client.request("GET", path)
        invoice = order["invoice"]
        if invoice["state"] == "settled":
            return order
        require(order_jobs(order) == ids and all(job["state"] == "awaiting_payment" for job in order["jobs"]),
                "An unsettled checkout changed its pending job set")
        if invoice["payment_reviews"] or (invoice["proof_unmatched"] and not invoice["proof_pending"]):
            return order
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return order
        if invoice["state"] != observed:
            observed = invoice["state"]
            print(f"{network}: {observed}; waiting for a finalized eligible transfer", file=sys.stderr, flush=True)
        time.sleep(min(5, remaining))


def settlement(store, order):
    invoice_id = order["checkout_id"]
    with store.transaction() as db:
        rows = db.execute(
            """SELECT s.network, s.tx_id, s.evidence, s.observed_at, d.tx_id IS NOT NULL AS discovered
               FROM settlements s LEFT JOIN discovered_proofs d ON s.invoice=d.invoice AND s.tx_id=d.tx_id
               WHERE s.invoice=?""",
            (invoice_id,),
        ).fetchall()
    require(len(rows) == 1, "Expected exactly one committed settlement")
    receipt = dict(rows[0])
    receipt["evidence"] = json.loads(receipt["evidence"])
    return receipt


def complete(output, config, blender, runtime_validator, tx_id, wait_seconds):
    plan = json.loads((output / PLAN).read_text(encoding="utf-8"))
    network, buyer = plan["request"]["rail"], plan["buyer"]
    require(network in PILOT_RAILS, "Use a pilot payment network")
    profile = NETWORKS[network]
    require(profile.kind != "solana" or tx_id is None, "Solana must settle by discovering the invoice reference")
    if tx_id is not None:
        tx_id = canonical_tx_id(profile.kind, tx_id)
    data = output / "data"
    require((data / DATABASE).is_file(), "The rehearsal has no order database")
    store = Store(data / DATABASE)
    row = read_config(config).get(network)
    require(row is not None, "The original pilot network must still have a configured RPC")
    rails = load_rails({network: row})

    with checkout_api(CheckoutService(store, data, lambda: {}), store.clock, buyer) as client:
        order = saved_order(client)
        require(order is not None and order["invoice"]["network_id"] == network, "Prepare the testnet invoice first")
        ids = order_jobs(order)
        path = f"/v1/checkouts/{order['checkout_id']}"
        if order["invoice"]["state"] != "settled":
            if profile.kind == "evm":
                require(tx_id is not None, "Supply the testnet wallet transaction hash with --tx-id")
                client.request("POST", f"{path}/payment-proofs", 202, data={"tx_id": tx_id})
            order = wait_for_settlement(client, store, rails, network, path, ids, wait_seconds)
            if order["invoice"]["state"] != "settled":
                return {"completed": False, "order": order}
        require(order_jobs(order) == ids and all(job["state"] in ("queued", "succeeded") for job in order["jobs"]),
                "Settlement must admit the two original jobs; inspect job state before retrying")
        receipt = settlement(store, order)
        evidence = receipt["evidence"]
        invoice = order["invoice"]
        require(receipt["network"] == network and evidence["recipient"] == invoice["recipient"]
                and evidence["reference"] == invoice["reference"]
                and evidence["amount_atomic"] == int(invoice["amount_atomic"]), "Settlement evidence differs from the invoice")
        if profile.kind == "solana":
            require(receipt["discovered"], "SOL was settled without automatic reference discovery")
        if tx_id is not None:
            require(tx_id == receipt["tx_id"], "The supplied hash differs from the settled payment")

        client.request("POST", f"{path}/payment-proofs", 202, data={"tx_id": receipt["tx_id"]})
        replayed = client.request("POST", "/v1/checkouts", 201, data=plan["request"], key=CHECKOUT_KEY)
        require(reconcile(store, rails, network=network) == 0 and settlement(store, order) == receipt
                and replayed["checkout_id"] == order["checkout_id"] and order_jobs(replayed) == ids
                and order_jobs(client.request("GET", path)) == ids, "Payment or checkout replay changed the settlement")

        worker = Worker(store, data, blender=blender, runtime_validator=runtime_validator)
        for job in order["jobs"]:
            if job["state"] == "queued":
                require(worker.run_once(), "The worker did not claim a paid job")
        deliveries = {}
        other = OTHER_ACCOUNT if buyer != OTHER_ACCOUNT else BUYER
        for job_id in ids:
            job_path = f"/v1/jobs/{job_id}"
            job = client.request("GET", job_path)
            require(job["state"] == "succeeded", f"{job_id}: Blender job did not succeed")
            require(sorted(item["kind"] for item in job["artifacts"]) == sorted(ARTIFACT_TYPES),
                    f"{job_id}: artifact bundle is incomplete")
            deliveries[job_id] = check_downloads(network, client, job_path, job, require_native=True)
            client.request("GET", f"{job_path}/artifacts/vrm", 404, owner=other)

    result = {"completed": True, "environment": "pilot", "network": network,
              "loopback_rpc_configured": any(urlsplit(url).scheme == "http" for url in rpc_urls(row)),
              "checkout_id": order["checkout_id"], "settlement": receipt, "duplicate_proof_safe": True,
              "paid_jobs": len(ids), "private_native_vrm_deliveries": deliveries}
    with NamedTemporaryFile(mode="w", encoding="utf-8", dir=output, delete=False) as stream:
        report = Path(stream.name)
        try:
            json.dump(result, stream, indent=2)
            stream.write("\n")
            stream.close()
            report.replace(output / "report.json")
        finally:
            report.unlink(missing_ok=True)
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True, help="Dedicated directory for one pilot order")
    parser.add_argument("--config", type=Path, required=True, help="Pilot rail configuration")
    commands = parser.add_subparsers(dest="command", required=True)
    create = commands.add_parser("prepare", help="Issue or recover the same two-character invoice")
    create.add_argument("--network", choices=PILOT_RAILS, required=True)
    create.add_argument("--buyer", type=UUID, default=UUID(BUYER), help="Disposable Studio account UUID")
    create.add_argument("--evm-recipient", help="Public address controlled by the testnet operator")
    verify = commands.add_parser("complete", help="Reconcile testnet payment and verify both private deliveries")
    verify.add_argument("--tx-id", help="Sepolia or BSC Testnet wallet transaction hash")
    verify.add_argument("--wait-seconds", type=int, default=1800, help="Settlement wait; zero checks once")
    verify.add_argument("--blender", type=executable, required=True)
    verify.add_argument("--runtime-validator", type=executable, required=True, help="OMOBA validate-runtime-vrm")
    args = parser.parse_args()
    output, config = args.output.expanduser().resolve(), args.config.expanduser().resolve()
    try:
        if args.command == "prepare":
            result = prepare(output, config, args.network, str(args.buyer), args.evm_recipient)
        else:
            require(args.wait_seconds >= 0, "The wait duration cannot be negative")
            result = complete(output, config, args.blender, args.runtime_validator, args.tx_id, args.wait_seconds)
        print(json.dumps(result, indent=2))
        return 2 if result.get("completed") is False else 0
    except (OSError, KeyError, ValueError, RuntimeError) as error:
        print(f"Testnet rehearsal: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
