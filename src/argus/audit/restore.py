"""Bring lost audit events back from the nightly copies after a database restore (#116).

Covers NF-01 and NF-05, ADR 0011. A restore from a backup (#82) holds the audit log only up
to the moment of that backup. The events written after it are still in the nightly copies
(#83). This command puts them back into the restored database with their original chain
number, time, content, previous hash and hash, so the chain is whole again and matches the
copies before ARGUS starts again::

    python -m argus.audit restore-events --audit-copy <copy file or folder> ... \\
        --stopped-at 2026-12-16T21:30:00+01:00 --by <your name or Entra object ID> [--dry-run]

Run it as the owner of the database (the person doing the restore), with ARGUS stopped. It
uses ``ARGUS_DATABASE_URL``, ``PGUSER`` and ``PGPASSWORD`` like the migrations and
``tools/restore_check.py``. Before it writes anything it checks that the copies continue the
restored chain, and that the database has no event that is not in the copies. The database
function ``audit_restore_events`` (migration 0037) checks the same again and writes one event
of its own, ``audit_events_restored``, in the same transaction.

It prints counts, chain numbers, times, hashes and file names only, never the content of an
event (NF-03), so the output may go into the restore record.
"""

import argparse
import sys
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from sqlalchemy import Connection, Engine, bindparam, text
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.exc import DBAPIError
from sqlalchemy.types import Text

from argus.audit.copies import (
    EVENT_SELECT,
    AuditCopy,
    CopyUnreadable,
    decode,
    dumps_exact,
    event_record,
)
from argus.db import engine_from_env


class RestoreRefused(Exception):
    """The events cannot be brought back. Nothing was written. The message holds chain
    numbers, times and file names only."""


@dataclass(frozen=True)
class RestorePlan:
    """What the restored database holds and what the copies would bring back."""

    restored_last_seq: int
    restored_last_at: datetime | None
    restored_last_hash: str | None
    copies_read: int
    copied_first_seq: int
    copied_last_seq: int
    newest_copied_at: datetime | None
    matched: int
    """Events that are both in the restore and in a copy, with the same hash."""
    events: list[dict[str, Any]] = field(default_factory=list)
    """The copied events newer than the restore, in chain order."""
    files: list[str] = field(default_factory=list)
    """The copy files those events come from."""
    newer_than_copies: int = 0
    """Events in the restore that no copy holds yet, all from before the old database stopped
    (after a point in time restore). Nothing to bring back then."""


@dataclass(frozen=True)
class RestoreResult:
    plan: RestorePlan
    stopped_at: datetime
    written: int
    own_event_seq: int | None
    chain_whole: bool
    copied_events_checked: int
    copied_events_differing: list[int]
    dry_run: bool = False
    next_ids: dict[str, int] | None = None
    """The next free ID of each table whose lost records the brought back events name."""

    @property
    def ok(self) -> bool:
        if self.dry_run:
            # Nothing was written, so the copied events newer than the restore are still missing.
            return self.chain_whole
        return self.chain_whole and not self.copied_events_differing


def read_copies(paths: Sequence[Path]) -> list[AuditCopy]:
    """Read copy files, or every ``*.jsonl`` file of a folder, as the runbook downloads them."""
    files: list[Path] = []
    for path in paths:
        files += sorted(path.glob("*.jsonl")) if path.is_dir() else [path]
    copies: list[AuditCopy] = []
    for path in files:
        try:
            copies.append(decode(f"audit-log/{path.name}", path.read_bytes()))
        except (OSError, CopyUnreadable) as error:
            raise RestoreRefused(f"cannot read {path.name}: {type(error).__name__}") from error
    return copies


def _parse_time(value: str) -> datetime:
    when = datetime.fromisoformat(value)
    if when.tzinfo is None:
        raise ValueError("give the time with its zone, for example 2026-12-16T21:30:00+01:00")
    return when


def _check_copies_follow_each_other(copies: list[AuditCopy]) -> list[AuditCopy]:
    """The copies in chain order, each continuing the one before. Refuses a copy that has a
    gap or a broken link, naming the chain number."""
    ordered = sorted(copies, key=lambda c: (c.header.first_seq, c.header.night))
    previous_last: int | None = None
    previous_hash: object = None
    for copy in ordered:
        header = copy.header
        if previous_last is not None and header.first_seq != previous_last + 1:
            raise RestoreRefused(
                f"{copy.name} starts at event {header.first_seq}, but the copy before it ends "
                f"at event {previous_last}; give every copy from the restore on"
            )
        if previous_hash is not None and header.prev_hash != previous_hash:
            raise RestoreRefused(
                f"{copy.name} does not continue the chain of the copy before it "
                f"(event {header.first_seq})"
            )
        seqs = [event.get("chain_seq") for event in copy.events]
        if seqs != list(range(header.first_seq, header.last_seq + 1)) or (
            header.event_count != len(seqs)
        ):
            raise RestoreRefused(
                f"{copy.name} does not hold exactly events {header.first_seq} to "
                f"{header.last_seq} in order"
            )
        link: object = header.prev_hash
        for event in copy.events:
            if event.get("prev_hash") != link:
                raise RestoreRefused(
                    f"in {copy.name}, event {event.get('chain_seq')} does not point to the "
                    "hash of the event before it"
                )
            link = event.get("hash")
        previous_last = header.last_seq
        previous_hash = link
    return ordered


