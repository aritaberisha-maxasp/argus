"""Take in the emails of the lost window again after a database restore (#117, ADR 0011).

Covers NF-01 and NF-05. A restore from a backup loses the cases, email records and document
links of every email that came after the backup. #116 brings the audit events of that window
back as history; this re-sweep takes the emails themselves in again, as if they were new, and
does nothing again that already went outside ARGUS::

    python -m argus.intake resweep --from <start of the lost window> --to <end>

Run it once, after ``python -m argus.audit restore-events`` and before ARGUS starts again,
with the same settings as the sweep job. The window is what ``restore-events`` printed.

Where the emails come from:

- the Inbox and each ARGUS folder (#26), every email received in the window, with
  :data:`MARGIN` before it, because an email received just before the backup may not have
  been seen yet;
- the brought back history: an email whose ``email_seen`` and ``email_stored`` events are
  there but that is no longer in the mailbox is read from the document store by its
  fingerprint and keeps its old Graph ID.

An email that already has a record is skipped, so a second run changes nothing and the sweep
after the restart picks up none of these emails a second time.

Each email goes through the normal steps (seen, stored, the statement import, sorted with the
sender check and the safety gates, one case per invoice), with the actor
``system:restore-resweep``, and stops at step classified. The re-sweep never forwards, sends,
moves or deletes anything. An email still in the Inbox is routed and filed by the sweep
afterwards. An email in an ARGUS folder or only in the document store stays at classified: the
sweep only works on the Inbox, so nothing moves it again.

Each case of the email, or the email when it has no case, goes to the exception queue as
``restored_lost_window`` when the email has no brought back history (it came after the newest
copied event, or its history is gone), when its history shows a step that went outside ARGUS
(:data:`OUTWARD_EMAIL`, :data:`OUTWARD_CASE`, :data:`OUTWARD_RUN`), or when it is sorted
differently now. The open exception stops the case, the sweep forwards no reminder with it and
the database refuses such a forward (migration 0038).

Records that are in the restore are checked too: each case or bank statement that the brought
back history names with an outward step (also through its payment run, and
:data:`OUTWARD_STATEMENT`) goes to the exception queue the same way, because the restored
database still shows it as it was at the backup.

What happened after the newest copy cannot be seen at all. The output names that stretch and
the runbook has the person check Outlook sent items, DATEV and Wise for it.

The result holds counts only, never a sender, a subject or content (NF-03).
"""

import argparse
import logging
import os
import sys
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from email import message_from_bytes
from email.utils import parsedate_to_datetime
from typing import Any

from sqlalchemy import Connection, Engine, text

from argus.cases.model import Actor, ExceptionReason
from argus.cases.store import open_exception, record_event, unit_of_work
from argus.intake.filing import FOLDER_FOR
from argus.intake.graph import GraphClient, InboxMessage
from argus.intake.mode import is_live
from argus.intake.records import EmailRecord, get_email
from argus.intake.statements import Statements, hand_over_from_inbox, imported_from
from argus.intake.sweep import (
    EmailArchive,
    Sorting,
    classify,
    see,
    store_raw,
    sweep_lock,
)
from argus.logsafe import log_outcome, use_safe_logging
from argus.sorting.models import Route

log = logging.getLogger("argus.intake.resweep")

RESWEEP_ACTOR = Actor.system("restore-resweep")
JOB = "resweep"
# An email received shortly before the backup may not have been seen by then.
MARGIN = timedelta(hours=1)
ARGUS_FOLDERS: tuple[str, ...] = tuple(dict.fromkeys(FOLDER_FOR.values()))
DOCUMENT_STORE = "document store"
INBOX = "Inbox"

