import asyncio
import hashlib
import hmac
import json
from pathlib import Path
import struct
from tempfile import TemporaryDirectory
import unittest

from avatar_service.checkout import ArtifactDownload, CheckoutService
from avatar_service.rails import Evidence, PaymentAmountMismatch, reconcile
from avatar_service.store import Offer, Store
from avatar_service.studio_auth import AUDIENCE, ISSUER, TOKEN_TYPE, StudioAssertions
from test_backup_restore import SKETCH
from test_paid_service import BLOCK, LINE, RECIPIENT, TX
from test_studio_checkout import ALICE, BOB, KEY, b64

try:
    from avatar_service.http import ArtifactResponse, create_app
except ModuleNotFoundError as exc:
    if exc.name != "fastapi":
        raise
    create_app = None


@unittest.skipIf(create_app is None, "Install requirements-service.txt to run HTTP tests")
class PaidHttpTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        self.store = Store(root / "orders.sqlite3", clock=lambda: 1000)
        offer = Offer("ethereum-sepolia", "evm", "ETH", 100, "USD", 250, "test", 5000)
        self.store.import_deposits(offer.network, [RECIPIENT])
        self.app = create_app(CheckoutService(self.store, root, lambda: {offer.network: offer}),
                              StudioAssertions({"test": KEY}, now=lambda: 1000), ready=lambda: None)
        self.checkout = json.dumps({"sku": "rigged-avatar-v1", "rail": offer.network, "lines": [LINE]}).encode()

    def signature(self, method, path, body, idempotency, actor):
        header = b64(json.dumps({"alg": "HS256", "typ": TOKEN_TYPE, "kid": "test"}).encode())
        claims = b64(json.dumps({
            "iss": ISSUER, "aud": AUDIENCE, "sub": actor, "iat": 1000, "exp": 1040,
            "method": method, "target": path, "body_sha256": hashlib.sha256(body).hexdigest(),
            "idempotency_key": idempotency,
        }).encode())
        signed = f"{header}.{claims}"
        return f"Bearer {signed}.{b64(hmac.digest(KEY, signed.encode('ascii'), 'sha256'))}".encode()

    async def request(self, method, path, body=b"", *, actor=ALICE, key=None, media="application/json",
                      signed_body=None, headers=(), query=b""):
        request_headers = [(b"content-type", media.encode()), *headers]
        if actor:
            authorized = body if signed_body is None else signed_body
            request_headers.append((b"authorization", self.signature(method, path, authorized, key, actor)))
        if key:
            request_headers.append((b"idempotency-key", key.encode()))
        scope = {"type": "http", "method": method, "path": path, "raw_path": path.encode(),
                 "query_string": query, "scheme": "http", "server": ("localhost", 80),
                 "headers": request_headers, "http_version": "1.1",
                 "asgi": {"version": "3.0", "spec_version": "2.4"}}
        midpoint = len(body) // 2
        chunks = iter(({"type": "http.request", "body": body[:midpoint], "more_body": True},
                       {"type": "http.request", "body": body[midpoint:], "more_body": False}))
        messages = []

        async def receive():
            return next(chunks)

        async def send(message):
            messages.append(message)

        await self.app(scope, receive, send)
        start = messages[0]
        return start["status"], dict(start["headers"]), b"".join(m.get("body", b"") for m in messages[1:])

    async def test_checkout_is_idempotent_scoped_and_requires_reconciliation(self):
        for path in ("/healthz", "/readyz"):
            self.assertEqual((await self.request("GET", path, actor=None))[0], 200)
        self.assertEqual((await self.request("GET", "/v1/catalog", actor=None))[0], 401)
        first = await self.request("POST", "/v1/checkouts", self.checkout, key="checkout-http")
        self.assertEqual(first[0], 201)
        self.assertEqual(first[1][b"cache-control"], b"private, no-store")
        second = await self.request("POST", "/v1/checkouts", self.checkout, key="checkout-http")
        self.assertEqual(second[2], first[2])
        checkout = json.loads(first[2])
        invoice_url = f"/v1/checkouts/{checkout['checkout_id']}"
        job_url = f"/v1/jobs/{checkout['jobs'][0]['id']}"
        self.assertEqual((await self.request("GET", invoice_url, actor=BOB))[0], 404)
        self.assertEqual((await self.request("GET", job_url + "/artifacts/vrm", actor=BOB))[0], 404)
        proof = json.dumps({"tx_id": TX}).encode()
        self.assertEqual((await self.request("POST", invoice_url + "/payment-proofs", proof))[0], 202)
        self.assertIsNone(self.store.claim())
        status = await self.request("GET", job_url)
        self.assertEqual(json.loads(status[2])["state"], "awaiting_payment")

    async def test_checkout_locks_the_selected_sketch_outfit(self):
        _, _, catalog = await self.request("GET", "/v1/catalog")
        self.assertEqual(json.loads(catalog)["sketch_outfits"], ["plate", "cape"])
        status, _, upload = await self.request("POST", "/v1/uploads", SKETCH, media="image/png")
        self.assertEqual(status, 201)
        line = {"class": "frostguard", "author": "Fixture", "input_id": json.loads(upload)["input_id"]}
        body = {**json.loads(self.checkout), "lines": [{**line, "outfit": "plate"}]}
        path = "/v1/checkouts"
        plate = json.dumps(body).encode()
        created = await self.request("POST", path, plate, key="outfit-http")
        self.assertEqual(created[0], 201)
        job = json.loads(created[2])["jobs"][0]
        self.assertEqual(job["outfit"], "plate")
        status = await self.request("GET", f"/v1/jobs/{job['id']}")
        self.assertEqual((status[0], json.loads(status[2])["outfit"]), (200, "plate"))
        replay = await self.request("POST", path, plate, key="outfit-http")
        self.assertEqual((replay[0], replay[2]), (201, created[2]))
        body["lines"][0]["outfit"] = "cape"
        changed = await self.request("POST", path, json.dumps(body).encode(), key="outfit-http")
        self.assertEqual(changed[0], 409)

        for invalid in ({**line, "outfit": []}, {**LINE, "outfit": "plate"}):
            body["lines"] = [invalid]
            denied = await self.request("POST", path, json.dumps(body).encode(), key="invalid-outfit-http")
            self.assertEqual(denied[0], 422)

    async def test_validates_exact_request_bytes_and_applies_body_bounds(self):
        path = "/v1/checkouts"
        tampered = await self.request("POST", path, self.checkout + b" ", signed_body=self.checkout, key="checkout-http")
        self.assertEqual(tampered[0], 401)
        rejected_query = await self.request("POST", path, self.checkout, key="checkout-http", query=b"unknown=1")
        self.assertEqual(rejected_query[0], 400)
        self.assertEqual(rejected_query[1][b"x-request-id"].decode(), json.loads(rejected_query[2])["request_id"])
        rejected_body = await self.request("POST", path, b"0" * (300 * 1024), key="checkout-http")
        self.assertEqual(rejected_body[0], 413)
        rejected_length = await self.request("POST", path, key="checkout-http",
                                             headers=[(b"content-length", b"400000")])
        self.assertEqual(rejected_length[0], 413)
        self.assertEqual((await self.request("POST", path, self.checkout, media="text/plain"))[0], 415)
        self.assertEqual(self.store.list_checkouts(ALICE), [])

    async def test_authenticated_customer_sees_payment_review_and_operator_notes_stay_private(self):
        _, _, body = await self.request("POST", "/v1/checkouts", self.checkout, key="review-http-test")
        invoice = json.loads(body)["checkout_id"]
        path = f"/v1/checkouts/{invoice}"
        proof = json.dumps({"tx_id": TX}).encode()
        self.assertEqual((await self.request("POST", path + "/payment-proofs", proof))[0], 202)
        _, _, state = await self.request("GET", path)
        self.assertTrue(json.loads(state)["invoice"]["proof_pending"])
        network = "ethereum-sepolia"

        class Underpaid:
            def verify(self, _invoice, tx_id):
                raise PaymentAmountMismatch(Evidence(network, tx_id, 85, RECIPIENT, None, BLOCK, 1000))

        self.assertEqual(reconcile(self.store, {network: Underpaid()}), 0)
        _, _, state = await self.request("GET", path)
        self.assertEqual(json.loads(state)["invoice"]["payment_reviews"], [
            {"transaction_id": TX, "status": "open", "reason": "short_payment", "amount_atomic": "85"},
        ])
        self.assertEqual((await self.request("GET", path, actor=BOB))[0], 404)
        self.store.resolve_payment_review(invoice, TX, "Private treasury record")
        _, _, state = await self.request("GET", path)
        self.assertNotIn(b"Private treasury record", state)
        self.assertEqual(json.loads(state)["invoice"]["payment_reviews"][0]["status"], "resolved")

    async def test_raw_sketch_and_download_disconnect(self):
        image = b"\x89PNG\r\n\x1a\n\0\0\0\rIHDR" + struct.pack(">II", 16, 16) + b"0" * 9
        status, _, upload = await self.request("POST", "/v1/uploads", image, media="image/png")
        self.assertEqual(status, 201)
        self.assertEqual(json.loads(upload)["sha256"], hashlib.sha256(image).hexdigest())
        self.assertEqual((await self.request("POST", "/v1/uploads", b"garbage", media="image/png"))[0], 422)

        from io import BytesIO

        stream = BytesIO(b"vrm")
        artifact = ArtifactResponse(ArtifactDownload(stream, "avatar.vrm", 3, "model/gltf-binary", "0" * 64))

        started = asyncio.Event()

        async def send(message):
            if message["type"] == "http.response.start":
                started.set()
                await asyncio.Future()

        async def disconnect():
            await started.wait()
            return {"type": "http.disconnect"}

        scope = {"type": "http", "asgi": {"spec_version": "2.3"}}
        await asyncio.wait_for(artifact(scope, disconnect, send), timeout=2)
        self.assertTrue(stream.closed)

    async def test_terms_acceptance_is_bound_to_the_authenticated_invoice_and_signed_request(self):
        text = "Example order terms for the automated test."
        original = self.store.publish_checkout_terms("first-v1", text)
        body = json.loads(self.checkout)
        body["terms_acceptance"] = {key: original[key] for key in ("revision", "sha256")}
        post = json.dumps(body).encode()
        path = "/v1/checkouts"
        self.assertEqual((await self.request("POST", path, post + b" ", signed_body=post, key="terms-auth-test"))[0], 401)
        status, _, response = await self.request("POST", path, post, key="terms-auth-test")
        self.assertEqual(status, 201)
        checkout = json.loads(response)
        self.assertEqual(checkout["invoice"]["terms"]["accepted_at"], "1970-01-01T00:16:40Z")
        self.assertEqual(checkout["invoice"]["terms"]["text"], text)
        self.store.publish_checkout_terms("second-v2", "Updated terms for the automated test.")
        self.assertEqual((await self.request("POST", path, post, key="terms-auth-test"))[2], response)
        status, _, response = await self.request("POST", path, post, key="terms-stale-test")
        self.assertEqual(status, 409)
        self.assertEqual(json.loads(response)["error"]["code"], "terms_changed")
        wrong_owner, *_ = await self.request("GET", f"{path}/{checkout['checkout_id']}", actor=BOB)
        self.assertEqual(wrong_owner, 404)


if __name__ == "__main__":
    unittest.main()
