"""The digest line about an invoice Wise paid after a hold, in plain words (#248, NF-03)."""

import pytest

from argus.intake.digest import PaymentLine, payment_line_text

pytestmark = pytest.mark.req("PY-11", "PY-13", "EX-03", "NF-05")


def line(**facts: object) -> PaymentLine:
    base: dict[str, object] = {
        "planned_on": "2031-01-15",
        "wise_transfer_id": 4711,
        "kind": "incoming_invoice",
        "document_number": "RE-5001-1",
        "gross_minor": 123456,
        "currency": "EUR",
        "why": "payment_hold",
    }
    return PaymentLine(1, "paid_after_hold", None, base | facts)


def test_a_held_invoice_paid_anyway_reads_plainly() -> None:
    assert payment_line_text(line()) == (
        "Payment run planned 15.01.2031: Invoice RE-5001-1 over EUR 1,234.56 was held back in"
        " ARGUS after the hand over, but Wise paid it anyway (Wise transfer 4711). ARGUS marked"
        " it Paid. If it was held for a reason, ask the vendor to send the money back."
    )


def test_a_direct_debit_credit_note_says_so() -> None:
    said = payment_line_text(
        line(kind="incoming_credit_note", why="direct_debit", currency="USD", gross_minor=5000)
    )
    assert said.startswith("Payment run planned 15.01.2031: Credit note RE-5001-1 over USD 50.00")
    assert "was marked as paid by direct debit in ARGUS after the hand over" in said


def test_a_missing_number_is_said_plainly() -> None:
    assert "Invoice without a number over EUR 1,234.56" in payment_line_text(
        line(document_number=None)
    )


def test_an_unknown_why_is_not_guessed() -> None:
    assert "was stopped in ARGUS after the hand over" in payment_line_text(line(why=None))
