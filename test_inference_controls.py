from concurrent.futures import ThreadPoolExecutor
from io import BytesIO
from pathlib import Path
import struct
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from avatar_service.checkout import CheckoutError, CheckoutService
from avatar_service.rails import Evidence
from avatar_service.store import InferencePlan, Offer, SECONDS_PER_DAY, Store
from avatar_service.studio_auth import StudioPrincipal
from avatar_service.uploads import stage_upload
from avatar_service.worker import Worker
from providers import propose
from test_paid_service import BLOCK, LINE
from test_studio_checkout import ALICE


NETWORK = "ethereum-sepolia"
SKETCH = b"\x89PNG\r\n\x1a\n\0\0\0\rIHDR" + struct.pack(">II", 16, 16) + b"0" * 9


class ControlsTests(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.now = SECONDS_PER_DAY - 10
        self.store = Store(self.root / "orders.sqlite3", clock=lambda: self.now)
        self.store.import_deposits(NETWORK, ["0x" + f"{number:02x}" * 20 for number in range(1, 5)])
        offer = Offer(NETWORK, "evm", "ETH", 100, "USD", 250, "controls-test", self.now + 4000)
        self.actor = StudioPrincipal(ALICE)
        self.service = CheckoutService(self.store, self.root, lambda: {NETWORK: offer})
        upload = stage_upload(self.store, self.root, ALICE, BytesIO(SKETCH))
        self.sketch = {"input_id": upload["input_id"], "class": "warrior", "author": "Avatar fixture"}

    def checkout(self, key, lines):
        return self.service.create(self.actor, key, {"sku": "rigged-avatar-v1", "rail": NETWORK, "lines": lines})

    def settle(self, order, number):
        invoice = order["invoice"]
        proof = Evidence(NETWORK, "0x" + f"{number:02x}" * 32, int(invoice["amount_atomic"]),
                         invoice["recipient"], None, BLOCK, self.now)
        self.assertTrue(self.store.settle(order["checkout_id"], proof))

    def test_checkout_and_renderer_pauses_are_independent_and_survive_reopen(self):
        old = self.checkout("prior-checkout", [LINE])
        self.store.set_operating_controls(checkout_paused=True)
        self.assertEqual(self.service.catalog()["rails"], [])
        self.assertEqual(self.checkout("prior-checkout", [LINE]), old)
        with self.assertRaises(CheckoutError) as exc:
            self.checkout("fresh-checkout", [LINE])
        self.assertEqual((exc.exception.status, exc.exception.code), (503, "checkout_paused"))
        self.settle(old, 1)
        started = self.store.claim()
        self.assertIsNotNone(started)
        self.store.set_operating_controls(checkout_paused=False, renderer_paused=True)
        self.assertTrue(self.store.finish(started, []))
        new = self.checkout("fresh-checkout", [LINE])
        self.settle(new, 2)
        reopened = Store(self.store.path, clock=lambda: self.now)
        self.assertIsNone(reopened.claim())
        self.assertEqual(reopened.checkout(ALICE, new["checkout_id"])["jobs"][0]["wait_reason"], "renderer_paused")
        reopened.set_operating_controls(renderer_paused=False)
        self.assertEqual(reopened.claim().job_id, new["jobs"][0]["id"])

    def test_parallel_batches_cannot_reserve_more_sketches_than_remaining_budget(self):
        self.store.set_operating_controls(daily_limit_micros=500_000, per_call_micros=400_000)
        with self.assertRaises(CheckoutError) as exc:
            self.checkout("too-many-sketches", [self.sketch, self.sketch])
        self.assertEqual(exc.exception.code, "inference_capacity_unavailable")
        self.assertEqual(self.store.list_checkouts(ALICE), [])

        def reserve(number):
            try:
                return self.checkout(f"concurrent-{number}", [self.sketch])["checkout_id"]
            except CheckoutError as error:
                return error.code

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(reserve, (0, 1)))
        self.assertEqual(sum(result.startswith("inv-") for result in results), 1)
        self.assertIn("inference_capacity_unavailable", results)
        self.assertFalse(self.service.catalog()["sketches_available"])
        self.assertEqual(self.store.operating_status()["undispatched_sketches"], 1)
        self.assertIsNotNone(self.checkout("saved-recipe-is-available", [LINE]))

    def test_unknown_provider_outcome_is_counted_once_and_queued_work_resumes_next_utc_day(self):
        self.store.set_operating_controls(daily_limit_micros=600_000, per_call_micros=300_000)
        order = self.checkout("paid-sketch-batch", [self.sketch, self.sketch, LINE])
        self.settle(order, 1)
        self.store.set_operating_controls(daily_limit_micros=300_000, per_call_micros=300_000)
        worker = Worker(self.store, self.root, provider="openai", model="fixture-vision")
        first, delayed, inline = [job["id"] for job in order["jobs"]]
        seen = []

        def request(command, *_args, **_kwargs):
            self.assertIn("--recipe-only", command)
            self.assertEqual(command[command.index("--max-output-tokens") + 1], "4096")
            self.assertEqual(self.store.operating_status()["reserved_today_micros"], 300_000)
            seen.append(command[command.index("--id") + 1])
            raise RuntimeError("render_deadline")

        with patch("avatar_service.worker.render", side_effect=request):
            self.assertTrue(worker.run_once())
            self.assertEqual(self.store.job(ALICE, first)["error"], "recipe_outcome_unknown")
            (self.root / first / "recipe-requested").unlink()
            self.store.retry(first)
            self.assertTrue(worker.run_once())
            self.assertEqual(seen, [first])
            current = self.store.checkout(ALICE, order["checkout_id"])["jobs"]
            self.assertEqual(current[1]["wait_reason"], "inference_capacity")
            self.assertNotIn("wait_reason", current[2])
            free = self.store.claim(inference=InferencePlan("openai", "fixture-vision", lambda _: False))
            self.assertEqual(free.job_id, inline)
            self.assertTrue(self.store.finish(free, []))
            self.assertFalse(worker.run_once())
            self.assertEqual(self.store.operating_status()["dispatches_today"], 1)
            self.now = SECONDS_PER_DAY
            self.assertEqual(self.store.operating_status()["dispatches_today"], 0)
            self.assertTrue(worker.run_once())
        self.assertEqual(seen, [first, delayed])
        with self.store.transaction() as db:
            rows = list(db.execute("SELECT utc_day,model FROM inference_dispatches ORDER BY utc_day"))
        self.assertEqual([tuple(row) for row in rows], [(0, "fixture-vision"), (1, "fixture-vision")])

    def test_sketch_with_a_saved_checkpoint_can_claim_when_inference_is_paused(self):
        self.store.set_operating_controls(daily_limit_micros=100, per_call_micros=100)
        order = self.checkout("saved-checkpoint", [self.sketch])
        self.settle(order, 1)
        self.store.set_operating_controls(daily_limit_micros=0, per_call_micros=100)
        job = order["jobs"][0]["id"]
        claim = self.store.claim(inference=InferencePlan("openai", "fixture", lambda job_id: job_id == job))
        self.assertEqual(claim.job_id, job)
        self.assertFalse(claim.inference_reserved)
        self.assertEqual(self.store.operating_status()["dispatches_today"], 0)

    def test_mainnet_allows_recipe_only_admission_until_budget_is_configured(self):
        mainnet = Store(self.root / "mainnet.sqlite3", environment="mainnet")
        mainnet.claim(inference=InferencePlan("openai", "fixture", lambda _: False))
        self.assertEqual(mainnet.checkout_policy(), (False, False))
        mainnet.set_operating_controls(daily_limit_micros=100, per_call_micros=20)
        self.assertEqual(mainnet.checkout_policy(), (False, True))


class ProviderTokenLimitTests(unittest.TestCase):
    def test_paid_worker_token_limit_is_supported_by_each_wire_adapter(self):
        responses = {
            "openai": {"output": [{"type": "message", "content": [{"type": "output_text", "text": "{}"}]}]},
            "anthropic": {"content": [{"type": "text", "text": "{}"}]},
            "compatible": {"choices": [{"message": {"content": "{}"}}]},
        }
        for provider, response in responses.items():
            with self.subTest(provider=provider), patch.dict("os.environ", {
                "OPENAI_API_KEY": "fixture", "ANTHROPIC_API_KEY": "fixture",
            }), patch("providers._post_json", return_value=response) as post:
                self.assertEqual(propose(provider, "fixture-vision", "Sketch", {}, SKETCH, "image/png",
                                         base_url="http://127.0.0.1:8000/v1", max_output_tokens=4096), "{}")
                key = "max_output_tokens" if provider == "openai" else "max_tokens"
                self.assertEqual(post.call_args.args[2][key], 4096)


if __name__ == "__main__":
    unittest.main()
