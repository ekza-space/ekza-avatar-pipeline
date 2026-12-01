"""Report paid-order cohorts and operator-reconciled costs in the locked fiat currency."""
from __future__ import annotations

from collections import Counter
from contextlib import closing
from dataclasses import dataclass, field
from datetime import date
from fractions import Fraction
import json
from pathlib import Path
import time

from .backup import open_order_database
from .delivery import duration_stats
from .market_rates import CURRENCY


EPOCH = date(1970, 1, 1)
COSTS = ("inference", "render", "storage_transfer", "support", "treasury_fx")


def load_costs(path: Path | None) -> dict:
    if path is None:
        return {}
    rows = json.loads(path.expanduser().read_text(encoding="utf-8"))
    if not isinstance(rows, list):
        raise ValueError("Costs must be an array of cohort entries")
    result = {}
    for row in rows:
        if not isinstance(row, dict) or set(row) != {"network", "currency", "fiat_decimals", "costs_minor"}:
            raise ValueError("A cost entry needs a network, currency, fiat_decimals, and costs_minor")
        network, currency, decimals, costs = (row[key] for key in ("network", "currency", "fiat_decimals", "costs_minor"))
        if (not isinstance(network, str) or not network or not isinstance(currency, str) or not CURRENCY.fullmatch(currency)
                or type(decimals) is not int or not 0 <= decimals <= 4 or not isinstance(costs, dict)
                or not costs.keys() <= set(COSTS)
                or any(type(amount) is not int or amount < 0 for amount in costs.values())):
            raise ValueError("Cost entries must use a valid cohort and nonnegative integer minor-unit amounts")
        key = network, currency, decimals
        if key in result:
            raise ValueError("Each cohort can have only one cost entry")
        result[key] = costs
    return result


@dataclass
class PaidCohort:
    invoices: set[str] = field(default_factory=set)
    states: Counter = field(default_factory=Counter)
    confirmed_refunds: int = 0
    pending_refunds: int = 0
    gross_minor: int = 0
    confirmed_refund_minor: int = 0
    pending_refund_minor: int = 0
    claim_to_ready: list[int] = field(default_factory=list)
    paid_to_ready: list[int] = field(default_factory=list)
    usage: Counter = field(default_factory=Counter)

    def add_line(self, line):
        self.invoices.add(line["invoice"])
        self.states[line["state"]] += 1
        amount = line["minor_amount"]
        self.gross_minor += amount
        if line["confirmed_refund"]:
            self.confirmed_refunds += 1
            self.confirmed_refund_minor += amount
        elif line["refund_opened"] is not None:
            self.pending_refunds += 1
            self.pending_refund_minor += amount
        if line["ready_at"] is not None:
            self.claim_to_ready.append(line["ready_at"] - line["started_at"])
            self.paid_to_ready.append(line["ready_at"] - line["paid_at"])
        if line["dispatched"]:
            self.usage["dispatches"] += 1
            self.usage["reserved_usd_micros"] += line["reserved_micros"] or 0
            receipt = json.loads(line["receipt"]) if line["receipt"] is not None else None
            if receipt is not None and receipt["http_status"] < 400 and receipt["usage"] is not None:
                self.usage["metered_dispatches"] += 1
                self.usage["input_tokens"] += receipt["usage"]["input_tokens"]
                self.usage["output_tokens"] += receipt["usage"]["output_tokens"]

    def report(self, costs: dict) -> dict:
        lines = sum(self.states.values())
        delivered = self.states["succeeded"]
        net = self.gross_minor - self.confirmed_refund_minor
        missing = [category for category in COSTS if category not in costs]
        total_cost = None if missing else sum(costs.values())
        contribution = None if total_cost is None else net - total_cost
        return {
            "settled_invoices": len(self.invoices), "paid_lines": lines, "delivered_lines": delivered,
            "line_states": dict(sorted(self.states.items())),
            "gross_invoice_minor": self.gross_minor, "confirmed_refunds_minor": self.confirmed_refund_minor,
            "net_after_confirmed_refunds_minor": net, "pending_refunds_minor": self.pending_refund_minor,
            "confirmed_refund_lines": self.confirmed_refunds, "pending_refund_lines": self.pending_refunds,
            "confirmed_refund_rate_bps": round(Fraction(10000 * self.confirmed_refunds, lines)),
            "delivery": {
                "samples": len(self.claim_to_ready), "successful_claim_seconds": sum(self.claim_to_ready),
                "claim_to_ready": duration_stats(self.claim_to_ready),
                "paid_to_ready": duration_stats(self.paid_to_ready),
            },
            "inference": {key: self.usage[key] for key in (
                "dispatches", "metered_dispatches", "input_tokens", "output_tokens", "reserved_usd_micros",
            )},
            "costs_minor": costs, "missing_costs": missing, "total_cost_minor": total_cost,
            "cost_per_delivered_line_minor": (
                round(Fraction(total_cost, delivered)) if total_cost is not None and delivered else None
            ),
            "contribution_minor": contribution,
            "contribution_margin_bps": (
                round(Fraction(10000 * contribution, net)) if contribution is not None and net else None
            ),
        }


