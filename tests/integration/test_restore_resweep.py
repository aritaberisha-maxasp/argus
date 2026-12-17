"""Taking in the emails of the lost window again after a database restore (#117, ADR 0011).

Each test plays a real loss: a ``pg_dump`` backup of the test database, then the sweep takes
in emails, files them and forwards a reminder (all after the backup), the nightly copy takes
the audit log, and the backup is restored into a new database with ``pg_restore``. Then
``restore-events`` (#116) brings the history back and the re-sweep takes the emails in again
from the fake Graph and the document store, against the restored database.

Covers NF-01 and NF-05. ``pg_dump`` and ``pg_restore`` of the server's major version must be on
the PATH, as for ``test_backup_restore.py``.
"""

import json
import subprocess
import uuid
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI
from sqlalchemy import Engine, create_engine, make_url, text

from argus.audit.copies import MemoryCopyStore, decode
from argus.audit.nightly import snapshot, write_copy
from argus.audit.restore import restore_events
from argus.cases.model import Actor, CaseKind, CaseStatus
from argus.cases.store import CaseRuleBroken, create_case, get_case, unit_of_work
from argus.documents.store import MemoryDocumentStore
from argus.intake.email_text import EmailReader
from argus.intake.graph import GraphClient
from argus.intake.invoices import Invoicing
from argus.intake.jobs import RESWEEP_CALLS
from argus.intake.mode import IntakeMode
from argus.intake.records import EmailStep, get_email
from argus.intake.resweep import (
    DOCUMENT_STORE,
    RESWEEP_ACTOR,
    ResweepRefused,
    resweep,
)
from argus.intake.sweep import DocumentArchive, Sorting, sweep
from argus.sorting import RecordedModel
from argus.working_days import berlin_date
from standins.graph.app import MAILBOX, Mailbox
from tests.acceptance.intake import FixtureDocumentReader
from tests.integration.conftest import migrate, set_mode
from tests.integration.test_backup_restore import libpq_url, server_major, tool
from tests.integration.test_reminder_forward import (
    FORWARD_TO,
    fake_graph_with,
    fixture_path,
    graph_for,
)
from tests.unit.intake.graph_helpers import BASE_URL, StaticTokens, standin_transport
from tests.unit.sorting_helpers import MODEL_ANSWERS, OWN_VAT_IDS, fixture_config

INVOICE, REMINDER, OTHER, LATE = "E01", "E25", "E32", "E02"
BY = "arita-test"
START = datetime(2020, 1, 1, tzinfo=UTC)  # the fixture emails carry old dates


def sorting_for(documents: MemoryDocumentStore, graph: GraphClient | None, model: Any) -> Sorting:
    return Sorting(
        documents=documents,
        model=model,
        config=fixture_config(),
        read=EmailReader(FixtureDocumentReader()),
        reminders=graph,
        invoicing=Invoicing(FixtureDocumentReader(), OWN_VAT_IDS),
    )


def resweep_graph(fake: FastAPI) -> GraphClient:
    """The re-sweep's client: it may list the Inbox and the ARGUS folders and read emails."""
    return GraphClient(
        StaticTokens(),
        MAILBOX,
        BASE_URL,
        transport=standin_transport(fake),
        sleep=lambda _: None,
        calls=RESWEEP_CALLS,
    )


def mailbox_of(fake: FastAPI) -> Mailbox:
    box: Mailbox = fake.state.mailbox
    return box


def message_id_of(fake: FastAPI, email: str) -> str:
    raw = fixture_path(email).read_bytes()
    return next(i for i, m in mailbox_of(fake).messages.items() if m.raw == raw)


@dataclass
class Loss:
    url: str
    fake: FastAPI
    documents: MemoryDocumentStore
    copies: MemoryCopyStore
    case_in_backup: int | None = None

    def app(self) -> Engine:
        return create_engine(self.url, connect_args={"options": "-c role=argus_app"})

    def owner(self) -> Engine:
        return create_engine(self.url)


