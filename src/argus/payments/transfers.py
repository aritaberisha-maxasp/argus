"""Turn a payment run into transfers: one per vendor and currency, net of credit notes (#48).

Covers PY-07, BK-05 (offset) and VM-04. The run of #47 lists the invoices and credit notes to
pay. Here the payment run job groups the open items of a run by vendor account and currency and
prepares one transfer per group:

- The amount is the group's invoices minus its credit notes.
- The IBAN is the one DATEV holds for the vendor right now, never one read from an invoice
  (VM-04). DATEV is read before the unit of work starts, never inside it (review of PR 79).
  When the vendor holds one IBAN in the transfer's currency, that one is used; otherwise, when it
  holds exactly one IBAN at all, that one. The IBAN must pass the format and the check digits
  (ISO 13616, mod 97). Anything else (none, several, not valid, no such account) is no IBAN:
  ARGUS does not guess.
- When DATEV does not answer for a vendor, that vendor's cases stay in the run as they are,
  without a transfer, and the next sweep asks again (code review of PR 233). A short DATEV
  outage on the build day so never fills the exception queue.
- The payment reference holds every invoice number, shortened by :func:`shorten_reference` when
  it is too long for Wise. The full list stays with the transfer.

Two groups get no transfer, and their cases leave the run and go back to Booked, so a later run
can take them:

- **No IBAN**: each case also goes to the exception queue (``vendor_iban_missing``) with a plain
  sentence. Once a person has fixed DATEV and ends it, the case is back in the pool.
- **Credit notes equal to or larger than the invoices** (default of the question on #48 until
  Arita answers it): nothing is paid to that vendor in that currency, and the run keeps a note
  for Benjamin's summary (#49).

The job runs on every sweep for each run that is not handed over yet and whose transfers no
longer match its open items, so a hold, a manual add or a direct debit flag after the build is
picked up. When a case leaves a run, the database withdraws its transfer at once (migration
0032), so a stale transfer is never live.

Nothing here calls Wise or can release a payment (NF-04). The hand over is #50.
"""

import logging
import re
from collections import defaultdict
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date
from enum import StrEnum

from sqlalchemy import Connection, Engine, text

from argus.cases.model import CaseKind, ExceptionReason
from argus.cases.store import open_exception, unit_of_work
from argus.datev.gateway import DatevError, DatevGateway
from argus.datev.models import Account
from argus.intake.vendors import clean_iban
from argus.payments.run import RUN_ACTOR

log = logging.getLogger("argus.payments.transfers")

# The longest payment reference Wise passes on, per currency (Wise help "Tips for paying
# invoices", December 2026). The sandbox run of #50 confirms them. A currency missing here gets
# the shortest one, so a reference is never too long.
REFERENCE_LIMITS: dict[str, int] = {"EUR": 140, "GBP": 18, "USD": 10}
DEFAULT_REFERENCE_LIMIT = 10


def reference_limit(currency: str) -> int:
    return REFERENCE_LIMITS.get(currency, DEFAULT_REFERENCE_LIMIT)


def shorten_reference(numbers: Sequence[str], limit: int) -> str:
    """The invoice numbers, separated by a space, as many as fit in order, then "+N more" for
    the rest. A number is never cut. When not even the first number fits, only "+N more"."""
    for keep in range(len(numbers), -1, -1):
        rest = len(numbers) - keep
        words = [*numbers[:keep], f"+{rest} more"] if rest else list(numbers[:keep])
        said = " ".join(words)
        if len(said) <= limit:
            return said
    raise ValueError(f"{len(numbers)} invoice numbers do not fit in {limit} characters")


class NoIban(StrEnum):
    """Why a vendor and currency got no IBAN."""

    NO_VENDOR_ACCOUNT = "no_vendor_account"
    NO_IBAN = "no_iban"
    SEVERAL_IBANS = "several_ibans"  # more than one in the transfer's currency
    SEVERAL_OTHER_IBANS = "several_other_ibans"  # none in the currency, several in others
    INVALID_IBAN = "invalid_iban"  # fails the format or the check digits


