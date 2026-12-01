from concurrent.futures import ThreadPoolExecutor
import hashlib
from pathlib import Path
import struct
from tempfile import TemporaryDirectory
import unittest

from avatar_service.checkout import CheckoutError, CheckoutService
from avatar_service.rails import EvmRail, Evidence, InvalidProof, SolanaRail, SYSTEM, Unavailable, base58_encode
from avatar_service.refunds import reconcile_refunds, verify_refund, verify_replacement
from avatar_service.store import ATTEMPT_LIMIT, Conflict, Offer, Store
from avatar_service.studio_auth import StudioPrincipal
from test_paid_service import BLOCK, LINE, RECIPIENT, TX
from test_studio_checkout import ALICE, BOB


TREASURY = "0x" + "12" * 20
CUSTOMER = "0x" + "34" * 20
REFUND_TX = "0x" + "be" * 32
SECOND_REFUND_TX = "0x" + "a5" * 32
SOL_TREASURY = base58_encode(b"t" * 32)
SOL_CUSTOMER = base58_encode(b"c" * 32)
SOL_REFUND_TX = base58_encode(b"u" * 64)
SOL_INBOUND_TX = base58_encode(b"i" * 64)
GENESIS = "fixture-genesis"


def evm_fixture(review, tx_id, chain, *, timestamp=1001, finalized=True, sender=None, amount=None,
                returned_chain=None):
    keys = {"blockNumber": "0x10", "blockHash": BLOCK, "to": review["recipient"], "from": sender or review["sender"]}
    transaction = {**keys, "hash": tx_id, "input": "0x", "value": hex(int(review["amount"]) if amount is None else amount)}
    receipt = {**keys, "transactionHash": tx_id, "status": "0x1"}

    def rpc(method, params):
        if method == "eth_getBlockByNumber":
            if params[0] == "finalized":
                return {"number": "0x11" if finalized else "0xf"}
            return {"number": "0x10", "hash": BLOCK, "timestamp": hex(timestamp)}
        return {
            "eth_chainId": hex(chain if returned_chain is None else returned_chain), "eth_getTransactionByHash": transaction, "eth_getTransactionReceipt": receipt,
        }[method]

    return EvmRail(review["network"], chain, rpc)


def solana_fixture(review, *, source=SOL_TREASURY, writable=True):
    amount = int(review["amount"])
    tx = {
        "version": 0, "slot": 15, "blockTime": 1002, "meta": {
            "err": None, "loadedAddresses": {"writable": [SOL_CUSTOMER] if writable else [],
                                             "readonly": [] if writable else [SOL_CUSTOMER]},
        },
        "transaction": {"signatures": [SOL_REFUND_TX], "message": {
            "accountKeys": [source, SYSTEM], "header": {
                "numRequiredSignatures": 1, "numReadonlySignedAccounts": 0, "numReadonlyUnsignedAccounts": 1,
            },
            "instructions": [{
                "programIdIndex": 1, "accounts": [0, 2], "data": base58_encode(struct.pack("<IQ", 2, amount)),
            }],
        }},
    }
    return SolanaRail("solana-devnet", GENESIS, lambda method, _params: {
        "getTransaction": tx, "getGenesisHash": GENESIS,
    }[method])


