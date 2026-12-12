# ruff: noqa: F811  the fixtures of test_datev_booking are imported and used by name
"""The voucher of a DATEV booking opens the stored original after sign in (#42).

Covers BK-03, NF-01, NF-02 and NF-03, against a real PostgreSQL with the rights of argus_app,
the fake DATEV and an in memory document store that checks fingerprints like the real one.
The e-invoices are the XRechnung (D08) and ZUGFeRD (D09) fixtures. Every name, number and
amount below is made up.
"""

import hashlib
import itertools
import json
import uuid
from datetime import UTC, datetime
from email.message import EmailMessage
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Connection, Engine, text

from argus.app import create_app
from argus.auth import Role
from argus.booking import book_approved, voucher_link
from argus.booking.datev import BOOKING_ACTOR, xml_link
from argus.cases.model import Actor, CaseKind
from argus.cases.store import CaseRuleBroken, change_case, create_case, unit_of_work
from argus.datev import DatevConnectGateway
from argus.datev.datevconnect import XML_LINK_TYPE
from argus.documents.email import store_email
from argus.documents.records import link_document_to_case, record_email_documents
from argus.documents.store import MemoryDocumentStore, location_of
from argus.einvoice.embedded import embedded_xml
from argus.einvoice.parser import READER
from argus.intake.graph import InboxMessage
from argus.intake.records import mark_classified, mark_stored, see_email
from argus.intake.sweep import SWEEP_ACTOR
from argus.invoices_page.trail import case_trail, describe
from argus.sorting.models import Route
from argus.vouchers import web as voucher_web
from standins.entra.app import FakeEntra
from tests.integration.approval_helpers import decide, send_for_approval
from tests.integration.test_datev_booking import (  # noqa: F401  fixtures, used by name
    APPROVER,
    always_live,
    attempts,
    bookings,
    datev,
    fake,
    history_proposal,
    vendor,
)
from tests.unit.sorting_helpers import decision_for

pytestmark = [pytest.mark.req("BK-03", "NF-01"), pytest.mark.usefixtures("live")]

DOCUMENTS = Path(__file__).parents[1] / "fixtures" / "documents"
XRECHNUNG = (DOCUMENTS / "D08_Rechnung_BCH-26-10-0057_xrechnung.xml").read_bytes()
ZUGFERD = (DOCUMENTS / "D09_Rechnung_BB-2026-1243_zugferd.pdf").read_bytes()
PDF = b"%PDF-1.4\n% made up invoice for the voucher test\n%%EOF\n"

APP_URL = "https://argus.maxasp-test.example"
INTAKE = Actor.system("intake")
BENJAMIN = "33333333-3333-4333-8333-333333333333"  # finance, made up
ARITA = "44444444-4444-4444-8444-444444444444"  # admin, made up
OTTO = "a0420000-0000-4000-8000-000000000042"  # an approver of other vendors, made up

_numbers = itertools.count(1)


@pytest.fixture(scope="module")
def entra() -> FakeEntra:
    return FakeEntra()


@pytest.fixture
def store() -> MemoryDocumentStore:
    return MemoryDocumentStore()


@pytest.fixture
def client(app: Engine, entra: FakeEntra, store: MemoryDocumentStore) -> TestClient:
    return TestClient(
        create_app(lambda: app, sign_in=entra.verifier, documents_factory=lambda: store)
    )


def as_person(entra: FakeEntra, who: str, role: Role | None, name: str = "Test Person") -> Any:
    token = entra.token(who, roles=[role] if role else [], name=name)
    return {"Authorization": f"Bearer {token}"}


def finance(entra: FakeEntra) -> Any:
    return as_person(entra, BENJAMIN, Role.FINANCE, "Benjamin Test")


# ----------------------------------------------------------------------------- the cases


