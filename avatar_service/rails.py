"""Read-only verification of direct native transfers."""
from __future__ import annotations

from dataclasses import dataclass, replace
from hashlib import sha256
from http.client import HTTPException
import json
import re
import struct
from time import monotonic
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener


BASE58 = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"
EVM_HASH = re.compile(r"0x[0-9a-fA-F]{64}")
EVM_ADDRESS = re.compile(r"0x[0-9a-fA-F]{40}")
HEX_QUANTITY = re.compile(r"0x(?:0|[1-9a-fA-F][0-9a-fA-F]*)")
SYSTEM = "11111111111111111111111111111111"
SOLANA_SCAN_LIMIT = 20
RPC_RETRY_DELAY = 30


class Unavailable(RuntimeError):
    """Retry when the configured chain can provide reliable evidence."""


class InconsistentChainState(Unavailable):
    """The provider supplied conflicting chain evidence for the observation."""


class InvalidProof(ValueError):
    """A finalized transaction fails the payment policy."""


@dataclass(frozen=True)
class Evidence:
    network: str
    tx_id: str
    amount_atomic: int
    recipient: str
    reference: str | None
    block: str
    included_at: int
    sender: str | None = None


class PaymentAmountMismatch(InvalidProof):
    """A finalized native transfer reaches the invoice with a different amount."""

    def __init__(self, evidence: Evidence):
        super().__init__("Amount does not match invoice")
        self.evidence = evidence


@dataclass(frozen=True)
class SignaturePage:
    first: str | None
    next_before: str | None
    candidates: tuple[str, ...]
    provider_key: str | None = None


def base58_encode(raw):
    zeros = len(raw) - len(raw.lstrip(b"\0"))
    number = int.from_bytes(raw, "big")
    result = ""
    while number:
        number, digit = divmod(number, 58)
        result = BASE58[digit] + result
    return "1" * zeros + result


def base58_decode(text, *, limit=128):
    if not isinstance(text, str) or not 0 < len(text) <= limit:
        raise InvalidProof("Malformed base58")
    zeros = len(text) - len(text.lstrip("1"))
    value = 0
    try:
        for digit in text:
            value = value * 58 + BASE58.index(digit)
    except ValueError as exc:
        raise InvalidProof("Malformed base58") from exc
    return b"\0" * zeros + value.to_bytes((value.bit_length() + 7) // 8, "big")


def canonical_tx_id(kind, value):
    if isinstance(value, str):
        if kind == "evm" and EVM_HASH.fullmatch(value):
            return value.lower()
        if kind == "solana" and len(base58_decode(value)) == 64:
            return value
        if kind == "fake" and re.fullmatch(r"fixture-[a-z0-9-]{1,64}", value):
            return value
    raise InvalidProof("Malformed transaction ID")


def quantity(value):
    if (not isinstance(value, str) or len(value) > 66 or not HEX_QUANTITY.fullmatch(value)):
        raise Unavailable("Invalid RPC quantity")
    return int(value, 16)


def evm_hash(value):
    if not isinstance(value, str) or not EVM_HASH.fullmatch(value):
        raise Unavailable("Invalid RPC hash")
    return value.lower()


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class JsonRpc:
    def __init__(self, url: str):
        if not isinstance(url, str) or any(ord(char) <= 32 or ord(char) == 127 for char in url):
            raise ValueError("Invalid RPC endpoint URL")
        parsed = urlsplit(url)
        if (parsed.scheme != "https" and not (
            parsed.scheme == "http" and parsed.hostname in ("127.0.0.1", "::1", "localhost")
        )) or parsed.username is not None or parsed.password is not None or parsed.fragment or not parsed.hostname:
            raise ValueError("Use an operator-configured HTTPS or loopback RPC endpoint")
        self.url = url
        self.opener = build_opener(NoRedirect())

    def __call__(self, method, params):
        body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params}).encode()
        request = Request(self.url, data=body, headers={"Content-Type": "application/json"}, method="POST")
        try:
            with self.opener.open(request, timeout=10) as response:
                raw = response.read(1_048_577)
            if len(raw) > 1_048_576:
                raise Unavailable("RPC response too large")
            answer = json.loads(raw)
        except (OSError, ValueError, RecursionError, HTTPException) as exc:
            raise Unavailable("RPC request failed") from exc
        if not isinstance(answer, dict) or answer.get("id") != 1 or "error" in answer or "result" not in answer:
            raise Unavailable("RPC method unavailable")
        return answer["result"]


