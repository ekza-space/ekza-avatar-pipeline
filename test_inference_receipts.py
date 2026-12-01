from contextlib import redirect_stderr, redirect_stdout
from io import BytesIO, StringIO
import json
from pathlib import Path
import struct
from tempfile import TemporaryDirectory
from time import time
from urllib.error import HTTPError
import unittest
from unittest.mock import patch

import avatar_harness
from avatar_service.backup import create_backup, restore_backup
from avatar_service.inference_receipts import import_receipt, receipt_path, recover_receipts
from avatar_service.rails import Evidence
from avatar_service.store import Conflict, InferencePlan, Offer, Store
from avatar_service.uploads import stage_upload
from avatar_service.worker import Worker
from providers import PROVIDER_RECEIPT, ProviderError, propose
from test_paid_service import BLOCK, RECIPIENT, TX


SKETCH = b"\x89PNG\r\n\x1a\n\0\0\0\rIHDR" + struct.pack(">II", 16, 16) + b"0" * 9
AUTH = {"OPENAI_API_KEY": "fixture-openai", "ANTHROPIC_API_KEY": "fixture-claude"}
NETWORK = "ethereum-sepolia"
REPLY = {
    "id": "resp-fixture", "model": "resolved-fixture",
    "output": [{"type": "message", "content": [{"type": "output_text", "text": "{}"}]}],
    "usage": {"input_tokens": 12, "output_tokens": 20},
}


class ProviderResponse(BytesIO):
    status = 200
    headers = {"x-request-id": "request-fixture"}

    def __init__(self, body):
        super().__init__(json.dumps(body).encode())


def fixture_receipt():
    receipt = []
    with patch.dict("os.environ", AUTH), patch("providers.build_opener") as opener:
        opener.return_value.open.return_value = ProviderResponse(REPLY)
        propose("openai", "fixture", "Sketch", {}, SKETCH, "image/png", record_receipt=receipt.append)
    return receipt[0]


class ReceiptTransportTests(unittest.TestCase):
    def test_usage_normalizes_provider_token_categories_and_preserves_ids(self):
        openai = {**REPLY, "usage": {"input_tokens": 100, "output_tokens": 50,
                                   "input_tokens_details": {"cached_tokens": 40, "cache_write_tokens": 12},
                                   "output_tokens_details": {"reasoning_tokens": 20}}}
        anthropic = {"id": "msg-fixture", "model": "claude-fixture",
                     "content": [{"type": "text", "text": "{}"}],
                     "usage": {"input_tokens": 100, "output_tokens": 50, "cache_read_input_tokens": 20,
                               "cache_creation_input_tokens": 30,
                               "cache_creation": {"ephemeral_5m_input_tokens": 10, "ephemeral_1h_input_tokens": 20},
                               "output_tokens_details": {"thinking_tokens": 15}}}
        compatible = {"id": "chat-fixture", "choices": [{"message": {"content": "{}"}}],
                      "usage": {"prompt_tokens": 90, "completion_tokens": 30,
                                "prompt_tokens_details": {"cached_tokens": 32},
                                "completion_tokens_details": {"reasoning_tokens": 11}}}
        fixtures = (
            ("openai", openai, (100, 50, 40, 12, None, None, 20)),
            ("anthropic", anthropic, (150, 50, 20, 30, 10, 20, 15)),
            ("compatible", compatible, (90, 30, 32, None, None, None, 11)),
        )
        for provider, body, expected in fixtures:
            captured = []
            with self.subTest(provider=provider), patch.dict("os.environ", AUTH), patch("providers.build_opener") as opener:
                opener.return_value.open.return_value = ProviderResponse({**body, "private_text": "do not record"})
                self.assertEqual(propose(provider, "fixture", "Private sketch prompt", {}, SKETCH, "image/png",
                                         base_url="http://127.0.0.1:8123/v1", record_receipt=captured.append), "{}")
                self.assertEqual(tuple(captured[0]["usage"].values()), expected)
                self.assertEqual(captured[0]["request_id"], "request-fixture")
                self.assertEqual(captured[0]["response_id"], body["id"])
                self.assertNotIn("do not record", json.dumps(captured))
                self.assertNotIn("Private sketch prompt", json.dumps(captured))

    def test_http_error_is_recorded_and_timeout_before_headers_stays_unknown(self):
        captured = []
        with patch.dict("os.environ", AUTH), patch("providers.build_opener") as opener:
            opener.return_value.open.side_effect = HTTPError(
                "https://api.example.invalid", 429, "Rate limited", {"request-id": "limited-fixture"}, BytesIO(b"secret"),
            )
            with self.assertRaises(ProviderError):
                propose("anthropic", "fixture", "Sketch", {}, SKETCH, "image/png", record_receipt=captured.append)
            self.assertEqual((captured[0]["http_status"], captured[0]["request_id"], captured[0]["usage"]),
                             (429, "limited-fixture", None))
            opener.return_value.open.side_effect = TimeoutError()
            with self.assertRaises(ProviderError):
                propose("anthropic", "fixture", "Sketch", {}, SKETCH, "image/png", record_receipt=captured.append)
        self.assertEqual(len(captured), 1)

    def test_harness_writes_receipt_before_rejecting_unusable_recipe(self):
        with TemporaryDirectory() as folder:
            root = Path(folder)
            sketch = root / "sketch.png"
            sketch.write_bytes(SKETCH)
            output = root / "proposal"
            args = ["avatar_harness.py", "--sketch", str(sketch), "--provider", "openai", "--model", "fixture",
                    "--id", "paid-sample", "--hero-class", "warrior", "--output", str(output),
                    "--recipe-only", "--record-provider-usage"]
            with patch("sys.argv", args), patch.dict("os.environ", AUTH), patch("providers.build_opener") as opener:
                opener.return_value.open.return_value = ProviderResponse(REPLY)
                with redirect_stdout(StringIO()), redirect_stderr(StringIO()):
                    self.assertEqual(avatar_harness.main(), 1)
            receipt = output / PROVIDER_RECEIPT
            self.assertEqual(json.loads(receipt.read_bytes())["usage"]["output_tokens"], 20)
            self.assertEqual(receipt.stat().st_mode & 0o777, 0o600)
            self.assertFalse((output / "spec.json").exists())


