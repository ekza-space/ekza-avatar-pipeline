"""Application operations for the authenticated Studio checkout API."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
import re
import sqlite3
from typing import BinaryIO, Callable

from avatar_harness import CLASSES, SKETCH_OUTFITS
from .pricing import INVOICE_WINDOW
from .private_files import open_private_file
from .storage import is_disk_full
from .store import (
    MAX_BATCH_LINES, CapacityExceeded, CheckoutPaused, Conflict, DeliveryWindowChanged, InferenceCapacityExceeded,
    Offer, PaymentBelowMinimum, PriceChanged, RailUnavailable, ReconcilerUnavailable, RendererUnavailable,
    StorageUnavailable,
    Store, TermsChanged,
)
from .studio_auth import StudioPrincipal
from .uploads import stage_upload


SKU = "rigged-avatar-v1"
ARTIFACT_TYPES = {
    "blend": "application/octet-stream",
    "vrm": "model/gltf-binary",
    "omoba_glb": "model/gltf-binary",
    "turnaround": "image/png",
    "recipe": "application/json",
    "import_manifest": "application/json",
    "validation_report": "application/json",
}
DIGEST = re.compile(r"[a-f0-9]{64}")


def _iso(timestamp: int) -> str:
    return datetime.fromtimestamp(timestamp, timezone.utc).isoformat().replace("+00:00", "Z")


def _delivery_view(job: dict) -> dict:
    if "delivery" not in job:
        return job
    delivery = job["delivery"]
    return {**job, "delivery": {
        **delivery, "ready_at": _iso(delivery["ready_at"]),
        "expires_at": _iso(delivery["expires_at"]) if delivery["expires_at"] is not None else None,
    }}


class CheckoutError(Exception):
    def __init__(self, status: int, code: str):
        super().__init__(code)
        self.status, self.code = status, code


@dataclass
class ArtifactDownload:
    stream: BinaryIO
    filename: str
    size: int
    media_type: str
    sha256: str

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.stream.close()


class CheckoutService:
    def __init__(self, store: Store, data_root: Path, offers: Callable[[], dict[str, Offer]]):
        self._store = store
        self._root = data_root.resolve()
        self._offers = offers

    def catalog(self) -> dict:
        now = int(self._store.clock())
        rails = []
        paused, sketches = self._store.checkout_policy()
        terms = self._store.checkout_terms()
        storage_lines = min(MAX_BATCH_LINES, self._store.storage_status()["available_jobs"])
        mainnet = self._store.environment == "mainnet"
        renderer_unavailable = mainnet and self._store.renderer_health()["status"] != "ready"
        paused = paused or renderer_unavailable or (mainnet and terms is None)
        offers = {} if paused or not storage_lines else self._offers()
        reconciliation = self._store.reconciliation_health({
            offer.network: offer.endpoint_key for offer in offers.values()
        }) if mainnet and offers else {}
        deposits = self._store.available_deposit_counts(
            offer.network for offer in offers.values() if offer.kind == "evm"
        )
        reconciliation_unavailable = []
        deposits_unavailable = []
        for offer in offers.values():
            if (offer.kind in ("evm", "solana") and offer.valid_until >= now + INVOICE_WINDOW
                    and (offer.rate is None or offer.rate.fresh(now))):
                if offer.network in reconciliation and not reconciliation[offer.network]["ready"]:
                    reconciliation_unavailable.append(offer.network)
                    continue
                minimum_lines = offer.minimum_batch_lines()
                if minimum_lines is None:
                    continue
                if offer.kind == "evm" and not deposits[offer.network]:
                    deposits_unavailable.append(offer.network)
                    continue
                rails.append({"id": offer.network, "asset": offer.asset, "revision": offer.revision,
                              "currency": offer.currency, "unit_minor": offer.unit_minor,
                              "fiat_decimals": offer.fiat_decimals, "price_quote": offer.price_quote,
                              "minimum_lines": minimum_lines})
        return {"sku": SKU, "classes": list(CLASSES), "max_lines": MAX_BATCH_LINES, "rails": rails,
                "checkouts_paused": paused, "sketches_available": sketches, "sketch_outfits": list(SKETCH_OUTFITS),
                "terms": terms,
                "storage_max_lines": storage_lines, "download_days": self._store.download_days(),
                "renderer_unavailable": renderer_unavailable, "reconciliation_unavailable": reconciliation_unavailable,
                "deposits_unavailable": deposits_unavailable}

    def upload(self, actor: StudioPrincipal, stream: BinaryIO) -> dict:
        try:
            return stage_upload(self._store, self._root, actor.account_id, stream)
        except StorageUnavailable as exc:
            raise CheckoutError(503, "storage_capacity_unavailable") from exc
        except CapacityExceeded as exc:
            raise CheckoutError(429, "upload_capacity") from exc
        except ValueError as exc:
            raise CheckoutError(422, "invalid_sketch") from exc
        except (OSError, sqlite3.Error) as exc:
            if not is_disk_full(exc):
                raise
            raise CheckoutError(503, "storage_capacity_unavailable") from exc

    def create(self, actor: StudioPrincipal, key: str | None, body: dict) -> dict:
        required = {"sku", "rail", "lines"}
        if (
            key is None or not isinstance(body, dict) or not required <= body.keys()
            or body.keys() - required - {"terms_acceptance", "download_days", "price_quote"}
            or body["sku"] != SKU or not isinstance(body["rail"], str) or not isinstance(body["lines"], list)
        ):
            raise CheckoutError(422, "invalid_checkout")
        terms_acceptance = body.get("terms_acceptance")
        download_days = body.get("download_days")
        price_quote = body.get("price_quote")
        offer = self._offers().get(body["rail"])
        if offer is None or offer.kind not in ("evm", "solana"):
            # A valid retry can retrieve its original invoice during a rail pause.
            try:
                result = self._store.replay_checkout(
                    actor.account_id, key, body["rail"], body["lines"], terms_acceptance=terms_acceptance,
                    download_days=download_days, price_quote=price_quote,
                )
            except Conflict as exc:
                raise CheckoutError(409, "idempotency_conflict") from exc
            except ValueError as exc:
                raise CheckoutError(422, "invalid_checkout") from exc
            if result is not None:
                return self._checkout_view(result)
            raise CheckoutError(503, "rail_unavailable")
        try:
            return self._checkout_view(self._store.create_checkout(
                actor.account_id, key, offer, body["lines"], terms_acceptance=terms_acceptance,
                download_days=download_days, price_quote=price_quote,
            ))
        except PriceChanged as exc:
            raise CheckoutError(409, "price_changed") from exc
        except TermsChanged as exc:
            raise CheckoutError(409, "terms_changed") from exc
        except DeliveryWindowChanged as exc:
            raise CheckoutError(409, "delivery_window_changed") from exc
        except CheckoutPaused as exc:
            raise CheckoutError(503, "checkout_paused") from exc
        except InferenceCapacityExceeded as exc:
            raise CheckoutError(503, "inference_capacity_unavailable") from exc
        except StorageUnavailable as exc:
            raise CheckoutError(503, "storage_capacity_unavailable") from exc
        except RendererUnavailable as exc:
            raise CheckoutError(503, "renderer_unavailable") from exc
        except ReconcilerUnavailable as exc:
            raise CheckoutError(503, "reconciler_unavailable") from exc
        except RailUnavailable as exc:
            raise CheckoutError(503, "rail_unavailable") from exc
        except PaymentBelowMinimum as exc:
            raise CheckoutError(422, "payment_below_minimum") from exc
        except CapacityExceeded as exc:
            raise CheckoutError(503, "checkout_capacity_unavailable") from exc
        except Conflict as exc:
            raise CheckoutError(409, "idempotency_conflict") from exc
        except KeyError as exc:
            raise CheckoutError(404, "upload_not_found") from exc
        except (ValueError, OverflowError) as exc:
            raise CheckoutError(422, "invalid_checkout") from exc
        except sqlite3.Error as exc:
            if not is_disk_full(exc):
                raise
            raise CheckoutError(503, "storage_capacity_unavailable") from exc

    @staticmethod
    def _checkout_view(value: dict) -> dict:
        invoice = {**value["invoice"], "expires_at": _iso(value["invoice"]["expires_at"])}
        if "terms" in invoice:
            terms = invoice["terms"]
            invoice["terms"] = {**terms, "accepted_at": _iso(terms["accepted_at"])}
        return {**value, "invoice": invoice, "jobs": [_delivery_view(job) for job in value["jobs"]]}

    def list_checkouts(self, actor: StudioPrincipal) -> dict:
        return {"items": [self._checkout_view(item) for item in self._store.list_checkouts(actor.account_id)]}

    def checkout(self, actor: StudioPrincipal, invoice_id: str) -> dict:
        try:
            return self._checkout_view(self._store.checkout(actor.account_id, invoice_id))
        except KeyError as exc:
            raise CheckoutError(404, "checkout_not_found") from exc

    def proof(self, actor: StudioPrincipal, invoice_id: str, body: dict) -> None:
        if not isinstance(body, dict) or set(body) != {"tx_id"} or not isinstance(body["tx_id"], str):
            raise CheckoutError(422, "invalid_proof")
        try:
            self._store.add_proof(actor.account_id, invoice_id, body["tx_id"])
        except KeyError as exc:
            raise CheckoutError(404, "checkout_not_found") from exc
        except CapacityExceeded as exc:
            raise CheckoutError(429, "proof_capacity") from exc
        except Conflict as exc:
            raise CheckoutError(409, "proof_conflict") from exc
        except ValueError as exc:
            raise CheckoutError(422, "invalid_proof") from exc

    def _job(self, actor: StudioPrincipal, job_id: str) -> dict:
        try:
            return self._store.job(actor.account_id, job_id)
        except KeyError as exc:
            raise CheckoutError(404, "job_not_found") from exc

    def job(self, actor: StudioPrincipal, job_id: str) -> dict:
        job = self._job(actor, job_id)
        artifacts = [] if job.get("delivery", {}).get("expired") else job["artifacts"]
        return {**_delivery_view(job), "artifacts": [
            {"id": item["id"], "kind": item["kind"], "filename": item["filename"], "bytes": item["bytes"],
             "sha256": item["sha256"], "media_type": ARTIFACT_TYPES[item["kind"]]}
            for item in artifacts if item["kind"] in ARTIFACT_TYPES
        ]}

    def cancel(self, actor: StudioPrincipal, job_id: str) -> None:
        try:
            self._store.cancel(actor.account_id, job_id)
        except KeyError as exc:
            raise CheckoutError(404, "job_not_found") from exc
        except Conflict as exc:
            raise CheckoutError(409, "cancel_conflict") from exc

    def artifact(self, actor: StudioPrincipal, job_id: str, artifact_id: str) -> ArtifactDownload:
        job = self._job(actor, job_id)
        artifact = next((item for item in job["artifacts"] if item["id"] == artifact_id), None)
        if job["state"] != "succeeded" or artifact is None or artifact["kind"] not in ARTIFACT_TYPES:
            raise CheckoutError(404, "artifact_not_found")
        delivery = job.get("delivery", {})
        if delivery.get("expired"):
            raise CheckoutError(410, "artifact_expired")
        try:
            path = PurePosixPath(artifact["path"])
            if (
                path.is_absolute() or len(path.parts) < 4 or path.parts[0] != job_id or ".." in path.parts
                or path.name != artifact["filename"] or not DIGEST.fullmatch(artifact["sha256"])
            ):
                raise ValueError("Invalid artifact record")
            stream = open_private_file(self._root, path, size=artifact["bytes"])
        except (OSError, ValueError) as exc:
            expires = delivery.get("expires_at")
            if expires is not None and expires <= int(self._store.clock()):
                raise CheckoutError(410, "artifact_expired") from exc
            raise CheckoutError(503, "artifact_unavailable") from exc
        return ArtifactDownload(
            stream, artifact["filename"], artifact["bytes"], ARTIFACT_TYPES[artifact["kind"]], artifact["sha256"],
        )