def _stored_email(
    app: Engine, store: MemoryDocumentStore, data: bytes, subtype: str, filename: str
) -> tuple[int, int]:
    """An email with one attachment, stored and recorded like the sweep does it. Returns the
    email ID and the attachment's document ID."""
    message = EmailMessage()
    message["From"] = "Lieferant Test <rechnung@lieferant-test.example>"
    message["To"] = "buchhaltung@max-asp-test.example"
    message["Subject"] = "Rechnung"
    message["Date"] = "Tue, 10 Nov 2026 09:00:00 +0100"
    message["Message-ID"] = f"<{uuid.uuid4().hex}@lieferant-test.example>"
    message.set_content("Guten Tag,\nanbei die Rechnung.\n")
    message.add_attachment(data, maintype="application", subtype=subtype, filename=filename)
    stored = store_email(store, message.as_bytes())
    with unit_of_work(app, SWEEP_ACTOR) as db:
        record, _ = see_email(
            db,
            InboxMessage(
                id=f"AAMk-{uuid.uuid4().hex}",
                internet_message_id=message["Message-ID"],
                received_at=datetime(2026, 11, 10, 8, 0, tzinfo=UTC),
            ),
        )
        assert mark_stored(db, record.id, stored.raw.sha256, stored.raw.location)
        ids = record_email_documents(db, record.id, stored)
        assert mark_classified(db, record.id, decision_for(Route.INVOICE_PROCESSING))
    return record.id, ids[1]


def _read(db: Connection, case_id: int, document_id: int, document: str, reader: str) -> None:
    fields = {
        "issuer_name": "Voucher Test Lieferant GmbH",
        "invoice_date": "2026-11-02",
        "due_date": "2026-12-02",
        "net_amount": "100.00",
        "vat_amount": "19.00",
    }
    reading = {
        "reader": reader,
        "kind": "invoice",
        "fields": {
            name: {"value": value, "source": "page_text", "confidence": 0.95, "flag": None}
            for name, value in fields.items()
        },
    }
    db.execute(
        text(
            "insert into invoice_reading (case_id, document_id, document, role, reading)"
            " values (:case_id, :document_id, :document, 'invoice', cast(:reading as jsonb))"
        ),
        {
            "case_id": case_id,
            "document_id": document_id,
            "document": document,
            "reading": json.dumps(reading),
        },
    )


def invoice(app: Engine, store: MemoryDocumentStore, vendor: str, form: str = "pdf") -> int:
    """An incoming invoice of the vendor in Received, read from a stored file: a plain PDF, an
    XRechnung XML or a ZUGFeRD PDF, with an account proposal from the booking history."""
    data, subtype, document, reader = {
        "pdf": (PDF, "pdf", "attachment 1", "document_intelligence"),
        "xrechnung": (XRECHNUNG, "xml", "attachment 1", READER),
        "zugferd": (ZUGFERD, "pdf", "attachment 1, embedded XML", READER),
    }[form]
    email_id, document_id = _stored_email(app, store, data, subtype, f"rechnung.{subtype}")
    number = f"RE-42-{next(_numbers)}-{uuid.uuid4().hex[:6]}"
    with unit_of_work(app, INTAKE) as db:
        case_id = create_case(
            db,
            CaseKind.INCOMING_INVOICE,
            source_email_id=email_id,
            document_number=number,
            gross_cents=11900,
            currency="EUR",
            duplicate_key=f"dup-{number}",
        )
        change_case(db, case_id, partner_account=vendor)
        link_document_to_case(db, case_id, document_id)
        _read(db, case_id, document_id, document, reader)
    with unit_of_work(app, Actor.system("account-proposal")) as db:
        history_proposal(db, case_id, vendor)
    return case_id


def approved(app: Engine, store: MemoryDocumentStore, vendor: str, form: str = "pdf") -> int:
    case_id = invoice(app, store, vendor, form)
    with unit_of_work(app, INTAKE) as db:
        assert send_for_approval(db, case_id)
        assert decide(db, case_id)
    return case_id


def sha_of(app: Engine, case_id: int) -> str:
    with app.connect() as connection:
        sha: str = connection.execute(
            text(
                "select d.sha256 from invoice_reading r join stored_document d"
                " on d.id = r.document_id where r.case_id = :id and r.role = 'invoice'"
            ),
            {"id": case_id},
        ).scalar_one()
    return sha


