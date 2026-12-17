"""Minimal HTTP-style handlers over the ledger (framework-free for the demo)."""
from __future__ import annotations

from typing import Any

from .ledger import Ledger, LedgerError

_ledger = Ledger()


def _ok(payload: dict[str, Any], status: int = 200) -> tuple[int, dict[str, Any]]:
    return status, payload


def _err(message: str, status: int) -> tuple[int, dict[str, Any]]:
    return status, {"error": message}


def post_charge(body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    try:
        ch = _ledger.charge(body["customer_id"], body["amount_cents"], body.get("currency", "USD"))
    except KeyError as e:
        return _err(f"missing field {e.args[0]}", 400)
    except LedgerError as e:
        return _err(str(e), 422)
    return _ok({"id": ch.id, "amount_cents": ch.amount_cents, "currency": ch.currency}, 201)


def post_refund(charge_id: str, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    try:
        rf = _ledger.refund(charge_id, body["amount_cents"], body.get("reason", "requested_by_customer"),
                            waive_fee=bool(body.get("waive_fee", False)))
    except KeyError as e:
        return _err(f"missing field {e.args[0]}", 400)
    except LedgerError as e:
        return _err(str(e), 422)
    return _ok({"id": rf.id, "charge_id": rf.charge_id, "amount_cents": rf.amount_cents, "fee_cents": rf.fee_cents}, 201)


def get_balance(customer_id: str) -> tuple[int, dict[str, Any]]:
    return _ok({"customer_id": customer_id, "balance_cents": _ledger.customer_balance_cents(customer_id)})