def paid_economics(database: Path, environment: str, first: date, last: date, *, costs_file: Path | None = None) -> dict:
    if first > last:
        raise ValueError("The report start date must be on or before its end date")
    costs = load_costs(costs_file)
    window = (first - EPOCH).days * 86_400, ((last - EPOCH).days + 1) * 86_400
    cohorts = {}
    with closing(open_order_database(database)) as db:
        db.execute("BEGIN")
        bound = db.execute("SELECT environment FROM service_environment WHERE singleton=1").fetchone()
        if bound is None or bound["environment"] != environment:
            raise ValueError("The order database belongs to a different payment environment")
        as_of = int(time.time())
        for line in db.execute(
            """SELECT i.id AS invoice, i.network, i.currency, COALESCE(r.fiat_decimals,2) AS fiat_decimals,
                      j.state, j.minor_amount, refunds.opened AS refund_opened,
                      attempt.job IS NOT NULL AS confirmed_refund,
                      d.started_at, d.paid_at, d.ready_at, dispatch.job IS NOT NULL AS dispatched,
                      dispatch.reserved_micros, receipt.receipt
               FROM settlements s JOIN invoices i ON s.invoice=i.id
               JOIN jobs j ON j.invoice=i.id
               LEFT JOIN invoice_rates r ON r.invoice=i.id
               LEFT JOIN refunds ON refunds.job=j.id
               LEFT JOIN refund_attempts attempt ON attempt.job=j.id AND attempt.state='confirmed'
               LEFT JOIN delivery_samples d ON d.job=j.id
               LEFT JOIN inference_dispatches dispatch ON dispatch.job=j.id
               LEFT JOIN inference_receipts receipt ON receipt.job=dispatch.job
               WHERE s.observed_at>=? AND s.observed_at<?""",
            window,
        ):
            key = line["network"], line["currency"], line["fiat_decimals"]
            cohort = cohorts.get(key)
            if cohort is None:
                cohort = cohorts[key] = PaidCohort()
            cohort.add_line(line)
        exceptions = [dict(row) for row in db.execute(
            """SELECT network, reason, COUNT(*) AS observed, COUNT(*)-COUNT(resolved_at) AS still_open
               FROM payment_reviews WHERE observed_at>=? AND observed_at<?
               GROUP BY network,reason ORDER BY network,reason""",
            window,
        )]

    if costs.keys() - cohorts.keys():
        raise ValueError("Costs contain a network, currency, or precision with no paid lines in this window")
    groups = [
        {"network": key[0], "currency": key[1], "fiat_decimals": key[2], **cohort.report(costs.get(key, {}))}
        for key, cohort in sorted(cohorts.items())
    ]
    return {
        "environment": environment, "from_utc": first.isoformat(), "through_utc": last.isoformat(),
        "as_of_unix": as_of, "cohorts": groups, "payment_review_events": exceptions,
    }
