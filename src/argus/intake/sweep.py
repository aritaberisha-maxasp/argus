"""The mailbox sweep: picks up every email in the accounts Inbox (ADR 0003, IN-01, NF-01).

It runs every 5 minutes and is the only thing that decides what to process. For each email in
the Inbox it makes sure there is one record (step ``seen``), then stores the raw email and its
attachments in the document store (step ``stored``) before anything else happens to it. When
it is given :class:`Sorting`, it then sorts the stored copy (step ``classified``, #91; an email
in doubt also gets an exception for a person, IN-09) and
routes it (step ``routed``): a payment reminder by forwarding it (#27), every other email by
recording its route. After the pass over the Inbox it files every routed email into its ARGUS
folder (#26, :mod:`argus.intake.filing`). When :class:`Sorting` has DATEV, it then matches each
new case to its vendor account (#35, :mod:`argus.intake.vendors`) and proposes the G/L account
and tax key from the vendor's booking history (#37, :mod:`argus.intake.accounts`). When
:class:`Sorting` has approvals, it then sends every fully checked invoice to its approver
(#191, :mod:`argus.intake.approvals`), with a Graph client of its own. With DATEV it then books
every approved invoice in DATEV (#41, :mod:`argus.booking`). Last, on a hand over day
of the run calendar, it builds the payment run and sends Benjamin any queued notice to remove a
transfer in Wise (#47, :mod:`argus.payments.daily`).

Shadow mode (#72, :mod:`argus.intake.mode`), the default: the sweep still stores every email
and sorts it, but records the result only as a proposal (:mod:`argus.intake.shadow`). It does
not classify, route, forward, file or open cases or exceptions, and it moves nothing. Instead
it records where a person put each proposed email once it left the Inbox. The mode is read for
each email, so a switch takes effect within one email.

Sorting calls the language model and the document reader outside any transaction. Only the
decision is recorded afterwards, and the database writes ``email_classified`` with it
(migration 0005). If the model or the reader cannot be reached, the email stays at ``stored``
and the next sweep tries again. An email that is classified but not routed yet (its forward
failed, or the sweep stopped in between) is routed by the next sweep from the recorded
decision, without asking the model again.

Wise statements (#166, :mod:`argus.intake.statements`): when it is given
:class:`~argus.intake.statements.Statements`, the sweep hands the CSV files of a stored email to
the statement import right before the email is sorted, the same in shadow and live mode. After
the pass over the Inbox it reads the statement folder and hands each email there over once.

Crash safety: every step is recorded before the next starts. After a crash the next sweep finds
the email still in the Inbox, reads its record and carries on from the last finished step.
Storing is content addressed, so storing the same email again returns the copy already there.

One sweep at a time: the sweep holds a PostgreSQL advisory lock while it runs. A sweep that
starts while another runs does nothing. The record's unique immutable ID and the step check in
:func:`argus.intake.records.mark_stored` keep each email processed once even without the lock.

Graph and the document store are never called inside a unit of work; their results are
recorded afterwards in a short one (PR #79 review).
"""

import logging
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from datetime import timedelta
from typing import Protocol

from sqlalchemy import Connection, Engine, text

from argus.booking import BookingPass, book_approved
from argus.cases.model import Actor, ExceptionReason
from argus.cases.store import open_exception, unit_of_work
from argus.datev.gateway import DatevGateway
from argus.documents.email import StoredEmail, store_email
from argus.documents.records import record_email_documents
from argus.documents.store import DocumentStore
from argus.intake.accounts import Chart, ProposalPass, propose_accounts
from argus.intake.approvals import ApprovalPass, Approvals, request_approvals
from argus.intake.filing import Folders, file_routed
from argus.intake.graph import GraphClient, InboxMessage
from argus.intake.invoices import (
    EmailInvoices,
    Invoicing,
    doubts_about,
    find_invoices,
    open_cases,
    to_manual_review,
)
from argus.intake.mode import is_live
from argus.intake.records import (
    EmailRecord,
    EmailStep,
    classification_of,
    get_email,
    mark_classified,
    mark_routed,
    mark_stored,
    see_email,
)
from argus.intake.reminders import ReminderMailbox, forward_reminder
from argus.intake.shadow import PersonFolders, has_proposal, mark_proposed, observe_person
from argus.intake.statements import (
    Statements,
    hand_over_from_folder,
    hand_over_from_inbox,
    handed_over_from_folder,
    imported_from,
)
from argus.intake.vendors import VendorPass, match_vendors
from argus.payments.daily import PaymentPass, Payments, run_payments
from argus.sorting import EmailToSort, LanguageModel, Route, SortingConfig, SortingDecision
from argus.sorting.gates import gate_labels
from argus.sorting.router import sort_email
from argus.vat_ids import clean_vat_id

