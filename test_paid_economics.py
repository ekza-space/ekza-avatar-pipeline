import json
from datetime import date
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from avatar_service.backup import DATABASE
from avatar_service.economics import COSTS, paid_economics
from avatar_service.pricing import RateSnapshot
from avatar_service.rails import Evidence
from avatar_service.store import InferencePlan, Offer, Store
from avatar_service.uploads import stage_upload
from test_inference_receipts import SKETCH, fixture_receipt
from test_paid_service import BLOCK, LINE
from test_refunds import CUSTOMER, REFUND_TX, TREASURY


NETWORK = "ethereum-sepolia"
DAY = date(2026, 12, 1)
MIDNIGHT = (DAY - date(1970, 1, 1)).days * 86_400


class PaidEconomicsTests(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.now = MIDNIGHT
        self.store = Store(self.root / DATABASE, clock=lambda: self.now)
        self.sequence = 0

    def checkout(self, lines, *, currency="USD", fiat_decimals=None, settle=True, payment_delta=0):
        self.sequence += 1
        address = f"0x{self.sequence:040x}"
        self.store.import_deposits(NETWORK, [address])
        rate = None if fiat_decimals is None else RateSnapshot("fixture", "3", self.now, fiat_decimals)
        offer = Offer(NETWORK, "evm", "ETH", None if rate else 100, currency, 250, "fixture",
                      self.now + 4000, rate=rate)
        order = self.store.create_checkout("buyer", f"report-order-{self.sequence}", offer, lines)
        if settle:
            tx = f"0x{self.sequence:064x}"
            amount = int(order["invoice"]["amount_atomic"]) + payment_delta
            self.store.add_proof("buyer", order["checkout_id"], tx)
            self.assertEqual(self.store.settle(
                order["checkout_id"], Evidence(NETWORK, tx, amount, address, None, BLOCK, self.now),
                review_mismatch=True,
            ), payment_delta == 0)
        return order

    def report(self, costs=None):
        file = None
        if costs is not None:
            file = self.root / "costs.json"
            file.write_text(json.dumps(costs), encoding="utf-8")
        return paid_economics(self.store.path, "pilot", DAY, DAY, costs_file=file)

    def test_cohort_links_settlements_deliveries_and_refunds_without_guessing_unknown_costs(self):
        upload = stage_upload(self.store, self.root, "buyer", BytesIO(SKETCH))
        sketch = {"input_id": upload["input_id"], "class": "warrior", "author": "Pilot fixture"}
        order = self.checkout([sketch, LINE, LINE])
        first, refunded, pending = [job["id"] for job in order["jobs"]]
        self.now += 5
        claim = self.store.claim(inference=InferencePlan("openai", "fixture", lambda _: False))
        self.assertEqual(claim.job_id, first)
        self.store.record_inference_receipt(first, claim.fence, fixture_receipt())
        self.now += 20
        self.assertTrue(self.store.finish(claim, [{"kind": "vrm"}]))
        self.store.cancel("buyer", refunded)
        self.store.cancel("buyer", pending)
        self.store.approve_refund(refunded, TREASURY, CUSTOMER)
        self.store.submit_refund_proof(refunded, REFUND_TX)
        self.assertTrue(self.store.confirm_refund(refunded, Evidence(
            NETWORK, REFUND_TX, 100, CUSTOMER, None, BLOCK, self.now, TREASURY,
        )))
        self.checkout([LINE], fiat_decimals=3)
        self.checkout([LINE], currency="CNY")
        self.checkout([LINE], payment_delta=-1)
        self.checkout([LINE], settle=False)
        self.now = MIDNIGHT + 86_400
        self.checkout([LINE], currency="EUR")
        self.checkout([LINE], payment_delta=-1)

        costs = [{"network": NETWORK, "currency": "USD", "fiat_decimals": 2,
                  "costs_minor": dict(zip(COSTS, (12, 18, 0, 25, 30)))}]
        result = self.report(costs)
        cny, usd, usd_thousandths = result["cohorts"]
        self.assertEqual((cny["currency"], cny["paid_lines"], usd_thousandths["fiat_decimals"]), ("CNY", 1, 3))
        self.assertEqual((usd["settled_invoices"], usd["paid_lines"], usd["delivered_lines"]), (1, 3, 1))
        self.assertEqual((usd["gross_invoice_minor"], usd["net_after_confirmed_refunds_minor"]), (750, 500))
        self.assertEqual((usd["confirmed_refunds_minor"], usd["pending_refunds_minor"]), (250, 250))
        self.assertEqual((usd["confirmed_refund_lines"], usd["pending_refund_lines"]), (1, 1))
        self.assertEqual(usd["confirmed_refund_rate_bps"], 3333)
        self.assertEqual((usd["total_cost_minor"], usd["cost_per_delivered_line_minor"]), (85, 85))
        self.assertEqual((usd["contribution_minor"], usd["contribution_margin_bps"]), (415, 8300))
        self.assertEqual(usd["delivery"], {
            "samples": 1, "successful_claim_seconds": 20,
            "claim_to_ready": {"median_seconds": 20, "p95_seconds": 20},
            "paid_to_ready": {"median_seconds": 25, "p95_seconds": 25},
        })
        self.assertEqual(usd["inference"]["input_tokens"], 12)
        self.assertEqual(usd["inference"]["metered_dispatches"], 1)
        self.assertIsNone(usd_thousandths["total_cost_minor"])
        self.assertEqual(result["payment_review_events"], [
            {"network": NETWORK, "reason": "short_payment", "observed": 1, "still_open": 1},
        ])

    def test_unknown_costs_neither_estimate_margin_nor_silently_match_the_wrong_currency(self):
        self.checkout([LINE])
        row = {"network": NETWORK, "currency": "USD", "fiat_decimals": 2, "costs_minor": {"render": 0}}
        cohort = self.report([row])["cohorts"][0]
        self.assertIn("inference", cohort["missing_costs"])
        self.assertNotIn("render", cohort["missing_costs"])
        self.assertIsNone(cohort["contribution_minor"])
        self.assertIsNone(cohort["cost_per_delivered_line_minor"])
        with self.assertRaisesRegex(ValueError, "no paid lines"):
            self.report([{**row, "currency": "EUR"}])
        with self.assertRaisesRegex(ValueError, "nonnegative integer"):
            self.report([{**row, "costs_minor": {"render": True}}])
        with self.assertRaisesRegex(ValueError, "different payment environment"):
            paid_economics(self.store.path, "mainnet", DAY, DAY)


if __name__ == "__main__":
    unittest.main()
