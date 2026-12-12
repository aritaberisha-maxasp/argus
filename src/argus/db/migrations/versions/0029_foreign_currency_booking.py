"""Book invoices and credit notes in another currency in EUR at the Wise rate (#44).

Covers BK-04, AR-05, EX-01, EX-03 and NF-01. NF-04: nothing here pays.

Until now the database refused to book a case in another currency than EUR (0025). The booking
job (:mod:`argus.booking`) now reads the Wise rate right before it books and converts the
amounts to EUR (:mod:`argus.booking.currency`). This migration holds the rules for that:

- ``datev_booking`` keeps the conversion with every attempt: the original currency, net, VAT
  and gross in that currency (with the case's sign), the Wise rate and its time. All six are
  set together, or none for a booking in EUR. The EUR amounts must be the original gross and VAT
  times the rate, each rounded half up to cents (half away from zero), and net is gross minus
  VAT (``datev_booking_converted``). The original gross must be the case's own amount, and the
  original currency the case's currency.
- The rate must be from the time of booking: at most an hour before the attempt is written and
  at most 5 minutes after (as 0023 allows for the approval rate, ADR 0004). A rate from the
  first approval (#39) is never used for booking, and the approval amount does not change.
- The audit event of a new attempt (``datev_booking_sent``, or ``booked_in_datev`` when it was
  found before sending) carries the conversion, so the case trail shows it.
- **No rate for a day.** The exception reason ``wise_rate_missing`` (0026) may now also be
  opened by the booking job (``system:datev-booking``), on an approved incoming invoice or
  credit note in another currency than EUR. The job opens it one working day after the case
  became Approved. It still ends in two ways only: ``retried`` by the job that opened that kind
  of case, or ``rejected`` by a person. The booking job may end it as retried only while the
  case would go back to Approved; it does so as soon as Wise gives a rate again, and books the
  case in the same pass. This is a new row in the list of automatic endings of 0016
  (``exception_ending_guard``), added on purpose as that migration asks.

Every statement can run twice. A downgrade keeps everything once a converted booking or a
missing rate exception from the booking job exists, because they are part of the audit trail
(NF-01), as 0019 to 0027 do.

Revision ID: 0029
Revises: 0026
Create Date: 2026-12-12
"""

import importlib.util
from pathlib import Path
from types import ModuleType

from alembic import op
from sqlalchemy import Connection, text

from argus.db import run_script

revision = "0029"
down_revision = "0026"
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


def _function(script: str, name: str) -> str:
    """The text of one ``create ... function`` statement in a migration script."""
    start = script.index(f"create or replace function {name}()")
    end = script.index("end $$;", start) + len("end $$;")
    return script[start:end]


def _replaced(original: str, old: str, new: str, where: str) -> str:
    if original.count(old) != 1:
        raise RuntimeError(f"{where} no longer reads as expected")
    return original.replace(old, new)


# ---------------------------------------------------------------- the booking guard (0025)

OLD_CURRENCY = """  if c.currency is distinct from 'EUR' then
    raise exception 'case % is in % and is booked in EUR only once it is converted (#44)',
      new.case_id, c.currency;
  end if;
  if (new.vendor_account, new.document_number, new.gross_minor)
     is distinct from (c.partner_account, c.document_number, c.gross_minor) then"""
NEW_CURRENCY = """  -- #44: a case in another currency is booked in EUR at the Wise rate of now.
  if coalesce(btrim(c.currency), '') = '' then
    raise exception 'case % has no currency and cannot be booked', new.case_id;
  end if;
  if upper(btrim(c.currency)) = 'EUR' then
    if new.original_currency is not null then
      raise exception 'case % is in EUR and is booked without a conversion', new.case_id;
    end if;
  else
    if new.original_currency is distinct from upper(btrim(c.currency)) then
      raise exception 'case % is in % and is booked in EUR converted from %', new.case_id,
        c.currency, c.currency;
    end if;
    if new.wise_rate_time < clock_timestamp() - interval '1 hour'
       or new.wise_rate_time > clock_timestamp() + interval '5 minutes' then
      raise exception 'case % is booked at the Wise rate of the time of booking', new.case_id;
    end if;
  end if;
  if (new.vendor_account, new.document_number, coalesce(new.original_gross_minor,
                                                        new.gross_minor))
     is distinct from (c.partner_account, c.document_number, c.gross_minor) then"""

# The end of 0025's list of what an attempt may not change once written.
_SENT = "old.gross_minor, old.due_date, old.voucher_link, old.sent_by, old.sent_at, old.txid,"
OLD_UNCHANGED = f"""        {_SENT}
        old.found_before_sending) then"""
NEW_UNCHANGED = f"""        {_SENT}
        old.found_before_sending)
       or (new.original_currency, new.original_net_minor, new.original_vat_minor,
           new.original_gross_minor, new.wise_rate, new.wise_rate_time)
       is distinct from
          (old.original_currency, old.original_net_minor, old.original_vat_minor,
           old.original_gross_minor, old.wise_rate, old.wise_rate_time) then"""


