"""The exception queue for Benjamin, after Microsoft sign in (#126, EX-01, EX-02, NF-03).

Two kinds of routes:

- **The page** (``/queue`` and its script, style and the Microsoft sign in library). It is the
  same fixed file for everyone and holds no business data, so it is public like the health
  checks. In the browser it signs the person in with Microsoft (ADR 0008) and then asks the
  routes below for the data, sending the access token.
- **The data** (``/exceptions/...``). Only a signed in person with the finance role (Benjamin)
  or the admin role (Arita) gets it. An approver gets 403, someone without a token 401.
- **The correction** (``POST /exceptions/{id}/correction``, #112). The same two roles correct
  the invoice number, amount and currency of a case that waits with values to check. The
  database keeps who, when and why and refuses a job or a blank reason (migration 0013).
- **The account** (``POST /exceptions/{id}/account``, #37). The same two roles enter the G/L
  account and tax key of a case for which ARGUS had no booking history to propose from. The
  database keeps who, when and why and refuses a job or a blank reason (migration 0019).
- **The answer** (``POST /exceptions/{id}/answer``, #192). The same two roles answer the
  question an approver sent back, and the invoice goes back to that approver with a new
  approval request, or they reject the invoice. The database keeps who, when and the text,
  and refuses a job or a text shorter than three characters (migration 0022).

Logs name only IDs, never a sender, subject or file name (NF-03).
"""

import html
import json
import logging
import re
from collections.abc import Callable
from dataclasses import asdict
from datetime import datetime
from decimal import Decimal
from importlib.resources import files
from typing import Annotated, Any, Literal
from urllib.parse import quote

from fastapi import Depends, FastAPI, HTTPException, Request, status
from fastapi.responses import HTMLResponse, Response
from pydantic import BaseModel, Field
from sqlalchemy import Engine

from argus.approvals_page.query import TEXT_MAX as ANSWER_MAX
from argus.approvals_page.query import (
    BadText,
    NotAnswerable,
    OtherExceptionOpen,
)
from argus.approvals_page.query import answer as answer_query
from argus.approvals_page.query import reject as reject_query
from argus.auth import Role, SignedInUser, require_role
from argus.auth.tokens import LOCAL_HOSTS, TokenVerifier
from argus.cases.money import to_cents
from argus.cases.store import CaseRuleBroken, unit_of_work
from argus.documents.store import DocumentStore
from argus.intake.accounts import (
    BadAccount,
    Chart,
    EnteredBy,
    NotEnterable,
    check_entered,
    enter_account,
)
from argus.intake.corrections import (
    BadCorrection,
    CorrectedBy,
    Correction,
    NotCorrectable,
    correct_flagged_values,
)
from argus.queue_page.run_endings import MAX_COMMENT as RUN_COMMENT_MAX
from argus.queue_page.run_endings import BadComment, NotARunException, end_run_exception
from argus.queue_page.views import (
    ExceptionDetail,
    QueueRow,
    email_files,
    open_exception_detail,
    queue_rows,
    read_email,
)

log = logging.getLogger(__name__)

STATIC = files("argus.queue_page") / "static"

# The page and the files it loads. Fixed files without business data, open like /health.
# The fonts are Geist and Geist Mono (SIL Open Font License, geist.LICENSE), served from here
# so the page loads nothing from another site (#152).
_ASSETS = {
    "/queue/app.js": ("app.js", "text/javascript; charset=utf-8"),
    "/queue/app.css": ("app.css", "text/css; charset=utf-8"),
    "/queue/msal-browser.min.js": ("msal-browser.min.js", "text/javascript; charset=utf-8"),
    "/queue/favicon.svg": ("favicon.svg", "image/svg+xml"),
    "/queue/favicon-16.svg": ("favicon-16.svg", "image/svg+xml"),
    "/queue/Geist-Regular.woff2": ("Geist-Regular.woff2", "font/woff2"),
    "/queue/Geist-Medium.woff2": ("Geist-Medium.woff2", "font/woff2"),
    "/queue/Geist-SemiBold.woff2": ("Geist-SemiBold.woff2", "font/woff2"),
    "/queue/GeistMono-Regular.woff2": ("GeistMono-Regular.woff2", "font/woff2"),
    "/queue/GeistMono-Medium.woff2": ("GeistMono-Medium.woff2", "font/woff2"),
    "/queue/geist.LICENSE": ("geist.LICENSE", "text/plain; charset=utf-8"),
}
PAGE_PATHS = frozenset({"/queue"} | set(_ASSETS))