# Steps that went outside ARGUS, as the brought back history shows them. Later stories that add
# an outward step add its event here (PO note on #117).
OUTWARD_EMAIL = frozenset({"reminder_forwarded"})
OUTWARD_CASE = frozenset(
    {
        "approval_request_sent",
        "approval_reminder_sent",
        "approval_escalation_sent",
        "datev_booking_sent",
        "booked_in_datev",
        "datev_booking_unclear",
        "wise_transfer_added",
        "wise_transfer_status_changed",
        "payment_stop_notice_sent",
    }
)
OUTWARD_RUN = frozenset(
    {
        "payment_run_summary_sent",
        "wise_recipient_created",
        "wise_batch_group_created",
        "wise_batch_group_completed",
    }
)
OUTWARD_STATEMENT = frozenset({"bank_notice_sent"})

DETAIL = (
    "This email came in during the time a database restore lost. ARGUS took it in again"
    " after the restore. Check what happened to it in that time before it carries on: {why}"
)
WHY = {
    "no_history": "ARGUS has no record of what it did with this email before the restore.",
    "outward": "before the restore ARGUS already did something outside ARGUS with it ({steps}),"
    " for example forwarded it, asked for approval, booked it in DATEV or paid it in Wise.",
    "sorted_differently": "ARGUS sorted it differently before the restore ({before}, now {now}).",
}
IN_RESTORE_DETAIL = (
    "This {what} is in the restored database, but the history brought back after the restore"
    " shows that ARGUS already did something outside ARGUS with it after the backup ({steps})."
    " The database still shows it as it was at the backup. Check in Outlook, DATEV and Wise"
    " what already happened before it carries on, so nothing happens twice."
)
UNSEEN = (
    "not in any copy: from {start} to {end} ARGUS cannot tell what it sent or did; check"
    " Outlook sent items, DATEV and Wise for that time and note it in the restore record"
)


class ResweepRefused(Exception):
    """The re-sweep cannot run. Nothing was taken in."""


@dataclass
class OldEmail:
    """An email of the lost window as the brought back history knows it."""

    id: int
    graph_message_id: str | None = None
    raw_sha256: str | None = None
    route: str | None = None
    outward: set[str] = field(default_factory=set)


@dataclass
class History:
    """What the brought back events say about the emails of the lost window."""

    emails: dict[int, OldEmail] = field(default_factory=dict)
    newest_copied_at: datetime | None = None
    # Outward steps by the record they name, also for records that are in the restore.
    case_outward: dict[int, set[str]] = field(default_factory=dict)
    run_outward: dict[int, set[str]] = field(default_factory=dict)
    statement_outward: dict[int, set[str]] = field(default_factory=dict)
    run_cases: dict[int, set[int]] = field(default_factory=dict)

    def by_graph_id(self, graph_message_id: str) -> OldEmail | None:
        return next(
            (e for e in self.emails.values() if e.graph_message_id == graph_message_id), None
        )

    def by_sha(self, sha256: str) -> OldEmail | None:
        return next((e for e in self.emails.values() if e.raw_sha256 == sha256), None)


@dataclass
class ResweepResult:
    listed: int = 0
    already_known: int = 0
    taken_in: int = 0
    from_document_store: int = 0
    stored_only: int = 0
    statements: int = 0
    classified: int = 0
    cases: int = 0
    flagged: int = 0
    in_restore_flagged: int = 0
    failed: int = 0
    findings: dict[str, int] = field(default_factory=dict)
    unseen_from: datetime | None = None
    unseen_to: datetime | None = None

    def lines(self) -> list[str]:
        found = ", ".join(f"{k} {v}" for k, v in sorted(self.findings.items())) or "none"
        unseen = []
        if self.unseen_to is not None:
            start = self.unseen_from.isoformat() if self.unseen_from else "the start of the window"
            unseen = [UNSEEN.format(start=start, end=self.unseen_to.isoformat())]
        return [
            f"emails in the window: {self.listed} found, {self.already_known} already known",
            f"taken in again: {self.taken_in} ({self.from_document_store} only from the"
            f" document store), {self.stored_only} stored only, {self.statements} handed to"
            f" the statement import, {self.classified} sorted, {self.cases} cases opened",
            f"for a person to check: {self.flagged} ({found})",
            f"records in the restore with an outward step after the backup, for a person to"
            f" check: {self.in_restore_flagged}",
            *unseen,
            f"failed: {self.failed}",
        ]


