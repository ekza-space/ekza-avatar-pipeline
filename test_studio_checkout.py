import base64
from dataclasses import replace
import hashlib
import hmac
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from avatar_service.checkout import CheckoutError, CheckoutService
from avatar_service.pricing import RateSnapshot
from avatar_service.rails import Evidence, base58_encode
from avatar_service.store import Offer, Store
from avatar_service.studio_auth import AUDIENCE, ISSUER, TOKEN_TYPE, InvalidAssertion, StudioAssertions, StudioPrincipal
from test_paid_service import BLOCK, LINE, RECIPIENT, TX


ALICE = "62acebee-f2e1-43d0-b7dc-95c2b4003735"
BOB = "c55a8a17-f75c-40bd-9bba-8036bf4d99d4"
KEY = hashlib.sha256(b"dedicated test fixture").digest()


def b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


class AuthenticationTests(unittest.TestCase):
    def setUp(self):
        self.auth = StudioAssertions({"test-key": KEY}, now=lambda: 1000)
        self.method, self.target = "POST", "/v1/checkouts"
        self.body = b'{"sku":"rigged-avatar-v1"}'
        self.key = "checkout-0001"
        self.header = {"alg": "HS256", "kid": "test-key", "typ": TOKEN_TYPE}
        self.claims = {
            "iss": ISSUER, "aud": AUDIENCE, "sub": ALICE,
            "iat": 1000, "exp": 1040, "method": self.method, "target": self.target,
            "body_sha256": hashlib.sha256(self.body).hexdigest(), "idempotency_key": self.key,
        }

    def assertion(self, claim_changes=None, header_changes=None, raw_claims=None):
        head = b64(json.dumps({**self.header, **(header_changes or {})}).encode())
        claims = b64(raw_claims or json.dumps({**self.claims, **(claim_changes or {})}).encode())
        signature = b64(hmac.digest(KEY, f"{head}.{claims}".encode("ascii"), "sha256"))
        return f"Bearer {head}.{claims}.{signature}"

    def authenticate(self, token, **changes):
        request = {"method": self.method, "target": self.target, "body": self.body, "idempotency_key": self.key}
        return self.auth.authenticate(token, **{**request, **changes})

    def test_authentication_binds_target_body_and_idempotency(self):
        token = self.assertion()
        self.assertEqual(self.authenticate(token), StudioPrincipal(ALICE))
        for mismatch in ({"method": "GET"}, {"target": "/v1/checkouts/x"},
                         {"body": b"other body"}, {"idempotency_key": "other-key"}):
            with self.subTest(mismatch=mismatch), self.assertRaises(InvalidAssertion):
                self.authenticate(token, **mismatch)

    def test_rejects_expired_cross_audience_and_unexpected_token_types(self):
        for reason in (
            self.assertion(claim_changes={"exp": 1000}),
            self.assertion(claim_changes={"exp": 100000}),
            self.assertion(claim_changes={"iat": True}),
            self.assertion(claim_changes={"iat": 1010}),
            self.assertion(claim_changes={"aud": "different-api"}),
            self.assertion(claim_changes={"sub": "operator"}),
            self.assertion(header_changes={"alg": "none"}),
            self.assertion(header_changes={"typ": "JWT"}),
            self.assertion(header_changes={"kid": "wrong"}),
            self.assertion(raw_claims=json.dumps(self.claims).encode()[:-1] + b', "sub":"duplicate"}'),
            self.assertion()[:-1] + ("x" if not self.assertion().endswith("x") else "a"),
        ):
            with self.assertRaises(InvalidAssertion):
                self.authenticate(reason)


class CheckoutServiceTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.now = 1000
        self.store = Store(self.root / "orders.sqlite3", clock=lambda: self.now)
        self.offer = Offer("ethereum-sepolia", "evm", "ETH", 100, "USD", 250, "retail-v1", 5000)
        self.offers = {self.offer.network: self.offer}
        self.store.import_deposits(self.offer.network, [RECIPIENT])
        self.service = CheckoutService(self.store, self.root, lambda: self.offers)
        self.alice, self.bob = StudioPrincipal(ALICE), StudioPrincipal(BOB)
        self.body = {"sku": "rigged-avatar-v1", "rail": self.offer.network, "lines": [LINE]}

    def create(self):
        return self.service.create(self.alice, "checkout-0002", self.body)

    def assert_code(self, expected, status, operation, *args):
        with self.assertRaises(CheckoutError) as failure:
            operation(*args)
        self.assertEqual((failure.exception.code, failure.exception.status), (expected, status))

    def test_customer_continues_own_order_during_disabled_rail(self):
        first = self.create()
        self.assertTrue(first["invoice"]["expires_at"].endswith("Z"))
        self.assertEqual(self.service.list_checkouts(self.alice)["items"], [first])
        self.assertEqual(self.service.list_checkouts(self.bob)["items"], [])
        self.assert_code("checkout_not_found", 404, self.service.checkout, self.bob, first["checkout_id"])

        self.offers.clear()
        self.assertEqual(self.create(), first)
        self.assert_code("rail_unavailable", 503, self.service.create, self.alice, "a-fresh-key", self.body)
        altered = {**self.body, "lines": [LINE, LINE]}
        self.assert_code("idempotency_conflict", 409, self.service.create, self.alice, "checkout-0002", altered)

    def test_merchant_sets_price_and_proof_only_creates_pending_work(self):
        self.assert_code("invalid_checkout", 422, self.service.create, self.alice, "valid-key",
                         {**self.body, "price": 1, "account_id": BOB})
        first = self.create()
        self.assert_code("checkout_not_found", 404, self.service.proof, self.bob, first["checkout_id"], {"tx_id": TX})
        self.service.proof(self.alice, first["checkout_id"], {"tx_id": TX})
        self.assertIsNone(self.store.claim())
        self.assertEqual(self.service.job(self.alice, first["jobs"][0]["id"])["state"], "awaiting_payment")
        self.assert_code("cancel_conflict", 409, self.service.cancel, self.alice, first["jobs"][0]["id"])

    def test_changed_fiat_price_waits_for_review_and_preserves_issued_invoices(self):
        network = self.offer.network
        self.store.import_deposits(network, ["0x" + "ac" * 20])
        before = self.service.catalog()["rails"][0]["price_quote"]
        body = {**self.body, "price_quote": before}
        order = self.service.create(self.alice, "already-issued", body)
        self.assertEqual(order["invoice"]["fiat_reference"]["minor_units"], 250)

        self.offers[network] = replace(self.offer, unit_minor=300)
        after = self.service.catalog()["rails"][0]["price_quote"]
        self.assertNotEqual(before, after)
        self.assert_code("price_changed", 409, self.service.create, self.bob, "stale-catalog", body)
        self.assert_code("invalid_checkout", 422, self.service.create, self.bob, "malformed-token",
                         {**body, "price_quote": "250"})
        self.assertEqual(self.store.available_deposit_counts([network]), {network: 1})
        self.assertEqual(self.service.list_checkouts(self.bob)["items"], [])
        reviewed = {**body, "price_quote": after}
        self.assert_code("idempotency_conflict", 409, self.service.create, self.alice, "already-issued", reviewed)
        self.assertEqual(self.service.create(self.alice, "already-issued", body), order)
        second = self.service.create(self.bob, "stale-catalog", reviewed)
        self.assertEqual(second["invoice"]["fiat_reference"]["minor_units"], 300)

        self.offers.clear()
        self.assertEqual(self.service.create(self.alice, "already-issued", body), order)

    def test_fiat_price_quote_survives_a_rate_update(self):
        network = self.offer.network
        initial = replace(self.offer, unit_atomic=None, rate=RateSnapshot("fixture", "2000", self.now))
        self.offers[network] = initial
        quote = self.service.catalog()["rails"][0]["price_quote"]
        self.now += 1
        updated = replace(initial, rate=RateSnapshot("fixture", "1000", self.now))
        self.offers[network] = updated
        self.assertEqual(self.service.catalog()["rails"][0]["price_quote"], quote)
        self.assertNotEqual(initial.allocations(1), updated.allocations(1))
        order = self.service.create(self.alice, "current-rate", {**self.body, "price_quote": quote})
        self.assertEqual(order["invoice"]["fiat_reference"]["minor_units"], 250)
        self.assertEqual(order["invoice"]["amount_atomic"], str(updated.allocations(1)[0]))

    def test_catalog_omits_expired_rail(self):
        self.offers[self.offer.network] = replace(self.offer, valid_until=1100)
        self.assertEqual(self.service.catalog()["rails"], [])

    def test_catalog_pauses_exhausted_deposits_and_keeps_existing_invoices(self):
        eth, sol = self.offer.network, "solana-devnet"
        self.offers[sol] = Offer(sol, "solana", "SOL", 100, "USD", 250, "retail-v1", 5000, base58_encode(b"s" * 32))
        self.assertEqual([rail["id"] for rail in self.service.catalog()["rails"]], [eth, sol])

        order = self.create()
        catalog = self.service.catalog()
        self.assertEqual([rail["id"] for rail in catalog["rails"]], [sol])
        self.assertEqual(catalog["deposits_unavailable"], [eth])
        self.assertEqual(self.store.available_deposit_counts([eth]), {eth: 0})
        self.assert_code("rail_unavailable", 503, self.service.create, self.bob, "empty-pool-key", self.body)
        self.assertEqual(self.service.list_checkouts(self.bob)["items"], [])
        self.assertEqual(self.create(), order)
        self.service.proof(self.alice, order["checkout_id"], {"tx_id": TX})
        self.assertTrue(self.store.settle(order["checkout_id"], Evidence(eth, TX, 100, RECIPIENT, None, BLOCK, 1000)))

        new_address = "0x" + "ac" * 20
        self.store.import_deposits(eth, [RECIPIENT, new_address])
        catalog = self.service.catalog()
        self.assertEqual(catalog["deposits_unavailable"], [])
        self.assertEqual([rail["id"] for rail in catalog["rails"]], [eth, sol])
        second = self.service.create(self.bob, "empty-pool-key", self.body)
        self.assertEqual(second["invoice"]["recipient"], new_address)

    def test_successful_artifact_is_private_and_cannot_escape_through_symlinks(self):
        first = self.create()
        self.store.settle(first["checkout_id"], Evidence(
            self.offer.network, TX, 100, RECIPIENT, None, BLOCK, 1000,
        ))
        claim = self.store.claim()
        output = self.root / claim.job_id / "attempt-1" / "published"
        output.mkdir(parents=True)
        path = output / "avatar.vrm"
        data = b"demo VRM"
        path.write_bytes(data)
        self.store.finish(claim, [{
            "id": "vrm", "kind": "vrm", "filename": "avatar.vrm", "bytes": len(data),
            "sha256": hashlib.sha256(data).hexdigest(), "path": path.relative_to(self.root).as_posix(),
        }])
        self.assertNotIn("path", self.service.job(self.alice, claim.job_id)["artifacts"][0])
        self.assert_code("job_not_found", 404, self.service.artifact, self.bob, claim.job_id, "vrm")
        with self.service.artifact(self.alice, claim.job_id, "vrm") as artifact:
            self.assertEqual(artifact.stream.read(), data)
            self.assertEqual(artifact.media_type, "model/gltf-binary")
        decoy = self.root / "unrelated"
        decoy.write_bytes(data)
        path.unlink()
        path.symlink_to(decoy)
        self.assert_code("artifact_unavailable", 503, self.service.artifact, self.alice, claim.job_id, "vrm")


if __name__ == "__main__":
    unittest.main()
