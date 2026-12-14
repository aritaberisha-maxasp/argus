"""The voucher a DATEV booking links to opens here, after Microsoft sign in (#42, BK-03, NF-01).

Every booking ARGUS sends to DATEV carries a voucher link ``<app>/vouchers/<sha256>`` to the
stored original, and an e-invoice also ``<app>/vouchers/<sha256>/xml`` to its XML
(:func:`argus.booking.datev.voucher_link`). Like the other pages there are two kinds of routes:

- **The page** (``/vouchers/<sha256>``, ``/vouchers/<sha256>/xml`` and its script). A fixed
  file without business data, open like the health checks. It signs in through ``/queue``, the
  one address registered in Entra, fetches the file with the person's token and shows it.
- **The file** (``/voucher-files/<sha256>`` and ``/voucher-files/<sha256>/xml``), for anyone
  signed in who may see a case whose voucher it is: finance and admin, and the approver (or
  deputy) of that case. Anyone else gets 404, exactly as for a file ARGUS does not hold, so
  nobody can probe for fingerprints. Without sign in: 401.

Opening a voucher only reads. The original stays as it was stored (#20, GoBD): the file served
is checked against its SHA-256 before it goes out. Every opening is written to the audit log
first, with the person and what they opened (``voucher_opened``, NF-01); if the log cannot be
written, the file is not served. Logs name the person's ID, the fingerprint and case IDs only,
never content (NF-03). Nothing here books or pays (NF-04).
"""

import html
import logging
from collections.abc import Callable
from importlib.resources import files
from typing import Annotated

from fastapi import FastAPI, HTTPException, Path, Request, status
from fastapi.responses import HTMLResponse, Response
from sqlalchemy import Engine

from argus.approvals_page.web import _page_headers
from argus.auth import CurrentUser, SignedInUser, may_view_case
from argus.auth.roles import CaseApprovers
from argus.auth.tokens import TokenVerifier
from argus.cases.store import record_event, unit_of_work
from argus.documents.store import DocumentStore, fingerprint
from argus.queue_page.web import _sign_in_mode
from argus.vouchers.files import (
    VoucherUnreadable,
    cases_with_voucher,
    einvoice_cases,
    read_original,
    stored_original,
    xml_of,
)

log = logging.getLogger(__name__)

STATIC = files("argus.vouchers") / "static"

PAGE_PATH = "/vouchers/{sha256}"
XML_PAGE_PATH = "/vouchers/{sha256}/xml"
ASSET_PATH = "/vouchers/app.js"
FILE_PATH = "/voucher-files/{sha256}"
XML_FILE_PATH = "/voucher-files/{sha256}/xml"
# The route templates of the page: the same fixed file for every voucher.
PAGE_PATHS = frozenset({PAGE_PATH, XML_PAGE_PATH, ASSET_PATH})

Sha256 = Annotated[str, Path(pattern=r"^[0-9a-f]{64}$")]

NOT_HERE = "ARGUS holds no voucher here that you may open"
# Shown in the browser: a PDF or an image. Everything else is a download.
INLINE = frozenset({"application/pdf", "image/png", "image/jpeg"})
EVENT = "voucher_opened"


def render_page(verifier: TokenVerifier | None) -> str:
    meta = "\n".join(
        f'  <meta name="argus-sign-in-{html.escape(k)}" content="{html.escape(v)}">'
        for k, v in _sign_in_mode(verifier).items()
    )
    template = (STATIC / "voucher.html").read_text(encoding="utf-8")
    return template.replace("  <!-- sign in settings -->", meta)


def _file_response(data: bytes, media_type: str, inline: bool, filename: str, sha: str) -> Response:
    return Response(
        data,
        media_type=media_type if inline else "application/octet-stream",
        headers={
            "Cache-Control": "no-store",
            "X-Content-Type-Options": "nosniff",
            "Content-Security-Policy": "sandbox; default-src 'none'",
            "Content-Disposition": "inline" if inline else f'attachment; filename="{filename}"',
            # The fingerprint of the stored original, which the page shows next to its own.
            "X-Argus-Voucher-SHA256": sha,
        },
    )


