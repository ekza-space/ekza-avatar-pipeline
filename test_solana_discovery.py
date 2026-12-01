import json
from pathlib import Path
import struct
from tempfile import TemporaryDirectory
import unittest
from urllib.parse import parse_qs, urlsplit

from avatar_service.__main__ import load_config
from avatar_service.rails import SignaturePage, SolanaRail, Unavailable, base58_encode, reconcile
from avatar_service.store import Offer, Store
from test_paid_service import LINE


def signature(number):
    return base58_encode(bytes([number]) * 64)


class DiscoveryTests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / "orders.sqlite3"
        self.now = 1000
        self.store = Store(self.path, clock=lambda: self.now)
        self.network = "solana-devnet"
        self.recipient = base58_encode(b"t" * 32)
        self.offer = Offer(self.network, "solana", "SOL", 25_000_001, "USD", 250, "test-price", 5000, self.recipient)
        self.checkout = self.store.create_checkout("alice", "solana-order-0001", self.offer, [LINE])
        self.invoice = self.checkout["invoice"]
        self.reference = self.invoice["reference"]

    def test_auto_discovery_uses_paginated_finalized_history_and_recovers_after_restart(self):
        instructions = urlsplit(self.invoice["payment_url"])
        self.assertEqual((instructions.scheme, instructions.path), ("solana", self.recipient))
        self.assertEqual(parse_qs(instructions.query)["amount"], ["0.025000001"])
        self.assertEqual(parse_qs(instructions.query)["reference"], [self.reference])
        valid = signature(21)
        failed = [signature(number) for number in range(1, 21)]
        requests = []

        def rpc(method, params):
            if method == "getGenesisHash":
                return "fixture-genesis"
            if method == "getSignaturesForAddress":
                ref, options = params
                self.assertEqual(ref, self.reference)
                self.assertEqual(options["commitment"], "finalized")
                requests.append(options)
                if options.get("before") == failed[-1]:
                    return [{"signature": valid, "err": None}]
                return [{"signature": row, "err": "failed"} for row in failed]
            if method == "getTransaction":
                self.assertEqual(params[0], valid)
                self.assertEqual(params[1]["commitment"], "finalized")
                return {
                    "slot": 4, "blockTime": 1020, "meta": {"err": None}, "version": "legacy",
                    "transaction": {"signatures": [valid], "message": {
                        "accountKeys": [base58_encode(b"p" * 32), self.recipient, self.reference, "1" * 32],
                        "header": {"numRequiredSignatures": 1, "numReadonlyUnsignedAccounts": 2},
                        "instructions": [{
                            "programIdIndex": 3, "accounts": [0, 1, 2],
                            "data": base58_encode(struct.pack("<IQ", 2, 25_000_001)),
                        }],
                    }},
                }
            self.fail(f"Unexpected RPC method {method}")

        rails = {self.network: SolanaRail(self.network, "fixture-genesis", rpc)}
        self.assertEqual(reconcile(self.store, rails), 0)
        self.assertIsNone(self.store.claim())
        self.now = 2000  # The transaction was included on time, but finalized after expiry.
        restarted = Store(self.path, clock=lambda: self.now)
        self.assertEqual(reconcile(restarted, rails), 1)
        self.assertEqual(requests[1]["before"], failed[-1])
        self.assertEqual(reconcile(restarted, rails), 0)
        self.assertEqual(restarted.claim().job_id, self.checkout["jobs"][0]["id"])
        self.assertEqual(restarted.checkout("alice", self.invoice["id"])["invoice"]["state"], "settled")

    def test_stale_page_cannot_advance_cursor_or_insert_proofs(self):
        stale = self.store.pending_solana_scans()[0]
        higher = signature(1)
        lower = signature(2)
        self.store.record_solana_page(stale, SignaturePage(higher, None, (higher,)))
        self.store.record_solana_page(stale, SignaturePage(lower, None, (lower,)))
        self.assertEqual([proof["tx_id"] for proof in self.store.pending_proofs()], [higher])
        self.now += 21
        self.assertEqual(self.store.pending_solana_scans()[0]["scan_after"], higher)

    def test_active_pre_discovery_invoice_is_backfilled_when_database_reopens(self):
        # Only the temporary test database simulates the previous schema.
        with self.store.transaction(write=True) as db:
            db.execute("DROP TABLE solana_scans")
        reopened = Store(self.path, clock=lambda: self.now)
        rows = reopened.pending_solana_scans()
        self.assertEqual([row["reference"] for row in rows], [self.reference])
        self.assertIsNone(rows[0]["scan_before"])

    def test_pilot_config_cannot_select_another_genesis_hash(self):
        config = self.path.parent / "rail.json"
        config.write_text(json.dumps({self.network: {
            "rpc_url": "https://example.invalid/solana",
            "genesis_hash": base58_encode(b"x" * 32),
            "recipient": self.recipient,
        }}))
        with self.assertRaisesRegex(ValueError, "known Solana Devnet"):
            load_config(config)

    def test_wrong_cluster_or_nonadvancing_cursor_is_retryable(self):
        invoice = self.store.pending_solana_scans()[0]
        rail = SolanaRail(self.network, "fixture-genesis", lambda method, _: "wrong-genesis")
        with self.assertRaises(Unavailable):
            rail.discover(invoice)
        cursor = signature(1)
        invoice["scan_before"] = cursor
        rail = SolanaRail(self.network, "fixture-genesis", lambda method, _: (
            "fixture-genesis" if method == "getGenesisHash" else [{"signature": cursor, "err": None}]
        ))
        with self.assertRaises(Unavailable):
            rail.discover(invoice)
        self.assertEqual(self.store.pending_proofs(), [])


if __name__ == "__main__":
    unittest.main()
