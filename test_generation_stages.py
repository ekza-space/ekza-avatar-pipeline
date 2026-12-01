from io import BytesIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from avatar_service.checkout import CheckoutError, CheckoutService
from avatar_service.rails import Evidence
from avatar_service.store import Offer, Store
from avatar_service.studio_auth import StudioPrincipal
from avatar_service.uploads import stage_upload
from avatar_service.worker import Worker
from test_backup_restore import SKETCH
from test_paid_service import BLOCK, LINE, RECIPIENT, TX
from test_studio_checkout import ALICE, BOB


NETWORK = "ethereum-sepolia"


class GenerationStagesTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.now = 1000
        self.store = Store(self.root / "orders.sqlite3", clock=lambda: self.now)
        self.store.import_deposits(NETWORK, [RECIPIENT])
        self.offer = Offer(NETWORK, "evm", "ETH", 100, "USD", 250, "fixture", self.now + 3000)
        self.service = CheckoutService(self.store, self.root, lambda: {NETWORK: self.offer})
        self.actor = StudioPrincipal(ALICE)

    def settle(self, line):
        order = self.store.create_checkout(ALICE, "fixture-generation-stages", self.offer, [line])
        self.invoice = order["checkout_id"]
        self.job = order["jobs"][0]["id"]
        self.store.settle(self.invoice, Evidence(NETWORK, TX, 100, RECIPIENT, None, BLOCK, self.now))

    def assert_stage(self, state, stage=None):
        order = self.service.checkout(self.actor, self.invoice)
        job = self.service.job(self.actor, self.job)
        for public in (order["jobs"][0], job):
            self.assertEqual(public["state"], state)
            if stage is None:
                self.assertNotIn("stage", public)
            else:
                self.assertEqual(public["stage"], stage)

    def test_worker_reports_actual_sketch_render_and_validation_beginnings(self):
        upload = stage_upload(self.store, self.root, ALICE, BytesIO(SKETCH))
        self.store.set_operating_controls(daily_limit_micros=300_000, per_call_micros=300_000)
        self.settle({"class": "warrior", "author": "Fixture", "input_id": upload["input_id"], "outfit": "plate"})
        self.assert_stage("queued")
        self.assertEqual(self.service.checkout(self.actor, self.invoice)["jobs"][0]["outfit"], "plate")
        stages = []

        def subprocess_fixture(command, *_args, observe=None, **_kwargs):
            output = Path(command[command.index("--output") + 1])
            if "--recipe-only" in command:
                stages.append("generating_recipe")
                self.assert_stage("running", "generating_recipe")
                self.assertEqual(command[command.index("--outfit") + 1], "plate")
                output.mkdir()
                spec = {**LINE["recipe"], "id": self.job, "detail": "plate"}
                (output / "spec.json").write_text(json.dumps(spec), encoding="utf-8")
            else:
                stages.append("rendering")
                self.assert_stage("running", "rendering")
                spec = Path(command[command.index("--spec") + 1])
                self.assertEqual(json.loads(spec.read_text())["detail"], "plate")
                self.assertFalse(observe())
                (output / self.job).mkdir(parents=True)
                (output / "verify.log").touch()
                self.assertTrue(observe())
                self.assert_stage("running", "validating")
                stages.append("validating")

        worker = Worker(self.store, self.root, provider="openai", model="fixture")
        with patch("avatar_service.worker.render", side_effect=subprocess_fixture), patch(
            "avatar_service.worker.verify_manifest", return_value=[{"kind": "vrm", "path": "fixture.vrm"}],
        ):
            self.assertTrue(worker.run_once())
        self.assertEqual(stages, ["generating_recipe", "rendering", "validating"])
        self.assertEqual(self.store.job(ALICE, self.job)["state"], "succeeded")
        self.assertNotIn("stage", self.store.job(ALICE, self.job))
        self.assertEqual(self.store.job(ALICE, self.job)["outfit"], "plate")

    def test_saved_recipe_retries_exclude_stale_progress_and_other_accounts(self):
        self.settle(LINE)
        first = self.store.claim(lease_seconds=3)
        self.assert_stage("running")
        self.assertFalse(self.store.advance_job_stage(first, "validating"))
        self.assertTrue(self.store.advance_job_stage(first, "rendering"))
        self.assert_stage("running", "rendering")
        self.assertTrue(self.store.advance_job_stage(first, "validating"))
        self.assertFalse(self.store.advance_job_stage(first, "rendering"))
        self.assert_stage("running", "validating")

        another_process = Store(self.store.path, clock=lambda: self.now)
        self.assertEqual(another_process.job(ALICE, self.job)["stage"], "validating")
        with self.assertRaises(CheckoutError) as inaccessible:
            self.service.job(StudioPrincipal(BOB), self.job)
        self.assertEqual(inaccessible.exception.status, 404)
        self.now += 3
        self.assert_stage("running")
        self.assertFalse(self.store.advance_job_stage(first, "validating"))
        self.assertIsNone(self.store.claim())
        self.assert_stage("needs_attention")
        self.store.retry(self.job)
        second = self.store.claim()
        self.assertNotEqual(first.fence, second.fence)
        self.assertFalse(self.store.advance_job_stage(first, "rendering"))
        self.assertTrue(self.store.advance_job_stage(second, "rendering"))
        self.assert_stage("running", "rendering")
        self.assertTrue(self.store.finish(second, None, "render_failed"))
        self.assert_stage("needs_attention")