def _create(owner: Engine, name: str) -> None:
    with owner.connect().execution_options(isolation_level="AUTOCOMMIT") as connection:
        connection.execute(text(f'create database "{name}"'))


def _drop(owner: Engine, name: str) -> None:
    with owner.connect().execution_options(isolation_level="AUTOCOMMIT") as connection:
        connection.execute(text(f'drop database if exists "{name}" with (force)'))


@pytest.fixture
def loss(
    owner: Engine, database_url: str, tmp_path: Path, request: pytest.FixtureRequest
) -> Iterator[Loss]:
    """A database of its own in live mode, then its backup; then the sweep files an invoice,
    forwards a reminder and puts Other in ARGUS/Removed; the nightly copy; a late invoice
    after it; the restore of the backup into a new database.

    With the parameter ``"case_in_backup"``, an invoice case is in the backup already and is
    booked in DATEV after it, so only the brought back history knows of the booking."""
    case_in_backup: int | None = None
    major = server_major(owner)
    source_name = f"argus_source_{uuid.uuid4().hex[:8]}_test"
    name = f"argus_resweep_{uuid.uuid4().hex[:8]}_test"
    source_url = make_url(database_url).set(database=source_name)
    _create(owner, source_name)
    source_owner = create_engine(source_url)
    source_app = create_engine(source_url, connect_args={"options": "-c role=argus_app"})
    try:
        migrate(source_owner, "head")
        set_mode(source_owner, IntakeMode.LIVE)
        if getattr(request, "param", None) == "case_in_backup":
            with unit_of_work(source_app, Actor.system("test")) as db:
                case_in_backup = create_case(db, CaseKind.INCOMING_INVOICE)
        dump = tmp_path / "argus.dump"
        with dump.open("wb") as out:
            subprocess.run(  # noqa: S603  the PostgreSQL tools with the test database's URL
                [tool("pg_dump", major), "--format=custom", libpq_url(database_url, source_name)],
                check=True,
                stdout=out,
            )
        fake = fake_graph_with(INVOICE, REMINDER, OTHER)
        documents = MemoryDocumentStore()
        graph = graph_for(fake, FORWARD_TO)
        model = RecordedModel.from_file(MODEL_ANSWERS)
        result = sweep(
            source_app, graph, DocumentArchive(documents), sorting_for(documents, graph, model)
        )
        assert (result.filed, result.failed) == (3, 0)
        assert len(mailbox_of(fake).sent) == 1  # the reminder went to Benjamin
        if case_in_backup is not None:
            # DATEV booked it after the backup. Only the database writes this event, so the
            # test writes it as the owner with that guard off for one statement.
            with unit_of_work(source_owner, Actor.system("datev-booking")) as db:
                db.execute(
                    text("alter table audit_event disable trigger audit_datev_booking_events")
                )
                db.execute(
                    text(
                        "insert into audit_event (case_id, event_type, details)"
                        " values (:case, 'booked_in_datev', '{}'::jsonb)"
                    ),
                    {"case": case_in_backup},
                )
                db.execute(
                    text("alter table audit_event enable trigger audit_datev_booking_events")
                )

        copies = MemoryCopyStore()
        today = berlin_date(datetime.now(UTC))
        with snapshot(source_owner) as connection:
            write_copy(connection, copies, today - timedelta(days=1), today=today)
        # A late invoice, after the newest copy: no history of it survives.
        mailbox_of(fake).add(fixture_path(LATE).read_bytes())

        _create(owner, name)
        with dump.open("rb") as source:
            subprocess.run(  # noqa: S603  the PostgreSQL tools with the test database's URL
                [
                    tool("pg_restore", major),
                    "--no-owner",
                    "--exit-on-error",
                    f"--dbname={libpq_url(database_url, name)}",
                ],
                check=True,
                stdin=source,
            )
        url = make_url(database_url).set(database=name).render_as_string(hide_password=False)
        yield Loss(url, fake, documents, copies, case_in_backup)
    finally:
        source_owner.dispose()
        source_app.dispose()
        _drop(owner, source_name)
        _drop(owner, name)


