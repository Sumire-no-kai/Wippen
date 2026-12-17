"""Aggregate billable events without counting reply and session summaries twice."""

import re
from dataclasses import dataclass, field, replace
from datetime import datetime
from decimal import Decimal
from threading import Lock
from typing import Protocol


class PriceCall(Protocol):
    def __call__(
        self, started: dict, usage: dict | None, when: datetime, *,
        began: datetime | None, service_tier: str | None, compaction: bool,
    ) -> Decimal | None: ...


CATEGORIES = ("primary", "children", "review", "compaction", "failed")


@dataclass(frozen=True)
class SessionCost:
    known_usd: Decimal = Decimal(0)
    priced_calls: int = 0
    unpriced_calls: int = 0

    # One level only. Equality still compares the billing totals of old and new logs.
    parts: tuple[tuple[str, "SessionCost"], ...] = field(default=(), compare=False)

    def attributed(self, name: str) -> "SessionCost":
        return replace(self, parts=((name, replace(self, parts=())),))

    def _combine(self, other: "SessionCost", sign: int) -> "SessionCost":
        totals = SessionCost(self.known_usd + sign * other.known_usd,
                             self.priced_calls + sign * other.priced_calls,
                             self.unpriced_calls + sign * other.unpriced_calls)
        if not self.parts and not other.parts:
            return totals
        # A child interrupted before settlement can add an unclassified gap.
        parts = dict(self.parts or (("children", self),))
        for name, charge in other.parts or (("children", other),):
            parts[name] = parts.get(name, SessionCost())._combine(charge, sign)
        # A fixed order, whichever kind of work came first.
        return replace(totals, parts=tuple((name, parts[name]) for name in CATEGORIES
                                           if parts.get(name, SessionCost()) != SessionCost()))

    def plus(self, other: "SessionCost") -> "SessionCost":
        return self._combine(other, 1)

    def since(self, earlier: "SessionCost") -> "SessionCost":
        """Only the current segment of a resumed child belongs on its new link."""
        return self._combine(earlier, -1)

    @classmethod
    def with_breakdown(cls, data: dict | None, *, child: bool = False) -> "SessionCost":
        total = cls.from_record(data)
        breakdown = data.get("breakdown") if isinstance(data, dict) else None
        if isinstance(breakdown, dict) and set(breakdown) <= set(CATEGORIES):
            result = cls()
            for name, item in breakdown.items():
                charge = cls.from_record(item)
                if not isinstance(item, dict) or item != charge.record():
                    break
                result = result.plus(charge.attributed("children" if child and name == "primary" else name))
            else:
                if result == total:
                    return result
        return total.attributed("children") if child else total

    @classmethod
    def from_record(cls, data: dict | None) -> "SessionCost":
        """An old or incomplete charge record represents a billing gap."""
        if isinstance(data, dict) and data.get("currency") == "USD":
            priced, missing = data.get("priced_calls"), data.get("unpriced_calls")
            amount = data.get("known_usd")
            if (type(priced) is int and priced >= 0 and type(missing) is int and missing >= 0
                    and isinstance(amount, str) and re.fullmatch(r"[0-9]+(?:\.[0-9]+)?", amount)):
                value = Decimal(amount)
                if priced or not value:
                    return cls(value, priced, missing)
        return cls(unpriced_calls=1)

    def record(self) -> dict:
        status = "complete"
        if self.unpriced_calls:
            status = "partial" if self.priced_calls else "unknown"
        amount = format(self.known_usd, "f")
        result = {"currency": "USD", "total_usd": amount if not self.unpriced_calls else None,
                  "known_usd": amount, "priced_calls": self.priced_calls,
                  "unpriced_calls": self.unpriced_calls, "status": status}
        if self.parts:
            result["breakdown"] = {name: part.record() for name, part in self.parts}
        return result

    def display(self) -> str:
        if self.unpriced_calls and not self.priced_calls:
            return "unknown"
        # Round only the terminal view. Keep the exact amount in JSONL and JSON.
        amount = f"${self.known_usd:.6f}"
        if self.known_usd and amount == "$0.000000":
            amount = "<$0.000001"
        return amount + (" + unknown" if self.unpriced_calls else "")


