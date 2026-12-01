from concurrent.futures import ThreadPoolExecutor
from http.client import IncompleteRead
import io
import json
from pathlib import Path
import struct
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from avatar_service.rails import EvmRail, Evidence, InvalidProof, JsonRpc, SolanaRail, Unavailable, base58_encode, reconcile
from avatar_service.store import CapacityExceeded, Conflict, Offer, Store
from avatar_service.uploads import stage_upload
from avatar_service.worker import Worker


RECIPE = json.loads((Path(__file__).parent / "examples/warrior-sketch.json").read_text())
LINE = {"class": "warrior", "author": "Example author", "recipe": RECIPE}
RECIPIENT = "0x" + "ab" * 20
TX = "0x" + "da" * 32
BLOCK = "0x" + "bc" * 32


class StoreTests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.time = 1000
        self.store = Store(self.root / "db.sqlite3", clock=lambda: self.time, global_capacity=3)
        self.offer = Offer("eth-sepolia", "evm", "ETH", 100, "USD", 250, "quote-1", self.time + 1200)
        self.store.import_deposits(self.offer.network, [RECIPIENT, "0x" + "ba" * 20])

    def invoice(self):
        return self.store.create_checkout("alice", "checkout-123", self.offer, [LINE, LINE])

    @staticmethod
    def evidence(checkout):
        invoice = checkout["invoice"]
        return Evidence(invoice["network_id"], TX, int(invoice["amount_atomic"]), invoice["recipient"],
                        invoice["reference"], BLOCK, 1020)

    def test_concurrent_checkout_and_settlement_survive_restart(self):
        with ThreadPoolExecutor(max_workers=4) as pool:
            orders = list(pool.map(lambda _: self.invoice(), range(8)))
        checkout = orders[0]
        self.assertTrue(all(order == checkout for order in orders))
        with self.assertRaises(Conflict):
            self.store.create_checkout("alice", "checkout-123", self.offer, [LINE])
        with self.assertRaises(CapacityExceeded):
            self.store.create_checkout("bob", "checkout-456", self.offer, [LINE, LINE])
        self.assertIsNone(self.store.claim())
        with self.assertRaises(KeyError):
            self.store.checkout("bob", checkout["checkout_id"])

        self.time = 2000  # Inclusion was timely even though verification was late.
        store = Store(self.root / "db.sqlite3", clock=lambda: self.time)
        with ThreadPoolExecutor(max_workers=4) as pool:
            settled = list(pool.map(lambda _: store.settle(checkout["checkout_id"], self.evidence(checkout)), range(8)))
        self.assertEqual(settled.count(True), 1)
        queued = store.checkout("alice", checkout["checkout_id"])
        self.assertEqual([p["state"] for p in queued["jobs"]], ["queued", "queued"])
        first = store.claim()
        self.assertIsNone(store.claim())
        self.assertTrue(store.finish(first, [{"id": "vrm"}]))
        self.assertEqual(store.job("alice", first.job_id)["artifacts"], [{"id": "vrm"}])
        store.cancel("alice", queued["jobs"][1]["id"])
        store.cancel("alice", queued["jobs"][1]["id"])

    def test_worker_lease_and_operator_retry_fence_stale_output(self):
        checkout = self.invoice()
        self.store.settle(checkout["checkout_id"], self.evidence(checkout))
        first = self.store.claim(lease_seconds=10)
        self.time += 11
        self.assertFalse(self.store.finish(first, [{"id": "stale"}]))
        second = self.store.claim()
        self.assertNotEqual(second.job_id, first.job_id)
        self.assertTrue(self.store.finish(second, [], None))
        self.store.retry(first.job_id)
        retried = self.store.claim()
        self.assertEqual(retried.job_id, first.job_id)
        self.assertGreater(retried.fence, first.fence)

    def test_upload_is_owned_and_checked_before_checkout(self):
        upload = stage_upload(self.store, self.root, "alice", io.BytesIO(b"\x89PNG\r\n\x1a\n\0\0\0\rIHDR" + struct.pack(">II", 128, 128) + b"0" * 9))
        line = {"input_id": upload["input_id"], "class": "mage", "author": "A"}
        with self.assertRaises(KeyError):
            self.store.create_checkout("bob", "checkout-456", self.offer, [line])
        checkout = self.store.create_checkout("alice", "checkout-456", self.offer, [line])
        self.store.settle(checkout["checkout_id"], self.evidence(checkout))
        claim = self.store.claim()
        self.assertEqual(claim.payload["upload"]["sha256"], upload["sha256"])

    def test_reconciler_distinguishes_rpc_outage_and_finalized_payment(self):
        checkout = self.invoice()
        invoice_id = checkout["checkout_id"]
        self.store.add_proof("alice", invoice_id, TX)
        self.store.add_proof("alice", invoice_id, TX)
        replies = iter([Unavailable("offline"), None, self.evidence(checkout)])

        class Fixture:
            def verify(self, invoice, tx_id):
                reply = next(replies)
                if isinstance(reply, Exception):
                    raise reply
                return reply

        rails = {self.offer.network: Fixture()}
        self.assertEqual(reconcile(self.store, rails), 0)
        self.assertIsNone(self.store.claim())
        self.time += 61
        self.assertEqual(reconcile(self.store, rails), 0)
        self.assertEqual(self.store.checkout("alice", invoice_id)["invoice"]["state"], "confirming")
        self.time += 31
        self.assertEqual(reconcile(self.store, rails), 1)
        self.assertEqual(reconcile(self.store, rails), 0)

    def test_worker_publishes_complete_bundle_from_existing_recipe(self):
        from avatar_service.worker import sha256

        checkout = self.invoice()
        self.store.settle(checkout["checkout_id"], self.evidence(checkout))
        job_id = checkout["jobs"][0]["id"]

        def blender_fixture(command, *args, **kwargs):
            output = Path(command[command.index("--output") + 1])
            recipe = Path(command[command.index("--spec") + 1])
            body = output / job_id
            body.mkdir(parents=True)
            files = []
            for suffix in (".blend", ".vrm", "-omoba.glb", "-turnaround.png"):
                path = body / (job_id + suffix)
                path.write_bytes(b"fixture")
                files.append({"path": str(path.relative_to(output)), "sha256": sha256(path)})
            (output / "spec.json").write_bytes(recipe.read_bytes())
            (output / "verification.json").write_text('{"passed": true}')
            (output / "omoba-import.json").write_text("{}")
            (output / "job.json").write_text(json.dumps({
                "id": job_id, "status": "verified", "artifacts": files,
                "spec_sha256": sha256(output / "spec.json"),
            }))

        with patch("avatar_service.worker.render", blender_fixture):
            self.assertTrue(Worker(self.store, self.root).run_once())
        job = self.store.job("alice", job_id)
        self.assertEqual(job["state"], "succeeded")
        self.assertEqual(len(job["artifacts"]), 7)
        for artifact in job["artifacts"]:
            self.assertEqual(sha256(self.root / artifact["path"]), artifact["sha256"])