def bring_back(loss: Loss) -> None:
    engine = loss.owner()
    try:
        copies = [decode(n, loss.copies.read(n)) for n in loss.copies.names()]
        stopped = datetime.now(UTC) + timedelta(minutes=5)
        assert restore_events(engine, copies, run_by=BY, stopped_at=stopped).ok
    finally:
        engine.dispose()


def run_resweep(loss: Loss, model: Any | None = None) -> Any:
    engine = loss.app()
    graph = resweep_graph(loss.fake)
    model = model or RecordedModel.from_file(MODEL_ANSWERS)
    try:
        return resweep(
            engine,
            graph,
            DocumentArchive(loss.documents),
            loss.documents,
            START,
            datetime.now(UTC) + timedelta(hours=1),
            sorting_for(loss.documents, None, model),
        )
    finally:
        engine.dispose()


def record_of(engine: Engine, graph_id: str) -> Any:
    with engine.connect() as connection:
        found = get_email(connection, graph_id)
    assert found is not None
    return found


def restored_exceptions(engine: Engine, email_id: int) -> list[dict[str, Any]]:
    with engine.connect() as connection:
        rows = connection.execute(
            text(
                "select x.case_id, x.email_id, x.facts from exception_item x"
                " left join invoice_case c on c.id = x.case_id"
                " where x.reason::text = 'restored_lost_window' and x.resolved_at is null"
                " and (x.email_id = :id or c.source_email_id = :id) order by x.id"
            ),
            {"id": email_id},
        ).mappings()
        return [dict(row) for row in rows]


