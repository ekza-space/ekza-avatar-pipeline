"""Estimate provider charges from observed token counts and an operator's USD rates."""
from __future__ import annotations

import argparse
from decimal import Decimal
from hashlib import sha256
import json
from pathlib import Path
import re

from providers import CACHE_WRITE_TOKEN_FIELDS, validate_provider_receipt


BASE_RATES = {"input", "cached_input", "output"}
CACHE_RATES = {"cache_write", *CACHE_WRITE_TOKEN_FIELDS}
USD_RATE = re.compile(r"(?:0|[1-9][0-9]{0,6})(?:\.[0-9]{1,8})?")
PER_MILLION = Decimal(1_000_000)


def load_prices(path: Path) -> tuple[str, dict]:
    raw = path.read_bytes()
    rows = json.loads(raw)
    if not isinstance(rows, list) or not rows:
        raise ValueError("Inference prices must be a nonempty array")
    prices = {}
    required = {"provider", "model", "service_tier", "usd_per_million"}
    for row in rows:
        if not isinstance(row, dict) or not required <= row.keys() <= required | {"max_input_tokens"}:
            raise ValueError("Invalid inference price entry")
        provider, model, tier = (row[field] for field in ("provider", "model", "service_tier"))
        identity = (provider, model, tier)
        if (not all(isinstance(value, str) and value.strip() == value and value for value in (provider, model))
                or (tier is not None and (not isinstance(tier, str) or not tier or tier.strip() != tier))
                or identity in prices):
            raise ValueError("Invalid or duplicate inference price identity")
        rates = row["usd_per_million"]
        if (not isinstance(rates, dict) or not BASE_RATES <= rates.keys() <= BASE_RATES | CACHE_RATES
                or any(not isinstance(rate, str) or not USD_RATE.fullmatch(rate) for rate in rates.values())):
            raise ValueError("Inference rates must be nonnegative USD decimal strings per million tokens")
        limit = row.get("max_input_tokens")
        if "max_input_tokens" in row and (type(limit) is not int or limit <= 0):
            raise ValueError("Invalid input-token limit for inference prices")
        prices[identity] = (limit, {field: Decimal(rate) for field, rate in rates.items()})
    return sha256(raw).hexdigest(), prices


def estimate(provider: str, receipt: dict | None, prices: dict) -> tuple[str, Decimal | None]:
    if receipt is None:
        return "missing_receipt", None
    if not 200 <= receipt["http_status"] < 300 or receipt["usage"] is None:
        return "unmetered_response", None
    usage = receipt["usage"]
    rate = prices.get((provider, receipt["response_model"], receipt["service_tier"]))
    if rate is None:
        return "missing_rate", None
    limit, rates = rate
    if limit is not None and usage["input_tokens"] > limit:
        return "input_limit_exceeded", None
    cached = usage["cache_read_input_tokens"] or 0
    written = usage["cache_write_input_tokens"] or 0
    counts = {
        "input": usage["input_tokens"] - cached - written,
        "cached_input": cached,
        "output": usage["output_tokens"],
    }
    for kind, field in CACHE_WRITE_TOKEN_FIELDS.items():
        count = usage.get(field) or 0
        if kind in rates:
            counts[kind] = count
            written -= count
    # A generic write rate may cover undifferentiated writes, or classes with
    # no specific rate. Without that price, any remaining write is unresolved.
    counts["cache_write"] = written
    if any(count and kind not in rates for kind, count in counts.items()):
        return "missing_cache_write_rate", None
    cost = sum((count * rates[kind] for kind, count in counts.items() if count), Decimal(0))
    return "estimated", cost / PER_MILLION


def cost_result(status: str, amount: Decimal | None) -> dict:
    return {"status": status, "estimated_usd": format(amount, "f") if amount is not None else None}


def add_costs(report: dict, price_file: Path) -> dict:
    revision, prices = load_prices(price_file)
    priced = []
    for dispatch in report["dispatches"]:
        status, amount = estimate(dispatch["provider"], dispatch["receipt"], prices)
        dispatch["inference_cost"] = cost_result(status, amount)
        if amount is not None:
            priced.append(amount)
    total = format(sum(priced, Decimal(0)), "f")
    count = len(report["dispatches"])
    report["inference_cost"] = {
        "price_sha256": revision,
        "priced_dispatches": len(priced),
        "unpriced_dispatches": count - len(priced),
        "known_usd": total,
        "total_usd": total if len(priced) == count else None,
    }
    return report


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--receipt", type=Path)
    source.add_argument("--job-dir", type=Path, help="Geometry build with draft and revision receipts")
    parser.add_argument("--provider", choices=("openai", "anthropic", "compatible"), required=True)
    parser.add_argument("--prices", type=Path, required=True)
    args = parser.parse_args()
    try:
        if args.job_dir:
            counters = json.loads((args.job_dir / "inference-usage.json").read_bytes())
            count = counters["provider_calls"]
            if type(count) is not int or count not in (1, 2):
                raise ValueError("Invalid geometry provider call count")
            stages = ("draft", "revision")[:count]
            dispatches = []
            for stage in stages:
                path = args.job_dir / stage / "provider-receipt.json"
                receipt = validate_provider_receipt(json.loads(path.read_bytes())) if path.is_file() else None
                dispatches.append({"pass": stage, "provider": args.provider, "receipt": receipt})
            report = add_costs({"dispatches": dispatches}, args.prices)
            for dispatch in dispatches:
                dispatch.pop("receipt")
            print(json.dumps(report, indent=2))
            return
        receipt = validate_provider_receipt(json.loads(args.receipt.read_bytes()))
        revision, prices = load_prices(args.prices)
        status, amount = estimate(args.provider, receipt, prices)
    except (OSError, ValueError, KeyError, TypeError) as error:
        parser.exit(1, f"Inference cost: {error}\n")
    print(json.dumps({"price_sha256": revision, **cost_result(status, amount)}, indent=2))


if __name__ == "__main__":
    main()