log = logging.getLogger("argus.intake.sweep")

SWEEP_INTERVAL = timedelta(minutes=5)
SWEEP_ACTOR = Actor.system("mailbox-sweep")
SWEEP_LOCK = "argus_mailbox_sweep"


class EmailArchive(Protocol):
    """Where the sweep keeps each email: ``store`` puts the files in blob storage, outside any
    transaction, and ``record`` records them inside the short unit of work that also marks the
    email stored. :class:`DocumentArchive` is the real one; tests wrap it to simulate crashes."""

    def store(self, raw: bytes) -> StoredEmail: ...

    def record(self, connection: Connection, email_id: int, stored: StoredEmail) -> None: ...


class DocumentArchive:
    """The document store of #20: the raw email and every attachment, byte for byte, named by
    their SHA-256 and never overwritten."""

    def __init__(self, documents: DocumentStore) -> None:
        self._documents = documents

    def store(self, raw: bytes) -> StoredEmail:
        return store_email(self._documents, raw)

    def record(self, connection: Connection, email_id: int, stored: StoredEmail) -> None:
        record_email_documents(connection, email_id, stored)


@dataclass(frozen=True)
class Sorting:
    """What the sweep needs to sort and route each stored email (#91).

    ``read`` turns the stored raw email into what the sorting reads:
    :class:`argus.intake.email_text.EmailReader` in production. ``reminders`` is the Graph
    client allowed to forward to the reminder address (#27). Without it, payment reminders
    stay classified in the Inbox until it is set."""

    documents: DocumentStore
    model: LanguageModel
    config: SortingConfig
    read: Callable[[bytes], EmailToSort]
    reminders: ReminderMailbox | None = None
    # Reads the invoices of an email sent to invoice processing and opens one case per invoice
    # (#30). Without it, such emails are routed and filed without cases.
    invoicing: Invoicing | None = None
    # Max ASP's folders and what each means, to see what the person did in shadow mode (#72).
    person_folders: PersonFolders = field(default_factory=PersonFolders)
    # DATEV, to match each new case to its vendor account at the end of a live sweep (#35).
    # Without it, cases wait without a vendor account.
    vendors: DatevGateway | None = None
    # The chart of accounts, to tell an invoice posting from a payment when ARGUS proposes the
    # G/L account and tax key from the vendor's booking history (#37).
    chart: Chart = Chart.SKR03
    # Sends each fully checked invoice to its approver at the end of a live sweep (#191).
    # Without it, checked cases wait in Received.
    approvals: Approvals | None = None

    def __post_init__(self) -> None:
        # Sorting and reading must skip the same VAT IDs as Max ASP's own. Otherwise sorting
        # could call an invoice incoming while the reading keys its case on Max ASP (#106).
        if self.invoicing is not None:
            sorting = {clean_vat_id(v) for v in self.config.own_vat_ids}
            reading = {clean_vat_id(v) for v in self.invoicing.reading_settings.own_vat_ids}
            if sorting != reading:
                raise ValueError(
                    "Max ASP's own VAT IDs must be the same for sorting and invoice reading"
                )


@dataclass
class SweepResult:
    ran: bool
    listed: int = 0
    new: int = 0
    stored: int = 0
    classified: int = 0
    routed: int = 0
    filed: int = 0
    failed: int = 0
    # Shadow mode (#72): proposals recorded, and emails whose folder after the person's sorting
    # was recorded.
    proposed: int = 0
    sorted_by_person: int = 0
    # Statement files handed to the import, from the Inbox and from the statement folder (#166).
    statement_files: int = 0
    # Cases matched to their DATEV vendor account, and the rest of that pass (#35).
    vendors: VendorPass | None = None
    # Cases that got a G/L account and tax key proposed, and the rest of that pass (#37).
    accounts: ProposalPass | None = None
    # Cases sent for approval and approval emails sent, and the rest of that pass (#191).
    approvals: ApprovalPass | None = None
    # Approved invoices booked in DATEV, and the rest of that pass (#41).
    bookings: BookingPass | None = None
    # The payment run built today, if any, and the stop notices sent (#47).
    payments: PaymentPass | None = None


