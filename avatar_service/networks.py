"""Pinned native payment networks and RPC health policy."""
from __future__ import annotations

from dataclasses import dataclass
from hashlib import sha256
import json


ENVIRONMENTS = ("pilot", "mainnet")
HEALTH_TTL = 120
RECONCILER_TTL = 60
PROBE_INTERVAL = 30


@dataclass(frozen=True)
class Network:
    environment: str
    asset: str
    identity: int | str
    max_finality_age: int = 120

    @property
    def kind(self) -> str:
        return "evm" if isinstance(self.identity, int) else "solana"

    def finality_window(self, now: int) -> tuple[int, int]:
        return now - self.max_finality_age, now + 60


NETWORKS = {
    "ethereum-sepolia": Network("pilot", "ETH", 11155111, max_finality_age=1800),
    "bsc-testnet": Network("pilot", "BNB", 97),
    "solana-devnet": Network("pilot", "SOL", "EtWTRABZaYq6iMfeYKouRu166VU2xqa1wcaWoxPkrZBG"),
    "ethereum-mainnet": Network("mainnet", "ETH", 1, max_finality_age=1800),
    "bsc-mainnet": Network("mainnet", "BNB", 56),
    "solana-mainnet": Network("mainnet", "SOL", "5eykt4UsFv8P8NJdTREpY1vzqKqZKvdpKuc147dw2N9d"),
}


def endpoint_key(network: str, *urls: str) -> str:
    profile = NETWORKS[network]
    endpoints = urls[0] if len(urls) == 1 else json.dumps(urls, separators=(",", ":"))
    return sha256(f"{network}\0{profile.identity}\0{endpoints}".encode()).hexdigest()