@pytest.mark.req("NF-01", "NF-05")
def test_every_email_of_the_window_is_taken_in_once_and_nothing_goes_out_again(
    loss: Loss,
) -> None:
    bring_back(loss)
    # Other is gone from the mailbox now: only the document store holds it.
    other_id = message_id_of(loss.fake, OTHER)
    mailbox_of(loss.fake).remove(other_id)
    moves, sent = len(mailbox_of(loss.fake).moves), len(mailbox_of(loss.fake).sent)

    result = run_resweep(loss)

    assert result.failed == 0
    assert result.taken_in == 4
    assert result.from_document_store == 1
    # Nothing moved, forwarded or sent again.
    assert len(mailbox_of(loss.fake).moves) == moves
    assert len(mailbox_of(loss.fake).sent) == sent

    engine = loss.app()
    try:
        invoice = record_of(engine, message_id_of(loss.fake, INVOICE))
        reminder = record_of(engine, message_id_of(loss.fake, REMINDER))
        late = record_of(engine, message_id_of(loss.fake, LATE))
        other = record_of(engine, other_id)
        for record in (invoice, reminder, late, other):
            assert record.step is EmailStep.CLASSIFIED
        with engine.connect() as connection:
            actors: set[str] = set(
                connection.execute(
                    text(
                        "select actor from audit_event where email_id = :id"
                        " and event_type in ('email_seen','email_stored','email_classified')"
                        " and chain_seq > (select max(chain_seq) from audit_event"
                        "                  where event_type = 'audit_ids_reserved')"
                    ),
                    {"id": invoice.id},
                ).scalars()
            )
            sources: dict[int, str] = dict(
                connection.execute(
                    text(
                        "select email_id, details->>'source' from audit_event"
                        " where event_type = 'restore_resweep_taken_in'"
                    )
                ).all()
            )
            invoice_cases: int = connection.execute(
                text("select count(*) from invoice_case where source_email_id = :id"),
                {"id": invoice.id},
            ).scalar_one()
        assert actors == {RESWEEP_ACTOR.name}
        assert sources[invoice.id] == "ARGUS/Incoming invoices"
        assert sources[reminder.id] == "ARGUS/Payment reminders"
        assert sources[late.id] == "Inbox"
        assert sources[other.id] == DOCUMENT_STORE
        assert invoice_cases == 1

        # The invoice was only filed before: nothing went outside ARGUS, so it carries on.
        assert restored_exceptions(engine, invoice.id) == []
        # The reminder was forwarded before the loss: a person checks it.
        [flag] = restored_exceptions(engine, reminder.id)
        assert flag["email_id"] == reminder.id
        assert flag["facts"]["findings"] == ["outward"]
        assert flag["facts"]["outward"] == ["reminder_forwarded"]
        # The late invoice has no history at all: its case waits for a person.
        [late_flag] = restored_exceptions(engine, late.id)
        assert late_flag["case_id"] is not None
        assert late_flag["facts"]["findings"] == ["no_history"]
        assert restored_exceptions(engine, other.id) == []
    finally:
        engine.dispose()

    # A second run changes nothing.
    again = run_resweep(loss)
    assert (again.taken_in, again.already_known, again.failed) == (0, 4, 0)

    # The sweep after the restart picks up none of them again and forwards nothing.
    engine = loss.app()
    try:
        graph = graph_for(loss.fake, FORWARD_TO)
        after = sweep(
            engine,
            graph,
            DocumentArchive(loss.documents),
            sorting_for(loss.documents, graph, RecordedModel.from_file(MODEL_ANSWERS)),
        )
        assert (after.new, after.classified, after.failed) == (0, 0, 0)
        assert len(mailbox_of(loss.fake).sent) == sent
        # Only the late invoice was in the Inbox; the sweep files it as usual.
        assert record_of(engine, message_id_of(loss.fake, LATE)).step is EmailStep.FILED
        assert record_of(engine, message_id_of(loss.fake, INVOICE)).step is EmailStep.CLASSIFIED
    finally:
        engine.dispose()


@pytest.mark.req("NF-01")
def test_a_reminder_waiting_for_a_person_is_never_forwarded(loss: Loss) -> None:
    """Even if it is back in the Inbox, and even if code tried: the database refuses."""
    bring_back(loss)
    reminder_id = message_id_of(loss.fake, REMINDER)
    box = mailbox_of(loss.fake)
    box.location[reminder_id] = next(i for i, f in box.folders.items() if f.name == "Inbox")
    sent = len(box.sent)
    assert run_resweep(loss).failed == 0

    engine = loss.app()
    try:
        reminder = record_of(engine, reminder_id)
        graph = graph_for(loss.fake, FORWARD_TO)
        after = sweep(
            engine,
            graph,
            DocumentArchive(loss.documents),
            sorting_for(loss.documents, graph, RecordedModel.from_file(MODEL_ANSWERS)),
        )
        assert after.failed == 0  # the late invoice is routed; the reminder is not
        assert len(box.sent) == sent
        assert record_of(engine, reminder_id).step is EmailStep.CLASSIFIED
        with (
            pytest.raises(CaseRuleBroken, match="waits for a person"),
            unit_of_work(engine, Actor.system("forward-test")) as db,
        ):
            db.execute(
                text(
                    "insert into reminder_forward (email_id, draft_message_id)"
                    " values (:id, 'AAMkAGDraft0001')"
                ),
                {"id": reminder.id},
            )
    finally:
        engine.dispose()


class ChangedModel:
    """The recorded answers, but the invoice now reads as Other."""

    def __init__(self) -> None:
        answers = json.loads(MODEL_ANSWERS.read_text(encoding="utf-8"))
        key = next(k for k in answers if k.startswith(f"<{INVOICE}."))
        answers[key] = {
            "category": "other",
            "confidence": 0.97,
            "invoices": [],
            "evidence": ["Newsletter"],
        }
        self._model = RecordedModel(answers)

    def propose(self, email: Any) -> Any:
        return self._model.propose(email)