# The same shape as the check on payment_transfer.iban in migration 0032, so a valid IBAN here
# is never refused there.
_IBAN_SHAPE = re.compile(r"[A-Z]{2}[0-9]{2}[A-Z0-9]{8,30}")


def valid_iban(iban: str) -> bool:
    """The format and the check digits of an IBAN (ISO 13616: the number mod 97 is 1)."""
    if not _IBAN_SHAPE.fullmatch(iban):
        return False
    moved = iban[4:] + iban[:4]
    return int("".join(str(int(ch, 36)) for ch in moved)) % 97 == 1


def iban_for(vendor: Account, currency: str) -> str | NoIban:
    """The IBAN DATEV holds for this vendor and currency, or why there is none (VM-04)."""
    in_currency = {clean_iban(b.iban) for b in vendor.bank_accounts if b.currency == currency}
    every = {clean_iban(b.iban) for b in vendor.bank_accounts}
    if len(in_currency) > 1:
        return NoIban.SEVERAL_IBANS
    if len(in_currency) == 1:
        chosen = next(iter(in_currency))
    elif len(every) > 1:
        return NoIban.SEVERAL_OTHER_IBANS
    elif len(every) == 1:
        chosen = next(iter(every))
    else:
        return NoIban.NO_IBAN
    return chosen if valid_iban(chosen) else NoIban.INVALID_IBAN


# What DATEV said about a vendor: the account, or None when DATEV has no such account.
VendorLookup = Account | None


def look_up_vendors(datev: DatevGateway, accounts: Iterable[str]) -> dict[str, VendorLookup]:
    """Read each vendor from DATEV, outside any unit of work. A vendor DATEV cannot give right
    now is left out, so its cases wait in the run for the next pass; the others carry on."""
    found: dict[str, VendorLookup] = {}
    for account in sorted(set(accounts)):
        if not account.isdigit():
            found[account] = None
            continue
        try:
            found[account] = datev.get_vendor(int(account))
        except DatevError:
            log.warning("DATEV did not give vendor account %s, the next sweep asks again", account)
    return found


@dataclass(frozen=True)
class Item:
    """An open item of a run, as the transfers see it."""

    case_id: int
    kind: CaseKind
    vendor: str | None
    currency: str
    gross_minor: int
    number: str | None

    @property
    def signed_minor(self) -> int:
        amount = abs(self.gross_minor)
        return -amount if self.kind is CaseKind.INCOMING_CREDIT_NOTE else amount

    @property
    def shown_number(self) -> str:
        return (
            self.number.strip() if self.number and self.number.strip() else f"ARGUS-{self.case_id}"
        )


@dataclass(frozen=True)
class PlannedTransfer:
    vendor: str
    currency: str
    iban: str
    amount_minor: int
    reference: str
    invoice_numbers: tuple[str, ...]
    items: tuple[Item, ...]
    vendor_name: str | None = None  # as DATEV holds it, for the summary (#49)


@dataclass(frozen=True)
class WithoutIban:
    vendor: str | None
    currency: str
    why: NoIban
    items: tuple[Item, ...]


@dataclass(frozen=True)
class CreditExceeds:
    vendor: str
    currency: str
    invoices_minor: int
    credits_minor: int
    items: tuple[Item, ...]
    vendor_name: str | None = None


@dataclass(frozen=True)
class Plan:
    transfers: list[PlannedTransfer] = field(default_factory=list)
    without_iban: list[WithoutIban] = field(default_factory=list)
    credit_exceeds: list[CreditExceeds] = field(default_factory=list)
    not_looked_up: list[tuple[str | None, str]] = field(default_factory=list)


