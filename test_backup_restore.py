from contextlib import closing
from hashlib import sha256
from io import BytesIO
import json
from pathlib import Path
import sqlite3
import struct
from tempfile import TemporaryDirectory
import time
import unittest

from avatar_service.backup import create_backup, restore_backup, verify_backup
from avatar_service.checkout import CheckoutError, CheckoutService
from avatar_service.rails import Evidence
from avatar_service.store import Conflict, Offer, RailUnavailable, Store
from avatar_service.studio_auth import StudioPrincipal
from avatar_service.uploads import stage_upload
from avatar_service.worker import WorkerBusy, renderer_lock
from test_paid_service import BLOCK, LINE, RECIPIENT, TX
from test_studio_checkout import ALICE, BOB


NETWORK = "ethereum-sepolia"
AVAILABLE = "0x" + "cd" * 20
NEW_ADDRESS = "0x" + "ef" * 20
SKETCH = b"\x89PNG\r\n\x1a\n\0\0\0\rIHDR" + struct.pack(">II", 16, 16) + b"0" * 9
VRM = b"verified asset fixture"


class BackupTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.source = self.root / "live"
        self.bundle = self.root / "backup"
        self.recovered = self.root / "restored"
        self.now = int(time.time())
        self.store = Store(self.source / "orders.sqlite3", clock=lambda: self.now)
        self.offer = Offer(NETWORK, "evm", "ETH", 100, "USD", 250, "backup-test", self.now + 4000)
        self.store.import_deposits(NETWORK, [RECIPIENT, AVAILABLE])

    def populate(self):
        upload = stage_upload(self.store, self.source, ALICE, BytesIO(SKETCH))
        sketch = {"class": "mage", "author": "Fixture", "input_id": upload["input_id"]}
        lines = [LINE, sketch, LINE]
        order = self.store.create_checkout(ALICE, "backup-checkout", self.offer, lines)
        invoice = order["checkout_id"]
        self.store.settle(invoice, Evidence(NETWORK, TX, 300, RECIPIENT, None, BLOCK, self.now))
        ready = self.store.claim()
        ready_directory = self.source / ready.job_id / "attempt-1/published"
        ready_directory.mkdir(parents=True)
        artifact = ready_directory / "character.vrm"
        artifact.write_bytes(VRM)
        self.store.finish(ready, [
            {"id": "vrm", "kind": "vrm", "filename": artifact.name, "path": str(artifact.relative_to(self.source)),
             "sha256": sha256(VRM).hexdigest(), "bytes": len(VRM)},
        ])
        pending = self.source / order["jobs"][1]["id"]
        pending.mkdir()
        (pending / "recipe-requested").touch()
        attempt = pending / "attempt-1"
        attempt.mkdir()
        (attempt / "proposal.log").write_text("private attempt log")
        self.store.cancel(ALICE, order["jobs"][2]["id"])
        late = "0x" + "aa" * 32
        self.store.add_proof(ALICE, invoice, late)
        self.store.settle(invoice, Evidence(NETWORK, late, 75, RECIPIENT, None, BLOCK, self.now), review_mismatch=True)
        (self.source / "provider-settings.json").write_text("not part of the service data model")
        return order, lines, artifact.relative_to(self.source), upload

    def test_round_trip_restores_wal_orders_private_assets_and_recovery_hold(self):
        with closing(sqlite3.connect(self.store.path)) as keeper:
            keeper.execute("PRAGMA journal_mode=WAL")
            order, lines, artifact, upload = self.populate()
            self.assertTrue((self.source / "orders.sqlite3-wal").is_file())
            report = create_backup(self.source, self.bundle, "pilot")
        self.assertEqual(verify_backup(self.bundle, "pilot"), report)
        self.assertEqual(report["files"], 4)
        self.assertFalse((self.bundle / "orders.sqlite3-wal").exists())
        metadata = json.loads((self.bundle / "backup.json").read_text())
        self.assertEqual(set(metadata["files"]), {
            "orders.sqlite3", artifact.as_posix(), f"inputs/{upload['sha256']}",
            f"{order['jobs'][1]['id']}/recipe-requested",
        })
        self.assertEqual(self.bundle.stat().st_mode & 0o777, 0o700)
        self.assertEqual((self.bundle / artifact).stat().st_mode & 0o777, 0o600)

        result = restore_backup(self.bundle, self.recovered, "pilot")
        self.assertEqual(result["recovery"]["retired_deposit_addresses"], 1)
        self.assertTrue(result["recovery"]["pending"])
        service_store = Store(self.recovered / "orders.sqlite3", clock=lambda: self.now)
        service = CheckoutService(service_store, self.recovered, lambda: {NETWORK: self.offer})
        order_id = order["checkout_id"]
        replay = service_store.create_checkout(ALICE, "backup-checkout", self.offer, lines)
        self.assertEqual(replay["checkout_id"], order_id)
        self.assertEqual(replay["invoice"]["state"], "settled")
        self.assertEqual(replay["invoice"]["payment_reviews"][0]["reason"], "additional_payment")
        self.assertEqual(replay["jobs"][2]["refund"]["status"], "review")
        self.assertTrue((self.recovered / order["jobs"][1]["id"] / "recipe-requested").is_file())
        self.assertEqual((self.recovered / "inputs" / upload["sha256"]).read_bytes(), SKETCH)
        self.assertFalse((self.recovered / "provider-settings.json").exists())
        with service.artifact(StudioPrincipal(ALICE), order["jobs"][0]["id"], "vrm") as model:
            self.assertEqual(model.stream.read(), VRM)
        with self.assertRaises(CheckoutError):
            service.artifact(StudioPrincipal(BOB), order["jobs"][0]["id"], "vrm")
        self.assertEqual(service.catalog()["rails"], [])
        self.assertIsNone(service_store.claim())
        with self.assertRaises(RailUnavailable):
            service_store.create_checkout(ALICE, "new-checkout", self.offer, [LINE])
        with self.assertRaises(Conflict):
            service_store.import_deposits(NETWORK, [AVAILABLE])
        service_store.resume_after_recovery("Reconciled fixture receipts and provider history")
        service_store.resume_after_recovery("Reconciled fixture receipts and provider history")
        self.assertFalse(service_store.recovery_pending())
        self.assertEqual(service_store.claim().job_id, order["jobs"][1]["id"])
        service_store.import_deposits(NETWORK, [NEW_ADDRESS])
        order_after = service_store.create_checkout(ALICE, "new-checkout", self.offer, [LINE])
        self.assertEqual(order_after["invoice"]["recipient"], NEW_ADDRESS)

    def test_corrupt_backup_cannot_publish_an_incomplete_restore(self):
        _, _, artifact, _ = self.populate()
        create_backup(self.source, self.bundle, "pilot")
        (self.bundle / artifact).write_bytes(b"x" * len(VRM))
        with self.assertRaisesRegex(ValueError, "failed verification"):
            verify_backup(self.bundle, "pilot")
        with self.assertRaisesRegex(ValueError, "failed verification"):
            restore_backup(self.bundle, self.recovered, "pilot")
        self.assertFalse(self.recovered.exists())

    def test_manifest_cannot_omit_files_required_by_the_order_database(self):
        _, _, artifact, _ = self.populate()
        create_backup(self.source, self.bundle, "pilot")
        manifest = self.bundle / "backup.json"
        metadata = json.loads(manifest.read_text())
        del metadata["files"][artifact.as_posix()]
        manifest.write_text(json.dumps(metadata))
        with self.assertRaisesRegex(ValueError, "file list"):
            restore_backup(self.bundle, self.recovered, "pilot")
        self.assertFalse(self.recovered.exists())

    def test_unavailable_artifact_fails_backup_before_publication(self):
        _, _, artifact, _ = self.populate()
        external = self.root / "external.vrm"
        external.write_bytes(VRM)
        entry = self.source / artifact
        entry.unlink()
        entry.symlink_to(external)
        with self.assertRaises(OSError):
            create_backup(self.source, self.bundle, "pilot")
        self.assertFalse(self.bundle.exists())

    def test_backup_respects_renderer_lock_and_existing_destinations(self):
        with renderer_lock(self.source), self.assertRaises(WorkerBusy):
            create_backup(self.source, self.bundle, "pilot")
        self.assertFalse(self.bundle.exists())
        create_backup(self.source, self.bundle, "pilot")
        with self.assertRaises(FileExistsError):
            create_backup(self.source, self.bundle, "pilot")
        with self.assertRaisesRegex(ValueError, "environment"):
            restore_backup(self.bundle, self.recovered, "mainnet")
        self.assertFalse(self.recovered.exists())
        self.recovered.mkdir()
        (self.recovered / "keep.txt").write_text("operator data")
        with self.assertRaises(FileExistsError):
            restore_backup(self.bundle, self.recovered, "pilot")
        self.assertEqual((self.recovered / "keep.txt").read_text(), "operator data")

    def test_mainnet_restore_requires_new_rpc_health_and_keeps_environment(self):
        source = self.root / "mainnet"
        mainnet = Store(source / "orders.sqlite3", environment="mainnet", clock=lambda: self.now)
        mainnet.record_rail_probe("ethereum-mainnet", "rpc", checked_at=self.now, finalized_at=self.now)
        self.assertTrue(mainnet.rail_is_healthy("ethereum-mainnet", "rpc"))
        create_backup(source, self.bundle, "mainnet")
        restore_backup(self.bundle, self.recovered, "mainnet")
        restored_path = self.recovered / "orders.sqlite3"
        with self.assertRaises(Conflict):
            Store(restored_path, environment="pilot")
        restored = Store(restored_path, environment="mainnet", clock=lambda: self.now)
        self.assertTrue(restored.recovery_pending())
        self.assertFalse(restored.rail_is_healthy("ethereum-mainnet", "rpc"))


if __name__ == "__main__":
    unittest.main()
