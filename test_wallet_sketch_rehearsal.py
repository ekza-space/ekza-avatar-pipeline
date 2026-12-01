from io import BytesIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from avatar_service.store import Store
from avatar_service.uploads import stage_upload
from test_inference_receipts import SKETCH
from tools.rehearse_testnet_order import save_json, sketch_batch, stage_sketches


class SketchRehearsalTests(unittest.TestCase):
    def test_signed_upload_preparation_reuses_live_ids_and_validates_snapshots_before_renewal(self):
        with TemporaryDirectory() as folder:
            root = Path(folder)
            (root / "first.png").write_bytes(SKETCH)
            (root / "second.png").write_bytes(SKETCH + b"2")
            description = root / "inputs.json"
            save_json(description, [
                {"class": "warrior", "image": "first.png", "brief": "Red cloak"},
                {"class": "frostguard", "image": "second.png"},
            ])
            batch = sketch_batch(description)
            sources = root / "sketches"
            sources.mkdir()
            for _, source, image in batch:
                (sources / source["sha256"]).write_bytes(image)
            plan = {
                "buyer": "fixture-buyer", "request": {"lines": [line for line, _, _ in batch]},
                "sketches": [source for _, source, _ in batch],
            }
            plan_path = root / "rehearsal.json"
            now = 1000
            store = Store(root / "data/orders.sqlite3", clock=lambda: now)
            posted = []

            class Client:
                def request(self, method, endpoint, status, *, binary):
                    posted.append((method, endpoint, status, binary))
                    return stage_upload(store, store.path.parent, plan["buyer"], BytesIO(binary))

            client = Client()
            stage_sketches(client, store, plan, plan_path)
            persisted = json.loads(plan_path.read_text())
            self.assertEqual(persisted, plan)
            self.assertEqual([call[:3] for call in posted], [("POST", "/v1/uploads", 201)] * 2)
            self.assertEqual([call[-1] for call in posted], [SKETCH, SKETCH + b"2"])
            stage_sketches(client, store, persisted, plan_path)
            self.assertEqual(len(posted), 2)
            self.assertEqual(persisted["request"]["lines"][0]["brief"], "Red cloak")

            now += 3601
            (sources / persisted["sketches"][0]["sha256"]).write_bytes(SKETCH + b"replacement")
            with self.assertRaisesRegex(RuntimeError, "saved sketch differs"):
                stage_sketches(client, store, persisted, plan_path)
            self.assertEqual(len(posted), 2)


if __name__ == "__main__":
    unittest.main()