class DurableReceiptTests(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name) / "live"
        self.now = int(time())
        self.store = Store(self.root / "orders.sqlite3", clock=lambda: self.now)
        self.store.set_operating_controls(daily_limit_micros=100, per_call_micros=100)
        self.store.import_deposits(NETWORK, [RECIPIENT])
        upload = stage_upload(self.store, self.root, "alice", BytesIO(SKETCH))
        offer = Offer(NETWORK, "evm", "ETH", 100, "USD", 250, "receipt-test", self.now + 4000)
        self.order = self.store.create_checkout("alice", "receipt-checkout", offer, [
            {"input_id": upload["input_id"], "class": "warrior", "author": "Local fixture"},
        ])
        self.job = self.order["jobs"][0]["id"]
        self.store.settle(self.order["checkout_id"], Evidence(NETWORK, TX, 100, RECIPIENT, None, BLOCK, self.now))

    def write_receipt(self, fence, receipt):
        output = (self.root / receipt_path(self.job, fence)).parent
        output.mkdir(parents=True)
        avatar_harness.write_provider_receipt(output, receipt)

    def test_failed_recipe_remains_metered_and_cannot_be_dispatched_again(self):
        receipt = fixture_receipt()
        worker = Worker(self.store, self.root, provider="openai", model="fixture")

        def timed_out(command, *_args, **_kwargs):
            self.assertIn("--record-provider-usage", command)
            self.write_receipt(1, receipt)
            raise RuntimeError("render_deadline")

        with patch("avatar_service.worker.render", side_effect=timed_out) as render:
            self.assertTrue(worker.run_once())
            self.assertEqual(self.store.job("alice", self.job)["error"], "recipe_outcome_unknown")
            self.store.retry(self.job)
            self.assertTrue(worker.run_once())
            render.assert_called_once()
        report = self.store.inference_usage(job=self.job)
        self.assertEqual(report["totals"], {"dispatches": 1, "metered_dispatches": 1, "input_tokens": 12,
                                            "output_tokens": 20, "reserved_micros": 100})
        self.assertEqual(report["dispatches"][0]["receipt"]["response_id"], "resp-fixture")
        self.assertNotIn("resp-fixture", json.dumps(self.store.checkout("alice", self.order["checkout_id"])))
        self.assertFalse(import_receipt(self.store, self.root, self.job, 1))
        with self.assertRaises(Conflict):
            self.store.record_inference_receipt(self.job, 1, {**receipt, "response_id": "different"})

    def test_restart_imports_the_receipt_left_by_an_interrupted_attempt(self):
        receipt = fixture_receipt()
        claim = self.store.claim(inference=InferencePlan("openai", "fixture", lambda _: False))
        self.write_receipt(claim.fence, receipt)
        self.assertEqual(self.store.inference_usage(job=self.job)["dispatches"][0]["outcome"], "unknown")
        with self.assertRaises(Conflict):
            self.store.record_inference_receipt(self.job, claim.fence + 1, receipt)
        self.assertFalse(Worker(self.store, self.root).run_once())
        self.assertEqual(self.store.inference_usage(job=self.job)["dispatches"][0]["receipt"], receipt)

    def test_backup_preserves_unimported_receipt_and_usage_recovery_is_idempotent(self):
        claim = self.store.claim(inference=InferencePlan("openai", "fixture", lambda _: False))
        self.write_receipt(claim.fence, fixture_receipt())
        bundle = self.root.parent / "bundle"
        restored = self.root.parent / "restored"
        create_backup(self.root, bundle, "pilot")
        restore_backup(bundle, restored, "pilot")
        store = Store(restored / "orders.sqlite3")
        self.assertTrue(store.recovery_pending())
        self.assertEqual(recover_receipts(store, restored), {"scanned": 1, "recovered": 1, "invalid_jobs": []})
        self.assertEqual(recover_receipts(store, restored), {"scanned": 0, "recovered": 0, "invalid_jobs": []})
        self.assertEqual(store.inference_usage()["totals"]["metered_dispatches"], 1)


if __name__ == "__main__":
    unittest.main()
