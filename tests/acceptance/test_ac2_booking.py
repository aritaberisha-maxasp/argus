"""AC-2: an approved test invoice appears in DATEV with correct account, tax key and voucher.

E01 is approved through the approval stand in. Passes when the DATEV stand in holds one booking
on vendor account 70001 with the G/L account, tax key and amounts of ``expected.json`` and the
invoice PDF attached as voucher (test strategy).
"""

import hashlib
import itertools
import json
import uuid
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, text

from argus.app import create_app
from argus.auth import Role
from argus.booking import book_approved
from argus.cases.model import Actor, CaseStatus
from argus.cases.store import get_case, unit_of_work
from argus.datev import DatevConnectGateway
from argus.datev.datevconnect import XML_LINK_TYPE
from argus.datev.fake import DEFAULT_CLIENT_ID, create_fake_datev
from argus.documents.store import AzureDocumentStore
from argus.einvoice.embedded import embedded_xml
from standins.entra.app import FakeEntra
from tests.acceptance.intake import IntakeRun
from tests.acceptance.test_ac5_exceptions import cases_of
from tests.integration.approval_helpers import decide, send_for_approval

DOCUMENTS = Path(__file__).parents[1] / "fixtures" / "documents"
EXPECTED = {d["document_id"]: d for d in json.loads((DOCUMENTS / "expected.json").read_text())}
APP_URL = "https://argus.maxasp-test.example"
SYSTEM = Actor.system("approval-request")
BENJAMIN = "33333333-3333-4333-8333-333333333333"  # finance, made up
# DATEV references must not repeat in the shared database, so each fake DATEV counts from its
# own start (AC-3 starts at 1).
_sequences = itertools.count(500_000 + uuid.uuid4().int % 400_000, 100)


def _always_live(engine: Engine) -> bool:
    return True


def _cents(amount: str) -> str:
    return f"{float(amount):.2f}"


def _the_one_case(app: Engine, intake_run: IntakeRun, fixture_id: str) -> int:
    [case] = cases_of(app, intake_run, fixture_id)
    case_id: int = case["id"]
    return case_id


def _status(app: Engine, case_id: int) -> CaseStatus:
    with app.connect() as connection:
        return get_case(connection, case_id).status


def _voucher_sha(app: Engine, case_id: int) -> str:
    with app.connect() as connection:
        sha: str = connection.execute(
            text(
                "select d.sha256 from invoice_reading r join stored_document d"
                " on d.id = r.document_id where r.case_id = :id and r.role = 'invoice'"
            ),
            {"id": case_id},
        ).scalar_one()
    return sha


def _book(app: Engine, case_id: int) -> dict[str, Any]:
    """Book the case through the fake DATEV as the live sweep does, and return the one
    accounting record DATEV holds for it."""
    with TestClient(create_fake_datev(first_sequence=next(_sequences))) as fake:
        datev = DatevConnectGateway(fake, DEFAULT_CLIENT_ID)
        done = book_approved(app, datev, cases=[case_id], live=_always_live, app_url=APP_URL)
        assert (done.booked, done.failed, done.stopped) == (1, 0, 0)
        [booked] = fake.get("/_fake/bookings").json()
    record: dict[str, Any] = booked["accounting_records"][0]
    return record


