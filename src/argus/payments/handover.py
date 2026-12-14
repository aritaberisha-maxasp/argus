"""Hand each payment run to Wise as unfunded batch groups (#50, PY-08, NF-04, AC-4).

The run (#47) lists the invoices, the transfers (#48) say what each vendor gets, and Benjamin
has the summary (#49). On the hand over day the sweep then hands the run to Wise:

1. **Check and record first.** In one short unit of work ARGUS checks that the run is what
   Benjamin saw (the summary lists every live transfer and every open item is in one)
   and stores, per transfer, a new ``customerTransactionId`` and the batch group it goes to.
   The database refuses a Wise payment for a case that is not listed in the run (migration
   0034). Nothing is sent before this is committed, so a retry always sends the same ID and
   Wise never creates a payment twice.
2. **One batch group per source currency.** A transfer is paid from the balance in its own
   currency when Max ASP holds one (``ARGUS_WISE_BALANCES``), otherwise from EUR (ADR 0004).
   A batch group is first looked up by its name, so a lost answer from Wise does not open a
   second one.
3. **Each transfer.** A recipient is created from the IBAN DATEV holds (stored with the
   transfer, never one from the invoice, VM-04), read back and compared; a difference stops
   the run. Then a quote for the exact amount and the transfer in the batch group. Each ID is
   recorded right after Wise answers, and the database logs it (NF-01, NF-05).
4. **Hand over, then complete.** ``payment_run.handed_over_at`` is set once every transfer is
   in Wise; the database checks it all again. Only then is each batch group marked
   ``COMPLETED``, so a hold that comes in meanwhile already follows #47 (Benjamin removes that
   transfer in Wise before funding). If the run changed while it was being handed over, it is
   not handed over and its batch groups are never completed; the exception tells Benjamin to
   delete them in Wise and not fund them.
5. **Read back.** Each completed batch group is read back and compared with what ARGUS
   handed over: the same transfers, recipients, amounts and IDs. A difference puts the run in
   the exception queue for Benjamin before he funds it.

ARGUS stops there. It never funds or releases anything: the Wise client refuses every call that
is not on its allowlist (NF-04).

- **After the summary** an add by hand waits for the next run. A hold, or a case that leaves,
  takes its whole vendor and currency transfer out of the run; the other transfers still go
  to Wise, so the hand over never pays more than Benjamin saw.
- **Shadow mode** calls nothing in Wise. The run is released to the pool after its day.
- **A run that missed its hand over day** (not handed over by the end of it: shadow mode, Wise
  not set, Wise refused, or the run changed after the summary) is released: its cases go back
  to Booked, so a later run takes them (review of PR 236). In live mode the run then goes to
  the exception queue (``payment_handover_failed``) with why.
- **A failed step** is logged as ``wise_call_failed`` and tried again on the next sweep of the
  same day. A batch group that cannot be completed is tried again on every sweep, and goes to
  the exception queue once its hand over day has passed.

Calls to Wise never happen inside a unit of work (review of PR 79). Logs hold IDs and counts
only, never a vendor, IBAN or amount (NF-03).
"""

import json
import logging
import uuid
from collections.abc import Collection, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import Connection, Engine, text

from argus.cases.model import ExceptionReason
from argus.cases.store import CaseRuleBroken, open_exception, unit_of_work
from argus.intake.mode import is_live
from argus.intake.vendors import clean_iban
from argus.payments.run import RUN_ACTOR
from argus.wise.client import JsonObject, WiseApiError, WiseClient
from argus.working_days import berlin_date

log = logging.getLogger("argus.payments.handover")

DEFAULT_BALANCES = frozenset({"EUR"})
LOCK = "select pg_advisory_xact_lock(hashtext('argus_payment_run'))"


class HandoverStopped(Exception):
    """A step of the hand over cannot go on for this run in this sweep. Holds no bank data."""