def _booking_guard(*, widened: bool) -> str:
    original = _function(_earlier("0025").UPGRADE, "datev_booking_guard")
    if not widened:
        return original
    guard = _replaced(original, OLD_CURRENCY, NEW_CURRENCY, "datev_booking_guard of 0025")
    return _replaced(guard, OLD_UNCHANGED, NEW_UNCHANGED, "datev_booking_guard of 0025")


# ------------------------------------------------------------------- the audit event (0025)

OLD_AUDIT = """              'voucher_link', new.voucher_link, 'reference', new.reference,"""
NEW_AUDIT = """              'voucher_link', new.voucher_link, 'reference', new.reference,
              'original_currency', new.original_currency,
              'original_net_minor', new.original_net_minor,
              'original_vat_minor', new.original_vat_minor,
              'original_gross_minor', new.original_gross_minor,
              'wise_rate', new.wise_rate, 'wise_rate_time', new.wise_rate_time,"""


def _booking_audit(*, widened: bool) -> str:
    original = _function(_earlier("0025").UPGRADE, "datev_booking_audit")
    if not widened:
        return original
    return _replaced(original, OLD_AUDIT, NEW_AUDIT, "datev_booking_audit of 0025")


# --------------------------------------------------------- the list of automatic endings

LIST_END_0026 = """          and wise_rate_stored(old.case_id))"""
LIST_END_0029 = """          and wise_rate_stored(old.case_id))
      -- #44: the booking job, once Wise gives a rate again, while the case goes back to
      -- Approved.
      or ((old.reason::text, new.outcome, a[2]) = ('wise_rate_missing', 'retried',
                                                   'datev-booking')
          and booking_waits_for_rate(old.case_id))"""


def _ending_guard(*, widened: bool) -> str:
    original = _function(
        _earlier("0016").UPGRADE.replace(
            _earlier("0026").OLD_LIST_END, _earlier("0026").NEW_LIST_END
        ),
        "exception_ending_guard",
    )
    if LIST_END_0026 not in original:
        raise RuntimeError("exception_ending_guard of 0026 no longer reads as expected")
    if not widened:
        return original
    return _replaced(original, LIST_END_0026, LIST_END_0029, "exception_ending_guard of 0026")