class EvmRail:
    def __init__(self, network: str, chain_id: int, rpc):
        self.network, self.chain_id, self.rpc = network, chain_id, rpc

    def verify(self, invoice: dict, tx_id: str) -> Evidence | None:
        return self._verify(invoice, tx_id)

    def verify_refund(self, transfer: dict, tx_id: str) -> Evidence | None:
        return self._verify(transfer, tx_id, sender=transfer["sender"])

    def _check_network(self, network: str):
        if network != self.network or quantity(self.rpc("eth_chainId", [])) != self.chain_id:
            raise Unavailable("Unexpected EVM network")

    def _finalized_block(self) -> dict:
        block = self.rpc("eth_getBlockByNumber", ["finalized", False])
        if not isinstance(block, dict):
            raise Unavailable("The RPC does not provide finalized blocks")
        return block

    def finalized_at(self) -> int:
        self._check_network(self.network)
        block = self._finalized_block()
        quantity(block.get("number"))
        evm_hash(block.get("hash"))
        return quantity(block.get("timestamp"))

    def _verify(self, invoice: dict, tx_id: str, *, sender: str | None = None) -> Evidence | None:
        self._check_network(invoice["network"])
        tx_id = canonical_tx_id("evm", tx_id)
        tx = self.rpc("eth_getTransactionByHash", [tx_id])
        receipt = self.rpc("eth_getTransactionReceipt", [tx_id])
        if tx is None or receipt is None:
            return None
        if not isinstance(tx, dict) or not isinstance(receipt, dict):
            raise Unavailable("Invalid EVM response")
        if evm_hash(tx.get("hash")) != tx_id or evm_hash(receipt.get("transactionHash")) != tx_id:
            raise InconsistentChainState("RPC transaction mismatch")
        height = quantity(receipt.get("blockNumber"))
        block_hash = evm_hash(receipt.get("blockHash"))
        if height != quantity(tx.get("blockNumber")) or block_hash != evm_hash(tx.get("blockHash")):
            raise InconsistentChainState("RPC reports conflicting inclusion blocks")
        if height > quantity(self._finalized_block().get("number")):
            return None
        block = self.rpc("eth_getBlockByNumber", [hex(height), False])
        if not isinstance(block, dict):
            raise Unavailable("The receipt block is unavailable")
        if quantity(block.get("number")) != height or block_hash != evm_hash(block.get("hash")):
            raise InconsistentChainState("Receipt block is no longer canonical")
        destination = tx.get("to")
        receipt_destination = receipt.get("to")
        if (isinstance(destination, str) and isinstance(receipt_destination, str)
                and destination.lower() != receipt_destination.lower()):
            raise InconsistentChainState("RPC reports conflicting recipients")
        if (
            not isinstance(destination, str) or not EVM_ADDRESS.fullmatch(destination)
            or not isinstance(receipt_destination, str)
            or destination.lower() != invoice["recipient"]
            or tx.get("input") != "0x" or quantity(receipt.get("status")) != 1
        ):
            raise InvalidProof("Expected a successful direct native transfer to this invoice")
        amount = quantity(tx.get("value"))
        stamp = quantity(block.get("timestamp"))
        if sender is not None:
            source, receipt_source = tx.get("from"), receipt.get("from")
            if (not isinstance(source, str) or not EVM_ADDRESS.fullmatch(source)
                    or not isinstance(receipt_source, str)):
                raise Unavailable("RPC sender information is unavailable")
            if source.lower() != receipt_source.lower():
                raise InconsistentChainState("RPC reports conflicting senders")
            if source.lower() != sender or stamp < invoice["approved_at"]:
                raise InvalidProof("Transfer does not match the approved refund")
        evidence = Evidence(self.network, tx_id, amount, destination.lower(), None, block_hash, stamp, sender)
        return check_amount(evidence, int(invoice["amount"]), refund=sender is not None)


