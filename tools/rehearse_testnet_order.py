"""Issue and verify a two-character order using an operator-funded testnet wallet."""
from __future__ import annotations

import argparse
from hashlib import sha256
import json
import os
from pathlib import Path
import sys
from tempfile import NamedTemporaryFile
import time
from urllib.parse import urlsplit
from uuid import UUID

from avatar_harness import CLASSES, MAX_IMAGE_BYTES, image_type, read_limited
from avatar_service.__main__ import load_config, load_rails, read_config, rpc_urls
from avatar_service.backup import DATABASE
from avatar_service.checkout import ARTIFACT_TYPES, SKU, CheckoutService
from avatar_service.networks import NETWORKS
from avatar_service.rails import EVM_ADDRESS, canonical_tx_id, reconcile
from avatar_service.store import Store
from avatar_service.worker import Worker, durable, renderer_lock
from providers import PROVIDER_KEYS, provider_configured

from .rehearse_paid_pilot import (
    BUYER, EXAMPLE, OTHER_ACCOUNT, PILOT_RAILS, check_downloads, checkout_api, executable, require,
)


PLAN = "rehearsal.json"
CHECKOUT_KEY = "wallet-rehearsal-v1"
DOWNLOAD_DAYS = 2


def save_json(path, value):
    with NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as stream:
        pending = Path(stream.name)
        try:
            json.dump(value, stream, indent=2)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
            stream.close()
            pending.replace(path)
            durable(path.parent)
        finally:
            pending.unlink(missing_ok=True)


def sketch_batch(description):
    inputs = json.loads(read_limited(description, 16 * 1024).decode("utf-8"))
    require(isinstance(inputs, list) and len(inputs) == 2, "A sketch plan needs exactly two input lines")
    batch = []
    for entry in inputs:
        require(isinstance(entry, dict) and {"class", "image"} <= entry.keys()
                and entry.keys() <= {"class", "image", "brief"}, "Each sketch needs a class and an image path")
        brief = entry.get("brief", "")
        require(entry["class"] in CLASSES and isinstance(entry["image"], str)
                and isinstance(brief, str) and len(brief) <= 1500, "Invalid sketch class, image path, or brief")
        image = read_limited(description.parent / Path(entry["image"]).expanduser(), MAX_IMAGE_BYTES)
        source = {"sha256": sha256(image).hexdigest(), "media_type": image_type(image)}
        line = {"class": entry["class"], "author": "Ekza Wallet Rehearsal", "brief": brief}
        batch.append((line, source, image))
    return batch


def stage_sketches(client, store, plan, plan_path):
    for line, source in zip(plan["request"]["lines"], plan["sketches"]):
        with store.transaction() as db:
            previous = db.execute(
                "SELECT sha256 FROM uploads WHERE id=? AND owner=? AND expires>?",
                (line.get("input_id"), plan["buyer"], int(store.clock())),
            ).fetchone()
        digest = source["sha256"]
        if previous is not None and previous["sha256"] == digest:
            continue
        image = read_limited(plan_path.parent / "sketches" / digest, MAX_IMAGE_BYTES)
        require(sha256(image).hexdigest() == digest, "The saved sketch differs from the rehearsal plan")
        uploaded = client.request("POST", "/v1/uploads", 201, binary=image)
        require(uploaded["sha256"] == digest and uploaded["media_type"] == source["media_type"],
                "The signed upload did not return the expected image")
        line["input_id"] = uploaded["input_id"]
        save_json(plan_path, plan)


def saved_order(client):
    orders = client.request("GET", "/v1/checkouts")["items"]
    require(len(orders) <= 1, "The rehearsal database contains more than one order")
    return client.request("GET", f"/v1/checkouts/{orders[0]['checkout_id']}") if orders else None


def order_jobs(order):
    ids = [job["id"] for job in order["jobs"]]
    require(len(ids) == 2 and len(set(ids)) == 2, "Expected two distinct job IDs for this checkout")
    return ids


