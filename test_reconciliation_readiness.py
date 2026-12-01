import json
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from avatar_service.__main__ import configured_endpoint_keys, run_reconciliation
from avatar_service.checkout import CheckoutError, CheckoutService
from avatar_service.networks import RECONCILER_TTL
from avatar_service.rails import Evidence, base58_encode, reconcile
from avatar_service.store import InferencePlan, Offer, Store
from avatar_service.studio_auth import StudioPrincipal
from test_paid_service import BLOCK, LINE, RECIPIENT, TX
from test_studio_checkout import ALICE


ETH, BNB, SOL = "ethereum-mainnet", "bsc-mainnet", "solana-mainnet"


class ReconciliationReadinessTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.now = 1000
        self.store = Store(self.root / "orders.sqlite3", environment="mainnet", clock=lambda: self.now)
        self.store.import_deposits(ETH, [RECIPIENT])
        self.store.import_deposits(BNB, ["0x" + "cd" * 20])
        terms = self.store.publish_checkout_terms("fixture-v1", "Terms for test traffic.")
        self.acceptance = {key: terms[key] for key in ("revision", "sha256")}
        self.rows = {network: {"rpc_url": f"https://fixture.example.test/{network}"} for network in (ETH, BNB, SOL)}
        recipient = base58_encode(b"x" * 32)
        self.rows[SOL]["recipient"] = recipient
        self.keys = configured_endpoint_keys(self.rows)
        self.offers = {
            ETH: Offer(ETH, "evm", "ETH", 100, "USD", 250, "fixture", 6000, endpoint_key=self.keys[ETH]),
            BNB: Offer(BNB, "evm", "BNB", 100, "USD", 250, "fixture", 6000, endpoint_key=self.keys[BNB]),
            SOL: Offer(SOL, "solana", "SOL", 100, "USD", 250, "fixture", 6000, recipient, endpoint_key=self.keys[SOL]),
        }
        for network, key in self.keys.items():
            self.store.record_rail_probe(network, key, checked_at=self.now, finalized_at=self.now)
        self.config = self.root / "networks.json"
        self.config.write_text(json.dumps(self.rows), encoding="utf-8")
        self.fixture_worker = InferencePlan(None, None, lambda _: False)
        self.store.claim(inference=self.fixture_worker)
        self.actor = StudioPrincipal(ALICE)
        self.service = CheckoutService(self.store, self.root, lambda: self.offers)

    def body(self, network):
        return {"sku": "rigged-avatar-v1", "rail": network, "lines": [LINE], "terms_acceptance": self.acceptance}

    def announce(self, *networks):
        for network in networks:
            self.store.record_reconciliation_cycle(network, self.keys[network], completed_at=self.now)

    def test_network_gates_recover_independently_and_leave_issued_invoices_payable(self):
        self.announce(ETH)
        catalog = self.service.catalog()
        self.assertEqual([rail["id"] for rail in catalog["rails"]], [ETH])
        self.assertEqual(set(catalog["reconciliation_unavailable"]), {BNB, SOL})
        with self.assertRaises(CheckoutError) as rejected:
            self.service.create(self.actor, "fixture-bnb", self.body(BNB))
        self.assertEqual((rejected.exception.status, rejected.exception.code), (503, "reconciler_unavailable"))
        self.assertEqual(self.store.list_checkouts(ALICE), [])
        old = self.service.create(self.actor, "fixture-eth", self.body(ETH))
        self.now += RECONCILER_TTL + 1
        self.store.claim(inference=self.fixture_worker)
        self.announce(BNB, SOL)
        catalog = self.service.catalog()
        self.assertEqual({rail["id"] for rail in catalog["rails"]}, {BNB, SOL})
        self.assertEqual(catalog["reconciliation_unavailable"], [ETH])
        self.assertEqual(self.service.create(self.actor, "fixture-eth", self.body(ETH)), old)
        invoice = old["checkout_id"]
        self.service.proof(self.actor, invoice, {"tx_id": TX})
        self.assertEqual(self.store.pending_proofs(network=BNB), [])
        self.assertEqual(self.store.pending_proofs(network=ETH)[0]["id"], invoice)
        self.assertTrue(self.store.settle(invoice, Evidence(ETH, TX, 100, RECIPIENT, None, BLOCK, self.now)))
        self.assertEqual(self.service.job(self.actor, old["jobs"][0]["id"])["state"], "queued")
        self.assertEqual(self.service.create(self.actor, "fixture-bnb", self.body(BNB))["invoice"]["state"], "open")

    def test_provider_changes_and_restore_require_fresh_matching_cycles(self):
        self.announce(ETH)
        old_key = self.keys[ETH]
        new_key = "different-provider-pool"
        self.assertFalse(self.store.reconciliation_health({ETH: new_key})[ETH]["ready"])
        self.store.record_reconciliation_cycle(ETH, new_key, completed_at=self.now)
        self.now += 10
        self.store.record_reconciliation_cycle(ETH, old_key, completed_at=self.now)
        self.store.record_reconciliation_cycle(ETH, new_key, completed_at=self.now - 20)
        current = self.store.reconciliation_health({ETH: new_key})[ETH]
        self.assertEqual(current, {"ready": True, "last_completed_at": self.now - 10})
        self.store.begin_recovery(self.now - 100)
        self.assertFalse(self.store.reconciliation_health({ETH: new_key})[ETH]["ready"])
        self.assertFalse(self.store.reconciliation_health({ETH: old_key})[ETH]["ready"])

    def test_single_run_does_not_advertise_a_continuous_reconciler(self):
        result = run_reconciliation(SimpleNamespace(config=self.config, once=True), self.store)
        self.assertEqual(result, {"settled": 0, "confirmed_refunds": 0})
        self.assertTrue(all(not row["ready"] for row in self.store.reconciliation_health(self.keys).values()))

    def test_a_delayed_ethereum_loop_does_not_hold_bnb_reconciliation(self):
        ethereum_started = Event()
        bnb_completed = Event()

        class EndFixture(RuntimeError):
            pass

        def settle_proofs(store, rails, *, network, stop):
            self.assertEqual(list(rails), [network])
            if network == ETH:
                ethereum_started.set()
                self.assertTrue(bnb_completed.wait(5))
                raise EndFixture("End the background fixture")
            self.assertTrue(ethereum_started.wait(5))
            return reconcile(store, rails, network=network, stop=stop)

        original = self.store.record_reconciliation_cycle

        def record_cycle(network, key, *, completed_at):
            original(network, key, completed_at=completed_at)
            if network == BNB:
                bnb_completed.set()

        with patch("avatar_service.__main__.reconcile", side_effect=settle_proofs), patch.object(
            self.store, "record_reconciliation_cycle", side_effect=record_cycle,
        ), self.assertRaises(EndFixture):
            run_reconciliation(SimpleNamespace(config=self.config, once=False), self.store)
        status = self.store.reconciliation_health(self.keys)
        self.assertFalse(status[ETH]["ready"])
        self.assertTrue(status[BNB]["ready"])