def _time(value: object) -> datetime | None:
    if isinstance(value, datetime):
        return value
    if isinstance(value, str):
        return datetime.fromisoformat(value)
    return None


def plan_restore(
    connection: Connection, copies: Sequence[AuditCopy], stopped_at: datetime
) -> RestorePlan:
    """Check the copies against the restored database and work out what to bring back.
    Reads only. Raises :class:`RestoreRefused` when anything does not fit."""
    if not copies:
        raise RestoreRefused("no nightly copy given")
    acting_owner: bool = connection.execute(text("select audit_owner_acting()")).scalar_one()
    if not acting_owner:
        role: str = connection.execute(text("select current_user")).scalar_one()
        raise RestoreRefused(
            f"run this as the owner of the database, not as {role}: "
            "only the person doing the restore may bring back audit events"
        )
    row = connection.execute(
        text(
            "select count(*), coalesce(max(chain_seq), 0),"
            " (select occurred_at from audit_event order by chain_seq desc limit 1),"
            " (select encode(hash, 'hex') from audit_event order by chain_seq desc limit 1)"
            " from audit_event"
        )
    ).one()
    held: int = row[0]
    last_seq: int = row[1]
    last_at: datetime | None = row[2]
    last_hash: str | None = row[3]
    if held != last_seq:
        raise RestoreRefused(
            f"the restored audit log has gaps ({held} events, last chain number {last_seq})"
        )
    broken = connection.execute(text("select broken_at from audit_verify()")).scalar()
    if broken is not None:
        raise RestoreRefused(f"the restored hash chain breaks at event {broken}")

    ordered = _check_copies_follow_each_other(list(copies))
    copied = {event["chain_seq"]: event for copy in ordered for event in copy.events}
    first_copied = ordered[0].header.first_seq
    last_copied = ordered[-1].header.last_seq

    newer_than_copies = 0
    if last_seq > last_copied:
        # Events in the restore that no copy holds yet. After a point in time restore that is
        # normal: the copies run at night, the restore point is later (review of PR 243).
        # Events written after the old database stopped, or a restore of events before, mean
        # the restored database was used: refused.
        already = connection.execute(
            text(
                "select min(chain_seq) from audit_event where chain_seq > :last"
                " and event_type = 'audit_events_restored'"
            ),
            {"last": last_copied},
        ).scalar()
        if already is not None:
            raise RestoreRefused(
                f"the copied events were already brought back (event {already} records it), "
                "nothing to do"
            )
        after_stop = connection.execute(
            text(
                "select min(chain_seq) from audit_event"
                " where chain_seq > :last and occurred_at > :stopped"
            ),
            {"last": last_copied, "stopped": stopped_at},
        ).scalar()
        if after_stop is not None:
            raise RestoreRefused(
                f"the database has events from {after_stop} on that were written after the old "
                f"database stopped ({_utc(stopped_at)}) and are not in the copies: ARGUS was "
                "started again on the restored database. Nothing was written"
            )
        newer_than_copies = last_seq - last_copied

    # Every event that is both in the restore and in a copy must be the same event.
    overlap_last = min(last_seq, last_copied)
    matched = 0
    if first_copied <= overlap_last:
        rows = connection.execute(
            text(
                f"select {EVENT_SELECT} from audit_event"  # noqa: S608 (fixed column list)
                " where chain_seq between :first and :last order by chain_seq"
            ),
            {"first": first_copied, "last": overlap_last},
        ).mappings()
        for found in rows:
            stored = event_record(found)
            seq = stored["chain_seq"]
            if stored == copied[seq]:
                matched += 1
                continue
            if stored["prev_hash"] == copied[seq]["prev_hash"]:
                raise RestoreRefused(
                    f"the database has its own event {seq}, which is not the event {seq} of "
                    "the copies: ARGUS wrote to the restored database before this ran. "
                    "Nothing was written"
                )
            raise RestoreRefused(
                f"event {seq} in the database differs from the copies: the copies do not "
                "continue the restored chain. Nothing was written"
            )

    newest_copied_at = _time(copied[last_copied]["occurred_at"]) if last_copied in copied else None
    events = [copied[seq] for seq in range(last_seq + 1, last_copied + 1)]
    if events:
        if first_copied > last_seq + 1:
            raise RestoreRefused(
                f"no copy holds event {last_seq + 1}: the copies start at event {first_copied}"
            )
        if events[0]["prev_hash"] != (last_hash or "00"):
            raise RestoreRefused(
                f"event {last_seq + 1} in the copies does not point to the hash of event "
                f"{last_seq}, the last one in the restore. Nothing was written"
            )
    files = [copy.name for copy in ordered if copy.events and copy.header.last_seq > last_seq]
    return RestorePlan(
        restored_last_seq=last_seq,
        restored_last_at=last_at,
        restored_last_hash=last_hash,
        copies_read=len(ordered),
        copied_first_seq=first_copied,
        copied_last_seq=last_copied,
        newest_copied_at=newest_copied_at,
        matched=matched,
        events=events,
        files=files,
        newer_than_copies=newer_than_copies,
    )