@contextmanager
def sweep_lock(engine: Engine) -> Iterator[bool]:
    """Try to take the sweep lock. Yields False when another sweep holds it.

    A session lock on its own connection, outside any transaction, so it is held while Graph
    and the document store are called without keeping a transaction open."""
    with engine.connect() as connection:
        connection.execution_options(isolation_level="AUTOCOMMIT")
        got = bool(
            connection.execute(
                text("select pg_try_advisory_lock(hashtext(:key))"), {"key": SWEEP_LOCK}
            ).scalar()
        )
        try:
            yield got
        finally:
            if got:
                connection.execute(
                    text("select pg_advisory_unlock(hashtext(:key))"), {"key": SWEEP_LOCK}
                )


def see(
    engine: Engine, message: InboxMessage, actor: Actor = SWEEP_ACTOR
) -> tuple[EmailRecord, bool]:
    """Step seen: make sure the email has its record. Returns it and whether it is new."""
    with unit_of_work(engine, actor) as db:
        return see_email(db, message)


def store(engine: Engine, graph: GraphClient, archive: EmailArchive, record: EmailRecord) -> bool:
    """Step stored: read the raw email from Graph, put it in the document store, then record
    both in one short unit of work. Returns False when there was nothing to do."""
    if record.step is not EmailStep.SEEN:
        return False
    return store_raw(engine, archive, record, graph.get_raw(record.graph_message_id))


def store_raw(
    engine: Engine,
    archive: EmailArchive,
    record: EmailRecord,
    raw: bytes,
    actor: Actor = SWEEP_ACTOR,
) -> bool:
    """Put the raw email in the document store and record it, as :func:`store` does once it
    has read the email. The store is content addressed, so an email it holds already gets no
    second copy, only its record and links (#117)."""
    if record.step is not EmailStep.SEEN:
        return False
    stored = archive.store(raw)
    with unit_of_work(engine, actor) as db:
        if not mark_stored(db, record.id, stored.raw.sha256, stored.raw.location):
            return False  # another worker recorded it first; nothing to undo
        archive.record(db, record.id, stored)
    return True


def decide(sorting: Sorting, raw: bytes) -> tuple[SortingDecision, EmailInvoices | None]:
    """Sort a stored email and, for an invoice, find its invoices (#30). Calls the model and
    the reader, so it runs outside any transaction. Live and shadow mode both use it, so the
    shadow run proposes exactly what live mode would do."""
    decision = sort_email(
        sorting.read(raw), sorting.model, sorting.config
    )  # outside any transaction
    invoices = None
    if decision.route is Route.INVOICE_PROCESSING and sorting.invoicing is not None:
        # Also outside any transaction: the reader and the model may be called (#30).
        invoices = find_invoices(raw, sorting.invoicing, sorting.config.own_company)
        decision = replace(decision, invoices_found=len(invoices.invoices))
        doubts = doubts_about(invoices, decision.model_invoices)
        if doubts:
            decision, invoices = to_manual_review(decision, doubts, invoices.gates), None
    return decision, invoices


def classify(
    engine: Engine, sorting: Sorting, record: EmailRecord, actor: Actor = SWEEP_ACTOR
) -> SortingDecision | None:
    """Step classified: sort the stored copy, then record the decision in one short unit of
    work. Returns None when the email is not at step stored or another worker recorded it
    first. Raises when the model or the reader cannot be reached; nothing is recorded then.
    The database refuses it in shadow mode (migration 0012)."""
    if record.step is not EmailStep.STORED or record.raw_sha256 is None:
        return None
    decision, invoices = decide(sorting, sorting.documents.get(record.raw_sha256))
    with unit_of_work(engine, actor) as db:
        if not mark_classified(db, record.id, decision):
            return None
        if invoices is not None:
            # In the same unit of work, so sorting twice never opens a case twice (IN-08).
            open_cases(db, record.id, invoices)
        if decision.route is Route.MANUAL_REVIEW and not _open_uncertain(db, record.id):
            # In the same unit of work, so sorting twice never opens a second one (IN-09, EX-01).
            # The statement handover may have opened one already (#166); one is enough.
            open_exception(
                db,
                ExceptionReason.UNCERTAIN_CLASSIFICATION,
                manual_review_detail(decision),
                email_id=record.id,
            )
    # The record ID and the route only: no Message-ID, sender or subject in the log (NF-03).
    log.info("Email record %s classified: %s", record.id, decision.route)
    return decision


