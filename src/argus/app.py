"""The ARGUS web app (ADR 0001)."""

import logging
import os
from collections.abc import Callable
from functools import partial
from pathlib import Path
from typing import Annotated

from alembic.script import ScriptDirectory
from fastapi import Depends, FastAPI, HTTPException, status
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import Engine, text
from sqlalchemy.exc import NoResultFound

from argus import __version__
from argus.approvals_page.web import PAGE_PATHS as APPROVALS_PAGE_PATHS
from argus.approvals_page.web import install_approvals_page
from argus.approvers import ApproverTable
from argus.approvers.web import install_approver_routes
from argus.auth import (
    CaseApprovers,
    CurrentUser,
    Role,
    SignedInUser,
    TokenVerifier,
    install_sign_in,
    may_view_case,
    require_role,
    verifier_from_env,
)
from argus.cases.model import CaseKind, CaseStatus
from argus.cases.store import CaseRuleBroken, get_case
from argus.connections import connections_from_env
from argus.db import engine_from_env
from argus.documents.store import AzureDocumentStore, DocumentStore
from argus.intake.accounts import chart_from_env
from argus.intake.graph import GraphClient
from argus.intake.mode import (
    REASON_MAX,
    REASON_MIN,
    IntakeMode,
    SwitchedBy,
    intake_mode,
    switch_intake_mode,
    trimmed_reason,
)
from argus.intake.shadow import PersonFolders, ShadowReport, shadow_report
from argus.invoices_page.web import PAGE_PATHS as INVOICES_PAGE_PATHS
from argus.invoices_page.web import install_invoices_page
from argus.mailbox_page.web import MAILBOX_PAGE_CALLS, install_mailbox_page
from argus.queue_page.web import PAGE_PATHS, install_queue_page
from argus.secrets import EnvironmentSecretStore
from argus.vouchers.web import PAGE_PATHS as VOUCHER_PAGE_PATHS
from argus.vouchers.web import install_voucher_page

log = logging.getLogger(__name__)

# The commit the image was built from. The deploy pipeline bakes it in (#81) and the smoke
# test checks it, so a smoke test can never pass on the previous version by mistake.
BUILD_ENV = "ARGUS_BUILD"
MIGRATIONS = Path(__file__).resolve().parent / "db" / "migrations"


class Health(BaseModel):
    status: str
    version: str
    build: str


class DatabaseHealth(BaseModel):
    status: str
    role: str | None = None
    revision: str | None = None
    head: str | None = None


class Me(BaseModel):
    object_id: str
    name: str
    roles: list[Role]


class CaseView(BaseModel):
    """What a signed in person may see of a case: its status at any time (NF-05)."""

    id: int
    kind: CaseKind
    status: CaseStatus
    document_number: str | None
    gross_cents: int | None
    currency: str | None


class ModeView(BaseModel):
    """Whether ARGUS only proposes routes (shadow) or acts on the mailbox (live) (#72), and
    whether the person asking may switch it, so the page shows the switch only to the admin
    (#134). The server checks the role again on every switch."""

    mode: IntakeMode
    may_switch: bool


BLANK_REASON = (
    "Please give a reason of at least 3 characters. Spaces, tabs and line breaks alone do not "
    "count."
)


class ModeChange(BaseModel):
    mode: IntakeMode
    # Why, for example "shadow report of 21 Nov, no invoice to Other". Kept in the audit log,
    # trimmed. Spaces, tabs or line breaks alone are no reason (#170).
    reason: str = Field(max_length=REASON_MAX)

    @field_validator("reason")
    @classmethod
    def reason_is_not_blank(cls, reason: str) -> str:
        reason = trimmed_reason(reason)
        if len(reason) < REASON_MIN:
            raise ValueError(BLANK_REASON)
        return reason


class ModeChanged(BaseModel):
    mode: IntakeMode
    changed: bool  # False when ARGUS already ran in that mode; nothing was logged then


# Only the admin (Arita) may switch to live mode, and back (#72, ADR 0008).
Admin = Annotated[SignedInUser, Depends(require_role(Role.ADMIN))]
# The shadow report shows which emails ARGUS got wrong, so only finance and admin see it. The
# mode itself is shown to the same two roles on the queue page (#134).
FinanceOrAdmin = Annotated[SignedInUser, Depends(require_role(Role.FINANCE, Role.ADMIN))]


# Routes anyone may call. They carry no business data: the health checks, and the exception
# queue page and the invoice status page (#62) with their script and style, which are the same
# fixed files for everyone and fetch their data with the person's token (#126). Every other
# route needs sign in, and a test walks all routes to make sure (#23).
# The approval page (#38) too: the email links to /approvals/<case ID>, which is the same fixed
# file for every case number. So is the voucher page (#42), which a DATEV booking links to.
PUBLIC_PATHS = (
    frozenset({"/health", "/health/database"})
    | PAGE_PATHS
    | INVOICES_PAGE_PATHS
    | APPROVALS_PAGE_PATHS
    | VOUCHER_PAGE_PATHS
)


def migrations_head() -> str | None:
    """The newest migration shipped with this version of ARGUS."""
    return ScriptDirectory(str(MIGRATIONS)).get_current_head()


def documents_from_env() -> DocumentStore:
    """The document store of #20. Its connection string comes from Key Vault in Azure."""
    return AzureDocumentStore.from_secrets(EnvironmentSecretStore())