def source_currency(currency: str, balances: Collection[str]) -> str:
    """The balance a transfer is paid from: its own currency when Max ASP holds a balance in
    it, otherwise EUR (ADR 0004)."""
    return currency if currency in balances else "EUR"


def batch_group_name(run_id: int, planned_on: date, currency: str) -> str:
    """Unique per run and source currency, so ARGUS finds its own group again by name."""
    return f"ARGUS run {run_id} of {planned_on.isoformat()} {currency}"


def wise_amount(minor: int) -> str:
    """Minor units as Wise takes an amount: two decimal places, as a string, never a float."""
    return str((Decimal(minor) / 100).quantize(Decimal("0.01")))


def recipient_body(vendor_name: str, currency: str, iban: str) -> JsonObject:
    """A Wise recipient for the IBAN DATEV holds (VM-04). The client adds ARGUS's profile."""
    return {
        "currency": currency,
        "type": "iban",
        "accountHolderName": vendor_name,
        "details": {"legalType": "BUSINESS", "IBAN": iban},
    }


def recipient_iban(recipient: JsonObject) -> str | None:
    """The IBAN a Wise recipient pays to, as Wise gives it back."""
    details = recipient.get("details")
    if not isinstance(details, dict):
        return None
    for key, value in details.items():
        if key.lower() == "iban" and isinstance(value, str):
            return clean_iban(value)
    return None


@dataclass
class HandoverPass:
    handed_over: int = 0
    completed: int = 0  # batch groups
    read_back: int = 0  # batch groups
    differences: int = 0  # batch groups whose read back did not match
    released: int = 0
    waiting: int = 0  # runs that wait: shadow mode, Wise not set, or not yet
    failed: int = 0
    run_ids: list[int] = field(default_factory=list)  # runs handed over in this pass


# --- reading the state ---------------------------------------------------------------------

# Runs due for a hand over today: summary sent, not handed over, not released.
_DUE = """
    select r.id, r.planned_on from payment_run r
    join payment_run_summary s on s.run_id = r.id and s.status = 'sent'
    where r.handover_on = :today and r.handed_over_at is null and r.released_at is null
    order by r.id
"""

# Handed over runs with a batch group not completed or not read back.
_TO_FINISH = """
    select distinct r.id, r.handover_on from payment_run r
    join wise_batch_group g on g.run_id = r.id
    where r.handed_over_at is not null and (g.completed_at is null or g.read_back_at is null)
    order by r.id
"""

# Runs whose hand over day has passed without a hand over.
_MISSED = """
    select r.id, r.planned_on, r.handover_on, s.status as summary,
           exists (select 1 from exception_item e
                   where e.reason::text = 'payment_summary_not_sent'
                     and e.facts ->> 'fingerprint' = 'payment_run:' || r.id) as summary_exception,
           array(select g.name from wise_batch_group g
                 where g.run_id = r.id and g.wise_id is not null and g.completed_at is null
                 order by g.id) as opened_in_wise
    from payment_run r left join payment_run_summary s on s.run_id = r.id
    where r.handover_on < :today and r.handed_over_at is null and r.released_at is null
    order by r.id
"""


@dataclass(frozen=True)
class Payment:
    """A Wise payment as the hand over works with it."""

    id: int
    transfer_id: int
    customer_transaction_id: str
    recipient_id: int | None
    wise_transfer_id: int | None
    group_id: int
    group_wise_id: str | None
    source_currency: str
    vendor_account: str
    vendor_name: str | None
    currency: str
    amount_minor: int
    iban: str
    reference: str


_PAYMENTS = """
    select w.id, w.transfer_id, w.customer_transaction_id::text as ctid, w.recipient_id,
           w.wise_transfer_id, g.id as group_id, g.wise_id as group_wise_id, g.source_currency,
           t.vendor_account, t.vendor_name, t.currency, t.amount_minor, t.iban, t.reference
    from wise_payment w
    join wise_batch_group g on g.id = w.batch_group_id
    join payment_transfer t on t.id = w.transfer_id
    where w.run_id = :run and t.withdrawn_at is null
    order by w.id
"""