def _open_uncertain(db: Connection, email_id: int) -> bool:
    found: bool = db.execute(
        text(
            "select exists (select 1 from exception_item where email_id = :id"
            " and reason = :reason and resolved_at is null)"
        ),
        {"id": email_id, "reason": ExceptionReason.UNCERTAIN_CLASSIFICATION.value},
    ).scalar_one()
    return found


def propose(engine: Engine, sorting: Sorting, record: EmailRecord) -> SortingDecision | None:
    """Shadow mode (#72): sort the stored copy exactly as :func:`classify` would, but record
    the result only as a proposal. Opens no case and no exception and leaves the email at step
    stored. Returns None when the email already has a proposal or is past step stored, without
    asking the model again."""
    if record.step is not EmailStep.STORED or record.raw_sha256 is None:
        return None
    with engine.connect() as connection:
        if has_proposal(connection, record.id):
            return None
    decision, _ = decide(sorting, sorting.documents.get(record.raw_sha256))
    with unit_of_work(engine, SWEEP_ACTOR) as db:
        if not mark_proposed(db, record.id, decision):
            return None
    log.info("Email record %s proposed: %s", record.id, decision.route)
    return decision


def manual_review_detail(decision: SortingDecision) -> str:
    """What the person in the exception queue reads: why ARGUS could not sort the email. It
    stays on the exception; the audit log gets the decision from ``email_classified``."""
    reasons = "; ".join(decision.reasons) or "no reason given"
    detail = f"ARGUS could not sort this email on its own. Check it and route it by hand: {reasons}"
    if decision.gates:
        # The gates first, so the person sees at a glance which rule stopped the email (#71).
        detail = f"Safety gate: {gate_labels(decision.gates)}. {detail}"
    return detail


def route(engine: Engine, sorting: Sorting, record: EmailRecord) -> bool:
    """Step routed: a payment reminder is forwarded (#27), which routes it once the forward is
    sent; every other email gets its route recorded. Works from the recorded decision.
    Returns False when nothing was routed now."""
    if record.step is not EmailStep.CLASSIFIED:
        return False
    with engine.connect() as connection:
        details = classification_of(connection, record.id)
    if details is None:
        raise RuntimeError(f"email record {record.id} is classified without a decision")
    decision = SortingDecision.from_audit_details(details)
    if decision.route is Route.FORWARD_REMINDER:
        if waits_after_restore(engine, record.id):
            # From the lost window of a restore, and maybe forwarded before it: a person
            # checks first (#117). The database refuses the forward too.
            log.info(
                "Email record %s not forwarded, it waits for a person after a restore", record.id
            )
            return False
        if not is_live(engine):
            log.info("Email record %s not forwarded, ARGUS runs in shadow mode", record.id)
            return False
        if sorting.reminders is None:
            log.warning("Email record %s is a payment reminder, forwarding is not set", record.id)
            return False
        if record.raw_sha256 is None:
            raise RuntimeError(f"email record {record.id} is classified without a stored copy")
        reminder = sorting.read(sorting.documents.get(record.raw_sha256))
        forward_reminder(engine, sorting.reminders, record, reminder, decision)
        routed = _step_of(engine, record) is EmailStep.ROUTED
    else:
        with unit_of_work(engine, SWEEP_ACTOR) as db:
            routed = mark_routed(db, record.id, decision.route)
    if routed:
        log.info("Email record %s routed: %s", record.id, decision.route)
    return routed


def waits_after_restore(engine: Engine, email_id: int) -> bool:
    """Whether the email has an open ``restored_lost_window`` exception (#117)."""
    with engine.connect() as connection:
        found: bool = connection.execute(
            text(
                "select exists (select 1 from exception_item where email_id = :id"
                " and reason = :reason and resolved_at is null)"
            ),
            {"id": email_id, "reason": ExceptionReason.RESTORED_LOST_WINDOW.value},
        ).scalar_one()
    return found