# Benjamin works the queue (#18, question 6); Arita runs ARGUS. Approvers do not see it.
QueueReader = Annotated[SignedInUser, Depends(require_role(Role.FINANCE, Role.ADMIN))]

_SAFE_CONTENT_TYPE = re.compile(r"^[a-z0-9][a-z0-9.+-]*/[a-z0-9][a-z0-9.+-]*$")

# An amount as a person types it: 1190, 1190.00 or 1190,00. A credit note may carry a minus as
# printed; an incoming invoice may not (checked against the case kind).
# No thousands separators, so "1.190" is never read as 1.19 or 1190 by mistake.
_AMOUNT = re.compile(r"^-?\d{1,12}(?:[.,]\d{1,2})?$")


class CorrectionForm(BaseModel):
    """What the person enters on the queue page (#112). Checked again by the database."""

    document_number: str
    gross_amount: str
    currency: str
    reason: str


class AccountForm(BaseModel):
    """What the person enters on the queue page (#37). Checked again by the database."""

    gl_account: str
    tax_key: str
    reason: str
    # "No tax key on purpose": needed with a blank tax key (#41).
    no_tax_key: bool = False


class AnswerForm(BaseModel):
    """The answer to an approver's question, or the reason to reject the invoice (#192)."""

    choice: Literal["answer", "reject"]
    # Longer than the stored limit, so a long text gets the plain sentence, not a 422 list.
    text: Annotated[str, Field(max_length=ANSWER_MAX * 4)]


class RunCheckedForm(BaseModel):
    """The comment of a person who checked a payment run exception (#50)."""

    # Longer than the stored limit, so a long text gets the plain sentence, not a 422 list.
    comment: Annotated[str, Field(max_length=RUN_COMMENT_MAX * 4)]


OTHER_OPEN = (
    "This case has another open exception. Resolve that one first, then answer the question."
)


def parse_correction(form: CorrectionForm) -> Correction:
    """The form as a correction, or ValueError with a sentence for the person."""
    number = form.document_number.strip()
    if not 1 <= len(number) <= 100 or "|" in number:
        raise ValueError("Enter the invoice number as printed on the invoice.")
    amount = form.gross_amount.strip().replace(" ", "")
    if not _AMOUNT.match(amount):
        raise ValueError(
            "Enter the gross amount without thousands separators and with at most two"
            " decimals, for example 1190,00."
        )
    cents = to_cents(Decimal(amount.replace(",", ".")))
    if cents == 0:
        raise ValueError("The gross amount cannot be zero.")
    currency = form.currency.strip().upper()
    if not re.fullmatch(r"[A-Z]{3}", currency):
        raise ValueError("Enter the currency as its three letter code, for example EUR.")
    reason = form.reason.strip()
    if not 3 <= len(reason) <= 500:
        raise ValueError("Say briefly why you correct the values (3 to 500 characters).")
    return Correction(number, cents, currency, reason)


def _page_headers() -> dict[str, str]:
    # The sign in library talks to Microsoft's sign in address, everything else stays here.
    login = "https://login.microsoftonline.com"
    return {
        "Content-Security-Policy": (
            "default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self' data:; "
            "font-src 'self'; "
            f"connect-src 'self' {login}; frame-src {login}; base-uri 'none'; "
            "form-action 'none'; frame-ancestors 'none'"
        ),
        "X-Content-Type-Options": "nosniff",
        "Referrer-Policy": "no-referrer",
        "Cache-Control": "no-store",
    }


def _data_headers() -> dict[str, str]:
    return {"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"}


