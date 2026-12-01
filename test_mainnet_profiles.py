from concurrent.futures import ThreadPoolExecutor
from http.client import IncompleteRead
from io import BytesIO
import json
from pathlib import Path
import sqlite3
import struct
from tempfile import TemporaryDirectory
from threading import Barrier
import unittest
from unittest.mock import patch
from urllib.parse import urlsplit

from avatar_service.__main__ import configured_endpoint_keys, load_config, probe_rails, read_config
from avatar_service.checkout import CheckoutError, CheckoutService
from avatar_service.rails import InconsistentChainState, InvalidProof, SignaturePage, base58_encode, reconcile
from avatar_service.store import Conflict, InferencePlan, RailUnavailable, Store
from avatar_service.studio_auth import StudioPrincipal
from test_paid_service import BLOCK, LINE, RECIPIENT, TX


ETH, BNB, SOL = "ethereum-mainnet", "bsc-mainnet", "solana-mainnet"
MAINNET_GENESIS = "5eykt4UsFv8P8NJdTREpY1vzqKqZKvdpKuc147dw2N9d"
DEVNET_GENESIS = "EtWTRABZaYq6iMfeYKouRu166VU2xqa1wcaWoxPkrZBG"
SENDER = "0x" + "99" * 20


class ProfileTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.state = {ETH: ("0x1", 1700000000), BNB: ("0x38", 1700000000), SOL: (MAINNET_GENESIS, 1700000000)}
        self.now = 1700000010
        self.calls = []
        self.overrides = {}

        transport = patch("avatar_service.rails.build_opener")
        opener = transport.start()
        self.addCleanup(transport.stop)
        opener.return_value.open.side_effect = self.rpc_response
        self.rows = {
            network: {"rpc_url": f"https://chain.example/{network}", "currency": "USD",
                      "unit_minor": 250, "unit_atomic": 100, "quote_valid_until": self.now + 4000,
                      "revision": "fixture-1"}
            for network in self.state
        }
        self.rows[SOL]["recipient"] = base58_encode(bytes(range(1, 33)))
        self.config = self.root / "rails.json"
        self.write_config()
        self.store = Store(self.root / "main.sqlite3", environment="mainnet", clock=lambda: self.now)
        self.store.claim(inference=InferencePlan(None, None, lambda _: False))
        for network, key in configured_endpoint_keys(self.rows).items():
            self.store.record_reconciliation_cycle(network, key, completed_at=self.now)
        self.store.import_deposits(ETH, [RECIPIENT])
        published = self.store.publish_checkout_terms("fixture-v1", "Test checkout terms.")
        self.terms = {key: published[key] for key in ("revision", "sha256")}
        self.actor = StudioPrincipal("62acebee-f2e1-43d0-b7dc-95c2b4003735")
        self.service = CheckoutService(self.store, self.root, self.offers)
        self.body = {"sku": "rigged-avatar-v1", "rail": ETH, "lines": [LINE], "terms_acceptance": self.terms}

    def rpc_response(self, request, *, timeout):
        network = urlsplit(request.full_url).path.removeprefix("/")
        body = json.loads(request.data)
        result = self.rpc(network, body["method"], body["params"])
        return BytesIO(json.dumps({"jsonrpc": "2.0", "id": body["id"], "result": result}).encode())

    def rpc(self, network, method, params):
        self.calls.append((network, method, params))
        if (network, method) in self.overrides:
            value = self.overrides[network, method]
            if isinstance(value, BaseException):
                raise value
            return value
        identity, head = self.state[network]
        block = {"number": "0x64", "hash": BLOCK, "timestamp": hex(head)}
        inclusion = {"blockNumber": "0x64", "blockHash": BLOCK, "to": RECIPIENT, "from": SENDER}
        return {
            "eth_chainId": identity,
            "eth_getBlockByNumber": block,
            "eth_getTransactionByHash": {"hash": TX, "input": "0x", "value": "0x64", **inclusion},
            "eth_getTransactionReceipt": {"transactionHash": TX, "status": "0x1", **inclusion},
            "getGenesisHash": identity,
            "getSlot": 100,
            "getBlockTime": head,
        }[method]

    def write_config(self):
        self.config.write_text(json.dumps(self.rows))

    def offers(self):
        return load_config(self.config, self.store)[0]

    def fallback(self, network):
        path = f"{network}-reserve"
        self.rows[network]["rpc_fallback_urls"] = [f"https://reserve.example/{path}"]
        self.state[path] = self.state[network]
        self.write_config()
        key = configured_endpoint_keys(self.rows)[network]
        self.store.record_reconciliation_cycle(network, key, completed_at=self.now)
        return path

    def test_isolates_legacy_and_new_databases_and_rejects_mixed_configuration(self):
        legacy = self.root / "legacy.sqlite3"
        with sqlite3.connect(legacy) as db:
            db.execute("CREATE TABLE invoices(id TEXT PRIMARY KEY, kind TEXT, settled_at INTEGER)")
        with self.assertRaisesRegex(Conflict, "different payment environment"):
            Store(legacy, environment="mainnet")
        with sqlite3.connect(legacy) as db:
            self.assertIsNone(db.execute("SELECT 1 FROM sqlite_master WHERE name='service_environment'").fetchone())
        with self.assertRaises(Conflict):
            Store(self.store.path)
        pilot = Store(self.root / "pilot.sqlite3")
        with self.assertRaises(Conflict):
            Store(pilot.path, environment="mainnet")
        with self.assertRaises(ValueError):
            self.store.import_deposits("ethereum-sepolia", [RECIPIENT])
        with self.assertRaisesRegex(ValueError, "pilot payment networks"):
            read_config(self.config)
        self.rows["ethereum-sepolia"] = self.rows[ETH]
        self.write_config()
        with self.assertRaisesRegex(ValueError, "mainnet payment networks"):
            self.offers()

    def test_only_matching_recent_finalized_rpc_unlocks_each_rail(self):
        self.assertEqual(self.service.catalog()["rails"], [])
        self.state[SOL] = DEVNET_GENESIS, self.now - 10
        self.state[BNB] = "0x38", self.now - 121
        self.assertEqual(probe_rails(self.config, self.store), {ETH: True, BNB: False, SOL: False})
        self.assertEqual(set(self.offers()), {ETH})
        self.assertIn((ETH, "eth_getBlockByNumber", ["finalized", False]), self.calls)
        self.assertNotIn((SOL, "getSlot", [{"commitment": "finalized"}]), self.calls)

        self.state[ETH] = "0xaa36a7", self.now - 10
        self.state[BNB] = "0x38", self.now - 10
        self.state[SOL] = MAINNET_GENESIS, self.now - 10
        self.now += 1
        self.assertEqual(probe_rails(self.config, self.store), {ETH: False, BNB: True, SOL: True})
        self.assertEqual(set(self.offers()), {BNB, SOL})
        self.assertIn((SOL, "getSlot", [{"commitment": "finalized"}]), self.calls)

    def test_pilot_rail_probe_accepts_ethereum_finality_and_rejects_stale_or_wrong_network(self):
        sepolia, testnet, devnet = "ethereum-sepolia", "bsc-testnet", "solana-devnet"
        self.state = {
            sepolia: ("0xaa36a7", self.now - 892),
            testnet: ("0x61", self.now - 121),
            devnet: (MAINNET_GENESIS, self.now - 2),
        }
        self.rows = {
            pilot: {**self.rows[mainnet], "rpc_url": f"https://chain.example/{pilot}"}
            for mainnet, pilot in zip((ETH, BNB, SOL), self.state)
        }
        self.write_config()
        store = Store(self.root / "pilot.sqlite3", clock=lambda: self.now)
        self.assertEqual(probe_rails(self.config, store), {sepolia: True, testnet: False, devnet: False})
        self.assertEqual(set(load_config(self.config, store)[0]), {sepolia, testnet, devnet})
        with self.assertRaisesRegex(ValueError, "mainnet payment networks"):
            probe_rails(self.config, self.store)

        self.state[sepolia] = "0xaa36a7", self.now - 1801
        self.state[testnet] = "0x61", self.now - 2
        self.state[devnet] = DEVNET_GENESIS, self.now - 2
        self.assertEqual(probe_rails(self.config, store), {sepolia: False, testnet: True, devnet: True})

    def test_concurrent_initialization_binds_the_database_once(self):
        path = self.root / "new.sqlite3"
        start = Barrier(2)

        def bind(environment):
            start.wait(timeout=5)
            try:
                Store(path, environment=environment)
            except Conflict:
                return False
            return True

        with ThreadPoolExecutor(max_workers=2) as pool:
            self.assertEqual(sorted(pool.map(bind, ("mainnet", "pilot"))), [False, True])

    def test_mainnet_issues_an_invoice_and_settles_it_when_the_primary_rpc_fails(self):
        reserve = self.fallback(ETH)
        self.state[ETH] = "0x1", self.now - 1801
        self.assertTrue(probe_rails(self.config, self.store)[ETH])
        first = self.service.create(self.actor, "fallback-checkout", self.body)
        self.service.proof(self.actor, first["checkout_id"], {"tx_id": TX})
        self.state[reserve] = "0x1", self.now + 5
        self.overrides[ETH, "eth_getTransactionReceipt"] = IncompleteRead(b"")
        self.now += 7
        _, rails = load_config(self.config, self.store)

        self.calls.clear()
        self.assertEqual(reconcile(self.store, rails), 1)
        self.assertEqual(self.service.job(self.actor, first["jobs"][0]["id"])["state"], "queued")
        self.assertEqual([(network, method) for network, method, _ in self.calls], [
            (ETH, "eth_chainId"), (ETH, "eth_getTransactionByHash"), (ETH, "eth_getTransactionReceipt"),
            (reserve, "eth_chainId"), (reserve, "eth_getTransactionByHash"), (reserve, "eth_getTransactionReceipt"),
            (reserve, "eth_getBlockByNumber"), (reserve, "eth_getBlockByNumber"),
        ])

        self.calls.clear()
        refund = {"network": ETH, "recipient": RECIPIENT, "sender": SENDER, "amount": "100",
                  "approved_at": self.now - 3}
        self.assertEqual(rails[ETH].verify_refund(refund, TX).sender, SENDER)
        self.assertTrue(all(network == reserve for network, _, _ in self.calls))

    def test_fallback_pool_change_and_wrong_network_suspend_new_orders(self):
        self.fallback(ETH)
        self.overrides[ETH, "eth_chainId"] = TimeoutError()
        self.assertTrue(probe_rails(self.config, self.store)[ETH])
        self.assertIn(ETH, self.offers())
        self.rows[ETH]["rpc_fallback_urls"] = [self.rows[BNB]["rpc_url"]]
        self.write_config()
        self.assertNotIn(ETH, self.offers())
        self.assertFalse(probe_rails(self.config, self.store)[ETH])
        self.assertNotIn(ETH, self.offers())

    def test_available_backup_can_supply_transaction_history_missing_from_primary(self):
        reserve = self.fallback(ETH)
        self.overrides[ETH, "eth_getTransactionByHash"] = None
        _, rails = load_config(self.config, self.store)
        invoice = {"network": ETH, "recipient": RECIPIENT, "amount": "100"}
        self.assertEqual(rails[ETH].verify(invoice, TX).block, BLOCK)
        self.assertIn((reserve, "eth_chainId", []), self.calls)
        self.overrides[reserve, "eth_getTransactionByHash"] = None
        self.assertIsNone(rails[ETH].verify(invoice, TX))

    def test_conflicting_or_invalid_finalized_payment_cannot_be_overridden_by_backup(self):
        self.fallback(ETH)
        _, rails = load_config(self.config, self.store)
        invoice = {"network": ETH, "recipient": RECIPIENT, "amount": "100"}
        for replacement, expected in (
            ({"blockHash": "0x" + "98" * 32}, InconsistentChainState),
            ({"status": "0x0"}, InvalidProof),
        ):
            self.calls.clear()
            receipt = self.rpc(ETH, "eth_getTransactionReceipt", [TX])
            self.overrides[ETH, "eth_getTransactionReceipt"] = {**receipt, **replacement}
            with self.assertRaises(expected):
                rails[ETH].verify(invoice, TX)
            self.assertTrue(all(network == ETH for network, _, _ in self.calls))
            del self.overrides[ETH, "eth_getTransactionReceipt"]

    def test_solana_backup_can_discover_and_verify_a_payment(self):
        reserve = self.fallback(SOL)
        self.overrides[SOL, "getGenesisHash"] = TimeoutError()
        self.assertTrue(probe_rails(self.config, self.store)[SOL])
        order = self.service.create(self.actor, "fallback-solana", {**self.body, "rail": SOL})
        invoice = order["invoice"]
        signature = base58_encode(b"r" * 64)
        self.overrides[reserve, "getSignaturesForAddress"] = [{"signature": signature, "err": None}]
        self.overrides[reserve, "getTransaction"] = {
            "slot": 100, "blockTime": self.now, "meta": {"err": None}, "version": "legacy",
            "transaction": {"signatures": [signature], "message": {
                "accountKeys": [base58_encode(b"a" * 32), invoice["recipient"], invoice["reference"], "1" * 32],
                "header": {"numRequiredSignatures": 1, "numReadonlyUnsignedAccounts": 2},
                "instructions": [{
                    "programIdIndex": 3, "accounts": [0, 1, 2], "data": base58_encode(struct.pack("<IQ", 2, 100)),
                }],
            }},
        }
        _, rails = load_config(self.config, self.store)
        self.assertEqual(reconcile(self.store, rails), 1)
        self.assertEqual(self.service.job(self.actor, order["jobs"][0]["id"])["state"], "queued")
        self.assertIn((reserve, "getTransaction", [
            signature, {"encoding": "json", "commitment": "finalized", "maxSupportedTransactionVersion": 0},
        ]), self.calls)

    def test_solana_switch_restarts_partial_history_from_last_complete_scan(self):
        reserve = self.fallback(SOL)
        probe_rails(self.config, self.store)
        order = self.service.create(self.actor, "solana-history", {**self.body, "rail": SOL})
        scan = self.store.pending_solana_scans()[0]
        anchor = base58_encode(b"p" * 64)
        self.store.record_solana_page(scan, SignaturePage(anchor, None, ()))
        self.now += 21
        partial = [base58_encode(bytes([number]) * 64) for number in range(1, 21)]
        self.overrides[SOL, "getSignaturesForAddress"] = [{"signature": sig, "err": "failed"} for sig in partial]
        _, rails = load_config(self.config, self.store)
        reconcile(self.store, rails)

        self.now += 6
        reopened = Store(self.store.path, environment="mainnet", clock=lambda: self.now)
        scan = reopened.pending_solana_scans()[0]
        self.assertEqual(scan["scan_before"], partial[-1])
        self.assertIsNotNone(scan["scan_provider"])
        self.overrides[SOL, "getSignaturesForAddress"] = TimeoutError()
        self.overrides[reserve, "getSignaturesForAddress"] = []
        reconcile(reopened, rails)

        self.now += 21
        scan = reopened.pending_solana_scans()[0]
        self.assertEqual(scan["scan_after"], anchor)
        self.assertIsNone(scan["scan_before"])
        self.assertIsNone(scan["scan_provider"])
        self.assertIn((reserve, "getSignaturesForAddress", [
            order["invoice"]["reference"], {"limit": 20, "commitment": "finalized", "until": anchor},
        ]), self.calls)

    def test_existing_solana_scan_retains_checkpoints_on_schema_upgrade(self):
        path = self.root / "previous.sqlite3"
        with sqlite3.connect(path) as db:
            db.execute(
                """CREATE TABLE solana_scans (
                   invoice TEXT PRIMARY KEY, scan_before TEXT, scan_after TEXT, scan_head TEXT,
                   scan_revision INTEGER NOT NULL DEFAULT 0, scan_at INTEGER NOT NULL DEFAULT 0)""",
            )
            db.execute("INSERT INTO solana_scans VALUES ('invoice', 'before', 'after', 'head', 2, 10)")
        reopened = Store(path)
        with reopened.transaction() as db:
            scan = db.execute("SELECT scan_before,scan_after,scan_head,scan_provider FROM solana_scans").fetchone()
        self.assertEqual(tuple(scan), ("before", "after", "head", None))

    def test_invalid_fallback_configuration_is_rejected(self):
        for fallbacks in ("https://reserve.example", [self.rows[ETH]["rpc_url"]],
                          ["http://reserve.example"], [1], ["a", "b", "c"]):
            self.rows[ETH]["rpc_fallback_urls"] = fallbacks
            self.write_config()
            with self.subTest(fallbacks=fallbacks), self.assertRaises(ValueError):
                self.offers()

    def test_stale_cached_offer_cannot_create_orders_and_existing_order_can_settle(self):
        probe_rails(self.config, self.store)
        offer = self.offers()[ETH]
        first = self.service.create(self.actor, "first-checkout", self.body)
        self.rows[ETH]["rpc_url"] = self.rows[BNB]["rpc_url"]
        self.write_config()
        self.assertNotIn(ETH, self.offers())

        self.rows[ETH]["rpc_url"] = self.rows[BNB]["rpc_url"].replace(BNB, ETH)
        self.write_config()
        self.now += 121
        self.assertNotIn(ETH, self.offers())
        with self.assertRaises(RailUnavailable):
            self.store.create_checkout(
                self.actor.account_id, "stale-cached-offer", offer, [LINE], terms_acceptance=self.terms,
            )
        with self.assertRaises(CheckoutError) as exc:
            self.service.create(self.actor, "new-checkout", self.body)
        self.assertEqual(exc.exception.code, "rail_unavailable")
        self.assertEqual(self.service.create(self.actor, "first-checkout", self.body), first)

        self.service.proof(self.actor, first["checkout_id"], {"tx_id": TX})
        self.state[ETH] = "0x1", self.now - 10
        _, rails = load_config(self.config, self.store)
        self.assertEqual(reconcile(self.store, rails), 1)
        self.assertEqual(self.service.job(self.actor, first["jobs"][0]["id"])["state"], "queued")


if __name__ == "__main__":
    unittest.main()
