"""Run the signed checkout, native verification, Blender, refund and restore flow on loopback fixtures."""
from __future__ import annotations

import argparse
from base64 import urlsafe_b64encode
from contextlib import contextmanager
from dataclasses import dataclass
from hashlib import sha256
import hmac
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
from secrets import token_bytes
import socket
from struct import pack
from threading import Thread
import time
from urllib.error import HTTPError
from urllib.request import ProxyHandler, Request, build_opener
from uuid import UUID

import uvicorn

from avatar_service.__main__ import load_config
from avatar_service.backup import DATABASE, create_backup, restore_backup, verify_backup
from avatar_service.checkout import ARTIFACT_TYPES, SKU, CheckoutService
from avatar_service.http import create_app
from avatar_service.networks import NETWORKS
from avatar_service.rails import NoRedirect, SYSTEM, base58_encode, reconcile
from avatar_service.refunds import reconcile_refunds
from avatar_service.store import Store
from avatar_service.studio_auth import AUDIENCE, ISSUER, TOKEN_TYPE, StudioAssertions, StudioPrincipal
from avatar_service.worker import Worker


PILOT_RAILS = ("ethereum-sepolia", "bsc-testnet", "solana-devnet")
BUYER = "3d5ad297-e5bf-4e56-93b5-b8ddb73b7011"
OTHER_ACCOUNT = "760a7a6b-e1cf-4cbc-9bfb-9e8499e15792"
EXAMPLE = Path(__file__).resolve().parents[1] / "examples/warrior-sketch.json"


def require(condition, message: str) -> None:
    if not condition:
        raise RuntimeError(message)


def fixture_address(network: str, number: int) -> str:
    value = bytes([number])
    return base58_encode(value * 32) if NETWORKS[network].kind == "solana" else "0x" + (value * 20).hex()


@dataclass
class Transfer:
    tx_id: str
    source: str
    recipient: str
    amount: int
    height: int
    stamp: int
    reference: str | None
    finalized: bool = False

    def solana_transaction(self) -> dict:
        accounts = [self.source, self.recipient, SYSTEM]
        indices = [0, 1]
        if self.reference is not None:
            indices.append(len(accounts))
            accounts.append(self.reference)
        return {
            "version": "legacy", "slot": self.height, "blockTime": self.stamp, "meta": {"err": None},
            "transaction": {"signatures": [self.tx_id], "message": {
                "accountKeys": accounts,
                "header": {"numRequiredSignatures": 1, "numReadonlyUnsignedAccounts": len(indices) - 1},
                "instructions": [{"programIdIndex": 2, "accounts": indices,
                                  "data": base58_encode(pack("<IQ", 2, self.amount))}],
            }},
        }

    def evm_fields(self) -> dict:
        return {"blockNumber": hex(self.height), "blockHash": f"0x{self.height:064x}",
                "from": self.source, "to": self.recipient}


class ChainFixtures:
    def __init__(self):
        self.transfers: dict[str, dict[str, Transfer]] = {network: {} for network in PILOT_RAILS}

    def transfer(self, network: str, source: str, recipient: str, amount: int, stamp: int,
                 reference: str | None = None) -> Transfer:
        history = self.transfers[network]
        height = len(history) + 1
        tx_id = (base58_encode(bytes([height]) * 64) if NETWORKS[network].kind == "solana" else f"0x{height:064x}")
        transfer = Transfer(tx_id, source, recipient, amount, height, stamp, reference)
        history[tx_id] = transfer
        return transfer

    def respond(self, network: str, method: str, params: list):
        history = self.transfers[network]
        profile = NETWORKS[network]
        if method == "eth_chainId":
            return hex(profile.identity)
        if method == "getGenesisHash":
            return profile.identity
        if method == "getSignaturesForAddress":
            return [{"signature": item.tx_id, "err": None} for item in reversed(tuple(history.values()))
                    if item.finalized and item.reference == params[0] and item.tx_id != params[1].get("until")]
        if method == "eth_getBlockByNumber":
            if params[0] == "finalized":
                return {"number": hex(max((item.height for item in history.values() if item.finalized), default=0))}
            for item in history.values():
                if item.height == int(params[0], 16):
                    return {"number": hex(item.height), "hash": item.evm_fields()["blockHash"], "timestamp": hex(item.stamp)}
            return None
        transfer = history.get(params[0])
        if method == "getTransaction":
            return transfer.solana_transaction() if transfer and transfer.finalized else None
        if method == "eth_getTransactionByHash":
            return {**transfer.evm_fields(), "hash": transfer.tx_id, "input": "0x",
                    "value": hex(transfer.amount)} if transfer else None
        if method == "eth_getTransactionReceipt":
            return {**transfer.evm_fields(), "transactionHash": transfer.tx_id, "status": "0x1"} if transfer else None
        raise ValueError(f"Unexpected fixture RPC method {method}")