class NativeRailTests(unittest.TestCase):
    def test_truncated_http_response_is_retryable(self):
        rpc = JsonRpc("http://127.0.0.1:8999")
        with patch.object(rpc.opener, "open", side_effect=IncompleteRead(b"bytes", 3)):
            with self.assertRaises(Unavailable):
                rpc("eth_chainId", [])

    def test_evm_timeout_reorg_finality_and_wrong_network(self):
        tx = {"hash": TX, "blockNumber": "0x10", "blockHash": BLOCK, "to": RECIPIENT,
              "input": "0x", "value": "0x1"}
        receipt = {"transactionHash": TX, "blockNumber": "0x10", "blockHash": BLOCK,
                   "to": RECIPIENT, "status": "0x1"}
        network = "bsc-testnet"
        chain_id = "0x61"
        final_number = "0xf"
        canonical_hash = BLOCK

        def rpc(method, params):
            if method == "eth_getBlockByNumber":
                return ({"number": final_number} if params[0] == "finalized"
                        else {"number": "0x10", "hash": canonical_hash, "timestamp": "0x64"})
            return {"eth_chainId": chain_id, "eth_getTransactionByHash": tx, "eth_getTransactionReceipt": receipt}[method]

        invoice = {"network": network, "recipient": RECIPIENT, "amount": "1"}
        rail = EvmRail(network, 97, rpc)
        self.assertIsNone(rail.verify(invoice, TX))
        final_number = "0x11"
        self.assertEqual(rail.verify(invoice, TX).amount_atomic, 1)
        canonical_hash = "0x" + "bb" * 32
        with self.assertRaises(Unavailable):
            rail.verify(invoice, TX)
        canonical_hash = BLOCK
        receipt["status"] = "0x0"
        with self.assertRaises(InvalidProof):
            rail.verify(invoice, TX)
        chain_id = "0x1"
        with self.assertRaises(Unavailable):
            rail.verify(invoice, TX)

    def test_solana_ref_must_be_on_exact_readonly_transfer(self):
        signature = base58_encode(bytes(range(64)))
        reference = base58_encode(b"r" * 32)
        destination = base58_encode(b"t" * 32)
        tx = {
            "slot": 4, "blockTime": 200, "meta": {"err": None}, "version": "legacy",
            "transaction": {"signatures": [signature], "message": {
                "accountKeys": [base58_encode(b"p" * 32), destination, reference, "1" * 32],
                "header": {"numRequiredSignatures": 1, "numReadonlyUnsignedAccounts": 2},
                "instructions": [{
                    "programIdIndex": 3, "accounts": [0, 1, 2], "data": base58_encode(struct.pack("<IQ", 2, 25)),
                }],
            }},
        }
        network = "solana-devnet"

        def rpc(method, params):
            if method == "getGenesisHash":
                return "fixture-genesis"
            self.assertEqual(params[1]["commitment"], "finalized")
            return tx

        invoice = {"network": network, "recipient": destination, "amount": "25", "reference": reference}
        verifier = SolanaRail(network, "fixture-genesis", rpc)
        self.assertEqual(verifier.verify(invoice, signature).reference, reference)
        tx["transaction"]["message"]["header"]["numReadonlyUnsignedAccounts"] = 1
        with self.assertRaises(InvalidProof):
            verifier.verify(invoice, signature)


if __name__ == "__main__":
    unittest.main()