def create_app(
    engine_factory: Callable[[], Engine] = engine_from_env,
    *,
    sign_in: Callable[[], TokenVerifier | None] = verifier_from_env,
    case_approvers: CaseApprovers | None = None,
    documents_factory: Callable[[], DocumentStore] = documents_from_env,
    demo_graph: Callable[[], GraphClient] | None = None,
) -> FastAPI:
    """``demo_graph`` builds the Graph client for the demo mailbox page; tests pass one wired
    to the fake Graph. By default it comes from the demo settings."""
    # Refuse to start when demo mode and the real Microsoft 365, DATEV or Wise settings mix
    # (#124, ADR 0009). The error names the settings, never their values.
    connections = connections_from_env()
    # No generated API pages: they would be routes without sign in.
    app = FastAPI(
        title="ARGUS", version=__version__, docs_url=None, redoc_url=None, openapi_url=None
    )
    install_sign_in(app, sign_in())
    # Who decides on a case comes from the approver table (#34): the vendor's approver, and the
    # deputy while the approver is away. Tests pass their own.
    approvers = case_approvers or ApproverTable()
    engines: list[Engine] = []
    stores: list[DocumentStore] = []

    def engine() -> Engine:
        if not engines:
            engines.append(engine_factory())
        return engines[0]

    def documents() -> DocumentStore:
        if not stores:
            stores.append(documents_factory())
        return stores[0]

    install_queue_page(app, engine, documents, chart_from_env(os.environ))
    install_invoices_page(app, engine)
    install_approvals_page(app, engine, documents, chart_from_env(os.environ))
    install_approver_routes(app, engine)
    install_voucher_page(app, engine, documents, approvers)
    # The fake mailbox page exists in demo mode only; otherwise its routes answer 404 (#135).
    if connections.demo:
        install_mailbox_page(
            app, demo_graph or partial(connections.graph_client, calls=MAILBOX_PAGE_CALLS)
        )

    @app.get("/health")
    def health() -> Health:
        return Health(status="ok", version=__version__, build=os.environ.get(BUILD_ENV, "dev"))

    @app.get("/health/database", response_model=DatabaseHealth)
    def database_health() -> JSONResponse:
        """Ready only when the app can sign in as itself and the database runs the migrations
        this version expects (#81). The deploy smoke test calls this."""
        head = migrations_head()
        try:
            with engine().connect() as connection:
                role: str = connection.execute(text("select current_user")).scalar_one()
                revision: str | None = connection.execute(
                    text("select version_num from alembic_version")
                ).scalar_one_or_none()
        except Exception:
            # The reason goes to the log only. The answer is public and names nothing inside.
            log.exception("database health check failed")
            body = DatabaseHealth(status="unreachable", head=head)
            return JSONResponse(body.model_dump(), status_code=503)
        status = "ok" if revision == head else "behind"
        body = DatabaseHealth(status=status, role=role, revision=revision, head=head)
        return JSONResponse(body.model_dump(), status_code=200 if status == "ok" else 503)

    @app.get("/me")
    def me(user: CurrentUser) -> Me:
        """Who is signed in and which ARGUS roles they have."""
        return Me(object_id=user.object_id, name=user.name, roles=sorted(user.roles))

    @app.get("/cases/{case_id}")
    def read_case(case_id: int, user: CurrentUser) -> CaseView:
        """One case, if the signed in person may see it. A case they may not see answers
        exactly like one that does not exist, so nobody learns which IDs are taken."""
        not_found = HTTPException(status.HTTP_404_NOT_FOUND, "no such case")
        with engine().connect() as connection:
            try:
                case = get_case(connection, case_id)
            except NoResultFound:
                raise not_found from None
            if not may_view_case(user, approvers.approvers_of(connection, case_id)):
                log.info("user %s may not see case %s", user.object_id, case_id)
                raise not_found
        return CaseView(
            id=case.id,
            kind=case.kind,
            status=case.status,
            document_number=case.document_number,
            gross_cents=case.gross_cents,
            currency=case.currency,
        )

    @app.get("/intake/mode")
    def read_mode(user: FinanceOrAdmin) -> ModeView:
        """Whether ARGUS runs in shadow or live mode. Finance and admin see it on the queue
        page; a person without either role gets nothing (#134, NF-03)."""
        with engine().connect() as connection:
            mode = intake_mode(connection)
        return ModeView(mode=mode, may_switch=Role.ADMIN in user.roles)

    @app.put("/intake/mode")
    def change_mode(change: ModeChange, user: Admin) -> ModeChanged:
        """Switch between shadow and live mode. Only the admin may, and must give a reason. The
        database writes the switch into the audit log with their Entra object ID, their name
        and sign in address as they are now, and the reason (#72, ADR 0008)."""
        by = SwitchedBy(
            actor=user.actor,
            name=user.name,
            reason=change.reason,  # already trimmed
            sign_in_address=user.sign_in_address,
        )
        try:
            changed = switch_intake_mode(engine(), by, change.mode)
        except CaseRuleBroken as refusal:
            # The database checks the name and the reason again (migration 0017). Its sentence
            # names no values, so it goes back as it is: a 422 the page can show, not a server
            # error (#170).
            raise HTTPException(
                status.HTTP_422_UNPROCESSABLE_ENTITY, f"ARGUS refused the switch: {refusal}."
            ) from None
        if changed:
            # Who and why are in the audit log; the app log only says that it happened.
            log.warning("ARGUS was switched to %s mode", change.mode)
        return ModeChanged(mode=change.mode, changed=changed)

    @app.get("/intake/shadow-report")
    def read_shadow_report(user: FinanceOrAdmin) -> ShadowReport:
        """What ARGUS proposed in shadow mode against what the person did, per category, and
        every invoice ARGUS would have sent to Other (#72). Warns when the folder list is
        missing or incomplete, so an empty list never reads as an all clear by mistake."""
        with engine().connect() as connection:
            return shadow_report(connection, PersonFolders.from_environment())

    return app


app = create_app()
