from datetime import datetime
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
import time
import unittest
from unittest.mock import patch

from avatar_service.backup import create_backup, restore_backup, verify_backup
from avatar_service.checkout import CheckoutError, CheckoutService
from avatar_service.rails import Evidence
from avatar_service.retention import purge_deliveries
from avatar_service.store import Offer, Store
from avatar_service.studio_auth import StudioPrincipal
from test_paid_service import BLOCK, LINE, RECIPIENT, TX
from test_studio_checkout import ALICE, BOB


NETWORK = "ethereum-sepolia"
DAY = 86400
VRM = b"private VRM fixture"


class DeliveryRetentionTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.data = self.root / "data"
        self.now = int(time.time())
        self.store = Store(self.data / "orders.sqlite3", clock=lambda: self.now)
        self.store.import_deposits(NETWORK, [RECIPIENT, "0x" + "cd" * 20])
        self.offer = Offer(NETWORK, "evm", "ETH", 100, "USD", 250, "fixture", self.now + 3000)
        self.service = CheckoutService(self.store, self.data, lambda: {NETWORK: self.offer})
        self.alice = StudioPrincipal(ALICE)

    @staticmethod
    def body(days=None):
        return {"sku": "rigged-avatar-v1", "rail": NETWORK, "lines": [LINE],
                **({"download_days": days} if days is not None else {})}

    def publish(self, *, days=1, current_days=None, unsafe=False):
        self.store.set_download_days(days)
        order = self.service.create(self.alice, "order-fixture-v1", self.body(days))
        self.store.set_download_days(current_days)
        self.store.settle(order["checkout_id"], Evidence(NETWORK, TX, 100, RECIPIENT, None, BLOCK, self.now))
        self.now += 2000
        claim = self.store.claim()
        path = Path(claim.job_id) / "attempt-1/published" / claim.job_id / "character.vrm"
        (self.data / path).parent.mkdir(parents=True)
        (self.data / path).write_bytes(VRM)
        manifest = {"id": "vrm", "kind": "vrm", "filename": path.name, "path": path.as_posix(),
                    "bytes": len(VRM), "sha256": sha256(VRM).hexdigest()}
        if unsafe:
            outside = Path(claim.job_id) / "attempt-1/render.log"
            (self.data / outside).write_bytes(VRM)
            manifest.update(path=outside.as_posix(), filename=outside.name)
        self.assertTrue(self.store.finish(claim, [manifest]))
        return order["checkout_id"], claim.job_id, path

    def test_policy_is_disclosed_validated_and_pinned_to_each_invoice(self):
        self.assertIsNone(self.service.catalog()["download_days"])
        original = self.service.create(self.alice, "legacy-checkout", self.body())
        self.store.set_download_days(30)
        self.assertEqual(self.service.catalog()["download_days"], 30)
        for duration in (None, 7, "30", True):
            with self.subTest(duration=duration), self.assertRaises(CheckoutError) as rejected:
                self.service.create(self.alice, "updated-checkout", self.body(duration))
            expected = (409, "delivery_window_changed") if duration in (None, 7) else (422, "invalid_checkout")
            self.assertEqual((rejected.exception.status, rejected.exception.code), expected)
        self.assertEqual(len(self.store.list_checkouts(ALICE)), 1)
        self.assertEqual(self.service.create(self.alice, "legacy-checkout", self.body()), original)
        accepted = self.service.create(self.alice, "updated-checkout", self.body(30))
        self.store.set_download_days(7)
        paused = CheckoutService(self.store, self.data, lambda: {})
        self.assertEqual(paused.create(self.alice, "updated-checkout", self.body(30)), accepted)
        self.assertEqual(accepted["invoice"]["download_days"], 30)
        self.assertNotIn("download_days", original["invoice"])

    def test_deadline_starts_at_publication_and_only_owner_can_see_it(self):
        checkout_id, job, _ = self.publish(days=1, current_days=14)
        ready = self.now
        view = self.service.checkout(self.alice, checkout_id)
        self.assertEqual(view["invoice"]["download_days"], 1)
        delivery = view["jobs"][0]["delivery"]
        self.assertEqual(datetime.fromisoformat(delivery["ready_at"].replace("Z", "+00:00")).timestamp(), ready)
        self.assertEqual(datetime.fromisoformat(delivery["expires_at"].replace("Z", "+00:00")).timestamp(), ready + DAY)
        self.now = ready + DAY - 1
        with self.service.artifact(self.alice, job, "vrm") as asset:
            self.assertEqual(asset.stream.read(), VRM)
        self.now += 1
        detail = self.service.job(self.alice, job)
        self.assertTrue(detail["delivery"]["expired"])
        self.assertEqual(detail["artifacts"], [])
        for actor, artifact, expected in ((self.alice, "vrm", 410), (self.alice, "missing", 404),
                                          (StudioPrincipal(BOB), "vrm", 404)):
            with self.subTest(expected=expected), self.assertRaises(CheckoutError) as denied:
                self.service.artifact(actor, job, artifact)
            self.assertEqual(denied.exception.status, expected)

    def test_orders_without_a_download_limit_keep_access(self):
        checkout_id, job, _ = self.publish(days=None, current_days=1)
        self.now += 100 * DAY
        self.assertIsNone(self.service.checkout(self.alice, checkout_id)["jobs"][0]["delivery"]["expires_at"])
        self.assertEqual(self.store.expired_deliveries(), [])
        with self.service.artifact(self.alice, job, "vrm") as asset:
            self.assertEqual(asset.stream.read(), VRM)

    def test_cleanup_is_explicit_idempotent_and_keeps_ledger_and_other_files(self):
        checkout_id, job, path = self.publish()
        volume = self.data / path
        sibling = volume.with_name("job.json")
        sibling.write_bytes(b"unlisted")
        self.assertEqual(purge_deliveries(self.store, self.data)["jobs"], [])
        self.now += DAY
        preview = purge_deliveries(self.store, self.data, job=job)
        self.assertEqual(preview["jobs"][0]["artifacts"], [{"path": path.as_posix(), "bytes": len(VRM)}])
        self.assertFalse(preview["applied"])
        self.assertTrue(volume.exists())
        applied = purge_deliveries(self.store, self.data, apply=True)
        self.assertEqual(applied["removed_bytes"], len(VRM))
        self.assertFalse(volume.exists())
        self.assertEqual(sibling.read_bytes(), b"unlisted")
        self.assertEqual(purge_deliveries(self.store, self.data, apply=True)["jobs"], [])
        view = self.service.checkout(self.alice, checkout_id)
        self.assertEqual(view["invoice"]["state"], "settled")
        self.assertEqual(view["jobs"][0]["state"], "succeeded")
        self.assertTrue(view["jobs"][0]["delivery"]["expired"])
        self.now -= 1
        self.assertTrue(self.service.job(self.alice, job)["delivery"]["expired"])

    def test_cleanup_refuses_files_outside_the_publication_directory(self):
        _, job, asset = self.publish(unsafe=True)
        self.now += DAY
        result = purge_deliveries(self.store, self.data, apply=True)
        self.assertTrue(result["jobs"][0]["errors"])
        self.assertEqual((self.data / job / "attempt-1/render.log").read_bytes(), VRM)
        self.assertEqual((self.data / asset).read_bytes(), VRM)
        self.assertEqual(len(self.store.expired_deliveries()), 1)

    def test_cleanup_refuses_changed_bytes_and_symlinks_and_can_resume(self):
        _, job, path = self.publish()
        asset = self.data / path
        self.now += DAY
        asset.write_bytes(b"x" * len(VRM))
        changed = purge_deliveries(self.store, self.data, apply=True)
        self.assertIn("digest", changed["jobs"][0]["errors"][0])
        replacement = self.root / "other-file"
        asset.rename(replacement)
        asset.symlink_to(replacement)
        self.assertTrue(purge_deliveries(self.store, self.data, apply=True)["jobs"][0]["errors"])
        self.assertTrue(asset.is_symlink())
        self.assertEqual(replacement.read_bytes(), b"x" * len(VRM))
        asset.unlink()
        repeated = purge_deliveries(self.store, self.data, apply=True)
        self.assertEqual(repeated["jobs"][0]["artifacts"][0]["status"], "missing")
        self.assertEqual(self.store.expired_deliveries(job), [])

    def test_backup_at_cutoff_keeps_the_order_without_expired_files(self):
        checkout_id, job, path = self.publish()
        before = self.root / "earlier-backup"
        after = self.root / "later-backup"
        restored = self.root / "restored"
        with patch("avatar_service.backup.time.time", return_value=self.now):
            create_backup(self.data, before, "pilot")
        self.assertTrue((before / path).is_file())
        self.now += DAY
        with patch("avatar_service.backup.time.time", return_value=self.now):
            create_backup(self.data, after, "pilot")
        self.assertFalse((after / path).exists())
        self.assertEqual(verify_backup(before, "pilot")["files"], 2)
        purge_deliveries(self.store, self.data, apply=True)
        self.assertEqual(verify_backup(after, "pilot")["files"], 1)
        restore_backup(after, restored, "pilot")
        recovered = Store(restored / "orders.sqlite3", clock=lambda: self.now)
        self.assertTrue(recovered.job(ALICE, job)["delivery"]["expired"])
        self.assertEqual(recovered.checkout(ALICE, checkout_id)["invoice"]["state"], "settled")
