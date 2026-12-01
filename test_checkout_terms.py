from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier
import time
import unittest

from avatar_service.backup import create_backup, restore_backup
from avatar_service.checkout import CheckoutError, CheckoutService
from avatar_service.store import CheckoutPaused, Conflict, InferencePlan, MAX_TERMS_BYTES, Offer, Store, TermsChanged
from avatar_service.studio_auth import StudioPrincipal
from test_paid_service import LINE, RECIPIENT
from test_studio_checkout import ALICE, BOB


PILOT = "ethereum-sepolia"
MAINNET = "ethereum-mainnet"
FIRST_TEXT = "Example terms for automated test accounts.\nLine two.\n"
NEXT_TEXT = "Updated example terms for automated test accounts.\n"


def reference(publication):
    return {key: publication[key] for key in ("revision", "sha256")}


class CheckoutTermsTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.temporary = Path(directory.name)
        self.now = int(time.time())
        self.actor = StudioPrincipal(ALICE)
        self.store, self.offer, self.service = self.setup_rail("pilot", PILOT)

    def setup_rail(self, environment, rail):
        root = self.temporary / environment
        store = Store(root / "orders.sqlite3", environment=environment, clock=lambda: self.now)
        store.import_deposits(rail, [RECIPIENT, "0x" + "cd" * 20])
        if environment == "mainnet":
            store.record_rail_probe(rail, "fixture", checked_at=self.now, finalized_at=self.now)
            store.record_reconciliation_cycle(rail, "fixture", completed_at=self.now)
            store.claim(inference=InferencePlan(None, None, lambda _: False))
        offer = Offer(rail, "evm", "ETH", 100, "USD", 250, "fixture-price", self.now + 3000,
                      endpoint_key="fixture")
        return store, offer, CheckoutService(store, root, lambda: {rail: offer})

    @staticmethod
    def body(rail=PILOT, acceptance=None):
        return {"sku": "rigged-avatar-v1", "rail": rail, "lines": [LINE],
                **({"terms_acceptance": acceptance} if acceptance is not None else {})}

    def test_terms_are_required_before_allocating_a_mainnet_deposit(self):
        store, _, service = self.setup_rail("mainnet", MAINNET)
        self.assertTrue(service.catalog()["checkouts_paused"])
        self.assertEqual(service.catalog()["rails"], [])
        with self.assertRaises(CheckoutError) as unavailable:
            service.create(self.actor, "mainnet-without-terms", self.body(MAINNET))
        self.assertEqual(unavailable.exception.code, "checkout_paused")
        publication = store.publish_checkout_terms("first-v1", FIRST_TEXT)
        self.assertEqual(publication["sha256"], sha256(FIRST_TEXT.encode()).hexdigest())
        self.assertEqual(service.catalog()["terms"]["text"], FIRST_TEXT)
        self.assertFalse(service.catalog()["checkouts_paused"])
        for consent in (None, {**reference(publication), "sha256": "f" * 64}):
            with self.subTest(consent=consent), self.assertRaises(CheckoutError) as rejected:
                service.create(self.actor, "mainnet-review-terms", self.body(MAINNET, consent))
            self.assertEqual((rejected.exception.code, rejected.exception.status), ("terms_changed", 409))
        self.assertEqual(store.list_checkouts(ALICE), [])
        order = service.create(self.actor, "mainnet-review-terms", self.body(MAINNET, reference(publication)))
        self.assertEqual(order["invoice"]["recipient"], RECIPIENT)

    def test_archives_the_exact_agreement_and_replays_it_during_a_rail_pause(self):
        old = reference(self.store.publish_checkout_terms("release-v1", FIRST_TEXT))
        body = self.body(acceptance=old)
        first = self.service.create(self.actor, "accepted-v1", body)
        self.now += 10
        new = reference(self.store.publish_checkout_terms("release-v2", NEXT_TEXT))
        with self.assertRaises(CheckoutError) as revised:
            self.service.create(self.actor, "accepted-v2", body)
        self.assertEqual(revised.exception.code, "terms_changed")
        paused = CheckoutService(self.store, self.temporary / "pilot", lambda: {})
        self.assertEqual(paused.create(self.actor, "accepted-v1", body), first)
        with self.assertRaises(CheckoutError) as clash:
            self.service.create(self.actor, "accepted-v1", self.body(acceptance=new))
        self.assertEqual(clash.exception.code, "idempotency_conflict")
        second = self.service.create(self.actor, "accepted-v2", self.body(acceptance=new))
        self.assertEqual(second["invoice"]["terms"]["text"], NEXT_TEXT)
        old_invoice = self.service.checkout(self.actor, first["checkout_id"])["invoice"]
        self.assertEqual(old_invoice["terms"], first["invoice"]["terms"])
        self.assertNotEqual(old_invoice["terms"]["accepted_at"], second["invoice"]["terms"]["accepted_at"])
        old_in_history = self.service.list_checkouts(self.actor)["items"][1]["invoice"]["terms"]
        self.assertEqual(old_in_history["sha256"], old["sha256"])
        self.assertNotIn("text", old_in_history)
        with self.assertRaises(CheckoutError) as denied:
            self.service.checkout(StudioPrincipal(BOB), first["checkout_id"])
        self.assertEqual(denied.exception.status, 404)

    def test_legacy_unversioned_orders_can_replay_after_terms_are_published(self):
        body = self.body()
        first = self.service.create(self.actor, "old-idempotency-key", body)
        self.store.publish_checkout_terms("release-v1", FIRST_TEXT)
        self.assertEqual(self.service.create(self.actor, "old-idempotency-key", body), first)
        with self.assertRaises(CheckoutError) as rejected:
            self.service.create(self.actor, "new-idempotency-key", body)
        self.assertEqual(rejected.exception.code, "terms_changed")

    def test_document_revisions_are_immutable_and_publish_retry_cannot_roll_back(self):
        first = self.store.publish_checkout_terms("first", FIRST_TEXT)
        self.assertEqual(self.store.publish_checkout_terms("first", FIRST_TEXT), first)
        with self.assertRaises(Conflict):
            self.store.publish_checkout_terms("first", NEXT_TEXT)
        second = self.store.publish_checkout_terms("second", NEXT_TEXT)
        with self.assertRaises(Conflict):
            self.store.publish_checkout_terms("first", FIRST_TEXT)
        self.assertEqual(reference(self.store.checkout_terms()), reference(second))
        for revision, text in (("../path", FIRST_TEXT), ("size", "x" * (MAX_TERMS_BYTES + 1)), ("blank", "\u00a0")):
            with self.subTest(revision=revision), self.assertRaises(ValueError):
                self.store.publish_checkout_terms(revision, text)

    def test_publish_and_invoice_creation_serialize_under_the_same_database_lock(self):
        old = reference(self.store.publish_checkout_terms("v1", FIRST_TEXT))
        start = Barrier(2)

        def checkout():
            start.wait(timeout=5)
            try:
                return self.store.create_checkout(ALICE, "racing-checkout", self.offer, [LINE], terms_acceptance=old)
            except TermsChanged:
                return None

        def rotate():
            start.wait(timeout=5)
            return self.store.publish_checkout_terms("v2", NEXT_TEXT)

        with ThreadPoolExecutor(max_workers=2) as workers:
            pending = workers.submit(checkout)
            publication = workers.submit(rotate)
            order, new = pending.result(), publication.result()
        self.assertEqual(reference(self.store.checkout_terms()), reference(new))
        if order is None:
            self.assertEqual(self.store.list_checkouts(ALICE), [])
        else:
            self.assertEqual(order["invoice"]["terms"]["text"], FIRST_TEXT)

    def test_mainnet_restore_preserves_archived_consent_and_requires_terms_reactivation(self):
        store, offer, service = self.setup_rail("mainnet", MAINNET)
        published = store.publish_checkout_terms("mainnet-v1", FIRST_TEXT)
        order = service.create(self.actor, "mainnet-before-recovery", self.body(MAINNET, reference(published)))
        bundle = self.temporary / "bundle"
        recovered = self.temporary / "recovered"
        create_backup(store.path.parent, bundle, "mainnet")
        restore_backup(bundle, recovered, "mainnet")
        reopened = Store(recovered / "orders.sqlite3", environment="mainnet")
        self.assertIsNone(reopened.checkout_terms())
        self.assertEqual(reopened.checkout(ALICE, order["checkout_id"])["invoice"]["terms"]["text"], FIRST_TEXT)
        reopened.resume_after_recovery("Reviewed fixture recovery")
        with self.assertRaises(CheckoutPaused):
            reopened.create_checkout(ALICE, "mainnet-after-restore", offer, [LINE], terms_acceptance=reference(published))
        self.assertEqual(reopened.publish_checkout_terms("mainnet-v1", FIRST_TEXT), published)


if __name__ == "__main__":
    unittest.main()
