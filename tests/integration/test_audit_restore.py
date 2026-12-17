"""Bringing audit events back from the nightly copies after a database restore (#116, ADR 0011).

Like ``test_backup_restore.py``, these tests take a backup of the test database with
``pg_dump``, write more events after it, copy the log as the nightly job does (#83) and restore
the backup into a new database with ``pg_restore``. The restore is then behind the copies, as
after a real loss, and ``python -m argus.audit restore-events`` brings the events back.

``pg_dump`` and ``pg_restore`` of the server's major version must be on the PATH (CI wraps them
from the ``postgres:16`` image).
"""

import subprocess
import uuid
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pytest
from sqlalchemy import Engine, create_engine, make_url, text
from sqlalchemy.exc import DBAPIError

from argus.audit.copies import (
    AuditCopy,
    CopyHeader,
    MemoryCopyStore,
    decode,
    dumps_exact,
    encode,
)
from argus.audit.nightly import check_copies, snapshot, write_copy
from argus.audit.restore import RestoreRefused, main, read_copies, restore_events
from argus.cases.model import Actor
from argus.cases.store import CaseRuleBroken, record_event, unit_of_work
from argus.working_days import berlin_date
from tests.integration.test_backup_restore import libpq_url, restore_check, server_major, tool

JOB = Actor.system("restore-events-test")
TODAY = berlin_date(datetime.now(UTC))
NIGHT_1 = TODAY - timedelta(days=2)
NIGHT_2 = TODAY - timedelta(days=1)
BY = "arita-test"


def add_events(engine: Engine, count: int) -> None:
    with unit_of_work(engine, JOB) as db:
        for n in range(1, count + 1):
            record_event(db, "restore_events_test", details={"step": n, "amount": "12.50"})


def add_exact_numbers(engine: Engine) -> None:
    """An event whose details hold numbers a float would change, as the database triggers
    write them (a Wise rate, for example). The copy must keep them exactly, or the hash
    cannot match after the restore."""
    with engine.begin() as connection:
        connection.execute(text("set local argus.actor = 'system:restore-events-test'"))
        connection.execute(
            text(
                "insert into audit_event (event_type, details) values ('restore_events_test',"
                ' \'{"rate": 1.0850, "tiny": 0.0000001, "big": 12345678901234567890.12}\'::jsonb)'
            )
        )


def last_seq(engine: Engine) -> int:
    with engine.connect() as connection:
        value: int = connection.execute(
            text("select coalesce(max(chain_seq), 0) from audit_event")
        ).scalar_one()
    return value


def copy_night(engine: Engine, store: MemoryCopyStore, night: date) -> None:
    with snapshot(engine) as connection:
        write_copy(connection, store, night, today=TODAY)


def copies_of(store: MemoryCopyStore) -> list[AuditCopy]:
    return [decode(name, store.read(name)) for name in sorted(store.names())]


@dataclass
class Lost:
    """A restored database that is behind the nightly copies by ``lost`` events."""

    url: str
    store: MemoryCopyStore
    backup_last: int
    copied_last: int

    @property
    def copies(self) -> list[AuditCopy]:
        return copies_of(self.store)

    def owner(self) -> Engine:
        return create_engine(self.url)

    def app(self) -> Engine:
        return create_engine(self.url, connect_args={"options": "-c role=argus_app"})


