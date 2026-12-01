"""Tell Benjamin to remove a transfer in Wise (#47, PY-10, PY-13, NF-04; Arita, 28 Oct).

When a hold or a direct debit flag reaches an invoice after its run was handed over to Wise,
ARGUS cannot take the transfer back: it may prepare payments but never release or cancel them.
The database then stops the case in the exception queue and queues a ``payment_stop_notice``
(migration 0027). The sweep sends every queued notice right away, as a short plain text email
to the one address set for payment reminders (``ARGUS_REMINDER_FORWARD_TO``, Benjamin), the
same way as the statement notices (#56). The Graph client refuses any other recipient.

Each notice is marked ``sent`` right after sending. A crash in between can send one twice on
the next sweep: the safe side for a warning like this. In shadow mode (#72) nothing is sent and
the notice ends as ``not_sent_shadow``. The database logs both.

The email names the case, the invoice number, the amount and the run, never a vendor name, an
IBAN or the person's reason.
"""

import logging
from dataclasses import dataclass

from sqlalchemy import Engine, text

from argus.bank.notices import Notifier
from argus.cases.model import Actor
from argus.cases.store import unit_of_work
from argus.intake.mode import is_live

log = logging.getLogger("argus.payments.notices")

NOTICE_ACTOR = Actor.system("payment-run")

WHY_TEXT = {
    "payment_hold": "zurückgehalten",
    "direct_debit": "als per Lastschrift bezahlt markiert",
}


def german_amount(cents: int) -> str:
    """12345678 cents as "123.456,78", the way Benjamin reads amounts."""
    sign = "-" if cents < 0 else ""
    euros, rest = divmod(abs(cents), 100)
    return f"{sign}{euros:,}".replace(",", ".") + f",{rest:02d}"


@dataclass(frozen=True)
class StopNotice:
    notice_id: int
    case_id: int
    document_number: str | None
    gross_cents: int | None
    currency: str | None
    planned_on: str
    why: str

    @property
    def subject(self) -> str:
        return f"ARGUS: Überweisung in Wise entfernen (Fall {self.case_id})"

    @property
    def body(self) -> str:
        amount = (
            f"{german_amount(self.gross_cents)} {self.currency}"
            if self.gross_cents is not None and self.currency
            else "unbekannt"
        )
        return (
            "Hallo Benjamin,\n\n"
            f"die Rechnung {self.document_number or '(ohne Nummer)'} (ARGUS Fall {self.case_id},"
            f" Betrag {amount}) wurde {WHY_TEXT.get(self.why, self.why)}, nachdem der"
            f" Zahlungslauf vom {self.planned_on} schon an Wise übergeben war.\n\n"
            "ARGUS kann die Überweisung nicht zurückholen. Bitte entferne sie in Wise, bevor du"
            " den Stapel freigibst. Danach beende die Ausnahme in ARGUS mit"
            ' "Removed in Wise, back to the pool".\n\n'
            "ARGUS\n"
        )


_PENDING = """
    select n.id, n.case_id, n.why, c.document_number, c.gross_minor, c.currency,
           to_char(r.planned_on, 'DD.MM.YYYY') as planned_on
    from payment_stop_notice n
    join invoice_case c on c.id = n.case_id
    join payment_run r on r.id = n.run_id
    where n.status = 'pending'
    order by n.id
"""


def pending_notices(engine: Engine) -> list[StopNotice]:
    with engine.connect() as connection:
        return [
            StopNotice(
                notice_id=r.id,
                case_id=r.case_id,
                document_number=r.document_number,
                gross_cents=r.gross_minor,
                currency=r.currency.strip() if r.currency else None,
                planned_on=r.planned_on,
                why=r.why,
            )
            for r in connection.execute(text(_PENDING))
        ]


def _mark(engine: Engine, notice_id: int, status: str) -> None:
    with unit_of_work(engine, NOTICE_ACTOR) as db:
        db.execute(
            text(
                "update payment_stop_notice set status = :status"
                " where id = :id and status = 'pending'"
            ),
            {"id": notice_id, "status": status},
        )


@dataclass
class NoticePass:
    sent: int = 0
    not_sent_shadow: int = 0
    waiting: int = 0  # no notifier, or sending failed; the next sweep tries again
    failed: int = 0


def send_stop_notices(engine: Engine, notifier: Notifier | None) -> NoticePass:
    """Send every queued notice. Without a notifier (no reminder address set) they wait."""
    result = NoticePass()
    notices = pending_notices(engine)
    if not notices:
        return result
    live = is_live(engine)
    for notice in notices:
        if not live:
            _mark(engine, notice.notice_id, "not_sent_shadow")
            result.not_sent_shadow += 1
            continue
        if notifier is None:
            result.waiting += 1
            continue
        try:
            notifier.send_notice(notice.subject, notice.body)
        except Exception:
            log.exception("Payment stop notice %s could not be sent", notice.notice_id)
            result.waiting += 1
            result.failed += 1
            continue
        _mark(engine, notice.notice_id, "sent")
        result.sent += 1
    if result.waiting and notifier is None:
        log.warning(
            "%d payment stop notices wait: ARGUS_REMINDER_FORWARD_TO is not set", result.waiting
        )
    return result
