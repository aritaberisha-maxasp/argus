"""Keep the link to the e-invoice XML with every DATEV booking of an e-invoice (#42).

Covers BK-03, NF-01 and NF-02. NF-04: nothing here pays.

Every booking already carries a voucher link to the stored original (0025). For an e-invoice
(XRechnung, ZUGFeRD, Factur-X) the booking now also carries a link to the XML, which is what
ARGUS booked from (ADR 0006). This migration holds the rules for it:

- ``datev_booking.xml_link`` is the voucher link plus ``/xml``, or empty. It is set for every
  attempt on a case read from an e-invoice XML, and for no other case, so the trail always
  shows where the XML is.
- Like every other value of an attempt, it never changes once the attempt is written.
- The audit event of a new attempt (``datev_booking_sent``, or ``booked_in_datev`` when it was
  found before sending) carries it, so the case trail shows it.

Opening a voucher writes the event ``voucher_opened`` from the app with the person's name; it
needs no rule here, and the stored original is never written (0003 keeps it append only).

Every statement can run twice. A downgrade keeps everything once a booking with an XML link
exists, because it is part of the audit trail (NF-01), as 0019 to 0029 do.

Revision ID: 0030
Revises: 0029
Create Date: 2026-12-12
"""

import importlib.util
from pathlib import Path
from types import ModuleType

from alembic import op
from sqlalchemy import Connection, text

from argus.db import run_script

revision = "0030"
down_revision = "0029"
branch_labels = None
depends_on = None


def _earlier(prefix: str) -> ModuleType:
    """An earlier migration of this folder, to reuse its SQL instead of copying it."""
    (path,) = Path(__file__).parent.glob(f"{prefix}_*.py")
    spec = importlib.util.spec_from_file_location(f"argus_migration_{prefix}", path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"migration {prefix} cannot be read")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _replaced(original: str, old: str, new: str, where: str) -> str:
    if original.count(old) != 1:
        raise RuntimeError(f"{where} no longer reads as expected")
    return original.replace(old, new)


# ---------------------------------------------------------------- the booking guard (0029)

OLD_EINVOICE = """  -- #44: a case in another currency is booked in EUR at the Wise rate of now."""
NEW_EINVOICE = """  -- #42: an e-invoice is booked with the link to its XML, no other case is.
  if (new.xml_link is not null) is distinct from exists (
       select 1 from invoice_reading r
       where r.case_id = new.case_id and r.role = 'invoice' and r.document_id is not null
         and r.reading ->> 'reader' = 'einvoice_xml') then
    raise exception 'case % is booked with the link to its XML exactly when it is an '
      'e-invoice', new.case_id;
  end if;
  -- #44: a case in another currency is booked in EUR at the Wise rate of now."""

OLD_UNCHANGED = """          (old.original_currency, old.original_net_minor, old.original_vat_minor,
           old.original_gross_minor, old.wise_rate, old.wise_rate_time) then"""
NEW_UNCHANGED = """          (old.original_currency, old.original_net_minor, old.original_vat_minor,
           old.original_gross_minor, old.wise_rate, old.wise_rate_time)
       or new.xml_link is distinct from old.xml_link then"""


def _booking_guard(*, widened: bool) -> str:
    original: str = _earlier("0029")._booking_guard(widened=True)
    if not widened:
        return original
    guard = _replaced(original, OLD_EINVOICE, NEW_EINVOICE, "datev_booking_guard of 0029")
    return _replaced(guard, OLD_UNCHANGED, NEW_UNCHANGED, "datev_booking_guard of 0029")


# ------------------------------------------------------------------- the audit event (0029)

OLD_AUDIT = """              'voucher_link', new.voucher_link, 'reference', new.reference,"""
NEW_AUDIT = """              'voucher_link', new.voucher_link, 'xml_link', new.xml_link,
              'reference', new.reference,"""


def _booking_audit(*, widened: bool) -> str:
    original: str = _earlier("0029")._booking_audit(widened=True)
    if not widened:
        return original
    return _replaced(original, OLD_AUDIT, NEW_AUDIT, "datev_booking_audit of 0029")


UPGRADE = r"""
alter table datev_booking add column if not exists xml_link text;

alter table datev_booking drop constraint if exists datev_booking_xml_link;
alter table datev_booking add constraint datev_booking_xml_link check (
  xml_link is null or xml_link = voucher_link || '/xml');

grant insert (xml_link) on datev_booking to argus_app;
"""

DOWNGRADE_CHECK = r"""
-- A booking with an XML link is part of the audit trail (NF-01). With any in the database
-- everything stays, as 0019 to 0029 do: code from before 0030 never writes it, and the
-- upgrade picks the rules up again.
do $$ begin
  if exists (select 1 from datev_booking where xml_link is not null) then
    raise notice 'bookings with an XML link exist; the column and its rules stay (NF-01)';
    perform set_config('argus.keep_0030', 'yes', true);
  end if;
end $$;
"""

DOWNGRADE_DROP = r"""
alter table datev_booking drop constraint if exists datev_booking_xml_link;
alter table datev_booking drop column if exists xml_link;
"""


def _kept(bind: Connection) -> bool:
    """Whether the downgrade keeps 0030's rules, because data stands on them."""
    found = bind.execute(text("select current_setting('argus.keep_0030', true)"))
    return found.scalar_one() == "yes"


def upgrade() -> None:
    run_script(
        op.get_bind(),
        UPGRADE + _booking_guard(widened=True) + "\n" + _booking_audit(widened=True),
    )


def downgrade() -> None:
    bind = op.get_bind()
    run_script(bind, DOWNGRADE_CHECK)
    if _kept(bind):
        return
    run_script(
        bind,
        _booking_guard(widened=False)
        + "\n"
        + _booking_audit(widened=False)
        + "\n"
        + DOWNGRADE_DROP,
    )
