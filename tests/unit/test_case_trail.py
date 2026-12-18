"""The words and the file of a case trail, without a database (#63, NF-01)."""

import csv
import io
from datetime import UTC, datetime

import pytest

from argus.cases.model import CaseKind, CaseStatus, ExceptionReason, Outcome
from argus.invoices_page.trail import (
    FILE_COLUMNS,
    MAX_STEPS,
    NOT_HASHED,
    OUTCOME_TEXT,
    CaseTrail,
    TrailStep,
    berlin,
    describe,
    fact_lines,
    trail_file,
)
from argus.invoices_page.views import CaseRow
from argus.queue_page.views import REASON_TEXT

pytestmark = pytest.mark.req("NF-01", "AP-08")

CASE = CaseRow(
    case_id=7,
    kind=CaseKind.INCOMING_INVOICE,
    status=CaseStatus.BOOKED,
    status_text="Booked",
    resume_status=None,
    closed_reason=None,
    partner_name="Lieferant Test GmbH",
    partner_account=None,
    sender=None,
    document_number="R-1",
    gross_cents=11900,
    currency="EUR",
    received_at=datetime(2026, 11, 10, 8, 0, tzinfo=UTC),
    invoice_date=None,
    due_date=None,
    updated_at=datetime(2026, 11, 10, 9, 0, tzinfo=UTC),
    exception_id=None,
    exception_reason=None,
    exception_text=None,
)


def step(n: int, comment: str | None = None, actor: str = "intake") -> TrailStep:
    return TrailStep(
        chain_seq=100 + n,
        occurred_at=datetime(2026, 7, 1, 10, 0, n, tzinfo=UTC),
        event_type="status_changed",
        what="The status changed from Received to Awaiting approval",
        actor_kind="system",
        actor=actor,
        actor_name=None,
        from_status=CaseStatus.RECEIVED,
        to_status=CaseStatus.AWAITING_APPROVAL,
        facts=[],
        details={"note": "x"},
        comment=comment,
        hash_hex="ab" * 32,
    )


def read(file: str) -> list[list[str]]:
    return list(csv.reader(io.StringIO(file), delimiter=";"))


def test_every_outcome_has_words() -> None:
    assert set(OUTCOME_TEXT) == set(Outcome)


@pytest.mark.parametrize(
    ("event", "before", "after", "details", "sentence"),
    [
        ("status_changed", "booked", "paid", {}, "The status changed from Booked to Paid"),
        ("case_created", None, "received", {}, "ARGUS opened the case as Received"),
        (
            "exception_opened",
            None,
            None,
            {"reason": "duplicate"},
            "An exception stopped the case: " + REASON_TEXT[ExceptionReason.DUPLICATE],
        ),
        ("email_seen", None, None, {}, "ARGUS found the email in the accounts inbox"),
        # A new kind of event still shows, in words.
        ("payment_released_somewhere", None, None, {}, "Payment released somewhere"),
        # A reason or status the page does not know yet shows in words, never an error.
        (
            "exception_opened",
            None,
            None,
            {"reason": "new_reason"},
            "An exception stopped the case: new reason",
        ),
    ],
)
def test_each_event_reads_as_a_sentence(
    event: str, before: str | None, after: str | None, details: dict[str, str], sentence: str
) -> None:
    assert describe(event, before, after, details) == sentence