def plan(items: Iterable[Item], vendors: Mapping[str, VendorLookup]) -> Plan:
    """What the open items of one run become. Pure, so the rules are tested without a
    database. A vendor missing from ``vendors`` (DATEV did not answer for it, or it joined the
    run after DATEV was read) waits for the next pass."""
    groups: dict[tuple[str | None, str], list[Item]] = defaultdict(list)
    for item in sorted(items, key=lambda i: i.case_id):
        groups[(item.vendor, item.currency)].append(item)
    result = Plan()
    for (vendor, currency), members in sorted(
        groups.items(), key=lambda g: (g[0][0] or "", g[0][1])
    ):
        if vendor is not None and vendor not in vendors:
            result.not_looked_up.append((vendor, currency))
            continue
        lookup = vendors.get(vendor) if vendor is not None else None
        iban = NoIban.NO_VENDOR_ACCOUNT if lookup is None else iban_for(lookup, currency)
        if isinstance(iban, NoIban) or vendor is None:
            why = iban if isinstance(iban, NoIban) else NoIban.NO_VENDOR_ACCOUNT
            result.without_iban.append(WithoutIban(vendor, currency, why, tuple(members)))
            continue
        invoices = [i for i in members if i.kind is CaseKind.INCOMING_INVOICE]
        credits = [i for i in members if i.kind is CaseKind.INCOMING_CREDIT_NOTE]
        invoices_minor = sum(i.signed_minor for i in invoices)
        credits_minor = -sum(i.signed_minor for i in credits)
        if credits_minor >= invoices_minor:
            result.credit_exceeds.append(
                CreditExceeds(
                    vendor,
                    currency,
                    invoices_minor,
                    credits_minor,
                    tuple(members),
                    vendor_name=_name(lookup),
                )
            )
            continue
        numbers = tuple(i.shown_number for i in invoices)
        result.transfers.append(
            PlannedTransfer(
                vendor=vendor,
                currency=currency,
                iban=iban,
                amount_minor=invoices_minor - credits_minor,
                reference=shorten_reference(numbers, reference_limit(currency)),
                invoice_numbers=numbers,
                items=tuple(members),
                vendor_name=_name(lookup),
            )
        )
    return result


def _name(vendor: Account | None) -> str | None:
    """The vendor's name as DATEV holds it, cut to what the database keeps."""
    if vendor is None or not vendor.name.strip():
        return None
    return vendor.name.strip()[:200]


def no_iban_text(group: WithoutIban, planned_on: date) -> str:
    """The plain sentence on the exception for a case whose vendor has no IBAN."""
    account = f"vendor account {group.vendor}" if group.vendor else "this invoice's vendor"
    why = {
        NoIban.NO_VENDOR_ACCOUNT: f"DATEV has no {account}.",
        NoIban.NO_IBAN: f"DATEV holds no IBAN for {account}.",
        NoIban.SEVERAL_IBANS: (
            f"DATEV holds more than one {group.currency} IBAN for {account}, and ARGUS does not"
            " guess which one to pay."
        ),
        NoIban.SEVERAL_OTHER_IBANS: (
            f"DATEV holds more than one IBAN for {account}, none of them in {group.currency},"
            " and ARGUS does not guess which one to pay."
        ),
        NoIban.INVALID_IBAN: (
            f"DATEV holds an IBAN for {account} that is not valid (wrong format or check digits)."
        ),
    }[group.why]
    fix = "Fix the bank details in DATEV, then end this exception."
    return (
        f"ARGUS could not prepare a transfer for this invoice in the payment run planned"
        f" {planned_on:%d.%m.%Y}: {why} It took the invoice out of the run. {fix} The invoice"
        " then goes back to the payment pool, and the next run takes it."
    )