def openings(app: Engine, case_id: int) -> list[dict[str, Any]]:
    with app.connect() as connection:
        rows = connection.execute(
            text(
                "select actor, details from audit_event where case_id = :id"
                " and event_type = 'voucher_opened' order by chain_seq"
            ),
            {"id": case_id},
        )
        return [{"actor": r.actor, **r.details} for r in rows]


# ------------------------------------------------------------------------------- opening


def test_finance_opens_the_stored_original_unchanged_and_the_opening_is_logged(
    app: Engine, client: TestClient, entra: FakeEntra, store: MemoryDocumentStore, vendor: str
) -> None:
    case_id = invoice(app, store, vendor)
    sha = sha_of(app, case_id)
    with app.connect() as connection:
        before = connection.execute(
            text("select * from stored_document where sha256 = :sha"), {"sha": sha}
        ).all()
        events_before = connection.execute(text("select count(*) from audit_event")).scalar()

    opened = client.get(f"/voucher-files/{sha}", headers=finance(entra))

    assert opened.status_code == 200
    assert hashlib.sha256(opened.content).hexdigest() == sha  # the one on the case
    assert opened.content == PDF
    assert opened.headers["content-type"] == "application/pdf"
    assert opened.headers["x-argus-voucher-sha256"] == sha
    assert opened.headers["content-security-policy"] == "sandbox; default-src 'none'"
    assert opened.headers["cache-control"] == "no-store"
    # NF-01: who opened what, with their name as it was then.
    [logged] = openings(app, case_id)
    assert logged["actor"] == BENJAMIN
    assert (logged["sha256"], logged["part"], logged["name"]) == (sha, "original", "Benjamin Test")
    # The store stays locked: the stored row and the file are as they were, and the opening is
    # the only new event.
    with app.connect() as connection:
        after = connection.execute(
            text("select * from stored_document where sha256 = :sha"), {"sha": sha}
        ).all()
        events_after = connection.execute(text("select count(*) from audit_event")).scalar()
    assert after == before
    assert events_after == (events_before or 0) + 1
    assert store.get(sha) == PDF


def test_admin_and_the_approver_of_the_case_may_open_it(
    app: Engine, client: TestClient, entra: FakeEntra, store: MemoryDocumentStore, vendor: str
) -> None:
    case_id = invoice(app, store, vendor)
    sha = sha_of(app, case_id)

    admin = client.get(f"/voucher-files/{sha}", headers=as_person(entra, ARITA, Role.ADMIN))
    approver = client.get(
        f"/voucher-files/{sha}", headers=as_person(entra, APPROVER, Role.APPROVER)
    )

    assert (admin.status_code, approver.status_code) == (200, 200)
    assert [e["actor"] for e in openings(app, case_id)] == [ARITA, APPROVER]


def test_another_approver_and_anyone_not_signed_in_are_refused(
    app: Engine, client: TestClient, entra: FakeEntra, store: MemoryDocumentStore, vendor: str
) -> None:
    case_id = invoice(app, store, vendor, "xrechnung")
    sha = sha_of(app, case_id)

    for path in (f"/voucher-files/{sha}", f"/voucher-files/{sha}/xml"):
        other = client.get(path, headers=as_person(entra, OTTO, Role.APPROVER))
        nobody = client.get(path)
        no_role = client.get(path, headers=as_person(entra, OTTO, None))
        bad_token = client.get(path, headers={"Authorization": "Bearer not-a-token"})

        # Another approver gets exactly what a file ARGUS does not hold gets.
        assert other.status_code == 404
        assert (
            other.json() == client.get(f"/voucher-files/{'f' * 64}", headers=finance(entra)).json()
        )
        assert (nobody.status_code, bad_token.status_code, no_role.status_code) == (401, 401, 403)
        assert PDF not in other.content and XRECHNUNG not in other.content
    assert openings(app, case_id) == []