def tokens_unknown(data: dict) -> bool:
    """Whether a charge leaves token usage unknown.

    A call without a token report does, unless the provider rejected it
    before billing. A child settlement can also report a known part in
    `tokens` and say that the rest is unknown.
    """
    return (data.get("tokens") is None and data.get("billing") != "http_rejected") or data.get("tokens_unknown") is True


@dataclass(frozen=True)
class TaskBaseline:
    """Session totals excluded from the current task. A missing token report invalidates the delta."""

    tokens: int | None = 0
    cost: SessionCost = SessionCost()

    def after_charge(self, event: str, data: dict, charge: SessionCost | None = None) -> "TaskBaseline":
        if event == "context.compacted" and data.get("trigger") == "user":
            # /compact between replies has its own allowance. Automatic compaction
            # remains part of the task, as do all child settlements.
            tokens = self.tokens + (data.get("tokens") or 0) if self.tokens is not None else None
            return TaskBaseline(tokens, self.cost.plus(charge or SessionCost.from_record(data.get("cost"))))
        if tokens_unknown(data):
            return replace(self, tokens=None)
        return self


class SharedCostAllowance:
    """Reserve a caller's remaining USD allowance while a child is using it."""

    def __init__(self, remaining: Decimal) -> None:
        self._initial = remaining
        self._remaining = remaining
        self._unknown = False
        self._lock = Lock()

    def reserve(self, slots: int = 1) -> Decimal:
        """Give each of `slots` concurrent children an equal share of the batch's allowance."""
        with self._lock:
            amount = max(Decimal(0), min(self._remaining, self._initial / slots))
            self._remaining -= amount
            return amount

    def settle(self, reserved: Decimal, cost: SessionCost) -> None:
        with self._lock:
            self._unknown = self._unknown or cost.unpriced_calls > 0
            if self._unknown:
                self._remaining = Decimal(0)
            else:
                self._remaining += reserved - cost.known_usd


@dataclass(frozen=True)
class CostLedger:
    """Follow one writer's event stream, including attempts left open by a crash."""

    started: dict = field(default_factory=dict)
    total: SessionCost = SessionCost()
    began: datetime | None = None
    price: PriceCall | None = None
    pending_category: str = "failed"

    @property
    def cost(self) -> SessionCost:
        if self.began is not None:
            return self.total.plus(SessionCost(unpriced_calls=1).attributed(self.pending_category))
        return self.total

    def advance(self, event: str, data: dict, when: datetime) -> tuple["CostLedger", SessionCost | None]:
        """Compute the next state and the charge or summary to persist on this event."""
        if event in ("session.started", "session.resumed"):
            return replace(self, started=data, total=self.cost, began=None), None
        if event in ("model.started", "context.compaction_started"):
            category = "compaction" if event == "context.compaction_started" else "failed"
            return replace(self, total=self.cost, began=when, pending_category=category), None
        if event == "session.finished":
            return self, self.cost
        if event not in ("model.finished", "context.compacted", "subagent.linked"):
            return self, None
        if event == "subagent.linked":
            charge = SessionCost.with_breakdown(data.get("cost"), child=True)
            return replace(self, total=self.total.plus(charge)), charge
        if "cost" in data:
            # On resume prefer the prices actually recorded.
            charge = SessionCost.from_record(data.get("cost"))
        elif data.get("billing") == "http_rejected":
            charge = SessionCost(Decimal(0), 1)
        elif event == "context.compacted" and data.get("request_sent") is False:
            return self, None
        else:
            amount = None if self.price is None else self.price(
                self.started, data.get("usage"), when, began=self.began,
                service_tier=data.get("service_tier"), compaction=event == "context.compacted",
            )
            charge = SessionCost(amount, 1) if amount is not None else SessionCost(unpriced_calls=1)
        if event == "context.compacted":
            category = "compaction"
        elif data.get("normalized_stop_reason") in ("error", "cancelled", "context_limit") or data.get("billing"):
            category = "failed"
        elif self.started.get("independent_review"):
            category = "review"
        elif self.started.get("parent_session_id"):
            category = "children"
        else:
            category = "primary"
        return replace(self, total=self.total.plus(charge.attributed(category)), began=None), charge