UPGRADE = r"""
-- ------------------------------------------------------------- the conversion of a booking

alter table datev_booking add column if not exists original_currency text;
alter table datev_booking add column if not exists original_net_minor bigint;
alter table datev_booking add column if not exists original_vat_minor bigint;
alter table datev_booking add column if not exists original_gross_minor bigint;
alter table datev_booking add column if not exists wise_rate numeric;
alter table datev_booking add column if not exists wise_rate_time timestamptz;

alter table datev_booking drop constraint if exists datev_booking_converted;
alter table datev_booking add constraint datev_booking_converted check (
  (original_currency is null and original_net_minor is null and original_vat_minor is null
   and original_gross_minor is null and wise_rate is null and wise_rate_time is null)
  or (original_currency is not null and original_net_minor is not null
      and original_vat_minor is not null and original_gross_minor is not null
      and wise_rate is not null and wise_rate_time is not null
      and original_currency ~ '^[A-Z]{3}$' and original_currency <> 'EUR'
      and wise_rate > 0
      and original_net_minor + original_vat_minor = original_gross_minor
      and sign(original_gross_minor) = sign(gross_minor)
      -- Gross and VAT converted and rounded half up to cents; net is gross minus VAT, which
      -- the table's own check (net + VAT = gross) then holds.
      and gross_minor = sign(original_gross_minor) * round(abs(original_gross_minor) * wise_rate)
      and vat_minor = sign(original_vat_minor) * round(abs(original_vat_minor) * wise_rate)));

grant insert (original_currency, original_net_minor, original_vat_minor, original_gross_minor,
              wise_rate, wise_rate_time)
  on datev_booking to argus_app;

-- ------------------------------------------------------------- no Wise rate for booking

-- Whether the case is an approved incoming invoice or credit note in another currency than
-- EUR that ARGUS has not booked yet, or one waiting in the exception queue to go back to
-- Approved. Only then may the booking job open or end a missing Wise rate exception.
create or replace function booking_waits_for_rate(case_id bigint) returns boolean
  language sql stable
set search_path = pg_catalog, public, pg_temp as $$
  select exists (
    select 1 from invoice_case c
    where c.id = $1
      and c.kind in ('incoming_invoice', 'incoming_credit_note')
      and upper(btrim(coalesce(c.currency, 'EUR'))) <> 'EUR'
      and (c.status = 'approved' or (c.status = 'exception' and c.resume_status = 'approved'))
      and not exists (select 1 from datev_booking b
                      where b.case_id = c.id and (b.outcome is null or b.outcome = 'booked')))
$$;

-- As in 0026, and the booking job may open and end it too (#44).
create or replace function wise_rate_missing_guard() returns trigger language plpgsql
set search_path = pg_catalog, public, pg_temp as $$
declare
  a text[];
  c record;
begin
  if tg_op = 'INSERT' then
    if new.reason::text <> 'wise_rate_missing' then
      return new;
    end if;
    a := current_actor();
    if a[1] <> 'system' or a[2] not in ('approval-request', 'datev-booking') then
      raise exception 'only the approval request and booking jobs open a missing Wise rate '
        'exception';
    end if;
    if new.case_id is null then
      raise exception 'a missing Wise rate exception always belongs to a case';
    end if;
    if a[2] = 'datev-booking' then
      select status into c from invoice_case where id = new.case_id;
      if c.status is distinct from 'approved' or not booking_waits_for_rate(new.case_id) then
        raise exception 'case % does not wait for a Wise rate to be booked', new.case_id;
      end if;
    else
      select status, upper(btrim(currency)) as currency into c
      from invoice_case where id = new.case_id;
      if c.status is distinct from 'awaiting_approval' or c.currency = 'EUR' then
        raise exception 'case % does not wait for a Wise rate', new.case_id;
      end if;
      if wise_rate_stored(new.case_id) or not exists (
           select 1 from approval_request q
           join approval_decision d on d.request_id = q.id and d.decision = 'approved'
           where q.case_id = new.case_id and q.step = 'first'
             and q.id = (select max(id) from approval_request where case_id = new.case_id)) then
        raise exception 'case % does not wait for a Wise rate', new.case_id;
      end if;
    end if;
    if exists (select 1 from exception_item
               where case_id = new.case_id and reason::text = 'wise_rate_missing'
                 and resolved_at is null) then
      raise exception 'case % has a missing Wise rate exception open already', new.case_id;
    end if;
    return new;
  end if;
  if old.reason::text <> 'wise_rate_missing' or new.outcome is null
     or old.outcome is not null then
    return new;
  end if;
  if new.outcome not in ('retried', 'rejected') then
    raise exception 'exception % can only end as retried by ARGUS or rejected', old.id;
  end if;
  if new.outcome = 'retried' then
    a := current_actor();
    if a[1] <> 'system' or a[2] not in ('approval-request', 'datev-booking') then
      raise exception 'only ARGUS ends exception % as retried', old.id;
    end if;
    if a[2] = 'approval-request' and (not wise_rate_stored(old.case_id)
       or (select resume_status from invoice_case where id = old.case_id)
          is distinct from 'awaiting_approval') then
      raise exception 'exception % ends as retried only once the Wise rate is stored', old.id;
    end if;
    if a[2] = 'datev-booking' and not booking_waits_for_rate(old.case_id) then
      raise exception 'exception % does not hold a case waiting to be booked', old.id;
    end if;
  end if;
  return new;
end $$;
"""

DOWNGRADE_CHECK = r"""
-- A converted booking and a missing rate exception from the booking job are part of the audit
-- trail (NF-01). With any in the database everything stays, as 0019 to 0027 do: code from
-- before 0029 never writes them, and the upgrade picks the rules up again.
do $$ begin
  if exists (select 1 from datev_booking where original_currency is not null)
     or exists (select 1 from audit_event
                where event_type = 'exception_opened' and actor = 'datev-booking'
                  and details ->> 'reason' = 'wise_rate_missing') then
    raise notice 'converted bookings exist; their columns and rules stay (NF-01)';
    perform set_config('argus.keep_0029', 'yes', true);
  end if;
end $$;
"""

DOWNGRADE_DROP = r"""
alter table datev_booking drop constraint if exists datev_booking_converted;
alter table datev_booking drop column if exists original_currency;
alter table datev_booking drop column if exists original_net_minor;
alter table datev_booking drop column if exists original_vat_minor;
alter table datev_booking drop column if exists original_gross_minor;
alter table datev_booking drop column if exists wise_rate;
alter table datev_booking drop column if exists wise_rate_time;
"""


def _kept(bind: Connection) -> bool:
    """Whether the downgrade keeps 0029's rules, because data stands on them."""
    found = bind.execute(text("select current_setting('argus.keep_0029', true)"))
    return found.scalar_one() == "yes"


def upgrade() -> None:
    run_script(
        op.get_bind(),
        UPGRADE
        + _booking_guard(widened=True)
        + "\n"
        + _booking_audit(widened=True)
        + "\n"
        + _ending_guard(widened=True),
    )


def downgrade() -> None:
    bind = op.get_bind()
    run_script(bind, DOWNGRADE_CHECK)
    if _kept(bind):
        return
    run_script(
        bind,
        _ending_guard(widened=False)
        + "\n"
        + _function(_earlier("0026").UPGRADE, "wise_rate_missing_guard")
        + "\n"
        + _booking_guard(widened=False)
        + "\n"
        + _booking_audit(widened=False)
        + "\n"
        + "drop function booking_waits_for_rate(bigint);"
        + DOWNGRADE_DROP,
    )