def load_history(connection: Connection) -> History:
    """The emails of the newest restore of events (#116), with what went outside ARGUS for
    each. Refuses when that restore has no reservation of the lost IDs after it."""
    restored = (
        connection.execute(
            text(
                "select chain_seq, details from audit_event"
                " where event_type = 'audit_events_restored' order by chain_seq desc limit 1"
            )
        )
        .mappings()
        .first()
    )
    if restored is None:
        return History()
    reserved = connection.execute(
        text(
            "select 1 from audit_event where event_type = 'audit_ids_reserved' and chain_seq > :seq"
        ),
        {"seq": restored["chain_seq"]},
    ).first()
    if reserved is None:
        raise ResweepRefused(
            "the IDs of the lost records are not reserved after the restore of audit events"
            f" (event {restored['chain_seq']}); run restore-events of this version first"
        )
    first, last = int(restored["details"]["first_seq"]), int(restored["details"]["last_seq"])
    rows = (
        connection.execute(
            text(
                "select chain_seq, occurred_at, event_type, email_id, case_id, payment_run_id,"
                " statement_id, details from audit_event where chain_seq between :first and :last"
                " order by chain_seq"
            ),
            {"first": first, "last": last},
        )
        .mappings()
        .all()
    )
    history = History()
    case_email: dict[int, int] = {}
    statement_email: dict[int, int] = {}
    run_cases = history.run_cases
    for row in rows:
        kind, email_id, case_id = row["event_type"], row["email_id"], row["case_id"]
        run_id, details = row["payment_run_id"], row["details"] or {}
        statement_id = row["statement_id"]
        if row["chain_seq"] == last:
            history.newest_copied_at = row["occurred_at"]
        if email_id is not None:
            old = history.emails.setdefault(email_id, OldEmail(email_id))
            if kind == "email_seen":
                old.graph_message_id = details.get("graph_message_id")
            elif kind == "email_stored":
                old.raw_sha256 = details.get("raw_sha256")
            elif kind == "email_classified":
                old.route = details.get("route")
            if kind in OUTWARD_EMAIL:
                old.outward.add(kind)
            if case_id is not None:
                case_email[case_id] = email_id
            if statement_id is not None:
                statement_email[statement_id] = email_id
        if case_id is not None and run_id is not None:
            run_cases.setdefault(run_id, set()).add(case_id)
        if case_id is not None and kind in OUTWARD_CASE:
            history.case_outward.setdefault(case_id, set()).add(kind)
        if run_id is not None and kind in OUTWARD_RUN:
            history.run_outward.setdefault(run_id, set()).add(kind)
        if statement_id is not None and kind in OUTWARD_STATEMENT:
            history.statement_outward.setdefault(statement_id, set()).add(kind)
    for case_id, kinds in history.case_outward.items():
        if case_id in case_email:
            history.emails[case_email[case_id]].outward |= kinds
    for run_id, kinds in history.run_outward.items():
        for case_id in run_cases.get(run_id, ()):
            if case_id in case_email:
                history.emails[case_email[case_id]].outward |= kinds
    for statement_id, kinds in history.statement_outward.items():
        if statement_id in statement_email:
            history.emails[statement_email[statement_id]].outward |= kinds
    return history


@dataclass(frozen=True)
class Found:
    """An email of the window and where the re-sweep found it."""

    message: InboxMessage
    source: str
    raw: bytes | None = None  # only for an email read from the document store
    unreadable: bool = False  # the document store could not give it; counted as failed


