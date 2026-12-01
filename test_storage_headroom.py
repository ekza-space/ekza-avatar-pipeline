from concurrent.futures import ThreadPoolExecutor
import errno
from hashlib import sha256
from io import BytesIO
from pathlib import Path
import struct
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from avatar_service.checkout import CheckoutError, CheckoutService
from avatar_service.rails import Evidence
from avatar_service.store import Offer, Store
from avatar_service.studio_auth import StudioPrincipal
from avatar_service.worker import Worker
from test_paid_service import BLOCK, LINE, RECIPIENT
from test_studio_checkout import ALICE


NETWORK = "ethereum-sepolia"
SKETCH = b"\x89PNG\r\n\x1a\n\0\0\0\rIHDR" + struct.pack(">II", 16, 16) + b"0" * 9


class StorageHeadroomTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.now = 10_000
        self.free = 1_400
        usage = patch("avatar_service.storage.disk_usage", side_effect=lambda path: SimpleNamespace(free=self.free))
        usage.start()
        self.addCleanup(usage.stop)
        self.store = Store(self.root / "orders.sqlite3", clock=lambda: self.now)
        self.store.set_storage_limits(minimum_free_bytes=1_000, bytes_per_job=200)
        self.store.import_deposits(NETWORK, [RECIPIENT, "0x" + "ee" * 20])
        self.offer = Offer(NETWORK, "evm", "ETH", 100, "USD", 250, "fixture", self.now + 5_000)
        self.actor = StudioPrincipal(ALICE)
        self.service = CheckoutService(self.store, self.root, lambda: {NETWORK: self.offer})

    def order(self, key, count=1):
        return self.service.create(self.actor, key, {"sku": "rigged-avatar-v1", "rail": NETWORK, "lines": [LINE] * count})

    def pay(self, order, number=1, included_at=None):
        invoice = order["invoice"]
        self.assertTrue(self.store.settle(order["checkout_id"], Evidence(
            NETWORK, "0x" + f"{number:02x}" * 32, int(invoice["amount_atomic"]), invoice["recipient"],
            None, BLOCK, self.now if included_at is None else included_at,
        )))

    def test_parallel_batches_share_the_same_storage_reserve_and_can_replay_under_pressure(self):
        self.assertEqual(self.service.catalog()["storage_max_lines"], 2)

        def reserve(number):
            try:
                return self.order(f"storage-race-{number}", 2)
            except CheckoutError as error:
                return error.code

        with ThreadPoolExecutor(max_workers=2) as workers:
            results = list(workers.map(reserve, (0, 1)))
        self.assertEqual(sum(isinstance(result, dict) for result in results), 1)
        self.assertIn("storage_capacity_unavailable", results)
        self.assertEqual(self.store.storage_status()["reserved_jobs"], 2)
        self.assertEqual(self.store.storage_status()["available_jobs"], 0)
        accepted = next(index for index, result in enumerate(results) if isinstance(result, dict))
        self.free = 900
        self.assertEqual(self.order(f"storage-race-{accepted}", 2), results[accepted])

    def test_paid_work_waits_and_resumes_when_one_workspace_fits(self):
        order = self.order("storage-waiting", 2)
        self.free = 1_199
        self.pay(order)
        self.assertIsNone(self.store.claim())
        status = self.service.checkout(self.actor, order["checkout_id"])
        self.assertEqual([job["wait_reason"] for job in status["jobs"]], ["storage_capacity", "storage_capacity"])
        self.assertFalse(any("delivery_estimate" in job for job in status["jobs"]))
        with self.store.transaction() as db:
            self.assertEqual([row["fence"] for row in db.execute("SELECT fence FROM jobs")], [0, 0])

        self.free = 1_200
        self.assertEqual(self.service.catalog()["storage_max_lines"], 0)
        claim = self.store.claim()
        self.assertEqual(claim.job_id, order["jobs"][0]["id"])
        name = f"{claim.job_id}/attempt-1/published/test.vrm"
        artifact = self.root / name
        artifact.parent.mkdir(parents=True)
        data = b"VRM artifact fixture"
        artifact.write_bytes(data)
        self.assertTrue(self.store.finish(claim, [
            {"id": "vrm", "kind": "vrm", "path": name, "filename": "test.vrm",
             "bytes": len(data), "sha256": sha256(data).hexdigest()},
        ]))
        self.free = 900
        with self.service.artifact(self.actor, claim.job_id, "vrm") as download:
            self.assertEqual(download.stream.read(), data)
        self.assertIsNone(self.store.claim())

    def test_expired_reservations_release_space_and_late_settlement_still_entitles_work(self):
        opened = self.now
        old = self.order("expiring-checkout", 2)
        self.now += 2701
        self.assertEqual(self.service.catalog()["storage_max_lines"], 2)
        fresh = self.order("fresh-checkout", 1)
        self.assertEqual(self.service.catalog()["storage_max_lines"], 1)
        self.pay(old, included_at=opened + 5)
        self.assertEqual(self.store.storage_status()["reserved_jobs"], 3)
        self.assertEqual(self.service.catalog()["storage_max_lines"], 0)
        self.assertEqual(self.store.checkout(ALICE, fresh["checkout_id"])["invoice"]["state"], "open")
        self.assertIsNotNone(self.store.claim())

    def test_uploads_report_reservation_pressure_and_actual_write_failure(self):
        self.order("storage-booking", 2)
        with self.assertRaises(CheckoutError) as reserved:
            self.service.upload(self.actor, BytesIO(SKETCH))
        self.assertEqual((reserved.exception.status, reserved.exception.code), (503, "storage_capacity_unavailable"))
        self.assertFalse((self.root / "inputs").exists())
        self.free += len(SKETCH)
        with patch("avatar_service.uploads.tempfile.NamedTemporaryFile", side_effect=OSError(errno.ENOSPC, "full")):
            with self.assertRaises(CheckoutError) as failed:
                self.service.upload(self.actor, BytesIO(SKETCH))
        self.assertEqual((failed.exception.status, failed.exception.code), (503, "storage_capacity_unavailable"))

    def test_worker_records_an_out_of_space_error_without_discarding_the_paid_order(self):
        order = self.order("storage-mid-render")
        self.pay(order)
        worker = Worker(self.store, self.root)
        with patch.object(worker, "_run", side_effect=OSError(errno.ENOSPC, "full")):
            self.assertTrue(worker.run_once())
        job = self.store.job(ALICE, order["jobs"][0]["id"])
        self.assertEqual((job["state"], job["error"]), ("needs_attention", "storage_exhausted"))
        self.assertEqual(self.store.checkout(ALICE, order["checkout_id"])["invoice"]["state"], "settled")
        self.assertEqual(self.store.storage_status()["reserved_jobs"], 1)
        self.store.open_refund_review(order["jobs"][0]["id"])
        self.assertEqual(self.store.storage_status()["reserved_jobs"], 0)

    def test_an_unreadable_volume_pauses_checks_and_settings_survive_restart(self):
        reopened = Store(self.store.path, clock=lambda: self.now)
        with patch("avatar_service.storage.disk_usage", side_effect=OSError(errno.ENODEV, "offline")):
            status = reopened.storage_status()
            self.assertIsNone(status["free_bytes"])
            self.assertTrue(status["renderer_blocked"])
            self.assertEqual(status["available_jobs"], 0)
            self.assertIsNone(reopened.claim())
        self.assertEqual(reopened.storage_status()["bytes_per_job"], 200)


if __name__ == "__main__":
    unittest.main()
