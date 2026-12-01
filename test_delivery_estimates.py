from io import BytesIO
from pathlib import Path
import struct
from tempfile import TemporaryDirectory
import unittest

from avatar_service.delivery import WORKER_RECENT_SECONDS
from avatar_service.rails import Evidence, base58_encode
from avatar_service.store import InferencePlan, Offer, SECONDS_PER_DAY, Store
from avatar_service.uploads import stage_upload
from test_paid_service import BLOCK, LINE


NETWORK = "solana-devnet"
RECIPIENT = base58_encode(b"r" * 32)
SKETCH = b"\x89PNG\r\n\x1a\n\0\0\0\rIHDR" + struct.pack(">II", 16, 16) + b"0" * 9
VRM = [{"kind": "vrm"}]
PLAN = InferencePlan("compatible", "local-fixture", lambda _job: False)


class DeliveryTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.now = 1_700_000_000
        self.store = Store(self.root / "orders.sqlite3", clock=lambda: self.now)
        self.number = 0

    def sketch(self, owner):
        upload = stage_upload(self.store, self.root, owner, BytesIO(SKETCH))
        return {"input_id": upload["input_id"], "class": "warrior", "author": "Test sketch"}

    def pay(self, owner, lines):
        self.number += 1
        offer = Offer(NETWORK, "solana", "SOL", 100, "USD", 250, "fixture", self.now + 4000, RECIPIENT)
        order = self.store.create_checkout(owner, f"delivery-fixture-{self.number}", offer, lines)
        invoice = order["invoice"]
        tx_id = base58_encode(bytes([self.number]) * 64)
        self.assertTrue(self.store.settle(order["checkout_id"], Evidence(
            NETWORK, tx_id, int(invoice["amount_atomic"]), RECIPIENT, invoice["reference"], BLOCK, self.now,
        )))
        return order["checkout_id"]

    def seed(self, durations, *, use_sketch=False):
        owner = "historical"
        line = self.sketch(owner) if use_sketch else LINE
        self.pay(owner, [line] * len(durations))
        for duration in durations:
            claim = self.store.claim(lease_seconds=400, inference=PLAN)
            self.now += duration
            self.assertTrue(self.store.finish(claim, VRM))
        self.assertIsNone(self.store.claim(inference=PLAN), "refresh idle worker presence")

    def estimate(self, owner, order, ordinal=0):
        return self.store.checkout(owner, order)["jobs"][ordinal].get("delivery_estimate")

    def test_estimates_follow_account_rotation_and_account_for_the_active_render(self):
        self.seed([30, 45, 60, 70, 90])
        earlier = self.pay("alice", [LINE, LINE])
        self.now += 1
        later = self.pay("bob", [LINE])
        self.assertEqual(self.estimate("alice", earlier), {"ready_min_seconds": 60, "ready_max_seconds": 90})
        self.assertEqual(self.estimate("bob", later), {"ready_min_seconds": 120, "ready_max_seconds": 180})
        self.assertEqual(self.estimate("alice", earlier, 1), {"ready_min_seconds": 180, "ready_max_seconds": 270})
        self.assertNotIn("delivery_estimate", self.store.list_checkouts("alice")[0]["jobs"][0])

        running = self.store.claim(lease_seconds=400, inference=PLAN)
        self.assertEqual(running.job_id, self.store.checkout("alice", earlier)["jobs"][0]["id"])
        self.now += 25
        self.assertEqual(self.estimate("bob", later), {"ready_min_seconds": 95, "ready_max_seconds": 155})
        self.now += 70
        self.assertIsNone(self.estimate("bob", later), "an overrun does not become a zero-second remaining estimate")
        self.assertTrue(self.store.finish(running, VRM))
        next_job = self.store.claim(inference=PLAN)
        self.assertEqual(next_job.job_id, self.store.checkout("bob", later)["jobs"][0]["id"])

    def test_omits_estimates_when_unmeasured_paused_or_worker_offline(self):
        self.seed([30, 45, 60, 70])
        order = self.pay("alice", [LINE])
        self.assertIsNone(self.estimate("alice", order))
        self.assertEqual(self.store.delivery_status()["modes"]["recipe"]["samples"], 4)
        claim = self.store.claim(lease_seconds=300, inference=PLAN)
        self.now += 60
        self.assertTrue(self.store.finish(claim, VRM))
        self.assertIsNone(self.store.claim(inference=PLAN))
        order = self.pay("bob", [LINE])
        self.assertIsNotNone(self.estimate("bob", order))
        self.store.set_operating_controls(renderer_paused=True)
        self.assertIsNone(self.estimate("bob", order))
        self.assertEqual(self.store.checkout("bob", order)["jobs"][0]["wait_reason"], "renderer_paused")
        self.store.set_operating_controls(renderer_paused=False)
        self.now += WORKER_RECENT_SECONDS + 1
        self.assertIsNone(self.estimate("bob", order))

    def test_projected_inference_usage_skips_blocked_sketches_and_keeps_recipes_eligible(self):
        self.seed([30, 30, 30, 30, 30])
        self.seed([60, 60, 60, 60, 60], use_sketch=True)
        self.now = (self.now // SECONDS_PER_DAY + 1) * SECONDS_PER_DAY
        self.store.set_operating_controls(daily_limit_micros=200, per_call_micros=100)
        self.assertIsNone(self.store.claim(inference=PLAN))
        early = self.pay("alice", [self.sketch("alice")])
        self.now += 1
        later = self.pay("bob", [self.sketch("bob"), LINE])
        self.store.set_operating_controls(daily_limit_micros=100, per_call_micros=100)
        self.assertEqual(self.estimate("alice", early), {"ready_min_seconds": 60, "ready_max_seconds": 60})
        self.assertIsNone(self.estimate("bob", later))
        self.assertEqual(self.estimate("bob", later, 1), {"ready_min_seconds": 90, "ready_max_seconds": 90})
        claim = self.store.claim(lease_seconds=300, inference=PLAN)
        self.assertTrue(claim.inference_reserved)
        self.now += 60
        self.assertTrue(self.store.finish(claim, VRM))
        self.assertEqual(self.store.claim(inference=PLAN).job_id, self.store.checkout("bob", later)["jobs"][1]["id"])

    def test_reports_verified_processing_and_paid_wall_time_separately(self):
        self.seed([30, 45, 60, 70, 90])
        status = self.store.delivery_status()
        self.assertEqual(status["modes"]["recipe"]["claim_to_ready"], {"median_seconds": 60, "p95_seconds": 90})
        self.assertEqual(status["modes"]["recipe"]["paid_to_ready"], {"median_seconds": 135, "p95_seconds": 295})
        self.assertEqual(status["modes"]["sketch"]["samples"], 0)
        self.pay("alice", [LINE])
        failed = self.store.claim(inference=PLAN)
        self.now += 10
        self.assertTrue(self.store.finish(failed, None, "render_failed"))
        self.assertEqual(self.store.delivery_status(), status)


if __name__ == "__main__":
    unittest.main()