def _in_window(message: InboxMessage, start: datetime, end: datetime) -> bool:
    return message.received_at is not None and start <= message.received_at <= end


def find_emails(
    graph: GraphClient,
    documents: Any,
    history: History,
    start: datetime,
    end: datetime,
) -> Iterator[Found]:
    """Every email of the window: the Inbox, each ARGUS folder, then the document store for
    those the history knows and the mailbox no longer holds. Oldest first per source."""
    seen: set[str] = set()
    since = start - MARGIN
    for message in graph.list_inbox():
        if _in_window(message, since, end) and message.id not in seen:
            seen.add(message.id)
            yield Found(message, INBOX)
    for folder in ARGUS_FOLDERS:
        for message in graph.list_argus_folder(folder, since):
            if _in_window(message, since, end) and message.id not in seen:
                seen.add(message.id)
                yield Found(message, folder)
    for old in sorted(history.emails.values(), key=lambda e: e.id):
        if old.graph_message_id is None or old.graph_message_id in seen:
            continue
        if old.raw_sha256 is None:
            continue  # seen but never stored: nothing to take in again
        try:
            raw = documents.get(old.raw_sha256)
        except Exception:
            # The ID only (NF-03). Counted as failed, so the run ends with exit code 1.
            log.exception("Re-sweep could not read email %s from the document store", old.id)
            seen.add(old.graph_message_id)
            yield Found(InboxMessage(old.graph_message_id, None, None), DOCUMENT_STORE, None, True)
            continue
        parsed = message_from_bytes(raw)
        received: datetime | None = None
        if parsed.get("Date"):
            try:
                received = parsedate_to_datetime(str(parsed["Date"])).astimezone(UTC)
            except (TypeError, ValueError):
                received = None
        seen.add(old.graph_message_id)
        yield Found(
            InboxMessage(old.graph_message_id, parsed.get("Message-ID"), received),
            DOCUMENT_STORE,
            raw,
        )


def _findings(old: OldEmail | None, route: Route | None) -> list[str]:
    if old is None:
        return ["no_history"]
    found = []
    if old.outward:
        found.append("outward")
    if old.route is not None and route is not None and old.route != route.value:
        found.append("sorted_differently")
    return found


def _detail(findings: list[str], old: OldEmail | None, route: Route | None) -> str:
    why = " ".join(
        WHY[f].format(
            steps=", ".join(sorted(old.outward)) if old else "",
            before=old.route if old else "",
            now=route.value if route else "",
        )
        for f in findings
    )
    return DETAIL.format(why=why)


def _current(engine: Engine, record: EmailRecord) -> EmailRecord:
    with engine.connect() as connection:
        found = get_email(connection, record.graph_message_id)
    if found is None:
        raise RuntimeError(f"email record {record.id} is missing")
    return found


def _flag(
    engine: Engine,
    record: EmailRecord,
    findings: list[str],
    old: OldEmail | None,
    route: Route | None,
) -> None:
    facts = {
        "findings": findings,
        "old_email_id": old.id if old else None,
        "outward": sorted(old.outward) if old else [],
    }
    with unit_of_work(engine, RESWEEP_ACTOR) as db:
        case_ids: list[int] = list(
            db.execute(
                text("select id from invoice_case where source_email_id = :id order by id"),
                {"id": record.id},
            ).scalars()
        )
        detail = _detail(findings, old, route)
        targets = [{"case_id": c} for c in case_ids] or [{"email_id": record.id}]
        for target in targets:
            open_exception(db, ExceptionReason.RESTORED_LOST_WINDOW, detail, facts=facts, **target)