def _payments(connection: Connection, run_id: int) -> list[Payment]:
    return [
        Payment(
            id=r.id,
            transfer_id=r.transfer_id,
            customer_transaction_id=r.ctid,
            recipient_id=r.recipient_id,
            wise_transfer_id=r.wise_transfer_id,
            group_id=r.group_id,
            group_wise_id=r.group_wise_id,
            source_currency=r.source_currency,
            vendor_account=r.vendor_account,
            vendor_name=r.vendor_name,
            currency=r.currency,
            amount_minor=r.amount_minor,
            iban=r.iban,
            reference=r.reference,
        )
        for r in connection.execute(text(_PAYMENTS), {"run": run_id})
    ]


def _groups(connection: Connection, run_id: int) -> list[Any]:
    return list(
        connection.execute(
            text(
                "select id, name, source_currency, wise_id, completed_at, read_back_at"
                " from wise_batch_group where run_id = :run order by id"
            ),
            {"run": run_id},
        )
    )


def _failed(engine: Engine, run_id: int, step: str, error: Exception, **ids: Any) -> None:
    """Log a failed Wise call in the audit log: the step, Wise's status and error codes and the
    IDs, never a body, IBAN or token (NF-01, NF-05)."""
    details: dict[str, Any] = {"run_id": run_id, "step": step, "outcome": "failed"}
    if isinstance(error, WiseApiError):
        details |= {"status": error.status, "codes": error.codes}
    else:
        details["error"] = type(error).__name__
    details |= {k: v for k, v in ids.items() if v is not None}
    try:
        with unit_of_work(engine, RUN_ACTOR) as db:
            db.execute(
                text(
                    "insert into audit_event (payment_run_id, event_type, details)"
                    " values (:run, 'wise_call_failed', cast(:details as jsonb))"
                ),
                {"run": run_id, "details": _json(details)},
            )
    except Exception:
        log.exception("The failed Wise call of payment run %s could not be logged", run_id)


def _json(details: dict[str, Any]) -> str:
    return json.dumps(details, sort_keys=True, default=str)


# --- step 1: check and record ----------------------------------------------------------------


def _record_plan(engine: Engine, run_id: int, planned_on: date, balances: Collection[str]) -> bool:
    """Store a Wise payment and its batch group for every live transfer that has none. False
    when the run is no longer what Benjamin saw (nothing is stored then)."""
    with unit_of_work(engine, RUN_ACTOR) as db:
        db.execute(text(LOCK))
        state = db.execute(
            text(
                "select handed_over_at is null and released_at is null as open,"
                " payment_run_matches_summary(id) as matches from payment_run where id = :run"
            ),
            {"run": run_id},
        ).one()
        if not state.open:
            return False
        if not state.matches:
            log.warning("Payment run %s changed since its summary, it does not go to Wise", run_id)
            return False
        groups = {g.source_currency: g.id for g in _groups(db, run_id)}
        missing = db.execute(
            text(
                "select t.id, t.currency from payment_transfer t"
                " where t.run_id = :run and t.withdrawn_at is null"
                "   and not exists (select 1 from wise_payment w where w.transfer_id = t.id)"
                " order by t.id"
            ),
            {"run": run_id},
        ).all()
        for transfer in missing:
            source = source_currency(transfer.currency, balances)
            if source not in groups:
                groups[source] = db.execute(
                    text(
                        "insert into wise_batch_group (run_id, source_currency, name)"
                        " values (:run, :source, :name) returning id"
                    ),
                    {
                        "run": run_id,
                        "source": source,
                        "name": batch_group_name(run_id, planned_on, source),
                    },
                ).scalar_one()
            db.execute(
                text(
                    "insert into wise_payment"
                    " (transfer_id, run_id, batch_group_id, customer_transaction_id)"
                    " values (:transfer, :run, :group, :ctid)"
                ),
                {
                    "transfer": transfer.id,
                    "run": run_id,
                    "group": groups[source],
                    "ctid": str(uuid.uuid4()),
                },
            )
    return True


