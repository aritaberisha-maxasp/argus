"""Hold an invoice back from payment runs, release the hold, or add it to the next run (PY-10).

Benjamin decides this on the invoices page (#47). Each choice is one ``payment_choice`` row with
a reason, and the database does the rest in the same transaction (migration 0027):

- **Hold**: the case is held back. A held case stays in the pool, but no run takes it. When it
  is in a run that is not handed over yet, it comes back out to the pool. When the run was
  already handed over to Wise, ARGUS cannot pull the transfer back (NF-04): the case goes to the
  exception queue and Benjamin gets an email to remove the transfer in Wise.
- **Release**: the hold ends; the next run decides as usual.
- **Add**: the next run takes the case whatever its due date. When a run is built and not handed
  over yet and the case is booked, it goes straight into that run.

Only a person makes a choice, and the database records who, their name at that moment and when.
Which role may (finance, never an approver) is checked by the page.
"""

from enum import StrEnum

from sqlalchemy import Connection, text

MIN_REASON = 3
MAX_REASON = 500


class PaymentChoice(StrEnum):
    HOLD = "hold"
    RELEASE = "release"
    ADD = "add"


class BadChoice(ValueError):
    """The reason cannot be taken. The message is a sentence for the person."""


def clean_reason(reason: str) -> str:
    cleaned = " ".join(reason.split())
    if not MIN_REASON <= len(cleaned) <= MAX_REASON:
        raise BadChoice(
            f"Say briefly why ({MIN_REASON} to {MAX_REASON} characters). Leave out personal"
            " details."
        )
    return cleaned


def make_choice(connection: Connection, case_id: int, choice: PaymentChoice, reason: str) -> int:
    """Record the choice. Run it in a unit of work under the person; the database refuses a
    job, a case that is not an incoming invoice or credit note, a paid or closed case, and a
    choice that does not fit (holding a held case, adding a held one or one paid by direct
    debit). Returns the choice's ID."""
    choice_id: int = connection.execute(
        text(
            "insert into payment_choice (case_id, choice, reason)"
            " values (:case, :choice, :reason) returning id"
        ),
        {"case": case_id, "choice": choice.value, "reason": clean_reason(reason)},
    ).scalar_one()
    return choice_id