# Open runs whose live transfers do not match their open items. The SQL text is fixed.
_OUT_OF_SYNC = """
    select r.id from payment_run r
    where r.handed_over_at is null and r.released_at is null
      and (exists (select 1 from payment_run_item i
                   where i.run_id = r.id and i.removed_at is null
                     and not exists (select 1 from payment_transfer_case l
                                     join payment_transfer t on t.id = l.transfer_id
                                     where t.run_id = r.id and t.withdrawn_at is null
                                       and l.case_id = i.case_id))
           or exists (select 1 from payment_transfer t
                      join payment_transfer_case l on l.transfer_id = t.id
                      where t.run_id = r.id and t.withdrawn_at is null
                        and not exists (select 1 from payment_run_item i
                                        where i.run_id = r.id and i.case_id = l.case_id
                                          and i.removed_at is null)))
    order by r.id
"""

_ITEMS = """
    select c.id, c.kind, c.partner_account, c.currency, c.gross_minor, c.document_number
    from payment_run_item i join invoice_case c on c.id = i.case_id
    where i.run_id = :run and i.removed_at is null
    order by c.id
"""


def _items(connection: Connection, run_id: int) -> list[Item]:
    return [
        Item(
            case_id=r.id,
            kind=CaseKind(r.kind),
            vendor=r.partner_account,
            currency=r.currency,
            gross_minor=r.gross_minor,
            number=r.document_number,
        )
        for r in connection.execute(text(_ITEMS), {"run": run_id})
    ]


@dataclass
class TransferPass:
    prepared: int = 0
    kept: int = 0
    withdrawn: int = 0
    without_iban: int = 0  # cases sent to the exception queue
    credit_exceeds: int = 0  # vendor and currency groups with nothing paid
    failed: int = 0


def _live(
    db: Connection, run_id: int
) -> dict[tuple[str, str], tuple[int, frozenset[int], str, int]]:
    rows = db.execute(
        text(
            "select t.id, t.vendor_account, t.currency, t.iban, t.amount_minor,"
            " array_agg(l.case_id order by l.case_id) as cases"
            " from payment_transfer t join payment_transfer_case l on l.transfer_id = t.id"
            " where t.run_id = :run and t.withdrawn_at is null"
            " group by t.id"
        ),
        {"run": run_id},
    )
    return {
        (r.vendor_account, r.currency): (r.id, frozenset(r.cases), r.iban, r.amount_minor)
        for r in rows
    }


def _withdraw(db: Connection, transfer_id: int) -> None:
    db.execute(
        text(
            "update payment_transfer set withdrawn_why = 'cases_changed'"
            " where id = :id and withdrawn_at is null"
        ),
        {"id": transfer_id},
    )


def _leave(db: Connection, case_id: int, why: str) -> None:
    db.execute(text("select payment_run_leave(:case, :why)"), {"case": case_id, "why": why})