def prepare(output, config, network, buyer, evm_recipient, sketch_plan=None):
    profile = NETWORKS[network]
    require(profile.environment == "pilot", "Use a pilot payment network")
    require((evm_recipient is not None) == (profile.kind == "evm"),
            "Pass the testnet receiving address with --evm-recipient on EVM networks only")
    if evm_recipient is not None:
        require(EVM_ADDRESS.fullmatch(evm_recipient) and int(evm_recipient, 16) != 0,
                "Expected a nonzero EVM receiving address")
        evm_recipient = evm_recipient.lower()

    batch = sketch_batch(sketch_plan) if sketch_plan is not None else None
    plan_path = output / PLAN
    if output.exists():
        require(plan_path.is_file(), "Choose a new output directory or resume an existing rehearsal")
        plan = json.loads(plan_path.read_text(encoding="utf-8"))
        require((buyer, network, evm_recipient) == (plan["buyer"], plan["request"]["rail"], plan["evm_recipient"]),
                "Resume with the original network, buyer, and EVM receiving address")
        if batch is not None:
            lines = [{key: value for key, value in line.items() if key != "input_id"} for line in plan["request"]["lines"]]
            require(plan.get("sketches") == [source for _, source, _ in batch]
                    and lines == [line for line, _, _ in batch], "Resume with the original sketches and briefs")
    else:
        if batch is None:
            recipe = json.loads(EXAMPLE.read_text(encoding="utf-8"))
            lines = [{"class": "warrior", "author": "Ekza Wallet Rehearsal",
                      "recipe": {**recipe, "name": f"Testnet Warrior {number}"}} for number in (1, 2)]
        else:
            lines = [line for line, _, _ in batch]
        plan = {
            "buyer": buyer, "evm_recipient": evm_recipient,
            "request": {"sku": SKU, "rail": network, "lines": lines, "download_days": DOWNLOAD_DAYS},
        }
        output.mkdir(mode=0o700)
        if batch is not None:
            plan["sketches"] = [source for _, source, _ in batch]
            snapshots = output / "sketches"
            snapshots.mkdir(mode=0o700)
            for _, source, image in batch:
                snapshot = snapshots / source["sha256"]
                snapshot.write_bytes(image)
                durable(snapshot)
            durable(snapshots)
        save_json(plan_path, plan)

    data = output / "data"
    store = Store(data / DATABASE)
    offers, rails = load_config(config, store)
    service = CheckoutService(store, data, lambda: offers)
    with renderer_lock(data), checkout_api(service, store.clock, buyer) as client:
        plan = json.loads(plan_path.read_text(encoding="utf-8"))
        previous = saved_order(client)
        if previous is None:
            require(network in offers, "The selected rail has no usable pilot offer")
            oldest, newest = profile.finality_window(int(store.clock()))
            head = rails[network].finalized_at(accept=lambda stamp: oldest <= stamp <= newest)
            require(head is not None, "The configured RPC returned a stale or future finalized head")
            store.set_download_days(DOWNLOAD_DAYS)
            if evm_recipient is not None:
                store.import_deposits(network, [evm_recipient])
            catalog = client.request("GET", "/v1/catalog")
            offer = next((rail for rail in catalog["rails"] if rail["id"] == network), None)
            require(offer is not None, "The selected rail is unavailable in the checkout catalog")
            plan["request"]["price_quote"] = offer["price_quote"]
            save_json(plan_path, plan)
            if "sketches" in plan:
                stage_sketches(client, store, plan, plan_path)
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


def sketch_receipt(store, job_id, source):
    usage = store.inference_usage(job=job_id)
    require(len(usage["dispatches"]) == 1, f"{job_id}: expected exactly one sketch inference dispatch")
    dispatch = usage["dispatches"][0]
    receipt = dispatch["receipt"]
    require(receipt is not None and 200 <= receipt["http_status"] < 300, f"{job_id}: missing successful provider receipt")
    return {
        "sketch_sha256": source["sha256"], "provider": dispatch["provider"], "model": dispatch["model"],
        "response_model": receipt["response_model"], "usage": receipt["usage"],
    }


def complete(output, config, blender, runtime_validator, tx_id, wait_seconds, *,
             provider=None, model=None, compatible_url=None, compatible_structured_output=False):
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

        sketches = plan.get("sketches")
        queued = [job for job in order["jobs"] if job["state"] == "queued"]
        if sketches and queued:
            require(provider_configured(provider, model, compatible_url),
                    "Set a vision provider and model before rendering the paid sketch jobs")
        worker = Worker(store, data, blender=blender, runtime_validator=runtime_validator, provider=provider,
                        model=model, compatible_url=compatible_url,
                        compatible_structured_output=compatible_structured_output)
        for _ in queued:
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
    if sketches:
        result["sketch_generation"] = {
            job_id: sketch_receipt(store, job_id, source) for job_id, source in zip(ids, sketches)
        }
    save_json(output / "report.json", result)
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
    create.add_argument("--sketch-plan", type=Path, help="JSON array describing two sketch inputs")
    verify = commands.add_parser("complete", help="Reconcile testnet payment and verify both private deliveries")
    verify.add_argument("--tx-id", help="Sepolia or BSC Testnet wallet transaction hash")
    verify.add_argument("--wait-seconds", type=int, default=1800, help="Settlement wait; zero checks once")
    verify.add_argument("--blender", type=executable, required=True)
    verify.add_argument("--runtime-validator", type=executable, required=True, help="OMOBA validate-runtime-vrm")
    verify.add_argument("--provider", choices=PROVIDER_KEYS, help="Vision provider for sketch jobs")
    verify.add_argument("--model", help="Vision model for sketch jobs")
    verify.add_argument("--compatible-url")
    verify.add_argument("--compatible-structured-output", action="store_true")
    args = parser.parse_args()
    output, config = args.output.expanduser().resolve(), args.config.expanduser().resolve()
    try:
        if args.command == "prepare":
            result = prepare(output, config, args.network, str(args.buyer), args.evm_recipient,
                             args.sketch_plan.expanduser().resolve() if args.sketch_plan is not None else None)
        else:
            require(args.wait_seconds >= 0, "The wait duration cannot be negative")
            result = complete(output, config, args.blender, args.runtime_validator, args.tx_id, args.wait_seconds,
                              provider=args.provider, model=args.model, compatible_url=args.compatible_url,
                              compatible_structured_output=args.compatible_structured_output)
        print(json.dumps(result, indent=2))
        return 2 if result.get("completed") is False else 0
    except (OSError, KeyError, ValueError, RuntimeError) as error:
        print(f"Testnet rehearsal: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