def _database_message(error: DBAPIError) -> str:
    """The database's own short message, without the statement or its values (NF-03)."""
    diag = getattr(error.orig, "diag", None)
    primary = getattr(diag, "message_primary", None)
    return str(primary) if primary else type(error.orig).__name__


def _verify(connection: Connection, copies: Sequence[AuditCopy]) -> tuple[bool, int, list[int]]:
    """The chain is whole, has no gap, and every copied event is in the database as copied."""
    broken = connection.execute(text("select broken_at from audit_verify()")).scalar()
    counts = connection.execute(
        text("select count(*), coalesce(max(chain_seq), 0) from audit_event")
    ).one()
    held: int = counts[0]
    last: int = counts[1]
    copied = {event["chain_seq"]: event for copy in copies for event in copy.events}
    differing: list[int] = []
    if copied:
        rows = connection.execute(
            text(
                f"select {EVENT_SELECT} from audit_event"  # noqa: S608 (fixed column list)
                " where chain_seq between :first and :last"
            ),
            {"first": min(copied), "last": max(copied)},
        ).mappings()
        stored = {row["chain_seq"]: event_record(row) for row in rows}
        differing = sorted(seq for seq, event in copied.items() if stored.get(seq) != event)
    return broken is None and held == last, len(copied), differing


def restore_events(
    engine: Engine,
    copies: Sequence[AuditCopy],
    *,
    run_by: str,
    stopped_at: datetime,
    dry_run: bool = False,
) -> RestoreResult:
    """Bring back the copied events newer than the restore, in one transaction, and check the
    result. Raises :class:`RestoreRefused`, with nothing written, when anything does not fit."""
    if stopped_at.tzinfo is None:
        raise RestoreRefused("give the time the old database stopped with its zone")
    if not run_by or any(ch.isspace() for ch in run_by):
        raise RestoreRefused("say who runs the restore, as one word with no spaces")
    own_event: int | None = None
    reserved: dict[str, int] | None = None
    try:
        with engine.begin() as connection:
            plan = plan_restore(connection, copies, stopped_at)
            for when, what in (
                (plan.newest_copied_at, "the newest copied event"),
                (plan.restored_last_at, "the last event in the restore"),
            ):
                if when is not None and stopped_at < when:
                    raise RestoreRefused(
                        f"the old database cannot have stopped at {_utc(stopped_at)}, before "
                        f"{what} at {_utc(when)}"
                    )
            if plan.events and not dry_run:
                statement = text(
                    "select audit_restore_events(cast(:events as jsonb), :files, :by, :stopped)"
                ).bindparams(bindparam("files", type_=ARRAY(Text)))
                connection.execute(
                    statement,
                    {
                        # Exactly as copied: the database parses it and checks every hash.
                        "events": "[" + ", ".join(dumps_exact(e) for e in plan.events) + "]",
                        "files": plan.files,
                        "by": run_by,
                        "stopped": stopped_at,
                    },
                )
                own_event = connection.execute(
                    text(
                        "select max(chain_seq) from audit_event"
                        " where event_type = 'audit_events_restored'"
                    )
                ).scalar_one()
                # The brought back events name lost records by ID. New records must never get
                # one of those IDs, or a trail would show another record's history (#117).
                reserved = connection.execute(
                    text("select audit_restore_reserve_ids(:by)"), {"by": run_by}
                ).scalar_one()
    except DBAPIError as error:
        raise RestoreRefused(f"the database refused: {_database_message(error)}") from error
    with engine.connect() as connection:
        whole, checked, differing = _verify(connection, copies)
        connection.rollback()
    return RestoreResult(
        plan=plan,
        stopped_at=stopped_at,
        written=0 if dry_run else len(plan.events),
        own_event_seq=own_event,
        next_ids=reserved,
        chain_whole=whole,
        copied_events_checked=checked,
        copied_events_differing=differing,
        dry_run=dry_run,
    )