@pytest.mark.req("NF-01", "IN-09")
def test_an_email_sorted_differently_now_waits_for_a_person(loss: Loss) -> None:
    bring_back(loss)
    assert run_resweep(loss, ChangedModel()).failed == 0
    engine = loss.app()
    try:
        invoice = record_of(engine, message_id_of(loss.fake, INVOICE))
        flags = restored_exceptions(engine, invoice.id)
        assert flags, "a changed decision must wait for a person"
        assert all("sorted_differently" in f["facts"]["findings"] for f in flags)
    finally:
        engine.dispose()


@pytest.mark.req("NF-01")
def test_the_resweep_refuses_a_restore_of_events_without_reserved_ids(loss: Loss) -> None:
    engine = loss.owner()
    try:
        with engine.begin() as connection:
            # As if restore-events of an older version had run: the reservation is missing.
            connection.execute(text("set local argus.actor = 'user:tester'"))
            connection.execute(
                text(
                    "insert into audit_event (event_type, details) values"
                    " ('audit_events_restored', '{\"first_seq\": 1, \"last_seq\": 1}')"
                )
            )
    finally:
        engine.dispose()
    with pytest.raises(ResweepRefused, match="not reserved"):
        run_resweep(loss)


@pytest.mark.req("NF-01")
def test_new_records_never_get_the_id_of_a_lost_one(loss: Loss) -> None:
    bring_back(loss)
    run_resweep(loss)
    engine = loss.app()
    try:
        with engine.connect() as connection:
            reserved = connection.execute(
                text(
                    "select chain_seq, details->'next_ids' from audit_event"
                    " where event_type = 'audit_ids_reserved'"
                )
            ).one()
            new_emails: int = connection.execute(
                text("select min(id) from mailbox_email")
            ).scalar_one()
            # Every email event after the reservation names a record that exists now.
            dangling: int = connection.execute(
                text(
                    "select count(*) from audit_event a where a.chain_seq > :seq"
                    " and a.email_id is not null"
                    " and not exists (select 1 from mailbox_email m where m.id = a.email_id)"
                ),
                {"seq": reserved[0]},
            ).scalar_one()
        assert new_emails >= reserved[1]["mailbox_email"]
        assert dangling == 0
    finally:
        engine.dispose()


@pytest.mark.req("NF-01", "NF-05")
@pytest.mark.parametrize("loss", ["case_in_backup"], indirect=True)
def test_a_case_in_the_restore_with_an_outward_step_after_the_backup_is_flagged(
    loss: Loss,
) -> None:
    """The case is in the backup, so the re-sweep takes nothing of it in again; but the
    brought back history shows it was booked in DATEV after the backup (code review must fix
    on PR 249). It goes to the exception queue, and a second run opens nothing more."""
    assert loss.case_in_backup is not None
    bring_back(loss)

    result = run_resweep(loss)

    assert result.failed == 0
    assert result.in_restore_flagged == 1
    engine = loss.app()
    try:
        with engine.connect() as connection:
            rows = connection.execute(
                text(
                    "select facts, detail from exception_item where case_id = :case"
                    " and reason::text = 'restored_lost_window' and resolved_at is null"
                ),
                {"case": loss.case_in_backup},
            ).all()
            assert len(rows) == 1
            assert rows[0].facts == {
                "findings": ["outward_in_restore"],
                "outward": ["booked_in_datev"],
            }
            assert "booked_in_datev" in rows[0].detail
            assert get_case(connection, loss.case_in_backup).status is CaseStatus.EXCEPTION
        assert any("cannot tell what it sent" in line for line in result.lines())

        again = run_resweep(loss)
        assert (again.in_restore_flagged, again.failed) == (0, 0)
    finally:
        engine.dispose()