@pytest.mark.req("AC-2", "BK-01", "BK-03")
def test_approved_e01_is_booked_on_vendor_70001_with_its_pdf_as_voucher(
    app: Engine, intake_run: IntakeRun, documents: AzureDocumentStore
) -> None:
    """Take E01 through intake, approve it as its approver on the approval page (#38), then
    read the DATEV stand in: exactly one booking on 70001 with G/L account, tax key, net, VAT
    and gross as in expected.json, and the original PDF (same SHA-256 as stored) attached."""
    case_id = _the_one_case(app, intake_run, "E01")
    with unit_of_work(app, SYSTEM) as db:
        assert send_for_approval(db, case_id)
    entra = FakeEntra()
    web = TestClient(
        create_app(lambda: app, sign_in=entra.verifier, documents_factory=lambda: documents)
    )
    with app.connect() as connection:
        approver: str = connection.execute(
            text(
                "select recipient_id from approval_request where case_id = :id"
                " order by id desc limit 1"
            ),
            {"id": case_id},
        ).scalar_one()
    as_approver = {
        "Authorization": "Bearer "
        + entra.token(approver, roles=[Role.APPROVER], name="Anna Muster")
    }
    shown = web.get(f"/approval-requests/{case_id}", headers=as_approver).json()
    decided = web.post(
        f"/approval-requests/{case_id}/decision",
        json={
            "request_id": shown["request"]["request_id"],
            "proposal_id": shown["proposal"]["proposal_id"],
            "choice": "approve",
            "comment": None,
        },
        headers=as_approver,
    )
    assert decided.status_code == 200, decided.text
    assert _status(app, case_id) is CaseStatus.APPROVED

    record = _book(app, case_id)

    expected = EXPECTED["D01"]
    assert record["account_number"] == 70001
    assert (record["contra_account_number"], record["tax_key"]) == (4930, "9")
    assert record["document_field1"] == expected["invoice_number"]
    assert record["date"] == expected["invoice_date"]
    assert (record["net_amount"], record["tax_amount"], record["amount"]) == (
        _cents(expected["net_amount"]),
        _cents(expected["vat_amount"]),
        _cents(expected["gross_amount"]),
    )
    assert _status(app, case_id) is CaseStatus.BOOKED
    # The voucher: the link opens the original PDF, with the SHA-256 stored on the case.
    sha = _voucher_sha(app, case_id)
    pdf = (DOCUMENTS / expected["files"][0]).read_bytes()
    assert sha == hashlib.sha256(pdf).hexdigest()
    assert record["document_link"] == f"{APP_URL}/vouchers/{sha}"
    as_finance = {"Authorization": "Bearer " + entra.token(BENJAMIN, roles=[Role.FINANCE])}
    opened = web.get(
        record["document_link"].removeprefix(APP_URL).replace("/vouchers/", "/voucher-files/"),
        headers=as_finance,
    )
    assert opened.status_code == 200
    assert hashlib.sha256(opened.content).hexdigest() == sha
    assert opened.content == pdf


@pytest.mark.req("AC-2", "BK-03", "NF-02")
@pytest.mark.parametrize(
    ("fixture_id", "document_id"),
    [("E08", "D08"), ("E09", "D09")],
    ids=["E08 XRechnung", "E09 ZUGFeRD"],
)
def test_an_e_invoice_is_booked_with_a_link_to_its_xml(
    app: Engine,
    intake_run: IntakeRun,
    documents: AzureDocumentStore,
    fixture_id: str,
    document_id: str,
) -> None:
    """E08 is an XRechnung, E09 a ZUGFeRD PDF. Each booking links the voucher and its XML, and
    the XML link gives the XML ARGUS booked from: the XRechnung file itself, or the XML inside
    the ZUGFeRD PDF."""
    case_id = _the_one_case(app, intake_run, fixture_id)
    with unit_of_work(app, SYSTEM) as db:
        assert send_for_approval(db, case_id)
        assert decide(db, case_id)

    record = _book(app, case_id)

    sha = _voucher_sha(app, case_id)
    assert record["document_link"] == f"{APP_URL}/vouchers/{sha}"
    [xml_link] = [
        info["content"]
        for info in record["additional_information"]
        if info["type"] == XML_LINK_TYPE
    ]
    assert xml_link == f"{APP_URL}/vouchers/{sha}/xml"
    entra = FakeEntra()
    web = TestClient(
        create_app(lambda: app, sign_in=entra.verifier, documents_factory=lambda: documents)
    )
    as_finance = {"Authorization": "Bearer " + entra.token(BENJAMIN, roles=[Role.FINANCE])}
    xml = web.get(f"/voucher-files/{sha}/xml", headers=as_finance)
    assert xml.status_code == 200
    files = EXPECTED[document_id]["files"]
    if fixture_id == "E08":
        assert xml.content == (DOCUMENTS / files[0]).read_bytes()
    else:
        assert xml.content == embedded_xml((DOCUMENTS / files[0]).read_bytes())


@pytest.mark.req("AC-2", "PR-04")
def test_matched_invoices_get_the_account_and_tax_key_of_their_booking_history(
    app: Engine, intake_run: IntakeRun
) -> None:
    """The account and tax key AC-2 books come from the proposal (#37). E01 (Muster Bürobedarf,
    70001) was booked to 4930 with tax key 9 before, and E13 (70008) to 4730. The proposal does
    not wait for the approver, so E13 has one too."""
    for fixture_id, expected in (("E01", ("4930", "9")), ("E13", ("4730", "9"))):
        [case] = cases_of(app, intake_run, fixture_id)
        with app.connect() as connection:
            proposal = connection.execute(
                text(
                    "select gl_account, tax_key, source from account_proposal"
                    " where case_id = :id order by id desc limit 1"
                ),
                {"id": case["id"]},
            ).one()
        assert (proposal.gl_account, proposal.tax_key) == expected, fixture_id
        assert proposal.source == "booking_history"