def test_only_a_fingerprint_is_a_voucher_address(client: TestClient, entra: FakeEntra) -> None:
    for wrong in ("ABC", "0" * 63, "0" * 65, "G" * 64, "../" + "0" * 61):
        answer = client.get(f"/voucher-files/{wrong}", headers=finance(entra))
        assert answer.status_code in (404, 422), wrong


def test_a_file_that_is_no_case_voucher_is_not_served(
    app: Engine, client: TestClient, entra: FakeEntra, store: MemoryDocumentStore
) -> None:
    """A stored file that no case stands on, such as the raw email of an invoice in a file,
    does not open as a voucher, not even for finance."""
    email_id, _ = _stored_email(app, store, PDF + b"%other", "pdf", "other.pdf")
    with app.connect() as connection:
        raw_sha: str = connection.execute(
            text("select sha256 from stored_document where email_id = :id and kind = 'email'"),
            {"id": email_id},
        ).scalar_one()

    assert client.get(f"/voucher-files/{raw_sha}", headers=finance(entra)).status_code == 404


@pytest.mark.req("NF-02")
def test_the_xml_of_an_xrechnung_is_the_stored_xml_file(
    app: Engine, client: TestClient, entra: FakeEntra, store: MemoryDocumentStore, vendor: str
) -> None:
    case_id = invoice(app, store, vendor, "xrechnung")
    sha = sha_of(app, case_id)

    xml = client.get(f"/voucher-files/{sha}/xml", headers=finance(entra))

    assert xml.status_code == 200
    assert xml.content == XRECHNUNG
    assert hashlib.sha256(xml.content).hexdigest() == sha
    # Never run in the browser: a download.
    assert xml.headers["content-type"] == "application/octet-stream"
    assert xml.headers["content-disposition"].startswith("attachment;")
    [logged] = openings(app, case_id)
    assert logged["part"] == "xml"


@pytest.mark.req("NF-02")
def test_the_xml_of_a_zugferd_invoice_is_the_xml_inside_its_pdf(
    app: Engine, client: TestClient, entra: FakeEntra, store: MemoryDocumentStore, vendor: str
) -> None:
    case_id = invoice(app, store, vendor, "zugferd")
    sha = sha_of(app, case_id)
    inside = embedded_xml(ZUGFERD)
    assert inside is not None

    xml = client.get(f"/voucher-files/{sha}/xml", headers=finance(entra))
    pdf = client.get(f"/voucher-files/{sha}", headers=finance(entra))

    assert xml.status_code == 200
    assert xml.content == inside
    assert xml.headers["x-argus-xml-sha256"] == hashlib.sha256(inside).hexdigest()
    assert xml.headers["x-argus-voucher-sha256"] == sha
    assert pdf.content == ZUGFERD  # the voucher itself stays the PDF
    assert store.get(sha) == ZUGFERD
    assert [e["part"] for e in openings(app, case_id)] == ["xml", "original"]


@pytest.mark.req("NF-02")
def test_an_invoice_that_is_no_einvoice_has_no_xml(
    app: Engine, client: TestClient, entra: FakeEntra, store: MemoryDocumentStore, vendor: str
) -> None:
    case_id = invoice(app, store, vendor)
    sha = sha_of(app, case_id)

    assert client.get(f"/voucher-files/{sha}/xml", headers=finance(entra)).status_code == 404
    with app.connect() as connection:
        assert xml_link(connection, case_id, APP_URL) is None
    assert openings(app, case_id) == []