@contextmanager
def fixture_rpc(fixtures: ChainFixtures):
    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            answer = fixtures.respond(self.path.removeprefix("/"), request["method"], request["params"])
            data = json.dumps({"jsonrpc": "2.0", "id": request["id"], "result": answer}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *_):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}"
        finally:
            server.shutdown()
            thread.join()


def encode(data: bytes) -> str:
    return urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


class SignedClient:
    def __init__(self, origin, clock, key, buyer=BUYER):
        self.origin, self.clock, self.key, self.buyer = origin, clock, key, buyer
        self.opener = build_opener(ProxyHandler({}), NoRedirect())

    def request(self, method: str, path: str, status=200, *, data=None, binary=None, key=None, owner=None, raw=False):
        require(data is None or binary is None, "Supply either JSON or binary request data")
        payload = binary if binary is not None else (json.dumps(data).encode() if data is not None else b"")
        stamp = int(self.clock())
        token_header = {"alg": "HS256", "typ": TOKEN_TYPE, "kid": "rehearsal"}
        claims = {"iss": ISSUER, "aud": AUDIENCE, "sub": owner or self.buyer, "iat": stamp, "exp": stamp + 30,
                  "method": method, "target": path, "body_sha256": sha256(payload).hexdigest(), "idempotency_key": key}
        signed = ".".join(encode(json.dumps(part).encode()) for part in (token_header, claims))
        signature = encode(hmac.digest(self.key, signed.encode("ascii"), "sha256"))
        headers = {"Authorization": f"Bearer {signed}.{signature}"}
        if key:
            headers["Idempotency-Key"] = key
        if data is not None:
            headers["Content-Type"] = "application/json"
        if binary is not None:
            headers["Content-Type"] = "application/octet-stream"
        request = Request(self.origin + path, method=method, data=payload or None, headers=headers)
        try:
            response = self.opener.open(request, timeout=10)
        except HTTPError as error:
            response = error
        with response:
            body = response.read()
            require(response.status == status, f"{method} {path}: expected {status}, got {response.status}")
            if not raw and response.headers.get_content_type() == "application/json" and body:
                return json.loads(body)
            return body, response.headers


@contextmanager
def checkout_api(service: CheckoutService, clock, buyer=BUYER):
    key = token_bytes(32)
    api = create_app(service, StudioAssertions({"rehearsal": key}, now=clock), ready=lambda: None)
    server = uvicorn.Server(uvicorn.Config(api, log_level="warning", access_log=False, timeout_graceful_shutdown=5))
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        thread = Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
        origin = f"http://127.0.0.1:{listener.getsockname()[1]}"
        thread.start()
        try:
            deadline = time.monotonic() + 15
            while not server.started and thread.is_alive() and time.monotonic() < deadline:
                time.sleep(0.05)
            require(server.started, "Loopback checkout API did not start")
            yield SignedClient(origin, clock, key, buyer)
        finally:
            server.should_exit = True
            thread.join(timeout=10)
            require(not thread.is_alive(), "Loopback checkout API did not stop")


def check_downloads(network, client, job_path, job, *, require_native):
    downloads = {}
    for artifact in job["artifacts"]:
        kind = artifact["kind"]
        data, headers = client.request("GET", f"{job_path}/artifacts/{artifact['id']}", raw=True)
        digest = sha256(data).hexdigest()
        require(digest == headers["X-Artifact-Sha256"] == artifact["sha256"] and len(data) == artifact["bytes"]
                and headers.get_content_type() == ARTIFACT_TYPES[kind], f"{network}: inconsistent {kind} download")
        if kind in ("vrm", "omoba_glb"):
            require(data[:4] == b"glTF", f"{network}: invalid {kind} container")
        if kind == "validation_report":
            validation = json.loads(data)
            require(validation["passed"] is True, f"{network}: validation did not pass")
            if require_native:
                require(validation["avatars"][0].get("runtime_validator"), f"{network}: native validation is missing")
        downloads[kind] = {"bytes": len(data), "sha256": digest}
    return downloads