# --- step 2 and 3: batch groups and transfers ------------------------------------------------


def _open_groups(engine: Engine, wise: WiseClient, run_id: int) -> None:
    with engine.connect() as connection:
        groups = [g for g in _groups(connection, run_id) if g.wise_id is None]
    if not groups:
        return
    known = {g.get("name"): g for g in wise.list_batch_groups()}
    for group in groups:
        found = known.get(group.name)
        if found is None:
            try:
                found = wise.create_batch_group(group.name, group.source_currency)
            except Exception as error:
                _failed(engine, run_id, "batch_group_created", error, batch_group=group.id)
                raise
        if found.get("sourceCurrency", group.source_currency) != group.source_currency:
            raise HandoverStopped(f"batch group {group.id} has another currency in Wise")
        with unit_of_work(engine, RUN_ACTOR) as db:
            db.execute(
                text("update wise_batch_group set wise_id = :wise where id = :id"),
                {"wise": str(found["id"]), "id": group.id},
            )


def _create_recipient(engine: Engine, wise: WiseClient, run_id: int, p: Payment) -> int:
    if not p.vendor_name:
        raise HandoverStopped(f"transfer {p.transfer_id} has no vendor name from DATEV")
    try:
        created = wise.create_recipient(recipient_body(p.vendor_name, p.currency, p.iban))
        recipient_id = int(created["id"])
        read = wise.get_recipient(recipient_id)
    except Exception as error:
        _failed(
            engine,
            run_id,
            "recipient_created",
            error,
            transfer_id=p.transfer_id,
            customer_transaction_id=p.customer_transaction_id,
        )
        raise
    if recipient_iban(read) != clean_iban(p.iban) or read.get("currency") != p.currency:
        _failed(
            engine,
            run_id,
            "recipient_read_back",
            HandoverStopped("recipient differs"),
            transfer_id=p.transfer_id,
            wise_recipient_id=recipient_id,
        )
        raise HandoverStopped(f"the Wise recipient of transfer {p.transfer_id} differs")
    with unit_of_work(engine, RUN_ACTOR) as db:
        db.execute(
            text("update wise_payment set recipient_id = :r where id = :id"),
            {"r": recipient_id, "id": p.id},
        )
    return recipient_id


def _add_transfers(engine: Engine, wise: WiseClient, run_id: int) -> None:
    with engine.connect() as connection:
        payments = [p for p in _payments(connection, run_id) if p.wise_transfer_id is None]
    for p in payments:
        if p.group_wise_id is None:
            raise HandoverStopped(f"batch group {p.group_id} is not open in Wise")
        recipient_id = p.recipient_id or _create_recipient(engine, wise, run_id, p)
        try:
            quote = wise.create_quote(p.source_currency, p.currency, wise_amount(p.amount_minor))
            added = wise.add_transfer(
                p.group_wise_id,
                recipient_id,
                str(quote["id"]),
                p.customer_transaction_id,
                p.reference,
            )
        except Exception as error:
            _failed(
                engine,
                run_id,
                "transfer_added",
                error,
                transfer_id=p.transfer_id,
                customer_transaction_id=p.customer_transaction_id,
                wise_recipient_id=recipient_id,
            )
            raise
        if (
            added.get("customerTransactionId") != p.customer_transaction_id
            or int(added.get("targetAccount", 0)) != recipient_id
        ):
            raise HandoverStopped(f"Wise answered with another transfer for {p.transfer_id}")
        with unit_of_work(engine, RUN_ACTOR) as db:
            db.execute(
                text(
                    "update wise_payment set quote_id = :quote, wise_transfer_id = :wise"
                    " where id = :id"
                ),
                {
                    "quote": str(added.get("quoteUuid") or quote["id"]),
                    "wise": int(added["id"]),
                    "id": p.id,
                },
            )


