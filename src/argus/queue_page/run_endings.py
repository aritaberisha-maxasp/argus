"""Ending a payment run exception on the queue page (#50, review of PR 236, EX-01, NF-05).

Two exceptions belong to a payment run, not to a case: the summary did not reach Benjamin on
the hand over day (``payment_summary_not_sent``, #49), and the run did not go to Wise as planned
(``payment_handover_failed``, #50). ARGUS has already done what it can: the run went back to the
pool, or the read back is recorded. What is left is for a person to check and say so.

So finance ends one with "Checked, close" and a short comment of at least three visible
characters. Nothing else changes: no case moves. The database records who, their name and
sign in address and when (migration 0016), and refuses a blank comment.
"""

import unicodedata
from dataclasses import dataclass

from sqlalchemy import Connection, text

from argus.cases.model import ExceptionReason, Outcome
from argus.cases.store import resolve_exception

RUN_LEVEL = frozenset(
    {ExceptionReason.PAYMENT_SUMMARY_NOT_SENT, ExceptionReason.PAYMENT_HANDOVER_FAILED}
)
MIN_COMMENT = 3
MAX_COMMENT = 500


class NotARunException(LookupError):
    """No open payment run exception with this ID."""


class BadComment(ValueError):
    """The comment is too short or too long. The message is a sentence for the person."""


@dataclass(frozen=True)
class RunEnding:
    exception_id: int
    run_id: int | None


def visible_length(comment: str) -> int:
    """Letters, digits and signs only: spaces and invisible characters do not count."""
    return sum(1 for ch in comment if not ch.isspace() and unicodedata.category(ch)[0] != "C")


def end_run_exception(connection: Connection, exception_id: int, comment: str) -> RunEnding:
    """End an open payment run exception as checked, with the person's comment, in this unit
    of work. Run it as the person; the database records who."""
    comment = comment.strip()
    if visible_length(comment) < MIN_COMMENT:
        raise BadComment(f"Write a comment of at least {MIN_COMMENT} characters.")
    if len(comment) > MAX_COMMENT:
        raise BadComment(f"Keep the comment to {MAX_COMMENT} characters.")
    row = connection.execute(
        text(
            "select reason::text as reason, case_id, email_id, statement_id,"
            " facts ->> 'run_id' as run_id from exception_item"
            " where id = :id and resolved_at is null for update"
        ),
        {"id": exception_id},
    ).one_or_none()
    if (
        row is None
        or row.reason not in {r.value for r in RUN_LEVEL}
        or (row.case_id, row.email_id, row.statement_id) != (None, None, None)
    ):
        raise NotARunException(exception_id)
    resolve_exception(connection, exception_id, Outcome.ACCEPTED_WITH_COMMENT, resolution=comment)
    return RunEnding(exception_id, int(row.run_id) if row.run_id else None)