def rehearse_network(network, client, store, rails, fixtures, clock, worker, line):
    source = fixture_address(network, 41)
    catalog = client.request("GET", "/v1/catalog")
    offer = next((rail for rail in catalog["rails"] if rail["id"] == network), None)
    require(offer is not None, f"{network}: payment network missing from the catalog")
    terms = {key: catalog["terms"][key] for key in ("revision", "sha256")}
    body = {"sku": SKU, "rail": network, "lines": [line, line], "download_days": catalog["download_days"],
            "price_quote": offer["price_quote"], "terms_acceptance": terms}
    request_key = f"rehearsal-{network}"
    checkout = client.request("POST", "/v1/checkouts", 201, data=body, key=request_key)
    repeated = client.request("POST", "/v1/checkouts", 201, data=body, key=request_key)
    require(checkout == repeated and len(checkout["jobs"]) == 2, f"{network}: inconsistent checkout replay")
    order_id = checkout["checkout_id"]
    path = f"/v1/checkouts/{order_id}"
    invoice = checkout["invoice"]
    require(invoice["fiat_reference"] == {"currency": offer["currency"], "minor_units": offer["unit_minor"] * 2},
            f"{network}: the invoice differs from the displayed price")
    require(all(invoice["terms"][key] == value for key, value in terms.items())
            and invoice["download_days"] == catalog["download_days"], f"{network}: invoice terms changed")
    delivered, canceled = (job["id"] for job in checkout["jobs"])
    pay = fixtures.transfer(network, source, invoice["recipient"], int(invoice["amount_atomic"]), clock(), invoice["reference"])
    proof = {"tx_id": pay.tx_id}
    if NETWORKS[network].kind == "evm":
        client.request("POST", f"{path}/payment-proofs", 202, data=proof)
    require(reconcile(store, rails) == 0 and store.claim() is None, f"{network}: unfinalized transfer entered the queue")
    expected = "confirming" if NETWORKS[network].kind == "evm" else "open"
    require(client.request("GET", path)["invoice"]["state"] == expected, f"{network}: incorrect pre-finality status")
    pay.finalized = True
    clock.advance(31)
    require(reconcile(store, rails) == 1, f"{network}: finalized payment did not settle")
    paid = client.request("GET", path)
    require(paid["invoice"]["state"] == "settled" and [(job["id"], job["state"]) for job in paid["jobs"]]
            == [(delivered, "queued"), (canceled, "queued")], f"{network}: expected two paid jobs")
    client.request("POST", f"{path}/payment-proofs", 202, data=proof)
    require(reconcile(store, rails) == 0 and client.request("GET", path) == paid, f"{network}: duplicate settlement")

    client.request("POST", f"/v1/jobs/{canceled}/cancel", 204)
    review = store.approve_refund(canceled, invoice["recipient"], source)
    refund = fixtures.transfer(network, invoice["recipient"], source, int(review["amount"]), clock())
    store.submit_refund_proof(canceled, refund.tx_id)
    require(reconcile_refunds(store, rails) == 0, f"{network}: refund confirmed before finality")
    refund.finalized = True
    clock.advance(31)
    require(reconcile_refunds(store, rails) == 1, f"{network}: finalized refund did not confirm")

    started = time.monotonic()
    require(worker.run_once(), f"{network}: paid job was not claimed")
    render_seconds = round(time.monotonic() - started, 2)
    job_path = f"/v1/jobs/{delivered}"
    job = client.request("GET", job_path)
    require(job["state"] == "succeeded" and job["delivery"]["expires_at"], f"{network}: avatar is not ready")
    kinds = sorted(item["kind"] for item in job["artifacts"])
    require(kinds == sorted(ARTIFACT_TYPES), f"{network}: bundle is incomplete")
    downloads = check_downloads(network, client, job_path, job, require_native=worker.runtime_validator is not None)
    other = OTHER_ACCOUNT if client.buyer != OTHER_ACCOUNT else BUYER
    client.request("GET", f"{job_path}/artifacts/vrm", 404, owner=other)
    require(client.request("GET", f"/v1/jobs/{canceled}")["refund"]["status"] == "confirmed",
            f"{network}: buyer cannot see the confirmed refund")
    return {"network": network, "checkout_id": order_id, "delivered_job": delivered, "canceled_job": canceled,
            "paid_jobs": 2, "refund_confirmed": True, "artifacts": downloads, "render_seconds": render_seconds,
            "fiat_reference": invoice["fiat_reference"], "terms_revision": terms["revision"]}


class RehearsalClock:
    def __init__(self):
        self.stamp = int(time.time())

    def __call__(self) -> int:
        return self.stamp

    def advance(self, seconds: int) -> None:
        self.stamp += seconds


