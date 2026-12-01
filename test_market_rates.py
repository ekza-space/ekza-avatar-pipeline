import gzip
import io
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlsplit

from avatar_service.__main__ import live_rate_pairs, load_config, load_rails, read_config, refresh_rates
from avatar_service.checkout import CheckoutError, CheckoutService, SKU
from avatar_service.market_rates import CoinGeckoRates, FEED, RatesUnavailable
from avatar_service.pricing import INVOICE_WINDOW, RATE_MAX_AGE, RateSnapshot
from avatar_service.rails import base58_encode
from avatar_service.store import Store
from avatar_service.studio_auth import StudioPrincipal
from test_paid_service import LINE, RECIPIENT


PAIRS = {("ETH", "USD"), ("SOL", "USD"), ("BNB", "USD")}


def http_body(raw: bytes, encoding="identity"):
    body = io.BytesIO(raw)
    body.headers = {"Content-Encoding": encoding}
    return body


class CoinGeckoTests(unittest.TestCase):
    def test_batch_uses_asset_ids_and_preserves_exact_decimals_and_timestamp(self):
        provider = CoinGeckoRates(pro_key="local-fixture", clock=lambda: 500)
        raw = (
            b'{"ethereum":{"usd":2536.100000038,"last_updated_at":498},'
            b'"solana":{"usd":6.09E1,"last_updated_at":490},'
            b'"binancecoin":{"usd":607.91,"last_updated_at":479}}'
        )
        with patch.object(provider._opener, "open", return_value=http_body(gzip.compress(raw), "gzip")) as get:
            prices = provider.quotes(PAIRS)
        request = get.call_args.args[0]
        url = urlsplit(request.full_url)
        self.assertEqual((url.scheme, url.hostname, url.path),
                         ("https", "pro-api.coingecko.com", "/api/v3/simple/price"))
        self.assertEqual(parse_qs(url.query), {
            "ids": ["binancecoin,ethereum,solana"], "vs_currencies": ["usd"], "include_last_updated_at": ["true"],
            "precision": ["full"],
        })
        self.assertEqual(request.get_header("X-cg-pro-api-key"), "local-fixture")
        self.assertEqual(prices, {
            ("ETH", "USD"): RateSnapshot(FEED, "2536.100000038", 498),
            ("SOL", "USD"): RateSnapshot(FEED, "60.9", 490),
            ("BNB", "USD"): RateSnapshot(FEED, "607.91", 479),
        })

    def test_partial_failure_does_not_assign_fetch_time_to_raw_rates(self):
        provider = CoinGeckoRates(demo_key="demo-fixture", clock=lambda: 1000)
        raw = (
            b'{"ethereum":{"usd":2536.1,"last_updated_at":1001},'
            b'"solana":{"usd":61,"last_updated_at":819},'
            b'"binancecoin":{"usd":607.91,"last_updated_at":820}}'
        )
        with patch.object(provider._opener, "open", return_value=http_body(raw)) as get:
            self.assertEqual(provider.quotes(PAIRS), {("BNB", "USD"): RateSnapshot(FEED, "607.91", 820)})
        request = get.call_args.args[0]
        self.assertEqual(urlsplit(request.full_url).hostname, "api.coingecko.com")
        self.assertEqual(request.get_header("X-cg-demo-api-key"), "demo-fixture")
        for malformed in (b"[]", b"{", b'{"ethereum":{"usd":"200","last_updated_at":999}}',
                          b'{"ethereum":{"usd":200,"last_updated_at":true}}', b"z" * 32769):
            with self.subTest(malformed=malformed[:40]), patch.object(
                provider._opener, "open", return_value=http_body(malformed),
            ), self.assertRaises(RatesUnavailable):
                provider.quotes(PAIRS)

    def test_compressed_response_cannot_bypass_the_size_limit(self):
        provider = CoinGeckoRates(clock=lambda: 500)
        raw = gzip.compress(b" " * 32769)
        with patch.object(provider._opener, "open", return_value=http_body(raw, "gzip")), self.assertRaisesRegex(
            RatesUnavailable, "size limit",
        ):
            provider.quotes(PAIRS)

    def test_rate_limit_is_reported_without_response_body_or_credentials(self):
        provider = CoinGeckoRates(clock=lambda: 500)
        error = HTTPError("https://api.coingecko.com", 429, "Rate Limit",
                          {"Retry-After": "90"}, io.BytesIO(b"provider-private-message"))
        with patch.object(provider._opener, "open", side_effect=error), self.assertRaises(RatesUnavailable) as caught:
            provider.quotes(PAIRS)
        self.assertEqual(caught.exception.retry_after, 90)
        self.assertEqual(str(caught.exception), "CoinGecko returned HTTP 429")