# --- step 4: hand over, then complete ------------------------------------------------------


def _mark_handed_over(engine: Engine, run_id: int) -> bool:
    try:
        with unit_of_work(engine, RUN_ACTOR) as db:
            db.execute(text(LOCK))
            changed = db.execute(
                text(
                    "update payment_run set handed_over_at = clock_timestamp()"
                    " where id = :run and handed_over_at is null and released_at is null"
                ),
                {"run": run_id},
            ).rowcount
    except CaseRuleBroken:
        # The run changed while it was handed over (a hold, an add): its batch groups stay
        # open in Wise, where nobody can fund them, and the run goes back to the pool after
        # its day.
        log.warning("Payment run %s changed while it was handed over; it stays open", run_id)
        return False
    return changed == 1


def _complete(engine: Engine, wise: WiseClient, run_id: int) -> int:
    done = 0
    with engine.connect() as connection:
        groups = [g for g in _groups(connection, run_id) if g.completed_at is None]
    for group in groups:
        try:
            found = wise.get_batch_group(group.wise_id)
            if found.get("status") != "COMPLETED":
                found = wise.complete_batch_group(group.wise_id, int(found["version"]))
        except Exception as error:
            _failed(
                engine,
                run_id,
                "batch_group_completed",
                error,
                batch_group=group.id,
                wise_batch_group_id=group.wise_id,
            )
            raise
        if found.get("status") != "COMPLETED":
            raise HandoverStopped(f"batch group {group.id} is not completed in Wise")
        with unit_of_work(engine, RUN_ACTOR) as db:
            db.execute(
                text("update wise_batch_group set completed_at = clock_timestamp() where id = :id"),
                {"id": group.id},
            )
        done += 1
    return done


# --- step 5: read back ---------------------------------------------------------------------


def read_back_matches(
    found: JsonObject, payments: list[Payment], transfers: dict[int, JsonObject]
) -> bool:
    """Whether a completed batch group in Wise holds exactly what ARGUS handed over."""
    wanted = {p.wise_transfer_id for p in payments}
    if found.get("status") != "COMPLETED" or set(found.get("transferIds") or []) != wanted:
        return False
    for p in payments:
        t = transfers.get(p.wise_transfer_id or 0)
        if t is None:
            return False
        value = Decimal(str(t.get("targetValue"))).quantize(Decimal("0.01"))
        if (
            t.get("customerTransactionId") != p.customer_transaction_id
            or int(t.get("targetAccount", 0)) != p.recipient_id
            or t.get("targetCurrency") != p.currency
            or value != Decimal(wise_amount(p.amount_minor))
        ):
            return False
    return True


def _read_back(engine: Engine, wise: WiseClient, run_id: int, result: HandoverPass) -> None:
    with engine.connect() as connection:
        groups = [
            g
            for g in _groups(connection, run_id)
            if g.completed_at is not None and g.read_back_at is None
        ]
        payments = _payments(connection, run_id)
    for group in groups:
        mine = [p for p in payments if p.group_id == group.id]
        try:
            found = wise.get_batch_group(group.wise_id)
            transfers = {
                p.wise_transfer_id: wise.get_transfer(p.wise_transfer_id)
                for p in mine
                if p.wise_transfer_id is not None
            }
        except Exception as error:
            _failed(
                engine,
                run_id,
                "batch_group_read_back",
                error,
                batch_group=group.id,
                wise_batch_group_id=group.wise_id,
            )
            raise
        matches = read_back_matches(found, mine, transfers)
        with unit_of_work(engine, RUN_ACTOR) as db:
            db.execute(
                text("update wise_batch_group set read_back_matches = :m where id = :id"),
                {"m": matches, "id": group.id},
            )
            if not matches:
                _open_once(db, run_id, "read_back", _read_back_text(group.source_currency))
        result.read_back += 1
        if not matches:
            result.differences += 1
            log.warning("Batch group %s of payment run %s differs in Wise", group.id, run_id)