def _utc(when: datetime) -> str:
    return when.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _span(first: int, last: int) -> str:
    return f"event {first}" if first == last else f"events {first} to {last}"


def report_lines(result: RestoreResult, *, dry_run: bool = False) -> list[str]:
    plan = result.plan
    lines = [
        f"restored database: last chain number {plan.restored_last_seq}"
        + (f" at {_utc(plan.restored_last_at)}" if plan.restored_last_at else "")
        + f", hash {plan.restored_last_hash or 'none'}",
        f"nightly copies: {plan.copies_read} read, events {plan.copied_first_seq} to "
        f"{plan.copied_last_seq}, {plan.matched} events match the restore",
    ]
    if plan.events:
        first, last = plan.events[0]["chain_seq"], plan.events[-1]["chain_seq"]
        verb = "would bring back" if dry_run else "brought back"
        lines.append(
            f"{verb}: {_span(first, last)} ({len(plan.events)}) from " + ", ".join(plan.files)
        )
    elif plan.newer_than_copies:
        first = plan.copied_last_seq + 1
        verb = "is" if first == plan.restored_last_seq else "are"
        lines.append(
            "brought back: nothing, the restore is newer than every copy "
            f"({_span(first, plan.restored_last_seq)} {verb} in the restore but in no copy yet)"
        )
    else:
        lines.append("brought back: nothing, the restore holds every copied event")
    if result.own_event_seq is not None:
        lines.append(f"own event: chain number {result.own_event_seq} (audit_events_restored)")
    if result.next_ids:
        lines.append(
            "IDs of lost records reserved, next free: "
            + ", ".join(f"{table} {number}" for table, number in sorted(result.next_ids.items()))
        )
    lines.append("hash chain: " + ("whole" if result.chain_whole else "BROKEN or with gaps"))
    if not dry_run:
        lines.append(
            f"copies against database: {result.copied_events_checked} copied events checked, "
            + (
                "all match"
                if not result.copied_events_differing
                else f"{len(result.copied_events_differing)} differ, first at event "
                f"{result.copied_events_differing[0]}"
            )
        )
    start = _utc(plan.restored_last_at) if plan.restored_last_at else "the start"
    lines.append(
        f"lost window: {start} to {_utc(result.stopped_at)} (cases, emails and documents of "
        "this window are not in the restore; #117 takes them in again)"
    )
    if plan.newest_copied_at is not None:
        no_copy_from = max(plan.newest_copied_at, plan.restored_last_at or plan.newest_copied_at)
        lines.append(
            f"no copy at all: {_utc(no_copy_from)} to {_utc(result.stopped_at)} (even the "
            "audit history of this part is gone)"
        )
    if dry_run:
        lines.append("restore of audit events: dry run, nothing written")
    else:
        lines.append("restore of audit events: " + ("done" if result.ok else "FAILED"))
    return lines


def main(argv: Sequence[str] | None = None) -> int:
    """``python -m argus.audit restore-events``. Exit code 0 when done (or nothing was
    missing), 1 when refused or when the check after it fails."""
    parser = argparse.ArgumentParser(
        prog="python -m argus.audit restore-events",
        description="Bring audit events back from the nightly copies after a database restore.",
    )
    parser.add_argument(
        "--audit-copy",
        action="append",
        required=True,
        type=Path,
        help="a nightly copy (<YYYY-MM-DD>.jsonl) or a folder of them; give it more than once",
    )
    parser.add_argument(
        "--stopped-at",
        required=True,
        help="when the old database stopped, with its zone, e.g. 2026-12-16T21:30:00+01:00",
    )
    parser.add_argument(
        "--by", required=True, help="who runs the restore: your name or Entra object ID"
    )
    parser.add_argument("--dry-run", action="store_true", help="check and print, but write nothing")
    args = parser.parse_args(argv)
    try:
        stopped_at = _parse_time(args.stopped_at)
        copies = read_copies(args.audit_copy)
        engine = engine_from_env()
        try:
            result = restore_events(
                engine, copies, run_by=args.by, stopped_at=stopped_at, dry_run=args.dry_run
            )
        finally:
            engine.dispose()
    except (RestoreRefused, ValueError) as error:
        print(f"restore of audit events: REFUSED: {error}")
        return 1
    for line in report_lines(result, dry_run=args.dry_run):
        print(line)
    return 0 if result.ok else 1


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