BOOKING_SENTENCES = [
    (
        "datev_booking_sent",
        {
            "document_number": "RE-1",
            "vendor_account": "70001",
            "gl_account": "4930",
            "tax_key": "9",
        },
        "ARGUS sent the booking of invoice RE-1 to DATEV: vendor account 70001, G/L account 4930"
        " with tax key 9",
    ),
    (
        "booked_in_datev",
        {"reference": "000123"},
        "DATEV confirmed the booking with reference 000123",
    ),
    (
        "booked_in_datev",
        {"reference": "found:20260101:70001:RE-1", "found_by_lookup": True},
        "DATEV confirmed the booking with reference found:20260101:70001:RE-1, found in DATEV"
        " after the answer got lost",
    ),
    (
        "booked_in_datev",
        {
            "reference": "found:20260101:70001:RE-1",
            "found_by_lookup": True,
            "found_before_sending": True,
        },
        "DATEV confirmed the booking with reference found:20260101:70001:RE-1, found in DATEV"
        " before sending, so nothing was sent",
    ),
    (
        "datev_booking_refused",
        {"refusal": "period_closed"},
        "DATEV refused the booking: the period is closed",
    ),
    (
        "datev_booking_not_sent",
        {},
        "The booking did not reach DATEV, ARGUS sends it again",
    ),
    (
        "datev_booking_unclear",
        {},
        "DATEV holds the invoice number with another amount, or does not show it a working day"
        " after the answer got lost",
    ),
    (
        "datev_booking_not_found",
        {"booking_id": 7, "looked_from": "2026-11-02", "looked_to": "2026-11-02"},
        "ARGUS looked in DATEV for the booking of the invoice on 02.11.2026 and did not find it"
        " yet. It sends nothing again by itself",
    ),
    (
        "datev_booking_not_found",
        {"booking_id": 7, "looked_from": "2026-01-01", "looked_to": "2026-11-20"},
        "ARGUS looked in DATEV for the booking of the invoice from 01.01.2026 to 20.11.2026 and"
        " did not find it yet. It sends nothing again by itself",
    ),
    (
        "datev_unreachable",
        {"booking_id": 7, "looked_from": "2026-11-02", "looked_to": "2026-11-02"},
        "ARGUS could not reach DATEV to look for the booking of the invoice on 02.11.2026. It"
        " sends nothing again by itself",
    ),
    ("datev_unreachable", {}, "ARGUS could not reach DATEV to look for the booking"),
]


@pytest.mark.req("NF-01", "BK-07")
@pytest.mark.parametrize(("event", "details", "sentence"), BOOKING_SENTENCES)
def test_each_booking_event_reads_as_a_sentence(
    event: str, details: dict[str, object], sentence: str
) -> None:
    assert describe(event, None, None, details) == sentence


CREDIT_NOTE_SENTENCES = [
    (
        "datev_booking_sent",
        {
            "document_number": "GS-1",
            "vendor_account": "70001",
            "gl_account": "4930",
            "tax_key": "9",
        },
        "ARGUS sent the booking of credit note GS-1 to DATEV: vendor account 70001, G/L account"
        " 4930 with tax key 9",
    ),
    (
        "datev_booking_refused",
        {"refusal": "duplicate_document_number"},
        "DATEV refused the booking: it already holds the credit note number",
    ),
    (
        "datev_booking_unclear",
        {},
        "DATEV holds the credit note number with another amount, or does not show it a working"
        " day after the answer got lost",
    ),
    (
        "datev_booking_not_found",
        {"booking_id": 7, "looked_from": "2026-11-02", "looked_to": "2026-11-02"},
        "ARGUS looked in DATEV for the booking of the credit note on 02.11.2026 and did not find"
        " it yet. It sends nothing again by itself",
    ),
    (
        "payment_run_case_added",
        {
            "run_kind": "mid_month",
            "planned_on": "2026-11-15",
            "handover_on": "2026-11-13",
            "reason": "credit_note",
        },
        "ARGUS took the credit note into the mid month run, November 2026 (planned 15.11.2026,"
        " hand over to Wise on 13.11.2026): a credit note, offset against the vendor's invoice"
        " in this run",
    ),
    ("payment_run_case_left_out", {}, "A payment run left the credit note in the pool"),
]


@pytest.mark.req("NF-01", "BK-05")
@pytest.mark.parametrize(("event", "details", "sentence"), CREDIT_NOTE_SENTENCES)
def test_booking_and_run_steps_of_a_credit_note_say_credit_note(
    event: str, details: dict[str, object], sentence: str
) -> None:
    assert describe(event, None, None, details, credit_note=True) == sentence


@pytest.mark.req("NF-01", "PR-04")
def test_a_blank_tax_key_confirmed_on_purpose_says_so() -> None:
    entered = {"gl_account": "4930", "tax_key": "", "source": "person"}
    assert describe("account_proposed", None, None, entered) == (
        "A person entered G/L account 4930 with no tax key"
    )
    confirmed = {**entered, "no_tax_key_confirmed": True}
    assert describe("account_proposed", None, None, confirmed) == (
        "A person entered G/L account 4930 with no tax key, confirmed on purpose"
    )
    at_approval = {**confirmed, "at_approval": True, "name": "Bea Test"}
    assert describe("account_proposed", None, None, at_approval) == (
        "Changed by Bea Test at approval: G/L account 4930 with no tax key, confirmed on purpose"
    )


def test_a_resolved_exception_names_how_it_ended() -> None:
    assert describe(
        "exception_resolved", None, None, {"reason": "booking_error", "outcome": "fixed_in_datev"}
    ).startswith("The exception was resolved as fixed in DATEV: ")