class LivePricingTests(unittest.TestCase):
    def setUp(self):
        scratch = TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name)
        self.config = self.root / "rails.json"
        self.now = 1000
        self.store = Store(self.root / "orders.sqlite3", clock=lambda: self.now)
        self.owner = StudioPrincipal("62acebee-f2e1-43d0-b7dc-95c2b4003735")
        self.networks = {"ethereum-sepolia": "ETH", "solana-devnet": "SOL", "bsc-testnet": "BNB"}
        self.spec = {
            network: {"rpc_url": "http://127.0.0.1:8899", "currency": "USD", "unit_minor": 250,
                      "revision": "retail-test", "rate_feed": FEED}
            for network in self.networks
        }
        self.spec["solana-devnet"]["recipient"] = base58_encode(b"s" * 32)
        self.config.write_text(json.dumps(self.spec))
        self.store.import_deposits("ethereum-sepolia", [RECIPIENT, "0x" + "cd" * 20])
        self.store.import_deposits("bsc-testnet", ["0x" + "fe" * 20])
        self.service = CheckoutService(self.store, self.root, lambda: load_config(self.config, self.store)[0])

    def save_rates(self, **values):
        return self.store.save_market_rates({(asset, "USD"): rate for asset, rate in values.items()})

    def create(self, network, key):
        return self.service.create(self.owner, key, {"sku": SKU, "rail": network, "lines": [LINE, LINE]})

    def test_live_quotes_survive_process_restart_and_expiry_preserves_issued_invoices(self):
        self.assertEqual(self.service.catalog()["rails"], [])
        self.assertEqual(set(load_rails(read_config(self.config))), set(self.networks))
        self.assertEqual(self.save_rates(
            ETH=RateSnapshot(FEED, "2000", self.now),
            SOL=RateSnapshot(FEED, "100", self.now),
            BNB=RateSnapshot(FEED, "500", self.now),
        ), 3)
        self.store = Store(self.root / "orders.sqlite3", clock=lambda: self.now)
        offers, _ = load_config(self.config, self.store)
        self.assertEqual(offers["ethereum-sepolia"].valid_until, self.now + INVOICE_WINDOW + RATE_MAX_AGE)
        expected = {"ethereum-sepolia": "2500000000000000", "solana-devnet": "50000000", "bsc-testnet": "10000000000000000"}
        for network in self.networks:
            first = self.create(network, f"initial-{network}")
            self.assertEqual(first["invoice"]["amount_atomic"], expected[network])
            self.assertEqual(first["invoice"]["rate"]["observed_at"], 1000)
        self.now += RATE_MAX_AGE + 1
        self.assertEqual(self.service.catalog()["rails"], [])
        with self.assertRaises(CheckoutError) as caught:
            self.create("ethereum-sepolia", "after-expiry")
        self.assertEqual(caught.exception.code, "rail_unavailable")
        self.assertEqual(self.create("ethereum-sepolia", "initial-ethereum-sepolia")["invoice"]["rate"]["observed_at"], 1000)

        self.save_rates(ETH=RateSnapshot(FEED, "1000", self.now))
        self.assertEqual({rail["id"] for rail in self.service.catalog()["rails"]}, {"ethereum-sepolia"})
        second = self.create("ethereum-sepolia", "after-expiry")
        self.assertEqual(second["invoice"]["amount_atomic"], "5000000000000000")
        old = self.create("ethereum-sepolia", "initial-ethereum-sepolia")
        self.assertEqual(old["invoice"]["amount_atomic"], expected["ethereum-sepolia"])
        self.assertEqual(old["invoice"]["rate"]["observed_at"], 1000)

    def test_refresh_loop_respects_rate_limits_and_can_recover_new_sales(self):
        snapshot = RateSnapshot(FEED, "2000", self.now)
        args = SimpleNamespace(config=self.config, once=False, interval=60)
        first = RatesUnavailable("CoinGecko returned HTTP 429", retry_after=90)
        with patch.dict("os.environ", {}, clear=True), patch(
            "avatar_service.__main__.CoinGeckoRates",
        ) as provider, patch("avatar_service.__main__.time.sleep", side_effect=[None, KeyboardInterrupt]) as sleep:
            provider.return_value.quotes.side_effect = [first, {("ETH", "USD"): snapshot}]
            with self.assertLogs("avatar_service.__main__", level="WARNING") as log, self.assertRaises(KeyboardInterrupt):
                refresh_rates(args, self.store)
        self.assertEqual([call.args[0] for call in sleep.call_args_list], [90, 60])
        self.assertIn("429", log.output[0])
        self.assertEqual({rail["id"] for rail in self.service.catalog()["rails"]}, {"ethereum-sepolia"})

    def test_out_of_order_refreshes_cannot_overwrite_a_newer_observation(self):
        self.assertEqual(self.save_rates(ETH=RateSnapshot(FEED, "2000", 999)), 1)
        other = Store(self.store.path)
        self.assertEqual(other.save_market_rates({("ETH", "USD"): RateSnapshot(FEED, "1", 998)}), 0)
        self.assertEqual(other.save_market_rates({("ETH", "USD"): RateSnapshot(FEED, "3", 999)}), 0)
        self.assertEqual(self.store.market_rates(FEED)[("ETH", "USD")].fiat_per_coin, "2000")

    def test_quote_pause_and_bad_price_settings_do_not_disable_chain_checks(self):
        self.spec["ethereum-sepolia"]["quote_valid_until"] = self.now
        self.spec["bsc-testnet"]["unit_atomic"] = 1
        self.config.write_text(json.dumps(self.spec))
        configured = read_config(self.config)
        self.assertEqual(set(load_rails(configured)), set(self.networks))
        with self.assertRaisesRegex(ValueError, "live pricing configuration"):
            live_rate_pairs(configured)
        del self.spec["bsc-testnet"]["unit_atomic"]
        self.config.write_text(json.dumps(self.spec))
        self.save_rates(ETH=RateSnapshot(FEED, "2000", 999))
        self.assertFalse(self.service.catalog()["rails"])


if __name__ == "__main__":
    unittest.main()