def _step_of(engine: Engine, record: EmailRecord) -> EmailStep | None:
    with engine.connect() as connection:
        found = get_email(connection, record.graph_message_id)
    return found.step if found else None


def _current(engine: Engine, record: EmailRecord) -> EmailRecord:
    with engine.connect() as connection:
        found = get_email(connection, record.graph_message_id)
    if found is None:
        raise RuntimeError(f"email record {record.id} is missing")
    return found


def hand_over_statements(
    engine: Engine,
    graph: GraphClient,
    statements: Statements,
    record: EmailRecord,
    live: bool,
) -> tuple[int, bool]:
    """Hand the statement files of a stored email to the import, right before it is sorted
    (#166). Returns the files handed over and whether the email is done: a statement from a
    confirmed sender is not sorted, so it never lands in manual review (code review of PR
    176). In live mode it is moved into the statement folder, where it stays at step stored;
    in shadow mode it stays in the Inbox, moves nothing and gets no proposal.

    Otherwise this runs once per email in practice, because an email is sorted once. A run
    that fails leaves the email unsorted, so the next sweep tries both again; the import adds
    nothing twice."""
    if record.step is not EmailStep.STORED or record.raw_sha256 is None:
        return 0, False
    with engine.connect() as connection:
        if imported_from(connection, record.id):
            files, handled = 0, True  # handed over before, only the move may be missing
        elif not live and has_proposal(connection, record.id):
            return 0, False
        else:
            files, handled = None, False
    if files is None:
        raw = statements.documents.get(record.raw_sha256)
        handover = hand_over_from_inbox(engine, statements, record.id, raw)
        files, handled = len(handover.results), handover.handled
    if handled and live:
        # Outside any unit of work; a move to the folder the email is in changes nothing.
        folder = Folders(graph).id_of(statements.settings.statement_folder)
        graph.move(record.graph_message_id, folder)
        log.info("Email record %s moved to the statement folder", record.id)
    return files, handled


def sweep_statement_folder(
    engine: Engine, graph: GraphClient, archive: EmailArchive, statements: Statements
) -> tuple[int, int]:
    """Hand over each email in the statement folder once (#166). The email is recorded and
    stored like an Inbox email first, so the statement links back to it. Returns the files
    handed over and the emails that failed; a failed email is tried again by the next sweep."""
    files = failed = 0
    try:
        if is_live(engine):
            # Live, ARGUS creates the folder like its other folders, so the text of the
            # exception that asks people to move mail there is never wrong (code review).
            Folders(graph).id_of(statements.settings.statement_folder)
        messages = list(graph.list_statement_folder())
    except Exception:
        log.exception("Statement folder could not be listed, next sweep retries")
        return 0, 1
    for message in messages:
        try:
            record, _ = see(engine, message)
            store(engine, graph, archive, record)
            record = _current(engine, record)
            if record.raw_sha256 is None:
                continue
            with engine.connect() as connection:
                if handed_over_from_folder(connection, record.id):
                    continue
            raw = statements.documents.get(record.raw_sha256)
            files += len(hand_over_from_folder(engine, statements, record.id, raw))
        except Exception:
            log.exception("Statement folder: email %s failed, next sweep retries", message.id)
            failed += 1
    return files, failed


def process_email(
    engine: Engine, graph: GraphClient, archive: EmailArchive, message: InboxMessage
) -> tuple[bool, bool]:
    """Take one email as far as this story goes. Returns (new record, stored now)."""
    record, new = see(engine, message)
    return new, store(engine, graph, archive, record)


