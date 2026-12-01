from dataclasses import replace
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from avatar_service.__main__ import load_config
from avatar_service.checkout import SKU, CheckoutError, CheckoutService
from avatar_service.pricing import RateSnapshot
from avatar_service.rails import base58_encode
from avatar_service.store import CapacityExceeded, Offer, Store
from avatar_service.studio_auth import StudioPrincipal
from test_paid_service import LINE, RECIPIENT


class CheckoutPricingTests(unittest.TestCase):
    def test_batch_rounds_once_and_preserves_rates_across_replays(self):
        with TemporaryDirectory() as scratch:
            now = 1000
            store = Store(Path(scratch) / "orders.sqlite3", clock=lambda: now)
            offer = Offer(
                "solana-devnet", "solana", "SOL", None, "USD", 1, "retail-v1",
                valid_until=10_000, recipient=base58_encode(b"r" * 32),
                rate=RateSnapshot("fixture-rate", "3.00", now),
            )
            lines = [LINE, LINE]
            quote = store.create_checkout("alice", "first-checkout", offer, lines)
            self.assertEqual(quote["invoice"]["amount_atomic"], "6666667")
            self.assertEqual([job["atomic_amount"] for job in quote["jobs"]], ["3333334", "3333333"])
            self.assertEqual(quote["invoice"]["rate"]["fiat_per_coin"], "3.00")

            now += 181
            with self.assertRaisesRegex(CapacityExceeded, "stale"):
                store.create_checkout("alice", "second-checkout", offer, lines)
            refreshed = replace(offer, rate=RateSnapshot("fixture-rate", "2.00", now))
            self.assertEqual(store.create_checkout("alice", "first-checkout", refreshed, lines), quote)
            new = store.create_checkout("alice", "second-checkout", refreshed, lines)
            self.assertEqual(new["invoice"]["amount_atomic"], "10000000")

    def test_native_minimum_uses_the_rounded_quote_and_leaves_issued_orders_alone(self):
        with TemporaryDirectory() as scratch:
            root = Path(scratch)
            now = 1000
            network = "solana-devnet"
            store = Store(root / "orders.sqlite3", clock=lambda: now)
            offer = Offer(network, "solana", "SOL", None, "USD", 1, "retail-1", now + 4000,
                          recipient=base58_encode(b"r" * 32), rate=RateSnapshot("fixture", "3", now),
                          minimum_atomic=6666667)
            offers = {network: offer}
            service = CheckoutService(store, root, lambda: offers)
            actor = StudioPrincipal("62acebee-f2e1-43d0-b7dc-95c2b4003735")
            body = {"sku": SKU, "rail": network, "lines": [LINE]}
            self.assertEqual(service.catalog()["rails"][0]["minimum_lines"], 2)
            with self.assertRaises(CheckoutError) as denied:
                service.create(actor, "below-minimum", body)
            self.assertEqual((denied.exception.status, denied.exception.code), (422, "payment_below_minimum"))
            self.assertEqual(service.list_checkouts(actor)["items"], [])

            body["lines"] = [LINE, LINE]
            order = service.create(actor, "exact-minimum", body)
            self.assertEqual(order["invoice"]["amount_atomic"], "6666667")
            offers[network] = replace(offer, minimum_atomic=10**9)
            self.assertEqual(service.catalog()["rails"], [])
            self.assertEqual(service.create(actor, "exact-minimum", body), order)
            with self.assertRaises(CheckoutError) as denied:
                service.create(actor, "raised-minimum", body)
            self.assertEqual(denied.exception.code, "payment_below_minimum")

    def test_configured_fixed_floor_rejects_before_reserving_a_deposit(self):
        with TemporaryDirectory() as scratch:
            root = Path(scratch)
            network = "ethereum-sepolia"
            store = Store(root / "orders.sqlite3", clock=lambda: 1000)
            store.import_deposits(network, [RECIPIENT])
            config = root / "rails.json"
            row = {"rpc_url": "https://rpc.example", "unit_atomic": 100, "currency": "USD",
                   "unit_minor": 1, "revision": "retail-1", "quote_valid_until": 5000}
            config.write_text(json.dumps({network: {**row, "minimum_atomic": 201}}))
            offers, _ = load_config(config, store)
            service = CheckoutService(store, root, lambda: offers)
            actor = StudioPrincipal("62acebee-f2e1-43d0-b7dc-95c2b4003735")
            body = {"sku": SKU, "rail": network, "lines": [LINE, LINE]}
            self.assertEqual(service.catalog()["rails"][0]["minimum_lines"], 3)
            with self.assertRaises(CheckoutError):
                service.create(actor, "too-few-characters", body)
            with store.transaction() as db:
                self.assertIsNone(db.execute("SELECT invoice FROM deposits").fetchone()[0])
                self.assertEqual(db.execute("SELECT COUNT(*) FROM jobs").fetchone()[0], 0)
            body["lines"] = [LINE] * 3
            self.assertEqual(service.create(actor, "enough-characters", body)["invoice"]["recipient"], RECIPIENT)
            for invalid in (0, True, -2, "200", 10**30):
                config.write_text(json.dumps({network: {**row, "minimum_atomic": invalid}}))
                with self.subTest(invalid=invalid), self.assertRaisesRegex(ValueError, "minimum native"):
                    load_config(config, store)

    def test_native_precision_and_invalid_rate_format(self):
        rate = RateSnapshot("fixture", "0.001", 1000)
        self.assertEqual(rate.allocations(15, 1, 18), [150_000_000_000_000_000_000])
        for value in ("0", "1e9", "1.2.3", 3.5):
            with self.subTest(value=value), self.assertRaises(ValueError):
                RateSnapshot("fixture", value, 1000)


if __name__ == "__main__":
    unittest.main()
