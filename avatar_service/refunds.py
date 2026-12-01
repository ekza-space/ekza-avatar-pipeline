"""Verify merchant-signed refunds using read-only chain adapters."""
from __future__ import annotations

from .rails import InvalidProof, Unavailable, canonical_tx_id
from .store import Conflict


def verify_refund(store, review: dict, rails: dict) -> bool:
    if review["status"] != "submitted":
        return False

    job_id, tx_id = review["job"], review["tx_id"]
    rail = rails.get(review["network"])
    try:
        if rail is None:
            raise Unavailable("The refund rail is not configured")
        evidence = rail.verify_refund(review, tx_id)
        if evidence is not None:
            return store.confirm_refund(job_id, evidence)
    except InvalidProof:
        store.reject_refund_proof(job_id, tx_id)
        return False
    except Conflict:
        return False
    except Unavailable:
        pass
    store.defer_refund_proof(job_id, tx_id)
    return False


def verify_replacement(store, review: dict, rails: dict, previous: str, replacement: str) -> bool:
    previous = canonical_tx_id(review["kind"], previous)
    replacement = canonical_tx_id(review["kind"], replacement)
    if review["status"] == "confirmed" and review["tx_id"] == replacement:
        return False
    if review["status"] != "submitted" or review["tx_id"] != previous or previous == replacement:
        raise Conflict("The replacement must identify the current pending reference and a different transfer")
    rail = rails.get(review["network"])
    if rail is None:
        raise Unavailable("The refund rail is not configured")
    evidence = rail.verify_refund(review, replacement)
    if evidence is None:
        raise Unavailable("The replacement transfer has not been finalized")
    return store.confirm_refund(review["job"], evidence, replaces=previous)


def reconcile_refunds(store, rails: dict, *, network=None, stop=None) -> int:
    confirmed = 0
    for review in store.pending_refunds(network=network):
        if stop is not None and stop.is_set():
            break
        confirmed += verify_refund(store, review, rails)
    return confirmed