def test_details_show_a_change_with_its_old_and_new_value() -> None:
    assert fact_lines(
        {"gross_minor": {"old": None, "new": 5000}, "kind": "incoming_invoice", "facts": {"a": 1}}
    ) == ['facts: {"a": 1}', "gross minor: none → 5000", "kind: incoming_invoice"]


def test_berlin_time_has_its_offset_in_summer_and_winter() -> None:
    assert berlin(datetime(2026, 7, 1, 10, 0, tzinfo=UTC)) == "2026-07-01T12:00:00+02:00"
    assert berlin(datetime(2026, 12, 1, 10, 0, tzinfo=UTC)) == "2026-12-01T11:00:00+01:00"


def test_the_file_says_what_it_is_then_one_row_per_step() -> None:
    trail = CaseTrail(case=CASE, steps=[step(1), step(2)], truncated=False)
    rows = read(
        trail_file(
            trail,
            chain_broken_at=None,
            exported_at=datetime(2026, 11, 18, 20, 0, tzinfo=UTC),
            exported_by="Arita Test (44444444)",
        )
    )
    assert rows[0] == ["ARGUS audit trail of case 7"]
    assert rows[1] == [
        "Exported 2026-11-18T21:00:00+01:00 by Arita Test (44444444), read from the audit log"
    ]
    assert rows[2] == ["Hash chain of the whole audit log: intact"]
    # It says plainly which columns the hash does not cover, and that names are today's.
    assert rows[3] == [NOT_HASHED]
    assert "the hash does not cover them" in NOT_HASHED
    assert "Name known to ARGUS now" in NOT_HASHED and "today" in NOT_HASHED
    assert rows[4] == ["Status now: Booked, 2 steps"]
    assert rows[5] == []
    assert rows[6] == list(FILE_COLUMNS)
    assert "Name known to ARGUS now" in FILE_COLUMNS
    assert [r[0] for r in rows[7:]] == ["1", "2"]
    assert rows[7][1] == "2026-07-01T12:00:01+02:00"
    assert rows[7][FILE_COLUMNS.index("Details")] == '{"note": "x"}'
    assert rows[7][FILE_COLUMNS.index("Chain number")] == "101"


def test_a_broken_chain_and_a_cut_trail_are_said_plainly() -> None:
    trail = CaseTrail(case=CASE, steps=[step(1)], truncated=True)
    rows = read(
        trail_file(trail, chain_broken_at=42, exported_at=datetime.now(UTC), exported_by="someone")
    )
    assert rows[2] == ["Hash chain of the whole audit log: BROKEN at chain number 42"]
    assert rows[4] == [
        "Status now: Booked, 1 step",
        f"Only the first {MAX_STEPS} steps are in this file",
    ]


@pytest.mark.parametrize("start", ["=", "+", "-", "@", "\t", "\r"])
def test_text_a_spreadsheet_would_run_gets_an_apostrophe(start: str) -> None:
    trail = CaseTrail(
        case=CASE, steps=[step(1, comment=start + "1+1", actor=start + "job")], truncated=False
    )
    row = read(
        trail_file(trail, chain_broken_at=None, exported_at=datetime.now(UTC), exported_by="x")
    )[7]
    assert row[FILE_COLUMNS.index("Comment")] == "'" + start + "1+1"
    assert row[FILE_COLUMNS.index("Actor")] == "'" + start + "job"


def test_semicolons_and_quotes_in_a_comment_stay_in_their_cell() -> None:
    trail = CaseTrail(case=CASE, steps=[step(1, comment='a; "b"\nc')], truncated=False)
    row = read(
        trail_file(trail, chain_broken_at=None, exported_at=datetime.now(UTC), exported_by="x")
    )[7]
    assert len(row) == len(FILE_COLUMNS)
    assert row[FILE_COLUMNS.index("Comment")] == 'a; "b"\nc'


def test_the_trail_panel_reads_only_and_has_nothing_to_type_into() -> None:
    """The trail cannot be edited from the page: its part of the page script has no field and
    asks ARGUS only with GET, and it puts server text on the page only as text."""
    from importlib.resources import files

    page = (files("argus.invoices_page") / "static" / "invoices.js").read_text(encoding="utf-8")
    start = page.index("async function trailRequest")
    part = page[start : page.index("// --- the filters", start)]
    panel = page[page.index("// --- the trail of a case") : page.index("// --- resolving an")]
    assert 'method: "GET"' in part and "POST" not in part
    for field in ('"input"', '"textarea"', '"select"', "contenteditable", "POST", "innerHTML"):
        assert field not in panel