def _sign_in_mode(verifier: TokenVerifier | None) -> dict[str, str]:
    """What the page needs to sign people in. None of it is secret (docs/operations/sign-in.md).
    With the local fake (standins/entra) there is no Microsoft sign in page, so the page asks
    for a token from the fake instead."""
    if verifier is None:
        return {"mode": "off"}
    s = verifier.settings
    local = any(s.authority.startswith(f"http://{host}") for host in LOCAL_HOSTS)
    return {
        "mode": "token" if local else "microsoft",
        "authority": f"{s.authority}/{s.tenant_id}",
        "client-id": s.api_client_id,
        "scope": f"api://{s.api_client_id}/{s.scope}",
    }


def render_page(verifier: TokenVerifier | None) -> str:
    meta = "\n".join(
        f'  <meta name="argus-sign-in-{html.escape(k)}" content="{html.escape(v)}">'
        for k, v in _sign_in_mode(verifier).items()
    )
    template = (STATIC / "queue.html").read_text(encoding="utf-8")
    return template.replace("  <!-- sign in settings -->", meta)


def _iso(moment: datetime | None) -> str | None:
    return moment.isoformat() if moment is not None else None


def row_json(row: QueueRow) -> dict[str, Any]:
    return {**asdict(row), "opened_at": _iso(row.opened_at)}


def detail_json(detail: ExceptionDetail) -> dict[str, Any]:
    out = asdict(detail)
    out["opened_at"] = _iso(detail.opened_at)
    out["received_at"] = _iso(detail.received_at)
    if out["case"] is not None:
        out["case"]["escalated_at"] = _iso(detail.case.escalated_at if detail.case else None)
    for f in out["files"]:
        f["fingerprint"] = f.pop("sha256")
    return out


def _download_name(document_id: int, kind: str, filename: str | None) -> str:
    """A header value that cannot break the response: an ASCII fallback plus the real name
    encoded as RFC 5987 allows."""
    fallback = f"argus-{document_id}.eml" if kind == "email" else f"argus-{document_id}"
    real = filename or fallback
    return f"attachment; filename=\"{fallback}\"; filename*=UTF-8''{quote(real, safe='')}"