def sweep(
    engine: Engine,
    graph: GraphClient,
    archive: EmailArchive,
    sorting: Sorting | None = None,
    statements: Statements | None = None,
    payments: Payments | None = None,
) -> SweepResult:
    """One pass over the Inbox. An email that fails is logged and retried by the next sweep;
    the others carry on. Without ``sorting`` the sweep stops at the step stored. Without
    ``statements`` no email goes to the statement import. With ``payments`` it last builds the
    payment run on its hand over day and sends the stop notices (#47)."""
    with sweep_lock(engine) as got:
        if not got:
            log.info("Mailbox sweep skipped, another sweep is running")
            return SweepResult(ran=False)
        result = SweepResult(ran=True)
        in_inbox: set[str] = set()
        for message in graph.list_inbox():
            result.listed += 1
            in_inbox.add(message.id)
            try:
                record, new = see(engine, message)
                result.new += new
                result.stored += store(engine, graph, archive, record)
                if sorting is None and statements is None:
                    continue
                record = _current(engine, record)
                live = is_live(engine)
                if statements is not None:
                    files, handled = hand_over_statements(engine, graph, statements, record, live)
                    result.statement_files += files
                    if handled:
                        continue
                if sorting is None:
                    continue
                if not live:
                    result.proposed += propose(engine, sorting, record) is not None
                    continue
                if classify(engine, sorting, record) is not None:
                    result.classified += 1
                    record = _current(engine, record)
                result.routed += route(engine, sorting, record)
            except Exception:
                # The ID only: no sender, subject or content in the log (NF-03).
                log.exception("Mailbox sweep failed on email %s, next sweep retries", message.id)
                result.failed += 1
        if statements is not None:
            files, failed = sweep_statement_folder(engine, graph, archive, statements)
            result.statement_files += files
            result.failed += failed
        if is_live(engine):
            filing = file_routed(engine, graph, Folders(graph))
            result.filed, result.failed = filing.filed, result.failed + filing.failed
            if sorting is not None and sorting.vendors is not None:
                result.vendors = match_vendors(engine, sorting.vendors, sorting.config.own_vat_ids)
                result.failed += result.vendors.failed
                result.accounts = propose_accounts(engine, sorting.vendors, sorting.chart)
                result.failed += result.accounts.failed
            if sorting is not None and sorting.approvals is not None:
                result.approvals = request_approvals(engine, sorting.approvals)
                result.failed += result.approvals.failed
            if sorting is not None and sorting.vendors is not None:
                # After the approvals, so the payment run below already finds what was booked.
                # The Wise rate for a case in another currency than EUR (#44) comes from the
                # same read only Wise client as the approval check (#39).
                rates = sorting.approvals.rates if sorting.approvals is not None else None
                # The voucher links open the original in the ARGUS app (#42). Nothing reaches
                # Approved without the app's address, which the approval requests need too.
                app_url = sorting.approvals.app_url if sorting.approvals is not None else None
                result.bookings = book_approved(
                    engine, sorting.vendors, rates=rates, app_url=app_url
                )
                result.failed += result.bookings.failed
        elif sorting is not None:
            seen = observe_person(engine, graph, sorting.person_folders, in_inbox)
            result.sorted_by_person = seen.sorted_by_person + seen.mapped_later
            result.failed += seen.failed
        if payments is not None:
            # Both modes: in shadow mode no case is booked, so the run is empty, and a stop
            # notice is recorded as not sent.
            result.payments = run_payments(engine, payments)
            result.failed += result.payments.failed
        log.info(
            "Mailbox sweep: %d in Inbox, %d new, %d stored, %d classified, %d routed, %d filed,"
            " %d proposed, %d sorted by a person, %d statement files, %d matched to a vendor,"
            " %d with an account proposed, %d sent for approval, %d approval emails sent,"
            " %d booked in DATEV, %d taken into a payment run, %d stop notices sent, %d failed",
            result.listed,
            result.new,
            result.stored,
            result.classified,
            result.routed,
            result.filed,
            result.proposed,
            result.sorted_by_person,
            result.statement_files,
            result.vendors.matched if result.vendors else 0,
            result.accounts.proposed if result.accounts else 0,
            result.approvals.requested if result.approvals else 0,
            result.approvals.sent if result.approvals else 0,
            result.bookings.booked if result.bookings else 0,
            len(result.payments.built.taken) if result.payments and result.payments.built else 0,
            result.payments.notices.sent if result.payments else 0,
            result.failed,
        )
        return result


def run_every(
    engine: Engine,
    graph: GraphClient,
    archive: EmailArchive,
    stop: threading.Event,
    interval: timedelta = SWEEP_INTERVAL,
    sorting: Sorting | None = None,
) -> None:
    """Sweep now and then every ``interval`` until ``stop`` is set. A sweep that fails as a
    whole (Graph or the database is down) is logged and the next one tries again."""
    while not stop.is_set():
        try:
            sweep(engine, graph, archive, sorting)
        except Exception:
            log.exception("Mailbox sweep failed, next sweep in %s", interval)
        stop.wait(interval.total_seconds())