def sync_run(
    db: Connection, run_id: int, vendors: Mapping[str, VendorLookup], result: TransferPass
) -> None:
    """Bring one run's transfers in line with its open items, in this unit of work, as
    :data:`RUN_ACTOR`. ``vendors`` was read from DATEV before the unit of work started."""
    db.execute(text("select pg_advisory_xact_lock(hashtext('argus_payment_run'))"))
    planned_on = db.execute(
        text(
            "select planned_on from payment_run"
            " where id = :id and handed_over_at is null and released_at is null"
        ),
        {"id": run_id},
    ).scalar_one_or_none()
    if planned_on is None:
        return  # handed over a moment ago
    wanted = plan(_items(db, run_id), vendors)
    for group in wanted.without_iban:
        for item in group.items:
            _leave(db, item.case_id, "no_iban")
            open_exception(
                db,
                ExceptionReason.VENDOR_IBAN_MISSING,
                no_iban_text(group, planned_on),
                case_id=item.case_id,
                facts={
                    "why": group.why.value,
                    "vendor_account": group.vendor,
                    "currency": group.currency,
                    "run_id": run_id,
                },
            )
            result.without_iban += 1
    for credit in wanted.credit_exceeds:
        db.execute(
            text(
                "insert into payment_run_note (run_id, kind, vendor_account, vendor_name, currency,"
                " invoices_minor, credits_minor, case_ids)"
                " values (:run, 'credit_exceeds_invoices', :vendor, :name, :currency, :invoices,"
                " :credits, :cases)"
                " on conflict (run_id, kind, vendor_account, currency) do nothing"
            ),
            {
                "run": run_id,
                "vendor": credit.vendor,
                "name": credit.vendor_name,
                "currency": credit.currency,
                "invoices": credit.invoices_minor,
                "credits": credit.credits_minor,
                "cases": [i.case_id for i in credit.items],
            },
        )
        for item in credit.items:
            _leave(db, item.case_id, "credit_exceeds_invoices")
        result.credit_exceeds += 1
    live = _live(db, run_id)  # after the leaves, whose transfers the database withdrew
    planned_keys = {(t.vendor, t.currency) for t in wanted.transfers}
    waiting = set(wanted.not_looked_up)
    for key, (transfer_id, _, _, _) in live.items():
        if key not in planned_keys and key not in waiting:
            _withdraw(db, transfer_id)
            result.withdrawn += 1
    for transfer in wanted.transfers:
        key = (transfer.vendor, transfer.currency)
        cases = frozenset(i.case_id for i in transfer.items)
        current = live.get(key)
        if current is not None:
            if current[1:] == (cases, transfer.iban, transfer.amount_minor):
                result.kept += 1
                continue
            _withdraw(db, current[0])
            result.withdrawn += 1
        transfer_id = db.execute(
            text(
                "insert into payment_transfer (run_id, vendor_account, vendor_name, currency,"
                " amount_minor, iban, reference, invoice_numbers)"
                " values (:run, :vendor, :name, :currency, :amount, :iban, :reference,"
                " :numbers)"
                " returning id"
            ),
            {
                "run": run_id,
                "vendor": transfer.vendor,
                "name": transfer.vendor_name,
                "currency": transfer.currency,
                "amount": transfer.amount_minor,
                "iban": transfer.iban,
                "reference": transfer.reference,
                "numbers": list(transfer.invoice_numbers),
            },
        ).scalar_one()
        for item in transfer.items:
            db.execute(
                text(
                    "insert into payment_transfer_case (transfer_id, case_id, signed_minor)"
                    " values (:transfer, :case, :amount)"
                ),
                {"transfer": transfer_id, "case": item.case_id, "amount": item.signed_minor},
            )
        result.prepared += 1


def prepare_transfers(
    engine: Engine, datev: DatevGateway, *, runs: Collection[int] | None = None
) -> TransferPass:
    """One pass: prepare the transfers of every run that is not handed over and whose
    transfers no longer match its open items. ``runs`` limits the pass to these run IDs
    (tests share one database). Each run is its own unit of work, so one failure leaves the
    others alone. DATEV is read before each unit of work, only for the vendors of that run."""
    result = TransferPass()
    with engine.connect() as connection:
        out_of_sync: list[int] = list(connection.execute(text(_OUT_OF_SYNC)).scalars())
        due = [r for r in out_of_sync if runs is None or r in runs]
        work = {run_id: _items(connection, run_id) for run_id in due}
    for run_id, items in work.items():
        try:
            vendors = look_up_vendors(datev, (i.vendor for i in items if i.vendor is not None))
            with unit_of_work(engine, RUN_ACTOR) as db:
                sync_run(db, run_id, vendors, result)
        except Exception:
            # The run ID only: no vendor, IBAN or amount in the log (NF-03).
            log.exception("Transfers of payment run %s failed, the next sweep tries again", run_id)
            result.failed += 1
    if due:
        log.info(
            "Payment transfers: %d prepared, %d kept, %d withdrawn, %d cases without IBAN,"
            " %d vendors with credit larger than invoices, %d failed",
            result.prepared,
            result.kept,
            result.withdrawn,
            result.without_iban,
            result.credit_exceeds,
            result.failed,
        )
    return result