# --- exceptions ----------------------------------------------------------------------------


# What went wrong, as the fact ``problem`` of a payment_handover_failed exception.
PROBLEMS = {
    "missed": "missed_hand_over_day",
    "read_back": "read_back_differs",
    "not_completed": "batch_not_completed",
}


def _open_once(db: Connection, run_id: int, kind: str, detail: str, **facts: Any) -> bool:
    fingerprint = f"payment_handover:{run_id}:{kind}"
    if db.execute(
        text(
            "select 1 from exception_item where reason::text = 'payment_handover_failed'"
            " and facts ->> 'fingerprint' = :fp"
        ),
        {"fp": fingerprint},
    ).first():
        return False
    open_exception(
        db,
        ExceptionReason.PAYMENT_HANDOVER_FAILED,
        detail,
        facts={"run_id": run_id, "fingerprint": fingerprint, "problem": PROBLEMS[kind], **facts},
    )
    return True


def _read_back_text(currency: str) -> str:
    return (
        f"ARGUS read the {currency} batch group of this payment run back from Wise after"
        " completing it, and it does not hold exactly the transfers ARGUS handed over (a transfer,"
        " recipient or amount differs, or one was added). Do not fund this batch in Wise before"
        " you have checked it against the summary email. Then end this exception."
    )


WHY_TEXT = {
    "summary_not_sent": "Its summary did not reach Benjamin, so nothing went to Wise.",
    "changed_since_summary": (
        "An invoice was held back, added or taken out after the summary was sent, so the run no"
        " longer matched what Benjamin saw, and ARGUS did not hand it over."
    ),
    "wise_not_set": "Wise is not set up for ARGUS yet, so nothing went to Wise.",
    "wise_failed": "Wise did not take the hand over, even after ARGUS tried again.",
}


def _missed_text(
    planned_on: date, handover_on: date, why: str, opened_in_wise: Sequence[str]
) -> str:
    text_ = (
        f"The payment run planned {planned_on:%d.%m.%Y} was not handed over to Wise on its hand"
        f" over day ({handover_on:%d.%m.%Y}). {WHY_TEXT[why]} Its invoices went back to the"
        " payment pool, and the next run takes them."
    )
    if opened_in_wise:
        names = ", ".join(f'"{name}"' for name in opened_in_wise)
        group = "this batch group" if len(opened_in_wise) == 1 else "these batch groups"
        text_ += (
            f" ARGUS had opened {group} in Wise and never completed it: {names}. Delete"
            f" {group} in Wise. Do not complete or fund it: its invoices are paid by a later"
            " run, so funding it would pay them twice."
        )
    return text_ + " Check why, then end this exception."


def _not_completed_text(planned_on: date) -> str:
    return (
        f"ARGUS handed over the payment run planned {planned_on:%d.%m.%Y} to Wise, but could not"
        " mark every batch group completed by the end of its hand over day. ARGUS keeps trying."
        " Check the batch in Wise before you fund it, then end this exception."
    )


# --- the passes ----------------------------------------------------------------------------


def _hand_over(
    engine: Engine, wise: WiseClient, run_id: int, planned_on: date, balances: Collection[str]
) -> bool:
    if not _record_plan(engine, run_id, planned_on, balances):
        return False
    _open_groups(engine, wise, run_id)
    _add_transfers(engine, wise, run_id)
    return _mark_handed_over(engine, run_id)


def _finish(engine: Engine, wise: WiseClient, run_id: int, result: HandoverPass) -> None:
    result.completed += _complete(engine, wise, run_id)
    _read_back(engine, wise, run_id, result)