def install_voucher_page(
    app: FastAPI,
    engine: Callable[[], Engine],
    documents: Callable[[], DocumentStore],
    approvers: CaseApprovers,
) -> None:
    """Add the page and its file routes."""

    def page(request: Request) -> HTMLResponse:
        verifier: TokenVerifier | None = getattr(request.app.state, "token_verifier", None)
        return HTMLResponse(render_page(verifier), headers=_page_headers())

    def asset() -> Response:
        body = (STATIC / "voucher.js").read_bytes()
        return Response(body, media_type="text/javascript; charset=utf-8", headers=_page_headers())

    # The script first, so /vouchers/app.js never reads as a fingerprint.
    app.add_api_route(ASSET_PATH, asset, methods=["GET"], include_in_schema=False)

    def voucher_page(request: Request, sha256: Sha256) -> HTMLResponse:
        return page(request)

    app.add_api_route(PAGE_PATH, voucher_page, methods=["GET"], include_in_schema=False)
    app.add_api_route(XML_PAGE_PATH, voucher_page, methods=["GET"], include_in_schema=False)

    def visible_cases(user: SignedInUser, sha256: str, xml: bool) -> list[int]:
        """The cases with this voucher that the person may see, or 404."""
        with engine().connect() as connection:
            cases = cases_with_voucher(connection, sha256)
            if xml:
                cases = einvoice_cases(connection, cases)
            seen = [
                case_id
                for case_id in cases
                if may_view_case(user, approvers.approvers_of(connection, case_id))
            ]
        if not seen:
            log.info("user %s may not open voucher %s", user.object_id, sha256)
            raise HTTPException(status.HTTP_404_NOT_FOUND, NOT_HERE)
        return seen

    def log_opening(
        user: SignedInUser, sha256: str, document_id: int, cases: list[int], part: str
    ) -> None:
        """Write who opened what into the audit log of each case, before anything is served.
        No log, no file (NF-01)."""
        try:
            with unit_of_work(engine(), user.actor) as db:
                for case_id in cases:
                    record_event(
                        db,
                        EVENT,
                        case_id=case_id,
                        details={
                            "sha256": sha256,
                            "document_id": document_id,
                            "part": part,
                            "name": user.name,
                        },
                    )
        except Exception as problem:
            log.error(
                "opening voucher %s by user %s could not be logged (%s)",
                sha256,
                user.object_id,
                type(problem).__name__,
            )
            raise HTTPException(
                status.HTTP_503_SERVICE_UNAVAILABLE, "the voucher could not be opened right now"
            ) from None

    def unreadable() -> HTTPException:
        return HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE, "the voucher could not be loaded right now"
        )

    @app.get(FILE_PATH)
    def voucher_file(sha256: Sha256, user: CurrentUser) -> Response:
        """The stored original exactly as it came, checked against its SHA-256."""
        cases = visible_cases(user, sha256, xml=False)
        with engine().connect() as connection:
            stored = stored_original(connection, sha256)
        if stored is None:  # a case names it, so the store has it; never serve a guess
            raise HTTPException(status.HTTP_404_NOT_FOUND, NOT_HERE)
        try:
            data = read_original(documents(), sha256)
        except VoucherUnreadable:
            raise unreadable() from None
        log_opening(user, sha256, stored.document_id, cases, "original")
        log.info("user %s opened voucher %s of cases %s", user.object_id, sha256, cases)
        if stored.kind == "email":
            # An invoice written in the email itself: the stored email is its voucher.
            return _file_response(data, "message/rfc822", False, f"argus-{sha256[:12]}.eml", sha256)
        inline = stored.content_type in INLINE
        return _file_response(data, stored.content_type, inline, f"argus-{sha256[:12]}", sha256)

    @app.get(XML_FILE_PATH)
    def voucher_xml(sha256: Sha256, user: CurrentUser) -> Response:
        """The e-invoice XML of the voucher: the XRechnung file itself, or the XML embedded in
        a ZUGFeRD or Factur-X PDF. Always a download, never run in the browser."""
        cases = visible_cases(user, sha256, xml=True)
        with engine().connect() as connection:
            stored = stored_original(connection, sha256)
            if stored is None:
                raise HTTPException(status.HTTP_404_NOT_FOUND, NOT_HERE)
            try:
                xml = xml_of(connection, cases[0], read_original(documents(), sha256))
            except VoucherUnreadable:
                raise unreadable() from None
        log_opening(user, sha256, stored.document_id, cases, "xml")
        log.info("user %s opened the XML of voucher %s of cases %s", user.object_id, sha256, cases)
        response = _file_response(xml, "application/xml", False, f"argus-{sha256[:12]}.xml", sha256)
        response.headers["X-Argus-XML-SHA256"] = fingerprint(xml)
        return response