class RefundTests(unittest.TestCase):
    def setUp(self):
        workspace = TemporaryDirectory()
        self.addCleanup(workspace.cleanup)
        self.root = Path(workspace.name)
        self.now = 1000
        self.store = Store(self.root / "pilot.sqlite3", clock=lambda: self.now)
        self.deposit_two = "0x" + "cd" * 20
        self.store.import_deposits("ethereum-sepolia", [RECIPIENT, self.deposit_two])
        self.store.import_deposits("bsc-testnet", ["0x" + "99" * 20])
        self.offers = {
            "ethereum-sepolia": Offer("ethereum-sepolia", "evm", "ETH", 125, "USD", 250, "test", 3000),
            "bsc-testnet": Offer("bsc-testnet", "evm", "BNB", 125, "USD", 250, "test", 3000),
            "solana-devnet": Offer("solana-devnet", "solana", "SOL", 125, "USD", 250, "test", 3000,
                                  recipient=base58_encode(b"s" * 32)),
        }
        self.service = CheckoutService(self.store, self.root, lambda: self.offers)

    def paid_order(self, network="ethereum-sepolia", *, count=1, key=None):
        first = self.store.create_checkout(ALICE, key or f"order-{network}", self.offers[network], [LINE] * count)
        invoice = first["invoice"]
        tx_id = SOL_INBOUND_TX if network == "solana-devnet" else TX
        self.assertTrue(self.store.settle(first["checkout_id"], Evidence(
            network, tx_id, int(invoice["amount_atomic"]), invoice["recipient"], invoice["reference"], BLOCK, self.now,
        )))
        return first

    def evm_review(self, network="ethereum-sepolia"):
        job_id = self.paid_order(network)["jobs"][0]["id"]
        self.store.cancel(ALICE, job_id)
        return job_id, self.store.approve_refund(job_id, TREASURY, CUSTOMER)

    def test_read_only_refunds_confirm_with_exact_allocation_on_all_three_rails(self):
        for network, chain in (("ethereum-sepolia", 11155111), ("bsc-testnet", 97), ("solana-devnet", None)):
            with self.subTest(network=network):
                order = self.paid_order(network, count=2)
                first, second = [job["id"] for job in order["jobs"]]
                self.store.cancel(ALICE, second)
                self.store.cancel(ALICE, second)
                status = self.service.checkout(StudioPrincipal(ALICE), order["checkout_id"])
                self.assertNotIn("refund", status["jobs"][0])
                self.assertEqual(status["jobs"][1]["refund"], {
                    "status": "review", "amount_atomic": "125", "reason": "canceled_before_claim",
                })
                with self.assertRaises(CheckoutError) as failure:
                    self.service.job(StudioPrincipal(BOB), second)
                self.assertEqual(failure.exception.status, 404)
                with self.assertRaises(Conflict):
                    self.store.submit_refund_proof(second, REFUND_TX if chain else SOL_REFUND_TX)
                addresses = (TREASURY, CUSTOMER) if chain else (SOL_TREASURY, SOL_CUSTOMER)
                review = self.store.approve_refund(second, *addresses)
                self.assertEqual(self.store.approve_refund(second, *addresses), review)
                with self.assertRaises(Conflict):
                    self.store.approve_refund(second, *addresses[::-1])
                tx_id = REFUND_TX if chain else SOL_REFUND_TX
                rail = evm_fixture(review, tx_id, chain) if chain else solana_fixture(review)
                first_attempt = self.store.submit_refund_proof(second, tx_id)
                self.assertEqual(self.store.submit_refund_proof(second, tx_id), first_attempt)
                self.assertEqual(self.service.job(StudioPrincipal(ALICE), second)["refund"]["status"], "submitted")
                self.now += 3
                self.assertTrue(verify_refund(self.store, first_attempt, {network: rail}))
                self.assertFalse(verify_refund(self.store, first_attempt, {network: rail}))
                record = self.service.job(StudioPrincipal(ALICE), second)["refund"]
                self.assertEqual(record["status"], "confirmed")
                self.assertEqual(record["transaction_id"], tx_id)
                self.assertEqual(record["amount_atomic"], "125")
                self.assertNotIn("recipient", record)
                self.assertNotIn("sender", record)
                self.assertEqual(self.store.job(ALICE, first)["state"], "queued")
                self.assertEqual(self.store.refunds_to_review(), [])
                self.now = 1000

    def test_wrong_chain_waits_and_reconciliation_retries_after_restart(self):
        job_id, review = self.evm_review()
        attempt = self.store.submit_refund_proof(job_id, REFUND_TX)
        wrong_network = evm_fixture(review, REFUND_TX, 11155111, returned_chain=97)
        self.assertFalse(verify_refund(self.store, attempt, {review["network"]: wrong_network}))
        self.assertEqual(self.store.refund(job_id)["status"], "submitted")
        self.assertEqual(self.store.pending_refunds(), [])
        with self.assertRaises(Conflict):
            self.store.submit_refund_proof(job_id, SECOND_REFUND_TX)
        self.now += 31
        self.store = Store(self.store.path, clock=lambda: self.now)
        pending = evm_fixture(review, REFUND_TX, 11155111, finalized=False)
        self.assertEqual(reconcile_refunds(self.store, {review["network"]: pending}), 0)
        self.assertEqual(self.store.refund(job_id)["status"], "submitted")
        self.now += 31
        confirmed = evm_fixture(review, REFUND_TX, 11155111)
        self.assertEqual(reconcile_refunds(self.store, {review["network"]: confirmed}), 1)
        self.assertEqual(reconcile_refunds(self.store, {review["network"]: confirmed}), 0)

    def test_bad_finalized_proof_is_retained_and_a_replacement_can_be_submitted(self):
        job_id, review = self.evm_review()
        for stamp, source, value in [(999, None, None), (1001, RECIPIENT, None), (1001, None, 123)]:
            with self.subTest(stamp=stamp, source=source, value=value):
                rail = evm_fixture(review, REFUND_TX, 11155111, timestamp=stamp, sender=source, amount=value)
                with self.assertRaises(InvalidProof):
                    rail.verify_refund(review, REFUND_TX)
        attempt = self.store.submit_refund_proof(job_id, REFUND_TX)
        wrong_sender = evm_fixture(review, REFUND_TX, 11155111, sender=RECIPIENT)
        self.assertFalse(verify_refund(self.store, attempt, {review["network"]: wrong_sender}))
        status = self.service.job(StudioPrincipal(ALICE), job_id)["refund"]
        self.assertEqual(status["status"], "needs_review")
        self.assertNotIn("transaction_id", status)
        replacement = self.store.submit_refund_proof(job_id, SECOND_REFUND_TX)
        with self.store.transaction() as db:
            old = db.execute("SELECT state FROM refund_attempts WHERE job=? AND tx_id=?", (job_id, REFUND_TX)).fetchone()
        self.assertEqual(old["state"], "rejected")
        self.assertEqual(replacement["status"], "submitted")

    def test_correction_preserves_the_pending_reference_until_the_replacement_is_verified(self):
        job_id, review = self.evm_review()
        submitted = self.store.submit_refund_proof(job_id, REFUND_TX)
        not_ready = evm_fixture(review, SECOND_REFUND_TX, 11155111, finalized=False)
        with self.assertRaises(Unavailable):
            verify_replacement(self.store, submitted, {review["network"]: not_ready}, REFUND_TX, SECOND_REFUND_TX)
        self.assertEqual(self.store.refund(job_id), submitted)

        ready = evm_fixture(review, SECOND_REFUND_TX, 11155111)
        self.assertTrue(verify_replacement(
            self.store, submitted, {review["network"]: ready}, REFUND_TX, SECOND_REFUND_TX,
        ))
        confirmed = self.store.refund(job_id)
        self.assertEqual(confirmed["tx_id"], SECOND_REFUND_TX)
        self.assertFalse(verify_replacement(self.store, confirmed, {}, REFUND_TX, SECOND_REFUND_TX))
        with self.store.transaction() as db:
            old = db.execute("SELECT state FROM refund_attempts WHERE job=? AND tx_id=?", (job_id, REFUND_TX)).fetchone()
        self.assertEqual(old["state"], "superseded")

    def test_one_finalized_transfer_cannot_refund_two_jobs_or_settle_an_invoice(self):
        order = self.paid_order(count=2)
        attempts = []
        for job in order["jobs"]:
            self.store.cancel(ALICE, job["id"])
            self.store.approve_refund(job["id"], TREASURY, self.deposit_two)
            attempts.append(self.store.submit_refund_proof(job["id"], REFUND_TX))
        rail = evm_fixture(attempts[0], REFUND_TX, 11155111)
        with ThreadPoolExecutor(max_workers=2) as workers:
            results = list(workers.map(lambda item: verify_refund(self.store, item, {"ethereum-sepolia": rail}), attempts))
        self.assertEqual(sorted(results), [False, True])
        self.assertEqual({self.store.refund(row["job"])["status"] for row in attempts}, {"confirmed", "rejected"})

        inbound = self.store.create_checkout(ALICE, "later-inbound", self.offers["ethereum-sepolia"], [LINE])
        self.assertEqual(inbound["invoice"]["recipient"], self.deposit_two)
        with self.assertRaisesRegex(Conflict, "recorded as a refund"):
            self.store.settle(inbound["checkout_id"], Evidence(
                "ethereum-sepolia", REFUND_TX, 125, self.deposit_two, None, BLOCK, 1001,
            ))

    def test_failed_line_review_excludes_retry_and_other_files_remain_available(self):
        order = self.paid_order(count=2)
        good, bad = [job["id"] for job in order["jobs"]]
        claim = self.store.claim()
        self.assertEqual(claim.job_id, good)
        payload = b"fixture model"
        relative = Path(good) / "attempt-1" / "published" / "avatar.vrm"
        model = self.root / relative
        model.parent.mkdir(parents=True)
        model.write_bytes(payload)
        self.assertTrue(self.store.finish(claim, [{
            "id": "vrm", "kind": "vrm", "filename": model.name, "bytes": len(payload),
            "sha256": hashlib.sha256(payload).hexdigest(), "path": relative.as_posix(),
        }]))
        for attempt in range(1, ATTEMPT_LIMIT + 1):
            claim = self.store.claim()
            self.assertEqual(claim.job_id, bad)
            if attempt < ATTEMPT_LIMIT:
                self.assertTrue(self.store.finish(claim, None, "render_failure"))
                self.store.retry(bad)
            else:
                self.now += 65
                self.assertIsNone(self.store.claim())
        self.assertEqual(self.store.refund(bad)["reason"], "service_failure")
        with self.service.artifact(StudioPrincipal(ALICE), good, "vrm") as artifact:
            self.assertEqual(artifact.stream.read(), payload)
        with self.assertRaises(Conflict):
            self.store.retry(bad)

        earlier = self.paid_order("bsc-testnet")["jobs"][0]["id"]
        claim = self.store.claim()
        self.assertTrue(self.store.finish(claim, None, "render_failure"))
        self.assertEqual(self.store.open_refund_review(earlier)["reason"], "service_failure")
        with self.assertRaises(Conflict):
            self.store.retry(earlier)

    def test_solana_refund_requires_signed_sender_and_writable_recipient(self):
        job_id = self.paid_order("solana-devnet")["jobs"][0]["id"]
        self.store.cancel(ALICE, job_id)
        review = self.store.approve_refund(job_id, SOL_TREASURY, SOL_CUSTOMER)
        for adapter in (solana_fixture(review, source=base58_encode(b"q" * 32)),
                        solana_fixture(review, writable=False)):
            with self.assertRaises(InvalidProof):
                adapter.verify_refund(review, SOL_REFUND_TX)

    def test_exhausted_paid_jobs_in_an_existing_database_are_backfilled(self):
        order = self.paid_order()
        job_id = order["jobs"][0]["id"]
        with self.store.transaction(write=True) as db:
            db.execute("UPDATE jobs SET state='needs_attention',fence=? WHERE id=?", (ATTEMPT_LIMIT, job_id))
        self.store = Store(self.store.path, clock=lambda: self.now)
        self.assertEqual(self.store.refund(job_id)["status"], "review")


if __name__ == "__main__":
    unittest.main()
