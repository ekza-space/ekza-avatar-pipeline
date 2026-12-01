from decimal import Decimal
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from avatar_service.inference_cost import add_costs, estimate, load_prices
from providers import _usage, validate_provider_receipt
from test_inference_receipts import fixture_receipt


PRICE = {
    "provider": "openai",
    "model": "resolved-fixture",
    "service_tier": "default",
    "max_input_tokens": 272000,
    "usd_per_million": {
        "input": "1", "cached_input": "0.05", "output": "5", "cache_write_30m": "1.25", "cache_write_12h": "2.50",
    },
}


class InferenceCostTests(unittest.TestCase):
    def setUp(self):
        self.directory = TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.price_file = Path(self.directory.name) / "prices.json"
        self.price_file.write_text(json.dumps([PRICE]))
        self.revision, self.prices = load_prices(self.price_file)
        self.receipt = fixture_receipt()
        self.receipt["service_tier"] = "default"

    def test_exact_rates_use_actual_model_and_price_each_token_once(self):
        self.receipt["usage"] = _usage("openai", {"usage": {
            "input_tokens": 100, "output_tokens": 50,
            "input_tokens_details": {
                "cached_tokens": 40, "cache_write_tokens": 12,
                "cache_write_tokens_details": {"ttl_30m_tokens": 9, "ttl_12h_tokens": 3},
            },
            "output_tokens_details": {"reasoning_tokens": 20},
        }})
        validate_provider_receipt(self.receipt)
        self.assertEqual(estimate("openai", self.receipt, self.prices), ("estimated", Decimal("0.00031875")))

    def test_missing_prices_or_usage_do_not_become_zero(self):
        self.assertEqual(estimate("openai", None, self.prices), ("missing_receipt", None))
        cases = (
            ({"response_model": "requested-alias"}, "missing_rate"),
            ({"service_tier": "priority"}, "missing_rate"),
            ({"usage": None}, "unmetered_response"),
            ({"http_status": 429}, "unmetered_response"),
            ({"usage": {**self.receipt["usage"], "input_tokens": 272001}}, "input_limit_exceeded"),
            ({"usage": {**self.receipt["usage"], "cache_write_input_tokens": 2}}, "missing_cache_write_rate"),
        )
        for fields, status in cases:
            with self.subTest(status=status):
                self.assertEqual(estimate("openai", {**self.receipt, **fields}, self.prices), (status, None))

    def test_totals_report_partial_spend_with_historical_receipts(self):
        report = add_costs({"dispatches": [
            {"provider": "openai", "receipt": self.receipt},
            {"provider": "openai", "receipt": None},
        ]}, self.price_file)
        self.assertEqual(report["inference_cost"], {
            "price_sha256": self.revision, "priced_dispatches": 1, "unpriced_dispatches": 1,
            "known_usd": "0.000112", "total_usd": None,
        })
        self.assertEqual(report["dispatches"][0]["inference_cost"]["estimated_usd"], "0.000112")
        self.assertEqual(report["dispatches"][1]["inference_cost"]["status"], "missing_receipt")

    def test_cache_breakdown_cannot_exceed_total(self):
        self.assertIsNone(_usage("openai", {"usage": {
            "input_tokens": 50, "output_tokens": 20,
            "input_tokens_details": {
                "cache_write_tokens": 5, "cache_write_tokens_details": {"ttl_30m_tokens": 10},
            },
        }}))

    def test_rate_card_rejects_duplicate_identities_and_non_decimal_values(self):
        for rows in ([PRICE, PRICE], [{**PRICE, "usd_per_million": {**PRICE["usd_per_million"], "input": 1.0}}]):
            with self.subTest(rows=rows):
                self.price_file.write_text(json.dumps(rows))
                with self.assertRaises(ValueError):
                    load_prices(self.price_file)