class SolanaRail:
    def __init__(self, network: str, genesis_hash: str, rpc):
        self.network, self.genesis_hash, self.rpc = network, genesis_hash, rpc

    def _check_network(self, network: str):
        if network != self.network or self.rpc("getGenesisHash", []) != self.genesis_hash:
            raise Unavailable("Unexpected Solana cluster")

    def finalized_at(self) -> int:
        self._check_network(self.network)
        slot = self.rpc("getSlot", [{"commitment": "finalized"}])
        if type(slot) is not int or slot < 0:
            raise Unavailable("Solana finalized slot is unavailable")
        stamp = self.rpc("getBlockTime", [slot])
        if type(stamp) is not int or stamp < 0:
            raise Unavailable("Solana finalized block time is unavailable")
        return stamp

    def discover(self, invoice: dict) -> SignaturePage:
        self._check_network(invoice["network"])
        params = {"commitment": "finalized", "limit": SOLANA_SCAN_LIMIT}
        if invoice["scan_before"]:
            params["before"] = invoice["scan_before"]
        if invoice["scan_after"]:
            params["until"] = invoice["scan_after"]
        rows = self.rpc("getSignaturesForAddress", [invoice["reference"], params])
        if not isinstance(rows, list) or len(rows) > SOLANA_SCAN_LIMIT:
            raise Unavailable("Invalid signature history page")
        try:
            signatures = [canonical_tx_id("solana", row["signature"]) for row in rows]
            if len(set(signatures)) != len(signatures) or invoice["scan_before"] in signatures:
                raise Unavailable("Signature history cursor did not advance")
            candidates = tuple(signature for signature, row in zip(signatures, rows) if row["err"] is None)
        except (InvalidProof, KeyError, TypeError) as exc:
            raise Unavailable("Malformed signature history page") from exc
        return SignaturePage(
            signatures[0] if signatures else None,
            signatures[-1] if len(signatures) == SOLANA_SCAN_LIMIT else None,
            candidates,
        )

    def verify(self, invoice: dict, tx_id: str) -> Evidence | None:
        return self._verify(invoice, tx_id)

    def verify_refund(self, transfer: dict, tx_id: str) -> Evidence | None:
        return self._verify(transfer, tx_id, sender=transfer["sender"])

    def _verify(self, invoice: dict, tx_id: str, *, sender: str | None = None) -> Evidence | None:
        self._check_network(invoice["network"])
        tx_id = canonical_tx_id("solana", tx_id)
        tx = self.rpc("getTransaction", [
            tx_id, {"encoding": "json", "commitment": "finalized", "maxSupportedTransactionVersion": 0},
        ])
        if tx is None:
            return None
        try:
            if tx["transaction"]["signatures"][0] != tx_id:
                raise InconsistentChainState("RPC returned a different signature")
            slot, stamp = tx["slot"], tx["blockTime"]
            if type(slot) is not int or type(stamp) is not int or min(slot, stamp) < 0:
                raise Unavailable("A finalized slot and block time are required")
            meta, message = tx["meta"], tx["transaction"]["message"]
            if meta["err"] is not None:
                raise InvalidProof("Failed Solana transaction")
            if tx["version"] not in ("legacy", 0):
                raise InvalidProof("Unsupported Solana message version")
            source, recipient, reference, amount = self._transfer(message, meta, with_reference=sender is None)
        except (KeyError, TypeError, IndexError) as exc:
            raise Unavailable("Incomplete Solana transaction data") from exc
        expected_reference = invoice["reference"] if sender is None else None
        if recipient != invoice["recipient"] or reference != expected_reference:
            raise InvalidProof("Destination or reference does not match the expected transfer")
        if sender is not None and (source != sender or stamp < invoice["approved_at"]):
            raise InvalidProof("Transfer does not match the approved refund")
        evidence = Evidence(self.network, tx_id, amount, recipient, reference, str(slot), stamp, sender)
        return check_amount(evidence, int(invoice["amount"]), refund=sender is not None)

    @staticmethod
    def _transfer(message, meta, *, with_reference: bool):
        static = message["accountKeys"]
        header = message["header"]
        signed, readonly = header["numRequiredSignatures"], header["numReadonlyUnsignedAccounts"]
        signed_readonly = header.get("numReadonlySignedAccounts", 0)
        loaded = meta.get("loadedAddresses") or {}
        writable, extra_readonly = loaded.get("writable", []), loaded.get("readonly", [])
        accounts = static + writable + extra_readonly
        if (not 1 <= signed <= len(static) or not 0 <= readonly <= len(static) - signed
                or not 0 <= signed_readonly <= signed):
            raise Unavailable("Invalid Solana message header")

        def key(index):
            if type(index) is not int or not 0 <= index < len(accounts):
                raise Unavailable("Invalid Solana account index")
            return accounts[index]

        transfers = []
        for ix in message["instructions"]:
            if key(ix["programIdIndex"]) != SYSTEM:
                continue
            data = base58_decode(ix["data"], limit=256)
            if data[:4] == b"\x02\0\0\0":
                transfers.append((ix["accounts"], data))
        if len(transfers) != 1:
            raise InvalidProof("Expected exactly one direct System Program transfer")
        indices, data = transfers[0]
        expected_accounts = 3 if with_reference else 2
        if len(data) != 12 or len(indices) != expected_accounts or len(set(indices)) != expected_accounts:
            raise InvalidProof("Unexpected direct transfer accounts")
        source, destination, *refs = indices
        source_key, destination_key = key(source), key(destination)
        if source >= signed - signed_readonly:
            raise InvalidProof("Expected a writable, signed payer")
        if (signed - signed_readonly <= destination < signed
                or len(static) - readonly <= destination < len(static)
                or destination >= len(static) + len(writable)):
            raise InvalidProof("Expected a writable destination")
        reference = None
        if refs:
            ref, = refs
            reference = key(ref)
            read_only = len(static) - readonly <= ref < len(static) or len(static) + len(writable) <= ref
            if not read_only:
                raise InvalidProof("Expected a read-only, unsigned invoice reference")
        return source_key, destination_key, reference, struct.unpack_from("<Q", data, 4)[0]


