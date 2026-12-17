"""In-memory payments ledger.

Amounts are integers in minor units (cents). The ledger records charges and
refunds per customer and enforces that a refund never exceeds the remaining
refundable balance of its charge.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from uuid import uuid4


class LedgerError(Exception):
    """Base class for ledger failures."""


class ChargeNotFound(LedgerError):
    pass


class InvalidAmount(LedgerError):
    pass


class RefundExceedsCharge(LedgerError):
    pass


@dataclass
class Charge:
    customer_id: str
    amount_cents: int
    currency: str
    id: str = field(default_factory=lambda: f"ch_{uuid4().hex[:12]}")
    refunded_cents: int = 0
    created_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))

    @property
    def refundable_cents(self) -> int:
        return self.amount_cents - self.refunded_cents


@dataclass
class Refund:
    charge_id: str
    amount_cents: int
    reason: str
    fee_cents: int = 0
    id: str = field(default_factory=lambda: f"re_{uuid4().hex[:12]}")
    created_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))


REFUND_FEE_RATE = 0.029  # 2.9% processing fee retained on refunds


def refund_fee(amount_cents: int) -> int:
    """Processing fee retained when a refund is issued."""
    return int(round(amount_cents * REFUND_FEE_RATE, 0))


class Ledger:
    def __init__(self) -> None:
        self._charges: dict[str, Charge] = {}
        self._refunds: dict[str, Refund] = {}

    # --- charges -----------------------------------------------------------
    def charge(self, customer_id: str, amount_cents: int, currency: str = "USD") -> Charge:
        if not isinstance(amount_cents, int) or amount_cents <= 0:
            raise InvalidAmount("charge amount must be a positive integer number of cents")
        ch = Charge(customer_id=customer_id, amount_cents=amount_cents, currency=currency.upper())
        self._charges[ch.id] = ch
        return ch

    def get_charge(self, charge_id: str) -> Charge:
        try:
            return self._charges[charge_id]
        except KeyError:
            raise ChargeNotFound(charge_id) from None

    # --- refunds -----------------------------------------------------------
    def refund(self, charge_id: str, amount_cents: int, reason: str = "requested_by_customer",
               waive_fee: bool = False) -> Refund:
        ch = self.get_charge(charge_id)
        if not isinstance(amount_cents, int) or amount_cents <= 0:
            raise InvalidAmount("refund amount must be a positive integer number of cents")
        fee = 0 if waive_fee else refund_fee(amount_cents)
        net = amount_cents - fee
        if net > ch.refundable_cents:
            raise RefundExceedsCharge(
                f"refund of {net} exceeds refundable balance {ch.refundable_cents}"
            )
        rf = Refund(charge_id=charge_id, amount_cents=net, reason=reason, fee_cents=fee)
        ch.refunded_cents += amount_cents
        self._refunds[rf.id] = rf
        return rf

    def refunds_for(self, charge_id: str) -> list[Refund]:
        return [r for r in self._refunds.values() if r.charge_id == charge_id]

    # --- reporting ---------------------------------------------------------
    def customer_balance_cents(self, customer_id: str) -> int:
        """Net amount captured from a customer after refunds."""
        return sum(c.amount_cents - c.refunded_cents for c in self._charges.values() if c.customer_id == customer_id)
