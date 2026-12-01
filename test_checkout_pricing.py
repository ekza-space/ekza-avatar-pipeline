from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from avatar_service.pricing import RateSnapshot
from avatar_service.rails import base58_encode
from avatar_service.store import CapacityExceeded, Offer, Store
from test_paid_service import LINE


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

    def test_native_precision_and_invalid_rate_format(self):
        rate = RateSnapshot("fixture", "0.001", 1000)
        self.assertEqual(rate.allocations(15, 1, 18), [150_000_000_000_000_000_000])
        for value in ("0", "1e9", "1.2.3", 3.5):
            with self.subTest(value=value), self.assertRaises(ValueError):
                RateSnapshot("fixture", value, 1000)


if __name__ == "__main__":
    unittest.main()
