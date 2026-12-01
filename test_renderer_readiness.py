from io import BytesIO
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from avatar_service.checkout import CheckoutError, CheckoutService
from avatar_service.delivery import WORKER_RECENT_SECONDS
from avatar_service.rails import Evidence
from avatar_service.store import InferencePlan, Offer, Store
from avatar_service.studio_auth import StudioPrincipal
from avatar_service.worker import Worker
from test_backup_restore import SKETCH
from test_paid_service import BLOCK, LINE, RECIPIENT, TX
from test_studio_checkout import ALICE


NETWORK = "ethereum-mainnet"
BACKUP_RECIPIENT = "0x" + "cd" * 20


class RendererReadinessTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.now = 1000
        self.store = Store(self.root / "orders.sqlite3", environment="mainnet", clock=lambda: self.now)
        self.store.import_deposits(NETWORK, [RECIPIENT, BACKUP_RECIPIENT])
        published = self.store.publish_checkout_terms("pilot-v1", "Test order terms.")
        self.terms = {item: published[item] for item in ("revision", "sha256")}
        self.offer = Offer(NETWORK, "evm", "ETH", 100, "USD", 250, "fixture", self.now + 4000, endpoint_key="fixture")
        self.store.record_rail_probe(NETWORK, "fixture", checked_at=self.now, finalized_at=self.now)
        self.store.record_reconciliation_cycle(NETWORK, "fixture", completed_at=self.now)
        self.service = CheckoutService(self.store, self.root, lambda: {NETWORK: self.offer})
        self.actor = StudioPrincipal(ALICE)
        self.body = {"sku": "rigged-avatar-v1", "rail": NETWORK, "lines": [LINE], "terms_acceptance": self.terms}
        self.recipe_worker = InferencePlan(None, None, lambda _: False)

    def reject(self, key, body, code):
        with self.assertRaises(CheckoutError) as failure:
            self.service.create(self.actor, key, body)
        self.assertEqual((failure.exception.status, failure.exception.code), (503, code))

    def settle(self, order):
        self.store.settle(order["checkout_id"], Evidence(NETWORK, TX, 100, RECIPIENT, None, BLOCK, self.now))
        return order["jobs"][0]["id"]

    def test_outage_holds_new_invoices_and_keeps_replays_settlement_and_recovery_available(self):
        catalog = self.service.catalog()
        self.assertTrue(catalog["renderer_unavailable"])
        self.assertTrue(catalog["checkouts_paused"])
        self.assertEqual(catalog["rails"], [])
        self.reject("worker-offline", self.body, "renderer_unavailable")
        self.assertEqual(self.store.list_checkouts(ALICE), [])
        self.assertEqual(self.store.renderer_health()["status"], "offline")

        self.assertIsNone(self.store.claim(inference=self.recipe_worker))
        self.assertFalse(self.service.catalog()["renderer_unavailable"])
        order = self.service.create(self.actor, "worker-recovered", self.body)
        self.assertEqual(order["invoice"]["recipient"], RECIPIENT)
        self.now += WORKER_RECENT_SECONDS + 1
        self.reject("when-worker-stopped", self.body, "renderer_unavailable")
        self.assertEqual(self.service.create(self.actor, "worker-recovered", self.body), order)
        paid_job = self.settle(order)
        existing = self.service.checkout(self.actor, order["checkout_id"])
        self.assertEqual(existing["invoice"]["state"], "settled")
        self.assertEqual(existing["jobs"][0]["wait_reason"], "renderer_unavailable")

        claim = self.store.claim(inference=self.recipe_worker)
        self.assertEqual(claim.job_id, paid_job)
        self.assertEqual(self.store.renderer_health()["status"], "ready")
        next_order = self.service.create(self.actor, "when-worker-stopped", self.body)
        self.assertEqual(next_order["invoice"]["recipient"], BACKUP_RECIPIENT)

    def test_lease_renewal_keeps_a_busy_worker_visible_and_expired_claim_cannot_refresh_it(self):
        self.store.claim(inference=self.recipe_worker)
        order = self.service.create(self.actor, "busy-renderer", self.body)
        self.settle(order)
        claim = self.store.claim(inference=self.recipe_worker)
        self.now += WORKER_RECENT_SECONDS - 1
        self.assertTrue(self.store.heartbeat(claim))
        self.now += WORKER_RECENT_SECONDS - 1
        self.assertEqual(self.store.renderer_health()["status"], "ready")
        self.assertFalse(self.service.catalog()["renderer_unavailable"])
        self.now += 60
        self.assertEqual(self.store.renderer_health()["status"], "stalled")
        self.assertFalse(self.store.heartbeat(claim))
        self.assertEqual(self.store.renderer_health()["status"], "stalled")
        self.assertIsNone(self.store.claim(inference=self.recipe_worker))
        self.assertEqual(self.store.renderer_health()["status"], "ready")
        self.assertEqual(self.service.job(self.actor, claim.job_id)["state"], "needs_attention")

    def test_healthy_recipe_worker_advertises_only_the_input_mode_it_supports(self):
        self.store.set_operating_controls(daily_limit_micros=50_000, per_call_micros=50_000)
        self.store.claim(inference=self.recipe_worker)
        upload = self.service.upload(self.actor, BytesIO(SKETCH))
        sketch_order = {**self.body, "lines": [{"class": "warrior", "author": "Fixture", "input_id": upload["input_id"]}]}
        self.assertFalse(self.service.catalog()["sketches_available"])
        self.reject("configured-sketch", sketch_order, "inference_capacity_unavailable")

        self.store.claim(inference=InferencePlan("openai", "test-model", lambda _: False))
        self.assertTrue(self.service.catalog()["sketches_available"])
        self.assertEqual(self.service.create(self.actor, "configured-sketch", sketch_order)["invoice"]["state"], "open")

    def test_held_claims_and_missing_render_tools_are_reported_independently(self):
        with self.assertRaisesRegex(RuntimeError, "executable Blender"):
            Worker(self.store, self.root, blender=self.root / "missing-blender").run_once()
        with self.assertRaisesRegex(RuntimeError, "runtime validator"):
            Worker(self.store, self.root, blender=Path(sys.executable), runtime_validator=self.root / "missing").run_once()
        self.assertIsNone(self.store.renderer_health()["last_seen_at"])

        self.store.set_operating_controls(renderer_paused=True)
        self.store.claim(inference=self.recipe_worker)
        self.assertTrue(self.store.renderer_health()["claims_paused"])
        self.assertEqual(self.store.renderer_health()["status"], "ready")
        self.assertFalse(self.service.catalog()["checkouts_paused"])

    def test_worker_advertises_only_provider_settings_it_can_use(self):
        self.store.set_operating_controls(daily_limit_micros=50_000, per_call_micros=50_000)
        worker = Worker(self.store, self.root, blender=Path(sys.executable), provider="openai", model="test-model")
        with patch.dict(os.environ, {}, clear=True):
            self.assertFalse(worker.run_once())
            self.assertFalse(self.service.catalog()["sketches_available"])
            self.assertFalse(self.service.catalog()["renderer_unavailable"])
        with patch.dict(os.environ, {"OPENAI_API_KEY": "mock-http-key"}, clear=True):
            self.assertFalse(worker.run_once())
            self.assertTrue(self.service.catalog()["sketches_available"])
        compatible = Worker(self.store, self.root, blender=Path(sys.executable), provider="compatible",
                            model="local-model", compatible_url="http://127.0.0.1:8012/v1")
        with patch.dict(os.environ, {}, clear=True):
            self.assertFalse(compatible.run_once())
            self.assertTrue(self.service.catalog()["sketches_available"])
