"""Refresh reference prices from CoinGecko's timestamped spot data."""
from __future__ import annotations

from decimal import Decimal, InvalidOperation
import gzip
from http.client import HTTPException
import io
import json
import re
import time
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, build_opener
import zlib

from .pricing import RateSnapshot
from .rails import NoRedirect


FEED = "coingecko"
COIN_IDS = {"BNB": "binancecoin", "ETH": "ethereum", "SOL": "solana"}
CURRENCY = re.compile(r"[A-Z]{3}")
MAX_RESPONSE_BYTES = 32 * 1024


class RatesUnavailable(RuntimeError):
    def __init__(self, message: str, retry_after: int = 0):
        super().__init__(message)
        self.retry_after = retry_after


class CoinGeckoRates:
    def __init__(self, *, demo_key: str | None = None, pro_key: str | None = None, clock=time.time):
        if demo_key and pro_key:
            raise ValueError("Choose one CoinGecko API plan")
        if any(key and not re.fullmatch(r"[A-Za-z0-9_-]{1,256}", key) for key in (demo_key, pro_key)):
            raise ValueError("Invalid CoinGecko API key format")
        self._clock = clock
        self._opener = build_opener(NoRedirect())
        host = "pro-api.coingecko.com" if pro_key else "api.coingecko.com"
        self._endpoint = f"https://{host}/api/v3/simple/price"
        self._headers = {"Accept": "application/json", "Accept-Encoding": "gzip", "Connection": "close"}
        if pro_key:
            self._headers["x-cg-pro-api-key"] = pro_key
        if demo_key:
            self._headers["x-cg-demo-api-key"] = demo_key

    def quotes(self, pairs: set[tuple[str, str]]) -> dict[tuple[str, str], RateSnapshot]:
        if not pairs or any(asset not in COIN_IDS or not CURRENCY.fullmatch(currency) for asset, currency in pairs):
            raise ValueError("Choose valid market rate pairs")
        ids = sorted({COIN_IDS[asset] for asset, _ in pairs})
        currencies = sorted({currency.lower() for _, currency in pairs})
        query = urlencode({
            "ids": ",".join(ids), "vs_currencies": ",".join(currencies),
            "include_last_updated_at": "true", "precision": "full",
        }, safe=",")
        request = Request(f"{self._endpoint}?{query}", headers=self._headers, method="GET")
        try:
            with self._opener.open(request, timeout=10) as response:
                encoding = response.headers.get("Content-Encoding", "identity").strip().lower()
                raw = response.read(MAX_RESPONSE_BYTES + 1)
            if len(raw) > MAX_RESPONSE_BYTES:
                raise RatesUnavailable("CoinGecko response exceeded the size limit")
            if encoding == "gzip":
                with gzip.GzipFile(fileobj=io.BytesIO(raw)) as compressed:
                    raw = compressed.read(MAX_RESPONSE_BYTES + 1)
                if len(raw) > MAX_RESPONSE_BYTES:
                    raise RatesUnavailable("CoinGecko response exceeded the size limit")
            elif encoding != "identity":
                raise RatesUnavailable("CoinGecko returned an unsupported content encoding")
            data = json.loads(raw, parse_float=Decimal)
        except HTTPError as exc:
            delay = exc.headers.get("Retry-After", "")
            exc.close()
            raise RatesUnavailable(f"CoinGecko returned HTTP {exc.code}",
                                   int(delay) if re.fullmatch(r"[0-9]{1,6}", delay) else 0) from None
        except (OSError, ValueError, HTTPException, RecursionError, InvalidOperation, EOFError, zlib.error) as exc:
            raise RatesUnavailable(f"CoinGecko quotes could not be read ({type(exc).__name__})") from None
        if not isinstance(data, dict):
            raise RatesUnavailable("CoinGecko returned an invalid price list")

        now = int(self._clock())
        quotes = {}
        for asset, currency in sorted(pairs):
            row = data.get(COIN_IDS[asset])
            if not isinstance(row, dict):
                continue
            value = row.get(currency.lower())
            if type(value) not in (int, Decimal) or not Decimal("1e-18") <= value < Decimal("1e16"):
                continue
            try:
                snapshot = RateSnapshot(FEED, format(value, "f"), row.get("last_updated_at"))
            except ValueError:
                continue
            if snapshot.fresh(now):
                quotes[asset, currency] = snapshot
        if not quotes:
            raise RatesUnavailable("CoinGecko supplied no fresh quotes")
        return quotes