@pytest.fixture
def lost(owner: Engine, app: Engine, database_url: str, tmp_path: Path) -> Iterator[Lost]:
    """Backup, then three events, then the nightly copies, then the restore of the backup."""
    add_events(app, 2)
    store = MemoryCopyStore()
    copy_night(owner, store, NIGHT_1)  # every event up to the backup, and the backup itself
    backup_last = last_seq(owner)
    major = server_major(owner)
    dump = tmp_path / "argus.dump"
    with dump.open("wb") as out:
        subprocess.run(  # noqa: S603  the PostgreSQL tools with the test database's own URL
            [tool("pg_dump", major), "--format=custom", libpq_url(database_url)],
            check=True,
            stdout=out,
        )
    add_events(app, 2)  # written after the backup: the restore loses them
    add_exact_numbers(app)
    copy_night(owner, store, NIGHT_2)
    copied_last = last_seq(owner)
    name = f"argus_lost_{uuid.uuid4().hex[:8]}_test"
    with owner.connect().execution_options(isolation_level="AUTOCOMMIT") as connection:
        connection.execute(text(f'create database "{name}"'))
    try:
        with dump.open("rb") as source:
            subprocess.run(  # noqa: S603  the PostgreSQL tools with the test database's own URL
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
        yield Lost(url, store, backup_last, copied_last)
    finally:
        with owner.connect().execution_options(isolation_level="AUTOCOMMIT") as connection:
            connection.execute(text(f'drop database if exists "{name}" with (force)'))


STOPPED = datetime.now(UTC) + timedelta(minutes=5)


def lost_copies_folder(lost: Lost, folder: Path, *, only_first: bool = False) -> Path:
    """The copies as files, as the runbook downloads them."""
    folder.mkdir()
    names = sorted(lost.store.names())
    for name in names[:1] if only_first else names:
        (folder / name.removeprefix("audit-log/")).write_bytes(lost.store.read(name))
    return folder


@pytest.mark.req("NF-01", "NF-05")
def test_lost_events_come_back_and_the_chain_matches_the_copies(lost: Lost) -> None:
    engine = lost.owner()
    try:
        assert last_seq(engine) == lost.backup_last < lost.copied_last
        result = restore_events(engine, lost.copies, run_by=BY, stopped_at=STOPPED)
        assert result.ok
        assert result.written == lost.copied_last - lost.backup_last == 3
        assert result.plan.files == [f"audit-log/{NIGHT_2.isoformat()}.jsonl"]
        assert result.own_event_seq == lost.copied_last + 1

        with engine.connect() as connection:
            assert connection.execute(text("select * from audit_verify()")).first() is None
            own = (
                connection.execute(
                    text(
                        "select event_type, actor_type, actor, details from audit_event"
                        " where chain_seq = :seq"
                    ),
                    {"seq": result.own_event_seq},
                )
                .mappings()
                .one()
            )
        assert (own["event_type"], own["actor_type"], own["actor"]) == (
            "audit_events_restored",
            "user",
            BY,
        )
        details = own["details"]
        assert details["copy_files"] == result.plan.files
        assert (details["first_seq"], details["last_seq"], details["event_count"]) == (
            lost.backup_last + 1,
            lost.copied_last,
            3,
        )
        assert details["restored_up_to"] == lost.backup_last
        # New records never get an ID that a brought back event names (#117).
        assert result.next_ids is not None
        with engine.connect() as connection:
            highest_named: int = connection.execute(
                text("select coalesce(max(email_id), 0) from audit_event")
            ).scalar_one()
            reserved = connection.execute(
                text(
                    "select actor, details from audit_event where event_type ="
                    " 'audit_ids_reserved' order by chain_seq desc limit 1"
                )
            ).one()
        assert result.next_ids["mailbox_email"] == highest_named + 1
        assert reserved[0] == BY
        assert reserved[1]["next_ids"] == result.next_ids

        # The restore check finds nothing newer than the restore any more, and the nightly
        # check finds nothing missing or changed.
        report = restore_check.check_restore(engine, lost.copies)
        assert report.ok, report.problems
        assert report.copy_events_after_backup == 0
        with snapshot(engine) as connection:
            nightly = check_copies(connection, lost.store, NIGHT_2)
        assert nightly.ok, nightly.findings
    finally:
        engine.dispose()

    # ARGUS can run again: a normal write gets the next chain number and a new ID.
    app = lost.app()
    try:
        add_events(app, 1)
        # Own event, then the reservation of the lost IDs, then the new one.
        assert last_seq(app) == lost.copied_last + 3
        with app.connect() as connection:
            assert connection.execute(text("select * from audit_verify()")).first() is None
    finally:
        app.dispose()


def _snapshot_count(engine: Engine) -> int:
    with engine.connect() as connection:
        value: int = connection.execute(text("select count(*) from audit_event")).scalar_one()
    return value


@pytest.mark.req("NF-01")
def test_a_copy_that_does_not_continue_the_restored_chain_is_refused(lost: Lost) -> None:
    second = lost.copies[-1]
    # A copy that starts right after the restore, but points to another event before it.
    forged = [dict(event) for event in second.events if event["chain_seq"] > lost.backup_last]
    forged[0]["prev_hash"] = "ab" * 32
    header = CopyHeader(
        night=second.header.night,
        first_seq=lost.backup_last + 1,
        last_seq=lost.copied_last,
        event_count=len(forged),
        prev_hash="ab" * 32,
    )
    copy = decode(second.name, encode(header, forged))
    engine = lost.owner()
    try:
        before = _snapshot_count(engine)
        with pytest.raises(RestoreRefused, match=rf"event {lost.backup_last + 1} in the copies"):
            restore_events(engine, [copy], run_by=BY, stopped_at=STOPPED)
        assert _snapshot_count(engine) == before
    finally:
        engine.dispose()


@pytest.mark.req("NF-01")
def test_the_database_itself_refuses_an_event_that_does_not_match_its_hash(lost: Lost) -> None:
    """The database function checks every event again, so even a caller that skips the checks
    of the command cannot bring back a changed event."""
    events = [e for e in lost.copies[-1].events if e["chain_seq"] > lost.backup_last]
    events[1] = {**events[1], "details": {"step": 99}}
    engine = lost.owner()
    try:
        before = _snapshot_count(engine)
        with engine.begin() as connection, pytest.raises(DBAPIError, match="its own hash"):
            connection.execute(
                text(
                    "select audit_restore_events(cast(:events as jsonb), array['x.jsonl'],"
                    " 'tester', now())"
                ),
                {"events": "[" + ", ".join(dumps_exact(e) for e in events) + "]"},
            )
        assert _snapshot_count(engine) == before
        with engine.connect() as connection:
            enabled: bool = connection.execute(
                text(
                    "select bool_and(tgenabled = 'O') from pg_trigger"
                    " where tgrelid = 'audit_event'::regclass and not tgisinternal"
                )
            ).scalar_one()
        assert enabled
    finally:
        engine.dispose()


@pytest.mark.req("NF-01")
def test_the_database_itself_refuses_an_event_that_does_not_point_to_the_one_before(
    lost: Lost,
) -> None:
    events = [e for e in lost.copies[-1].events if e["chain_seq"] > lost.backup_last]
    events[0] = {**events[0], "prev_hash": "ab" * 32}
    engine = lost.owner()
    try:
        with (
            engine.begin() as connection,
            pytest.raises(DBAPIError, match=rf"event {lost.backup_last + 1} does not point"),
        ):
            connection.execute(
                text(
                    "select audit_restore_events(cast(:events as jsonb), array['x.jsonl'],"
                    " 'tester', now())"
                ),
                {"events": "[" + ", ".join(dumps_exact(e) for e in events) + "]"},
            )
    finally:
        engine.dispose()


@pytest.mark.req("NF-01")
def test_it_refuses_when_argus_wrote_to_the_restored_database_first(lost: Lost) -> None:
    app = lost.app()
    try:
        add_events(app, 1)  # ARGUS was started again before the restore of the events
    finally:
        app.dispose()
    engine = lost.owner()
    try:
        before = _snapshot_count(engine)
        with pytest.raises(RestoreRefused, match=r"ARGUS wrote to the restored database"):
            restore_events(engine, lost.copies, run_by=BY, stopped_at=STOPPED)
        assert _snapshot_count(engine) == before
    finally:
        engine.dispose()


def database_now(engine: Engine) -> datetime:
    with engine.connect() as connection:
        now: datetime = connection.execute(text("select clock_timestamp()")).scalar_one()
    return now


@pytest.mark.req("NF-01")
def test_a_restore_newer_than_every_copy_has_nothing_to_bring_back(
    lost: Lost,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """After a point in time restore the database holds events the nightly copy has not taken
    yet, all from before the old database stopped. Nothing to bring back, but the lost window
    is still printed for #117 (review of PR 243)."""
    folder = lost_copies_folder(lost, tmp_path / "copies", only_first=True)
    app = lost.app()
    try:
        add_events(app, 2)  # written before the old database stopped, not copied yet
    finally:
        app.dispose()
    engine = lost.owner()
    try:
        before = last_seq(engine)
        result = restore_events(engine, lost.copies[:1], run_by=BY, stopped_at=STOPPED)
        assert result.ok and result.written == 0 and result.own_event_seq is None
        assert result.plan.newer_than_copies == 2
        assert last_seq(engine) == before
    finally:
        engine.dispose()

    monkeypatch.setenv("ARGUS_DATABASE_URL", lost.url)
    args = ["--audit-copy", str(folder), "--stopped-at", STOPPED.isoformat(), "--by", BY]
    assert main(args) == 0
    out = capsys.readouterr().out
    first = lost.backup_last + 1
    assert (
        f"brought back: nothing, the restore is newer than every copy (events {first} to "
        f"{first + 1} are in the restore but in no copy yet)"
    ) in out
    assert "lost window: " in out
    assert "restore of audit events: done" in out


@pytest.mark.req("NF-01")
def test_events_written_after_the_old_database_stopped_are_refused(lost: Lost) -> None:
    engine = lost.owner()
    app = lost.app()
    try:
        add_events(app, 1)  # before the stop
        stopped = database_now(engine)
        add_events(app, 1)  # after the stop: ARGUS ran on the restored database
        before = _snapshot_count(engine)
        with pytest.raises(RestoreRefused, match=rf"events from {lost.backup_last + 2} on"):
            restore_events(engine, lost.copies[:1], run_by=BY, stopped_at=stopped)
        assert _snapshot_count(engine) == before
    finally:
        app.dispose()
        engine.dispose()


@pytest.mark.req("NF-01", "NF-04")
def test_argus_app_cannot_bring_back_events(lost: Lost) -> None:
    app = lost.app()
    try:
        before = _snapshot_count(app)
        with pytest.raises(RestoreRefused, match=r"not as argus_app"):
            restore_events(app, lost.copies, run_by=BY, stopped_at=STOPPED)
        with app.begin() as connection, pytest.raises(DBAPIError, match="permission denied"):
            connection.execute(
                text("select audit_restore_events('[]'::jsonb, array['x'], 'x', now())")
            )
        # Nor can it fake the event of a restore.
        with (
            pytest.raises(CaseRuleBroken, match="only by the restore of audit events"),
            unit_of_work(app, JOB) as db,
        ):
            record_event(db, "audit_events_restored", details={})
        assert _snapshot_count(app) == before
    finally:
        app.dispose()


@pytest.mark.req("NF-01")
def test_nothing_to_bring_back_when_the_restore_holds_every_copied_event(lost: Lost) -> None:
    engine = lost.owner()
    try:
        result = restore_events(engine, lost.copies[:1], run_by=BY, stopped_at=STOPPED)
        assert result.ok and result.written == 0 and result.own_event_seq is None
        assert last_seq(engine) == lost.backup_last
    finally:
        engine.dispose()


@pytest.mark.req("NF-01")
def test_a_stop_time_before_the_newest_copied_event_is_refused(lost: Lost) -> None:
    engine = lost.owner()
    try:
        with pytest.raises(RestoreRefused, match="cannot have stopped"):
            restore_events(
                engine, lost.copies, run_by=BY, stopped_at=datetime(2020, 1, 1, tzinfo=UTC)
            )
    finally:
        engine.dispose()


@pytest.mark.req("NF-01", "NF-03")
def test_the_command_prints_the_lost_window_and_no_event_content(
    lost: Lost,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    folder = tmp_path / "copies"
    folder.mkdir()
    for name in lost.store.names():
        (folder / name.removeprefix("audit-log/")).write_bytes(lost.store.read(name))
    assert len(read_copies([folder])) == 2
    monkeypatch.setenv("ARGUS_DATABASE_URL", lost.url)
    stopped = STOPPED.isoformat()
    args = ["--audit-copy", str(folder), "--stopped-at", stopped, "--by", BY]

    assert main([*args, "--dry-run"]) == 0
    out = capsys.readouterr().out
    first, last = lost.backup_last + 1, lost.copied_last
    assert f"would bring back: events {first} to {last} (3)" in out
    assert "dry run, nothing written" in out
    engine = lost.owner()
    try:
        assert last_seq(engine) == lost.backup_last
    finally:
        engine.dispose()

    assert main(args) == 0
    out = capsys.readouterr().out
    assert f"restored database: last chain number {lost.backup_last} at " in out
    assert f"brought back: events {first} to {last} (3) from audit-log/{NIGHT_2}.jsonl" in out
    assert f"own event: chain number {last + 1} (audit_events_restored)" in out
    assert "hash chain: whole" in out
    assert "lost window: " in out and "no copy at all: " in out
    assert "IDs of lost records reserved, next free: " in out
    assert "restore of audit events: done" in out
    # Only numbers, times, hashes and file names: no event content (NF-03).
    assert "restore_events_test" not in out and "step" not in out and "12.50" not in out

    # Run again: the restore now holds every copied event, nothing more comes back.
    assert main(args) == 1
    assert f"already brought back (event {last + 1} records it)" in capsys.readouterr().out


@pytest.mark.req("NF-01")
def test_the_command_needs_a_time_with_its_zone(capsys: pytest.CaptureFixture[str]) -> None:
    code = main(["--audit-copy", "x.jsonl", "--stopped-at", "2026-12-16T21:30", "--by", BY])
    assert code == 1
    assert "with its zone" in capsys.readouterr().out