def run(output: Path, blender: Path, runtime_validator: Path | None, *, buyer: str = BUYER) -> dict:
    buyer = str(UUID(buyer))
    # The fixture RPC also uses a private loopback listener.
    os.environ["no_proxy"] = "127.0.0.1"
    output.mkdir(mode=0o700, exist_ok=False)
    data = output / "data"
    clock = RehearsalClock()
    store = Store(data / DATABASE, clock=clock)
    store.set_download_days(2)
    store.publish_checkout_terms("fixture-v1", "These terms apply to the local payment rehearsal.")
    line = {"class": "warrior", "author": "Ekza Pilot Rehearsal", "recipe": json.loads(EXAMPLE.read_text("utf-8"))}
    fixtures = ChainFixtures()
    worker = Worker(store, data, blender=blender, runtime_validator=runtime_validator)
    cases = []
    with fixture_rpc(fixtures) as rpc:
        config = {}
        for index, network in enumerate(PILOT_RAILS, start=1):
            address = fixture_address(network, index)
            config[network] = {"rpc_url": f"{rpc}/{network}", "currency": "USD", "unit_minor": 250,
                               "unit_atomic": 125, "revision": "fixture-1", "quote_valid_until": clock() + 3600}
            if NETWORKS[network].kind == "solana":
                config[network]["recipient"] = address
            else:
                store.import_deposits(network, [address])
        config_path = output / "fixture-rails.json"
        config_path.write_text(json.dumps(config, indent=2) + "\n", encoding="utf-8")
        offers, rails = load_config(config_path, store)
        with checkout_api(CheckoutService(store, data, lambda: offers), clock, buyer) as client:
            catalog = client.request("GET", "/v1/catalog")
            require({rail["id"] for rail in catalog["rails"]} == set(PILOT_RAILS), "Fixture catalog is incomplete")
            for network in PILOT_RAILS:
                print(f"Rehearsing {network}", flush=True)
                cases.append(rehearse_network(network, client, store, rails, fixtures, clock, worker, line))
    backup, restored = output / "backup", output / "restored"
    summary = create_backup(data, backup, "pilot")
    require(verify_backup(backup, "pilot") == summary, "Backup verification failed")
    restore_backup(backup, restored, "pilot")
    recovered = Store(restored / DATABASE, clock=clock)
    service = CheckoutService(recovered, restored, lambda: {})
    require(recovered.recovery_pending(), "Restored checkout is missing its recovery hold")
    for case in cases:
        order = recovered.checkout(buyer, case["checkout_id"])
        require(order["invoice"]["state"] == "settled" and order["jobs"][1]["refund"]["status"] == "confirmed",
                "Restored order is missing its settlement or refund")
        require(order["invoice"]["fiat_reference"] == case["fiat_reference"]
                and all(order["invoice"]["terms"][key] == catalog["terms"][key] for key in ("revision", "sha256", "text")),
                "Restored order is missing its original price or terms")
        for kind, artifact in case["artifacts"].items():
            with service.artifact(StudioPrincipal(buyer), case["delivered_job"], kind) as download:
                require(sha256(download.stream.read()).hexdigest() == artifact["sha256"],
                        f"{case['network']}: restored {kind} differs from delivery")
    report = {"environment": "loopback-fixtures", "native_validator": runtime_validator is not None,
              "cases": cases, "settlements": len(cases), "paid_jobs": sum(case["paid_jobs"] for case in cases),
              "vrm_deliveries": len(cases), "confirmed_refunds": len(cases), "restored_vrms": len(cases),
              "restored_artifacts": sum(len(case["artifacts"]) for case in cases)}
    (output / "report.json").write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    return report


def executable(value: str) -> Path:
    path = Path(value).expanduser().resolve()
    if not path.is_file() or not os.access(path, os.X_OK):
        raise argparse.ArgumentTypeError("Expected an executable file")
    return path


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True, help="New local directory for fixture data and report")
    parser.add_argument("--blender", type=executable, required=True)
    parser.add_argument("--runtime-validator", type=executable, help="OMOBA validate-runtime-vrm executable")
    parser.add_argument("--buyer", type=UUID, help="UUID of a disposable Studio account for a local import rehearsal")
    args = parser.parse_args()
    result = run(args.output.expanduser().absolute(), args.blender, args.runtime_validator,
                 buyer=str(args.buyer) if args.buyer else BUYER)
    print(json.dumps(result, indent=2))