def install_queue_page(
    app: FastAPI,
    engine: Callable[[], Engine],
    documents: Callable[[], DocumentStore],
    chart: Chart = Chart.SKR03,
) -> None:
    @app.get("/queue", include_in_schema=False)
    def queue_page(request: Request) -> HTMLResponse:
        verifier: TokenVerifier | None = getattr(request.app.state, "token_verifier", None)
        return HTMLResponse(render_page(verifier), headers=_page_headers())

    for path, (name, media_type) in _ASSETS.items():

        def asset(name: str = name, media_type: str = media_type) -> Response:
            body = (STATIC / name).read_bytes()
            return Response(body, media_type=media_type, headers=_page_headers())

        app.add_api_route(path, asset, methods=["GET"], include_in_schema=False)

    @app.get("/exceptions")
    def list_exceptions(user: QueueReader) -> Response:
        """Every open exception, oldest first (EX-01)."""
        with engine().connect() as connection:
            rows = queue_rows(connection)
        log.info("user %s listed the exception queue (%d open)", user.object_id, len(rows))
        return _json({"exceptions": [row_json(r) for r in rows]})

    @app.get("/exceptions/{exception_id}")
    def read_exception(exception_id: int, user: QueueReader) -> Response:
        """One open exception: why ARGUS stopped, the case and the original email (EX-02)."""
        with engine().connect() as connection:
            detail = open_exception_detail(connection, exception_id)
        if detail is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "no such open exception")
        body = detail_json(detail)
        body["email"], body["email_problem"] = None, None
        raw = next((f for f in detail.files if f.kind == "email"), None)
        if raw is not None:
            try:
                body["email"] = asdict(read_email(documents().get(raw.sha256)))
            except Exception as problem:
                # The type of problem only: its message could name the file (NF-03).
                log.error(
                    "exception %s: stored email %s could not be read (%s)",
                    exception_id,
                    raw.document_id,
                    type(problem).__name__,
                )
                body["email_problem"] = "The stored email could not be loaded right now."
        elif detail.email_id is not None:
            body["email_problem"] = "No stored copy of this email is recorded."
        log.info("user %s opened exception %s", user.object_id, exception_id)
        return _json(body)

    @app.post("/exceptions/{exception_id}/correction")
    def correct_values(exception_id: int, form: CorrectionForm, user: QueueReader) -> Response:
        """Correct the invoice number, gross amount and currency of a case with values to check,
        then check it for duplicates again (#112, EX-01, IN-10)."""
        try:
            correction = parse_correction(form)
        except ValueError as problem:
            return _json({"problem": str(problem)}, status.HTTP_422_UNPROCESSABLE_ENTITY)
        by = CorrectedBy(user.actor, user.name, user.sign_in_address)
        try:
            with unit_of_work(engine(), user.actor) as db:
                done = correct_flagged_values(db, exception_id, correction, by)
        except BadCorrection as problem:
            return _json({"problem": str(problem)}, status.HTTP_422_UNPROCESSABLE_ENTITY)
        except NotCorrectable:
            raise HTTPException(
                status.HTTP_404_NOT_FOUND, "no open exception with values to check"
            ) from None
        except CaseRuleBroken as refusal:
            # The database's sentence names IDs only, never the values or the reason.
            log.warning(
                "user %s: correction for exception %s refused (%s)",
                user.object_id,
                exception_id,
                type(refusal).__name__,
            )
            return _json(
                {"problem": f"ARGUS refused the correction: {refusal}."},
                status.HTTP_409_CONFLICT,
            )
        log.info(
            "user %s corrected case %s (exception %s, correction %s, duplicate of %s)",
            user.object_id,
            done.case_id,
            exception_id,
            done.correction_id,
            done.duplicate_of,
        )
        return _json(
            {
                "case_id": done.case_id,
                "correction_id": done.correction_id,
                "duplicate_of": done.duplicate_of,
                "outcome": "duplicate" if done.duplicate_of is not None else "continues",
            }
        )

    @app.post("/exceptions/{exception_id}/account")
    def enter_gl_account(exception_id: int, form: AccountForm, user: QueueReader) -> Response:
        """Enter the G/L account and tax key of a case ARGUS could not propose them for, and
        let it carry on (#37, PR-04, EX-01)."""
        try:
            entered = check_entered(
                chart, form.gl_account, form.tax_key, form.reason, no_tax_key=form.no_tax_key
            )
        except BadAccount as problem:
            return _json({"problem": str(problem)}, status.HTTP_422_UNPROCESSABLE_ENTITY)
        by = EnteredBy(user.actor, user.name, user.sign_in_address)
        try:
            with unit_of_work(engine(), user.actor) as db:
                done = enter_account(db, exception_id, entered, by, chart)
        except NotEnterable:
            raise HTTPException(
                status.HTTP_404_NOT_FOUND, "no open exception without an account proposal"
            ) from None
        except CaseRuleBroken as refusal:
            # The database's sentence names IDs only, never the values or the reason.
            log.warning(
                "user %s: account for exception %s refused (%s)",
                user.object_id,
                exception_id,
                type(refusal).__name__,
            )
            return _json(
                {"problem": f"ARGUS refused the account: {refusal}."},
                status.HTTP_409_CONFLICT,
            )
        log.info(
            "user %s entered the account of case %s (exception %s, proposal %s)",
            user.object_id,
            done.case_id,
            exception_id,
            done.proposal_id,
        )
        return _json({"case_id": done.case_id, "proposal_id": done.proposal_id})

    @app.post("/exceptions/{exception_id}/answer")
    def answer_approver(exception_id: int, form: AnswerForm, user: QueueReader) -> Response:
        """Answer the question an approver sent back, so the invoice goes back to them with a
        new approval request, or reject the invoice (#192, AP-03, AP-05, EX-01)."""
        try:
            with unit_of_work(engine(), user.actor) as db:
                if form.choice == "answer":
                    done = answer_query(db, exception_id, form.text)
                else:
                    done = reject_query(db, exception_id, form.text)
        except BadText as problem:
            return _json({"problem": str(problem)}, status.HTTP_422_UNPROCESSABLE_ENTITY)
        except NotAnswerable:
            raise HTTPException(
                status.HTTP_404_NOT_FOUND, "no open question from an approver"
            ) from None
        except OtherExceptionOpen:
            return _json({"problem": OTHER_OPEN}, status.HTTP_409_CONFLICT)
        except CaseRuleBroken as refusal:
            # The database's sentence names IDs only, never the question or the answer.
            log.warning(
                "user %s: answer to exception %s refused (%s)",
                user.object_id,
                exception_id,
                type(refusal).__name__,
            )
            return _json(
                {"problem": f"ARGUS refused the answer: {refusal}."},
                status.HTTP_409_CONFLICT,
            )
        log.info(
            "user %s ended approver question %s of case %s as %s (new request %s)",
            user.object_id,
            exception_id,
            done.case_id,
            done.outcome.value,
            done.request_id,
        )
        return _json(
            {
                "case_id": done.case_id,
                "outcome": done.outcome.value,
                "request_id": done.request_id,
                "sent_to": done.recipient_name,
            }
        )

    @app.post("/exceptions/{exception_id}/run-checked")
    def end_run_exception_route(
        exception_id: int, form: RunCheckedForm, user: QueueReader
    ) -> Response:
        """End a payment run exception as checked, with a comment (#50, review of PR 236).
        Payments are Benjamin's: only finance ends one, like a hold (#47). An admin sees the
        exception and gets a plain sentence instead."""
        if Role.FINANCE not in user.roles:
            return _json(
                {"problem": "Only finance can close a payment run exception."},
                status.HTTP_409_CONFLICT,
            )
        try:
            with unit_of_work(engine(), user.actor) as db:
                done = end_run_exception(db, exception_id, form.comment)
        except BadComment as problem:
            return _json({"problem": str(problem)}, status.HTTP_422_UNPROCESSABLE_ENTITY)
        except NotARunException:
            raise HTTPException(
                status.HTTP_404_NOT_FOUND, "no open payment run exception"
            ) from None
        except CaseRuleBroken as refusal:
            log.warning(
                "user %s: ending run exception %s refused (%s)",
                user.object_id,
                exception_id,
                type(refusal).__name__,
            )
            return _json({"problem": f"ARGUS refused it: {refusal}."}, status.HTTP_409_CONFLICT)
        log.info(
            "user %s ended payment run exception %s of run %s as checked",
            user.object_id,
            exception_id,
            done.run_id,
        )
        return _json({"exception_id": done.exception_id, "run_id": done.run_id})

    @app.get("/exceptions/{exception_id}/files/{document_id}")
    def download_file(exception_id: int, document_id: int, user: QueueReader) -> Response:
        """One file of the exception's email, exactly as stored (#20). Always as a download,
        never shown inline, so an HTML file from a sender cannot run in this site."""
        not_found = HTTPException(status.HTTP_404_NOT_FOUND, "no such file")
        with engine().connect() as connection:
            detail = open_exception_detail(connection, exception_id)
            if detail is None or detail.email_id is None:
                raise not_found
            found = next(
                (
                    f
                    for f in email_files(connection, detail.email_id, None)
                    if f.document_id == document_id
                ),
                None,
            )
        if found is None:
            raise not_found
        try:
            data = documents().get(found.sha256)
        except Exception as problem:
            log.error(
                "exception %s: file %s could not be read (%s)",
                exception_id,
                document_id,
                type(problem).__name__,
            )
            raise HTTPException(
                status.HTTP_503_SERVICE_UNAVAILABLE, "the file could not be loaded right now"
            ) from None
        content_type = (
            found.content_type.lower()
            if _SAFE_CONTENT_TYPE.match(found.content_type.lower())
            else "application/octet-stream"
        )
        log.info(
            "user %s downloaded file %s of exception %s", user.object_id, document_id, exception_id
        )
        return Response(
            data,
            media_type=content_type,
            headers={
                **_data_headers(),
                "Content-Disposition": _download_name(document_id, found.kind, found.filename),
                "Content-Security-Policy": "sandbox; default-src 'none'",
            },
        )


def _json(body: dict[str, Any], status_code: int = status.HTTP_200_OK) -> Response:
    return Response(
        json.dumps(body, default=str),
        status_code=status_code,
        media_type="application/json",
        headers=_data_headers(),
    )