def take_in(
    engine: Engine,
    graph: GraphClient,
    archive: EmailArchive,
    sorting: Sorting | None,
    statements: Statements | None,
    history: History,
    found: Found,
    result: ResweepResult,
) -> None:
    """One email of the window, as far as the normal steps go without anything outward."""
    if found.unreadable:
        raise RuntimeError(f"email {found.message.id} is not in the document store")
    record, new = see(engine, found.message, RESWEEP_ACTOR)
    if not new:
        result.already_known += 1
        return
    raw = found.raw if found.raw is not None else graph.get_raw(record.graph_message_id)
    store_raw(engine, archive, record, raw, RESWEEP_ACTOR)
    record = _current(engine, record)
    result.taken_in += 1
    result.from_document_store += found.source == DOCUMENT_STORE
    old = history.by_graph_id(record.graph_message_id) or (
        history.by_sha(record.raw_sha256) if record.raw_sha256 else None
    )
    with unit_of_work(engine, RESWEEP_ACTOR) as db:
        record_event(
            db,
            "restore_resweep_taken_in",
            email_id=record.id,
            details={"source": found.source, "old_email_id": old.id if old else None},
        )
    if sorting is None or not is_live(engine):
        # Shadow mode: the sweep proposes for the Inbox as usual; nothing is classified here.
        result.stored_only += 1
        return
    if statements is not None and found.source == INBOX and record.raw_sha256 is not None:
        with engine.connect() as connection:
            handled = imported_from(connection, record.id)
        if not handled:
            handled = hand_over_from_inbox(
                engine, statements, record.id, statements.documents.get(record.raw_sha256)
            ).handled
        if handled:
            # The sweep moves it into the statement folder afterwards.
            result.statements += 1
            return
    decision = classify(engine, sorting, record, RESWEEP_ACTOR)
    if decision is None:
        return
    result.classified += 1
    with engine.connect() as connection:
        result.cases += connection.execute(
            text("select count(*) from invoice_case where source_email_id = :id"),
            {"id": record.id},
        ).scalar_one()
    findings = _findings(old, decision.route)
    if findings:
        _flag(engine, _current(engine, record), findings, old, decision.route)
        result.flagged += 1
        for finding in findings:
            result.findings[finding] = result.findings.get(finding, 0) + 1


def _open_once(db: Connection, detail: str, facts: dict[str, Any], **target: int) -> bool:
    """Open ``restored_lost_window`` on one record unless one is open already."""
    column, value = next(iter(target.items()))
    already = db.execute(
        text(
            f"select 1 from exception_item where {column} = :id"  # noqa: S608  fixed names
            " and reason::text = 'restored_lost_window' and resolved_at is null"
        ),
        {"id": value},
    ).first()
    if already is not None:
        return False
    open_exception(db, ExceptionReason.RESTORED_LOST_WINDOW, detail, facts=facts, **target)
    return True


def flag_records_in_restore(engine: Engine, history: History, result: ResweepResult) -> None:
    """Every case and bank statement that is in the restored database and that the brought
    back history names with an outward step goes to the exception queue (#117 AC 4 and 5).
    The restored database still shows it as it was at the backup, so after the restart ARGUS
    would do the step again: a new approval request, a new payment run, a new Wise batch
    group. A payment run's step counts for each case of the run, from the history and from
    the database. A closed case does nothing again and is left as it is."""
    case_steps = {c: set(k) for c, k in history.case_outward.items()}
    with engine.connect() as connection:
        for run_id, kinds in history.run_outward.items():
            cases = set(history.run_cases.get(run_id, ()))
            cases |= set(
                connection.execute(
                    text("select case_id from payment_run_item where run_id = :run"),
                    {"run": run_id},
                ).scalars()
            )
            for case_id in cases:
                case_steps.setdefault(case_id, set()).update(kinds)
        open_cases: set[int] = set(
            connection.execute(
                text("select id from invoice_case where id = any(:ids) and status <> 'closed'"),
                {"ids": list(case_steps)},
            ).scalars()
        )
        statements: set[int] = set(
            connection.execute(
                text("select id from bank_statement where id = any(:ids)"),
                {"ids": list(history.statement_outward)},
            ).scalars()
        )
    targets: list[tuple[str, int, set[str], str]] = [
        ("case_id", c, case_steps[c], "case") for c in sorted(open_cases)
    ] + [
        ("statement_id", s, history.statement_outward[s], "bank statement")
        for s in sorted(statements)
    ]
    for column, record_id, kinds, what in targets:
        steps = sorted(kinds)
        facts = {"findings": ["outward_in_restore"], "outward": steps}
        detail = IN_RESTORE_DETAIL.format(what=what, steps=", ".join(steps))
        with unit_of_work(engine, RESWEEP_ACTOR) as db:
            if _open_once(db, detail, facts, **{column: record_id}):
                result.in_restore_flagged += 1