def check_amount(evidence: Evidence, expected: int, *, refund: bool) -> Evidence:
    if evidence.amount_atomic == expected:
        return evidence
    if refund or evidence.amount_atomic <= 0:
        raise InvalidProof("Amount does not match the expected transfer")
    raise PaymentAmountMismatch(evidence)


class RpcPool:
    """Retry whole operations on separately configured providers for one network."""

    def __init__(self, providers):
        self._providers = tuple(providers)
        self._retry_at = {}

    def _request(self, operation, *, accept, preferred=None):
        providers = self._providers
        if preferred is not None:
            providers = (preferred, *(provider for provider in providers if provider is not preferred))
        unaccepted = False
        last_failure = None
        for provider in providers:
            if self._retry_at.get(provider, 0) > monotonic():
                continue
            try:
                result = operation(provider)
            except InconsistentChainState:
                raise
            except Unavailable as exc:
                if len(self._providers) > 1:
                    self._retry_at[provider] = monotonic() + RPC_RETRY_DELAY
                last_failure = exc
                continue
            if accept(result):
                return result
            unaccepted = True
        if unaccepted:
            return None
        raise Unavailable("No configured RPC endpoint could verify this observation") from last_failure

    def finalized_at(self, *, accept) -> int | None:
        return self._request(lambda provider: provider.finalized_at(), accept=accept)

    def verify(self, invoice: dict, tx_id: str) -> Evidence | None:
        return self._request(lambda provider: provider.verify(invoice, tx_id), accept=lambda value: value is not None)

    def verify_refund(self, transfer: dict, tx_id: str) -> Evidence | None:
        return self._request(
            lambda provider: provider.verify_refund(transfer, tx_id), accept=lambda value: value is not None,
        )


class SolanaRpcPool(RpcPool):
    def __init__(self, providers):
        super().__init__(providers)
        self._keys = {provider: sha256(provider.rpc.url.encode()).hexdigest() for provider in self._providers}

    def discover(self, invoice: dict) -> SignaturePage:
        previous_key = invoice.get("scan_provider")
        preferred = next((provider for provider, key in self._keys.items() if key == previous_key), None)

        def read(provider):
            current = invoice
            if invoice["scan_before"] is not None and provider is not preferred:
                current = {**invoice, "scan_before": None}
            page = provider.discover(current)
            return replace(page, provider_key=self._keys[provider])

        return self._request(read, accept=lambda _: True, preferred=preferred)


def reconcile(store, rails: dict, *, network=None, stop=None) -> int:
    for invoice in store.pending_solana_scans(network=network):
        if stop is not None and stop.is_set():
            return 0
        verifier = rails.get(invoice["network"])
        if not isinstance(verifier, (SolanaRail, SolanaRpcPool)):
            store.defer_solana_scan(invoice, delay=60)
            continue
        try:
            page = verifier.discover(invoice)
        except Unavailable:
            store.defer_solana_scan(invoice, delay=60)
        else:
            store.record_solana_page(invoice, page)

    settled = 0
    for invoice in store.pending_proofs(network=network):
        if stop is not None and stop.is_set():
            break
        invoice_id, tx_id = invoice["id"], invoice["tx_id"]
        verifier = rails.get(invoice["network"])
        if verifier is None:
            store.observe(invoice_id, tx_id, "pending", delay=60)
            continue
        try:
            evidence = verifier.verify(invoice, tx_id)
        except Unavailable:
            store.observe(invoice_id, tx_id, "pending", delay=60)
            continue
        except PaymentAmountMismatch as exc:
            evidence = exc.evidence
        except InvalidProof:
            store.observe(invoice_id, tx_id, "invalid")
            continue
        if evidence is None:
            store.observe(invoice_id, tx_id, "confirming")
        else:
            from .store import Conflict
            try:
                settled += store.settle(invoice_id, evidence, review_mismatch=True)
            except Conflict:
                store.observe(invoice_id, tx_id, "invalid")
    return settled
