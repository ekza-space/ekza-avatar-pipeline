from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import struct
from tempfile import TemporaryDirectory
from threading import Barrier
import unittest

from avatar_service.checkout import CheckoutError, CheckoutService
from avatar_service.rails import EvmRail, SolanaRail, base58_encode, reconcile
from avatar_service.store import Conflict, Offer, Store
from avatar_service.studio_auth import StudioPrincipal
from test_paid_service import BLOCK, LINE, RECIPIENT, TX
from test_studio_checkout import ALICE, BOB


ETH = "ethereum-sepolia"
SOL = "solana-devnet"


class PaymentReviewTests(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.now = 1000
        self.store = Store(self.root / "orders.sqlite3", clock=lambda: self.now)
        self.offers = {
            ETH: Offer(ETH, "evm", "ETH", 100, "USD", 250, "test-price", 5000),
            SOL: Offer(SOL, "solana", "SOL", 100, "USD", 250, "test-price", 5000, base58_encode(b"r" * 32)),
        }
        self.store.import_deposits(ETH, [RECIPIENT])
        self.service = CheckoutService(self.store, self.root, lambda: self.offers)
        self.actor = StudioPrincipal(ALICE)
        self.txs = {}

    def order(self, network=ETH):
        return self.service.create(self.actor, "test-review-checkout", {
            "sku": "rigged-avatar-v1", "rail": network, "lines": [LINE],
        })

    def submit_evm(self, invoice, tx, amount, stamp, *, destination=RECIPIENT):
        self.service.proof(self.actor, invoice, {"tx_id": tx})
        height = hex(len(self.txs) + 10)
        self.txs[tx] = (height, stamp, amount, destination)
        return EvmRail(ETH, 11155111, self.evm_rpc)

    def evm_rpc(self, method, params):
        if method == "eth_chainId":
            return "0xaa36a7"
        if method == "eth_getBlockByNumber":
            if params[0] == "finalized":
                return {"number": "0x100"}
            timestamp = next(stamp for height, stamp, _, _ in self.txs.values() if height == params[0])
            return {"number": params[0], "hash": BLOCK, "timestamp": hex(timestamp)}
        tx_id = params[0]
        height, _, amount, destination = self.txs[tx_id]
        common = {"blockNumber": height, "blockHash": BLOCK, "to": destination}
        if method == "eth_getTransactionByHash":
            return {**common, "hash": tx_id, "input": "0x", "value": hex(amount)}
        return {**common, "transactionHash": tx_id, "status": "0x1"}

    def test_split_short_and_excess_transfers_are_durable_and_cannot_queue_work(self):
        order = self.order()
        invoice = order["checkout_id"]
        self.now = 1030
        self.submit_evm(invoice, "0x" + "33" * 32, 70, 1010)
        self.submit_evm(invoice, "0x" + "44" * 32, 30, 1015)
        rails = {ETH: self.submit_evm(invoice, TX, 120, 1020)}
        self.assertTrue(self.service.checkout(self.actor, invoice)["invoice"]["proof_pending"])
        self.assertEqual(reconcile(self.store, rails), 0)
        self.assertEqual(reconcile(self.store, rails), 0)
        self.assertIsNone(self.store.claim())
        reopened = Store(self.store.path, clock=lambda: self.now)
        checks = reopened.payment_reviews(invoice)
        self.assertEqual([(item["reason"], item["amount"]) for item in checks], [
            ("short_payment", "70"), ("short_payment", "30"), ("excess_payment", "120"),
        ])
        self.assertEqual(checks[-1]["evidence"]["block"], BLOCK)
        self.assertEqual(checks[-1]["evidence"]["included_at"], 1020)
        self.assertEqual(checks[-1]["invoice_amount"], "100")
        public = self.service.checkout(self.actor, invoice)["invoice"]
        self.assertFalse(public["proof_pending"])
        self.assertEqual(public["payment_reviews"][0], {
            "reason": "excess_payment", "transaction_id": TX, "amount_atomic": "120", "status": "open",
        })
        with self.assertRaises(CheckoutError) as failure:
            self.service.checkout(StudioPrincipal(BOB), invoice)
        self.assertEqual(failure.exception.status, 404)
        reopened.resolve_payment_review(invoice, TX, "Treasury investigation completed")
        reopened.resolve_payment_review(invoice, TX, "Treasury investigation completed")
        self.assertEqual(len(reopened.payment_reviews()), 2)
        public = self.service.checkout(self.actor, invoice)["invoice"]["payment_reviews"]
        self.assertEqual(next(review for review in public if review["transaction_id"] == TX)["status"], "resolved")
        self.assertTrue(all("resolution" not in item for item in public))
        with self.assertRaises(Conflict):
            reopened.resolve_payment_review(invoice, TX, "Rewrite the resolution")

    def test_late_transfer_and_additional_payment_do_not_affect_a_timely_settlement(self):
        order = self.order()
        invoice = order["checkout_id"]
        self.now = 2600
        self.submit_evm(invoice, "0x" + "aa" * 32, 100, 2500)
        rails = {ETH: EvmRail(ETH, 11155111, self.evm_rpc)}
        self.assertEqual(reconcile(self.store, rails), 0)
        self.assertEqual(self.service.checkout(self.actor, invoice)["invoice"]["state"], "expired")
        self.assertEqual(self.store.payment_reviews(invoice)[0]["reason"], "late_payment")
        self.assertIsNone(self.store.claim())
        self.submit_evm(invoice, TX, 100, 1020)
        self.assertEqual(reconcile(self.store, rails), 1)
        self.submit_evm(invoice, "0x" + "ee" * 32, 100, 1025)
        self.assertEqual(reconcile(self.store, rails), 0)
        self.assertEqual(self.service.checkout(self.actor, invoice)["invoice"]["state"], "settled")
        self.assertEqual(self.store.payment_reviews(invoice)[1]["reason"], "additional_payment")
        self.assertEqual(self.store.claim().job_id, order["jobs"][0]["id"])
        self.assertIsNone(self.store.claim())

    def test_wrong_recipient_is_unmatched_and_legacy_proof_can_be_rechecked(self):
        invoice = self.order()["checkout_id"]
        self.now = 1030
        rails = {ETH: self.submit_evm(invoice, TX, 80, 1020, destination="0x" + "99" * 20)}
        self.assertEqual(reconcile(self.store, rails), 0)
        public = self.service.checkout(self.actor, invoice)["invoice"]
        self.assertTrue(public["proof_unmatched"])
        self.assertEqual(public["payment_reviews"], [])
        self.assertEqual(self.store.payment_reviews(), [])
        self.store.recheck_payment_proof(invoice, TX)
        self.txs[TX] = ("0xa", 1020, 80, RECIPIENT)
        self.assertEqual(reconcile(self.store, rails), 0)
        self.assertEqual(self.store.payment_reviews(invoice)[0]["reason"], "short_payment")
        with self.assertRaises(Conflict):
            self.store.recheck_payment_proof(invoice, TX)

    def test_concurrent_finalized_solana_observation_creates_one_review(self):
        order = self.order(SOL)
        invoice = order["invoice"]
        tx_id = base58_encode(b"t" * 64)
        self.service.proof(self.actor, invoice["id"], {"tx_id": tx_id})
        self.now = 1050
        self.start = Barrier(2)

        def rpc(method, params):
            if method == "getGenesisHash":
                return "devnet-fixture"
            if method == "getSignaturesForAddress":
                return []
            self.start.wait(timeout=5)
            return {
                "slot": 120, "blockTime": 1020, "meta": {"err": None}, "version": "legacy",
                "transaction": {"signatures": [tx_id], "message": {
                    "accountKeys": [base58_encode(b"p" * 32), invoice["recipient"], invoice["reference"], "1" * 32],
                    "header": {"numRequiredSignatures": 1, "numReadonlyUnsignedAccounts": 2},
                    "instructions": [{
                        "programIdIndex": 3, "accounts": [0, 1, 2],
                        "data": base58_encode(struct.pack("<IQ", 2, 110)),
                    }],
                }},
            }

        rails = {SOL: SolanaRail(SOL, "devnet-fixture", rpc)}
        with ThreadPoolExecutor(max_workers=2) as workers:
            self.assertEqual(list(workers.map(lambda _: reconcile(self.store, rails), range(2))), [0, 0])
        reviews = self.store.payment_reviews()
        self.assertEqual([(review["reason"], review["amount"]) for review in reviews], [("excess_payment", "110")])
        self.assertEqual(reviews[0]["evidence"]["reference"], invoice["reference"])
        self.assertIsNone(self.store.claim())


if __name__ == "__main__":
    unittest.main()
