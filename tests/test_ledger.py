import pytest

from payments.ledger import InvalidAmount, Ledger, RefundExceedsCharge


def test_charge_and_full_refund():
    led = Ledger()
    ch = led.charge("cus_1", 5000)
    led.refund(ch.id, 5000)
    assert led.get_charge(ch.id).refundable_cents == 0
    assert led.customer_balance_cents("cus_1") == 0


def test_partial_refunds_accumulate():
    led = Ledger()
    ch = led.charge("cus_1", 5000)
    led.refund(ch.id, 1000, waive_fee=True)
    led.refund(ch.id, 1500, waive_fee=True)
    assert led.get_charge(ch.id).refunded_cents == 2500
    assert led.customer_balance_cents("cus_1") == 2500


def test_refund_fee_is_retained():
    led = Ledger()
    ch = led.charge("cus_1", 10000)
    rf = led.refund(ch.id, 1000)
    assert rf.fee_cents == 29
    assert rf.amount_cents == 971


def test_refund_cannot_exceed_charge():
    led = Ledger()
    ch = led.charge("cus_1", 5000)
    led.refund(ch.id, 4000, waive_fee=True)
    with pytest.raises(RefundExceedsCharge):
        led.refund(ch.id, 2000, waive_fee=True)


def test_non_positive_amounts_rejected():
    led = Ledger()
    with pytest.raises(InvalidAmount):
        led.charge("cus_1", 0)
    ch = led.charge("cus_1", 100)
    with pytest.raises(InvalidAmount):
        led.refund(ch.id, -5)