def test_no_file_goes_out_when_the_opening_cannot_be_logged(
    app: Engine,
    client: TestClient,
    entra: FakeEntra,
    store: MemoryDocumentStore,
    vendor: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    case_id = invoice(app, store, vendor)
    sha = sha_of(app, case_id)

    def broken(*args: Any, **kwargs: Any) -> int:
        raise RuntimeError("the audit log is down")

    monkeypatch.setattr(voucher_web, "record_event", broken)
    answer = client.get(f"/voucher-files/{sha}", headers=finance(entra))

    assert answer.status_code == 503
    assert PDF not in answer.content


def test_a_file_that_lost_its_fingerprint_is_not_served(
    app: Engine, client: TestClient, entra: FakeEntra, store: MemoryDocumentStore, vendor: str
) -> None:
    case_id = invoice(app, store, vendor)
    sha = sha_of(app, case_id)
    store.files[location_of(sha)] = (b"%PDF-1.4 changed behind ARGUS's back", "application/pdf")

    answer = client.get(f"/voucher-files/{sha}", headers=finance(entra))

    assert answer.status_code == 503
    assert openings(app, case_id) == []


def test_the_page_is_a_fixed_file_that_opens_without_sign_in(
    client: TestClient, entra: FakeEntra
) -> None:
    sha = "ab" * 32
    page = client.get(f"/vouchers/{sha}")
    xml_page = client.get(f"/vouchers/{sha}/xml")
    script = client.get("/vouchers/app.js")

    assert page.status_code == xml_page.status_code == script.status_code == 200
    assert page.text == xml_page.text == client.get(f"/vouchers/{'cd' * 32}").text
    assert sha not in page.text
    assert "/vouchers/app.js" in page.text
    assert "default-src 'none'" in page.headers["content-security-policy"]
    assert client.get("/vouchers/not-a-fingerprint").status_code in (404, 422)


def test_the_trail_says_who_opened_the_voucher(
    app: Engine, client: TestClient, entra: FakeEntra, store: MemoryDocumentStore, vendor: str
) -> None:
    case_id = invoice(app, store, vendor, "xrechnung")
    sha = sha_of(app, case_id)
    client.get(f"/voucher-files/{sha}", headers=finance(entra))
    client.get(f"/voucher-files/{sha}/xml", headers=finance(entra))

    with app.connect() as connection:
        trail = case_trail(connection, case_id)
    assert trail is not None
    said = [step.what for step in trail.steps if step.event_type == "voucher_opened"]
    assert said == [
        "Benjamin Test opened the voucher",
        "Benjamin Test opened the e-invoice XML of the voucher",
    ]
    assert describe("voucher_opened", None, None, {}) == "A person opened the voucher"


# ------------------------------------------------------------------------------- booking


def _xml_links(record: dict[str, Any]) -> list[str]:
    return [
        info["content"]
        for info in record.get("additional_information", [])
        if info["type"] == XML_LINK_TYPE
    ]


def test_a_booking_carries_a_voucher_link_that_opens_the_original(
    app: Engine,
    client: TestClient,
    entra: FakeEntra,
    store: MemoryDocumentStore,
    fake: TestClient,
    datev: DatevConnectGateway,
    vendor: str,
) -> None:
    case_id = approved(app, store, vendor)
    sha = sha_of(app, case_id)

    done = book_approved(app, datev, cases=[case_id], live=always_live, app_url=APP_URL + "/")

    assert (done.booked, done.failed) == (1, 0)
    [record] = bookings(fake)
    assert record["document_link"] == f"{APP_URL}/vouchers/{sha}"
    assert _xml_links(record) == []  # a plain PDF has no XML
    [attempt] = attempts(app, case_id)
    assert (attempt.voucher_link, attempt.xml_link) == (record["document_link"], None)
    # The link opens the original: the page address, and the file behind it.
    path = record["document_link"].removeprefix(APP_URL)
    assert client.get(path).status_code == 200
    opened = client.get(path.replace("/vouchers/", "/voucher-files/"), headers=finance(entra))
    assert hashlib.sha256(opened.content).hexdigest() == sha


@pytest.mark.req("NF-02")
@pytest.mark.parametrize("form", ["xrechnung", "zugferd"])
def test_an_einvoice_booking_also_links_its_xml(
    app: Engine,
    client: TestClient,
    entra: FakeEntra,
    store: MemoryDocumentStore,
    fake: TestClient,
    datev: DatevConnectGateway,
    vendor: str,
    form: str,
) -> None:
    case_id = approved(app, store, vendor, form)
    sha = sha_of(app, case_id)

    done = book_approved(app, datev, cases=[case_id], live=always_live, app_url=APP_URL)

    assert (done.booked, done.failed) == (1, 0)
    [record] = bookings(fake)
    assert record["document_link"] == f"{APP_URL}/vouchers/{sha}"
    assert _xml_links(record) == [f"{APP_URL}/vouchers/{sha}/xml"]
    [attempt] = attempts(app, case_id)
    assert attempt.xml_link == f"{APP_URL}/vouchers/{sha}/xml"
    with app.connect() as connection:
        sent: dict[str, Any] = connection.execute(
            text(
                "select details from audit_event where case_id = :id"
                " and event_type = 'datev_booking_sent'"
            ),
            {"id": case_id},
        ).scalar_one()
    assert (sent["voucher_link"], sent["xml_link"]) == (attempt.voucher_link, attempt.xml_link)
    xml = client.get(f"/voucher-files/{sha}/xml", headers=finance(entra))
    assert xml.status_code == 200
    assert xml.content == (XRECHNUNG if form == "xrechnung" else embedded_xml(ZUGFERD))


def test_without_the_app_address_the_link_still_names_the_original(
    app: Engine,
    store: MemoryDocumentStore,
    vendor: str,
) -> None:
    case_id = invoice(app, store, vendor, "zugferd")
    sha = sha_of(app, case_id)
    with app.connect() as connection:
        assert voucher_link(connection, case_id) == f"argus-document:sha256:{sha}"
        assert xml_link(connection, case_id) == f"argus-document:sha256:{sha}/xml"
        assert voucher_link(connection, case_id, APP_URL) == f"{APP_URL}/vouchers/{sha}"


def _attempt(db: Connection, case_id: int, voucher: str, xml: str | None) -> None:
    db.execute(
        text(
            """
            insert into datev_booking (case_id, proposal_id, decision_id, vendor_account,
                                       gl_account, tax_key, document_number, document_date,
                                       net_minor, vat_minor, gross_minor, voucher_link, xml_link)
            select c.id, p.id, d.id, c.partner_account, p.gl_account, p.tax_key,
                   c.document_number, date '2026-11-02', 10000, 1900, c.gross_minor,
                   :voucher, :xml
            from invoice_case c
            join lateral (select * from account_proposal where case_id = c.id
                          order by id desc limit 1) p on true
            join lateral (select * from approval_decision where case_id = c.id
                          and decision = 'approved' order by id desc limit 1) d on true
            where c.id = :id
            """
        ),
        {"id": case_id, "voucher": voucher, "xml": xml},
    )


@pytest.mark.req("NF-02")
def test_the_database_wants_the_xml_link_exactly_for_an_einvoice(
    app: Engine,
    store: MemoryDocumentStore,
    vendor: str,
) -> None:
    einvoice = approved(app, store, vendor, "xrechnung")
    plain = approved(app, store, vendor)
    link = f"{APP_URL}/vouchers/{'a' * 64}"

    for case_id, xml in (
        (einvoice, None),  # an e-invoice without its XML
        (plain, link + "/xml"),  # an XML link on a PDF invoice
    ):
        with pytest.raises(CaseRuleBroken, match="XML"), unit_of_work(app, BOOKING_ACTOR) as db:
            _attempt(db, case_id, link, xml)
    # The XML link is always the voucher link plus /xml.
    with pytest.raises(CaseRuleBroken), unit_of_work(app, BOOKING_ACTOR) as db:
        _attempt(db, einvoice, link, f"{APP_URL}/vouchers/{'b' * 64}/xml")
    with unit_of_work(app, BOOKING_ACTOR) as db:
        _attempt(db, einvoice, link, link + "/xml")
    # And it never changes once written.
    with pytest.raises(CaseRuleBroken), unit_of_work(app, BOOKING_ACTOR) as db:
        db.execute(
            text("update datev_booking set xml_link = null where case_id = :id"),
            {"id": einvoice},
        )