def hand_over_runs(
    engine: Engine,
    wise: WiseClient | None,
    today: date | None = None,
    *,
    balances: Collection[str] = DEFAULT_BALANCES,
    runs: Collection[int] | None = None,
) -> HandoverPass:
    """One pass: hand over today's runs whose summary was sent, then complete and read back
    the batch groups of runs already handed over. In shadow mode, or without Wise, nothing is
    called. ``runs`` limits the pass to these run IDs (tests share one database)."""
    day = today if today is not None else berlin_date(datetime.now(UTC))
    result = HandoverPass()
    with engine.connect() as connection:
        due = [r for r in connection.execute(text(_DUE), {"today": day}) if _mine(r.id, runs)]
        to_finish = [r for r in connection.execute(text(_TO_FINISH)) if _mine(r.id, runs)]
    if not due and not to_finish:
        return result
    if wise is None or not is_live(engine):
        result.waiting += len(due)
        return result
    for run in due:
        try:
            if _hand_over(engine, wise, run.id, run.planned_on, balances):
                result.handed_over += 1
                result.run_ids.append(run.id)
                to_finish.append(run)
            else:
                result.waiting += 1
        except Exception:
            # The run ID only: no vendor, IBAN or amount in the log (NF-03).
            log.exception(
                "Payment run %s could not be handed to Wise, the next sweep tries again", run.id
            )
            result.failed += 1
    finishing = {r.id: r for r in to_finish}
    for run_id in sorted(finishing):
        try:
            _finish(engine, wise, run_id, result)
        except Exception:
            log.exception(
                "Payment run %s could not be completed in Wise, the next sweep tries again", run_id
            )
            result.failed += 1
            _late_completion(engine, run_id, day)
    return result


def _late_completion(engine: Engine, run_id: int, day: date) -> None:
    """A batch group still not completed after the hand over day goes to the queue, once."""
    with engine.connect() as connection:
        run = connection.execute(
            text("select planned_on, handover_on from payment_run where id = :run"),
            {"run": run_id},
        ).one()
    if run.handover_on >= day:
        return
    try:
        with unit_of_work(engine, RUN_ACTOR) as db:
            _open_once(db, run_id, "not_completed", _not_completed_text(run.planned_on))
    except Exception:
        log.exception("Payment run %s could not go to the exception queue", run_id)


def _mine(run_id: int, runs: Collection[int] | None) -> bool:
    return runs is None or run_id in runs


def release_missed_runs(
    engine: Engine,
    today: date | None = None,
    *,
    wise_set: bool = True,
    runs: Collection[int] | None = None,
) -> HandoverPass:
    """Release every run whose hand over day has passed without a hand over: its cases go back
    to the pool (review of PR 236). In live mode the run then goes to the exception queue with
    why, unless the summary exception (#49) already tells Benjamin. A run whose summary was
    never sent waits until that exception is open."""
    day = today if today is not None else berlin_date(datetime.now(UTC))
    result = HandoverPass()
    live = is_live(engine)
    with engine.connect() as connection:
        missed = [r for r in connection.execute(text(_MISSED), {"today": day}) if _mine(r.id, runs)]
    for run in missed:
        if run.summary != "sent" and not run.summary_exception:
            result.waiting += 1  # the summary step opens its exception first (#49)
            continue
        try:
            with unit_of_work(engine, RUN_ACTOR) as db:
                db.execute(text(LOCK))
                changed = not db.execute(
                    text("select payment_run_matches_summary(:run)"), {"run": run.id}
                ).scalar_one()
                why = "not_handed_over" if live else "shadow_mode"
                db.execute(
                    text("select payment_run_release(:run, :why)"), {"run": run.id, "why": why}
                )
                if live and run.summary == "sent":
                    reason = (
                        "wise_not_set"
                        if not wise_set
                        else "changed_since_summary"
                        if changed
                        else "wise_failed"
                    )
                    _open_once(
                        db,
                        run.id,
                        "missed",
                        _missed_text(run.planned_on, run.handover_on, reason, run.opened_in_wise),
                        why=reason,
                    )
            result.released += 1
            log.info("Payment run %s missed its hand over day and went back to the pool", run.id)
        except Exception:
            log.exception(
                "Payment run %s could not be released, the next sweep tries again", run.id
            )
            result.failed += 1
    return result