def resweep(
    engine: Engine,
    graph: GraphClient,
    archive: EmailArchive,
    documents: Any,
    start: datetime,
    end: datetime,
    sorting: Sorting | None = None,
    statements: Statements | None = None,
) -> ResweepResult:
    """Take in every email of the window ``start`` to ``end`` again. Holds the sweep lock, so
    no sweep runs meanwhile. An email that fails is counted and taken in by a second run."""
    if start.tzinfo is None or end.tzinfo is None or end < start:
        raise ResweepRefused("give the window with its zone, the end after the start")
    if statements is not None:
        # No notice goes out from here; the daily statement job sends it (#166).
        statements = replace(statements, notifier=None)
    with sweep_lock(engine) as got:
        if not got:
            raise ResweepRefused("a sweep is running: stop ARGUS before the re-sweep")
        with engine.connect() as connection:
            history = load_history(connection)
        result = ResweepResult(unseen_from=history.newest_copied_at, unseen_to=end)
        for found in find_emails(graph, documents, history, start, end):
            result.listed += 1
            try:
                take_in(engine, graph, archive, sorting, statements, history, found, result)
            except Exception:
                # The ID only: no sender, subject or content in the log (NF-03).
                log.exception("Re-sweep failed on email %s, a second run retries", found.message.id)
                result.failed += 1
        try:
            flag_records_in_restore(engine, history, result)
        except Exception:
            log.exception("Re-sweep could not flag the records in the restore, a run retries")
            result.failed += 1
        return result


def _time(value: str) -> datetime:
    when = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if when.tzinfo is None:
        raise ValueError("give the time with its zone, for example 2026-12-16T21:30:00Z")
    return when


def main(argv: Sequence[str] | None = None, environ: Mapping[str, str] | None = None) -> int:
    """``python -m argus.intake resweep --from <time> --to <time>``. Exit code 0 when every
    email of the window is taken in, 1 otherwise. Ends with ``argus-job ok resweep`` or
    ``argus-job failed resweep``."""
    from argus.intake.jobs import RESWEEP_CALLS, services_from_env

    parser = argparse.ArgumentParser(
        prog="python -m argus.intake resweep",
        description="Take in the emails of the lost window again after a database restore.",
    )
    parser.add_argument("--from", dest="start", required=True, help="start of the lost window")
    parser.add_argument("--to", dest="end", required=True, help="end of the lost window")
    args = parser.parse_args(argv)
    use_safe_logging()
    logging.getLogger("httpx").setLevel(logging.WARNING)
    environ = os.environ if environ is None else environ
    ok = False
    try:
        start, end = _time(args.start), _time(args.end)
        services = services_from_env(environ, calls=RESWEEP_CALLS)
        try:
            result = resweep(
                services.engine,
                services.graph,
                services.archive,
                services.sorting.documents,
                start,
                end,
                services.sorting,
                services.statements,
            )
        finally:
            services.close()
        for line in result.lines():
            print(line)
        ok = result.failed == 0
    except (ResweepRefused, ValueError) as error:
        print(f"re-sweep: REFUSED: {error}")
    except Exception:
        log.exception("The re-sweep could not finish")
    log_outcome(log, JOB, ok)
    return 0 if ok else 1


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
