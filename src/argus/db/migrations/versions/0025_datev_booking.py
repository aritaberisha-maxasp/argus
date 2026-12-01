"""Booking approved invoices in DATEV (#41).

Covers BK-01, BK-02, BK-03, BK-06, BK-07, AP-09, AP-10 and NF-01. Once an incoming invoice is
approved, the booking job (:mod:`argus.booking`) books it in DATEV through the gateway
(ADR 0002). This migration holds the rules the database keeps, so no code path can book a case
twice or book something nobody approved.

- ``datev_booking``: one row per attempt to book a case. The job writes the row and commits it
  *before* it sends the booking to DATEV, then records DATEV's answer on the same row. The
  database refuses a second open or booked row for the same case (a unique index), so the same
  case can never be sent twice, not by a second worker and not after a crash. An attempt ends
  as:

  - ``booked``: DATEV confirmed it, with its reference (BK-07). ``found_by_lookup`` says the
    answer got lost and ARGUS found the booking afterwards by its document number.
  - ``refused``: DATEV refused it (a closed period, an unknown account, ...), or ARGUS refused
    it before sending (no voucher link). The case goes to the exception queue (BK-06).
  - ``not_sent``: nothing left ARGUS, or ARGUS looked after a lost answer and DATEV does not
    hold it. The next sweep starts a new attempt.
  - ``unclear``: after a lost answer DATEV holds a booking with this document number but a
    different amount. The case goes to the exception queue; a person checks in DATEV.

  An attempt that is still open (sent, no answer recorded) is never sent again. The next run
  looks the document number up in DATEV first (the ``BookingOutcomeUnknown`` rule of ADR 0002).

  The database checks every new attempt: only the booking job starts one; the case is an
  incoming invoice or credit note in Approved (so above EUR 5,000 only after the second
  approval, #39, AC-3); vendor account, document number and gross amount are the case's own;
  the G/L account and tax key are the case's current proposal (#37), and that proposal is the
  one the newest approval saw (#38). A blank tax key a person entered is only booked when that
  person ticked "no tax key on purpose", or a person confirmed it afterwards in the exception
  queue (compliance review of PR 190). The voucher link is never blank (BK-03, GoBD).

- **Approved to Booked** (``case_in_datev_guard``): an incoming invoice or credit note moves
  from Approved to Booked only when it has a booked attempt with the same reference. Nothing
  else can mark a case booked.

- **No new account after approval**: the account proposal guard (0019, 0021) still let a new
  proposal in while an approved case waited in the exception queue. That would book an
  account nobody approved, so it is refused now (``account_proposal_after_approval``).

- **"No tax key" on purpose**: ``account_proposal.no_tax_key_confirmed``. Only a person's entry
  with a blank tax key may carry it. The audit event ``account_proposed`` shows it.

- **New exception reason** ``tax_key_unconfirmed``: a person left the tax key blank without
  confirming it. It ends only as ``accepted_with_comment`` (a person says no tax key is right,
  and that is the confirmation, kept with their name and comment) or ``rejected``.

- **The audit log**: ``datev_booking_sent`` (ARGUS is about to send; for the re-sweep after a
  restore, #117, this means it may have happened), ``booked_in_datev`` (it happened, with the
  reference), ``datev_booking_refused``, ``datev_booking_not_sent`` and
  ``datev_booking_unclear``. Only the database writes them, each in the same transaction as the
  change. They hold account numbers, the document number, dates and amounts, no names (NF-03).

The new reason is compared as text, because a value added to an enum cannot be used in the
same transaction. Every statement can run twice. A downgrade keeps everything once a booking
attempt or a confirmation exists, because they are part of the audit trail (NF-01).

Revision ID: 0025
Revises: 0027
Create Date: 2026-12-01
"""

import importlib.util
from pathlib import Path
from types import ModuleType

from alembic import op

from argus.db import run_script

revision = "0025"
down_revision = "0027"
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


def _proposal_audit_0021() -> str:
    """0021's ``account_proposal_audit``, which the downgrade puts back."""
    script: str = _earlier("0021").UPGRADE
    start = script.index("create or replace function account_proposal_audit()")
    end = script.index("end $$;", start) + len("end $$;")
    return script[start:end]


UPGRADE = r"""
alter type exception_reason add value if not exists 'tax_key_unconfirmed';

-- ----------------------------------------------------------- "no tax key" on purpose

alter table account_proposal
  add column if not exists no_tax_key_confirmed boolean not null default false;
alter table account_proposal drop constraint if exists account_proposal_no_tax_key_confirmed;
alter table account_proposal add constraint account_proposal_no_tax_key_confirmed
  check (not no_tax_key_confirmed or (source = 'person' and tax_key = ''));

-- As in 0021, plus whether a person confirmed that the invoice has no tax key.
create or replace function account_proposal_audit() returns trigger
  language plpgsql security definer
set search_path = pg_catalog, public, pg_temp as $$
begin
  insert into audit_event (case_id, exception_id, event_type, details)
  values (new.case_id, new.exception_id, 'account_proposed',
          jsonb_strip_nulls(jsonb_build_object(
            'proposal_id', new.id,
            'vendor_account', new.vendor_account,
            'gl_account', new.gl_account,
            'tax_key', new.tax_key,
            'chart', new.chart,
            'source', new.source,
            'from_document_number', new.from_document_number,
            'from_posting_date', new.from_posting_date,
            'name', new.proposed_by_name,
            'sign_in_address', new.proposed_by_address,
            'reason', new.reason,
            'no_tax_key_confirmed', case when new.no_tax_key_confirmed then true end,
            'at_approval', case when (select status from invoice_case where id = new.case_id)
                                     = 'awaiting_approval' then true end)));
  return null;
end $$;

-- Once a case is past approval its account is settled, also while it waits in the exception
-- queue on the way: otherwise ARGUS would book an account nobody approved (#41).
create or replace function account_proposal_after_approval() returns trigger language plpgsql
set search_path = pg_catalog, public, pg_temp as $$
begin
  if exists (select 1 from invoice_case
             where id = new.case_id and status = 'exception'
               and resume_status in ('approved', 'booked', 'in_payment_run', 'paid')) then
    raise exception 'case % is past approval; its account cannot change now', new.case_id;
  end if;
  return new;
end $$;
create or replace trigger account_proposal_after_approval before insert on account_proposal
  for each row execute function account_proposal_after_approval();

grant insert (no_tax_key_confirmed) on account_proposal to argus_app;

-- ------------------------------------------------------------------ booking attempts

create table if not exists datev_booking (
  id bigint generated always as identity primary key,
  case_id bigint not null references invoice_case(id),
  proposal_id bigint not null references account_proposal(id),
  decision_id bigint not null references approval_decision(id),
  vendor_account text not null,
  gl_account text not null,
  tax_key text not null,
  document_number text not null check (length(btrim(document_number)) between 1 and 36),
  document_date date not null,
  -- The amounts carry the case's sign: a credit note's are below zero (#45 books those).
  net_minor bigint not null,
  vat_minor bigint not null,
  gross_minor bigint not null check (gross_minor <> 0),
  due_date date,
  voucher_link text not null check (length(btrim(voucher_link)) > 0),
  sent_by text not null,                   -- system:<job>, set by the database
  sent_at timestamptz not null,            -- set by the database
  txid bigint not null,                    -- set by the database
  outcome text check (outcome in ('booked', 'refused', 'not_sent', 'unclear')),
  reference text check (length(btrim(reference)) between 1 and 120),
  found_by_lookup boolean not null default false,
  -- DATEV already held the invoice when ARGUS looked before sending, for example because a
  -- person booked it by hand (compliance review of PR 226). Nothing was sent then.
  found_before_sending boolean not null default false,
  refusal text check (refusal in ('period_closed', 'unknown_account',
                                  'duplicate_document_number', 'invalid', 'no_voucher_link')),
  ended_at timestamptz,                    -- set by the database
  check (net_minor + vat_minor = gross_minor),
  check (sign(net_minor) in (0, sign(gross_minor)) and sign(vat_minor) in (0, sign(gross_minor))),
  check ((outcome is null) = (ended_at is null)),
  check ((reference is not null) = (coalesce(outcome, '') = 'booked')),
  check ((refusal is not null) = (coalesce(outcome, '') = 'refused')),
  check (not found_by_lookup or outcome = 'booked'),
  check (not found_before_sending or found_by_lookup)
);
-- One open or booked attempt per case: the same case is never sent to DATEV twice.
create unique index if not exists datev_booking_once on datev_booking (case_id)
  where outcome is null or outcome = 'booked';
create unique index if not exists datev_booking_reference on datev_booking (reference)
  where reference is not null;

create or replace function datev_booking_guard() returns trigger language plpgsql
set search_path = pg_catalog, public, pg_temp as $$
declare
  a text[] := current_actor();
  c record;
  p record;
  d record;
begin
  if tg_op = 'DELETE' then
    raise exception 'a booking attempt is part of the audit trail and is never removed';
  end if;
  if a[1] <> 'system' or a[2] <> 'datev-booking' then
    raise exception 'only the booking job books in DATEV, not %',
      current_setting('argus.actor', true);
  end if;

  if tg_op = 'UPDATE' then
    if old.outcome is not null then
      raise exception 'booking attempt % has ended and cannot change', old.id;
    end if;
    if new.outcome is null then
      raise exception 'booking attempt % only changes to record how it ended', old.id;
    end if;
    if (new.case_id, new.proposal_id, new.decision_id, new.vendor_account, new.gl_account,
        new.tax_key, new.document_number, new.document_date, new.net_minor, new.vat_minor,
        new.gross_minor, new.due_date, new.voucher_link, new.sent_by, new.sent_at, new.txid,
        new.found_before_sending)
       is distinct from
       (old.case_id, old.proposal_id, old.decision_id, old.vendor_account, old.gl_account,
        old.tax_key, old.document_number, old.document_date, old.net_minor, old.vat_minor,
        old.gross_minor, old.due_date, old.voucher_link, old.sent_by, old.sent_at, old.txid,
        old.found_before_sending) then
      raise exception 'what was sent for booking attempt % cannot change', old.id;
    end if;
    new.ended_at := clock_timestamp();
    return new;
  end if;

  -- INSERT: a new attempt, before anything is sent. Or the record that DATEV already held the
  -- invoice when ARGUS looked first: then it is booked at once and nothing is sent.
  if new.found_before_sending then
    if new.outcome is distinct from 'booked' or new.reference is null or not new.found_by_lookup
       or new.refusal is not null then
      raise exception 'an invoice DATEV already holds is recorded as booked, found by lookup';
    end if;
  elsif new.outcome is not null or new.reference is not null or new.refusal is not null
     or new.found_by_lookup then
    raise exception 'a booking attempt starts open, before DATEV answers';
  end if;
  select kind, status, partner_account, document_number, gross_minor, currency into c
  from invoice_case where id = new.case_id for update;
  if not found then
    raise exception 'case % does not exist', new.case_id;
  end if;
  if c.kind not in ('incoming_invoice', 'incoming_credit_note') then
    raise exception 'case % is not an incoming invoice or credit note', new.case_id;
  end if;
  -- AP-09, AP-10, AC-3: only an approved case, so above EUR 5,000 only after both approvals.
  if c.status <> 'approved' then
    raise exception 'case % is % and only an approved case is booked', new.case_id, c.status;
  end if;
  if c.currency is distinct from 'EUR' then
    raise exception 'case % is in % and is booked in EUR only once it is converted (#44)',
      new.case_id, c.currency;
  end if;
  if (new.vendor_account, new.document_number, new.gross_minor)
     is distinct from (c.partner_account, c.document_number, c.gross_minor) then
    raise exception 'the booking of case % must carry the vendor account, number and amount of '
      'the case', new.case_id;
  end if;
  -- The current proposal (#37): the newest for the vendor account the case has.
  select id, gl_account, tax_key, source, no_tax_key_confirmed into p
  from account_proposal
  where case_id = new.case_id and vendor_account = c.partner_account
  order by id desc limit 1;
  if not found or p.id <> new.proposal_id
     or (p.gl_account, p.tax_key) is distinct from (new.gl_account, new.tax_key) then
    raise exception 'the booking of case % must use its current account proposal', new.case_id;
  end if;
  -- And the one the newest approval saw (#38).
  select id, proposal_id into d
  from approval_decision
  where case_id = new.case_id and decision = 'approved'
  order by id desc limit 1;
  if not found or d.id <> new.decision_id or d.proposal_id is distinct from p.id then
    raise exception 'case % is booked only with the account its newest approval saw',
      new.case_id;
  end if;
  -- A blank tax key from a person only when confirmed on purpose (compliance, PR 190).
  if p.source = 'person' and p.tax_key = '' and not p.no_tax_key_confirmed and not exists (
       select 1 from exception_item
       where case_id = new.case_id and reason::text = 'tax_key_unconfirmed'
         and outcome = 'accepted_with_comment' and resolved_by like 'user:%'
         and facts ->> 'proposal_id' = p.id::text) then
    raise exception 'case % has a blank tax key nobody confirmed', new.case_id;
  end if;
  new.sent_by := a[1] || ':' || a[2];
  new.sent_at := clock_timestamp();
  new.txid := txid_current();
  new.ended_at := case when new.found_before_sending then clock_timestamp() end;
  return new;
end $$;
drop trigger if exists datev_booking_guard on datev_booking;
create trigger datev_booking_guard before insert or update or delete on datev_booking
  for each row execute function datev_booking_guard();

create or replace function datev_booking_no_truncate() returns trigger language plpgsql
set search_path = pg_catalog, public, pg_temp as $$
begin raise exception 'booking attempts are part of the audit trail and are never removed'; end $$;
drop trigger if exists datev_booking_no_truncate on datev_booking;
create trigger datev_booking_no_truncate before truncate on datev_booking
  execute function datev_booking_no_truncate();

-- Runs as the owner, like the other audit triggers. Numbers, dates and amounts, no names.
create or replace function datev_booking_audit() returns trigger language plpgsql
security definer
set search_path = pg_catalog, public, pg_temp as $$
begin
  if tg_op = 'INSERT' then
    -- Sent: it may have happened. Found before sending: DATEV already holds it, it happened.
    insert into audit_event (case_id, event_type, details)
    values (new.case_id,
            case when new.found_before_sending then 'booked_in_datev'
                 else 'datev_booking_sent' end,
            jsonb_strip_nulls(jsonb_build_object(
              'booking_id', new.id, 'proposal_id', new.proposal_id,
              'decision_id', new.decision_id, 'vendor_account', new.vendor_account,
              'gl_account', new.gl_account, 'tax_key', new.tax_key,
              'document_number', new.document_number, 'document_date', new.document_date,
              'net_minor', new.net_minor, 'vat_minor', new.vat_minor,
              'gross_minor', new.gross_minor, 'due_date', new.due_date,
              'voucher_link', new.voucher_link, 'reference', new.reference,
              'found_before_sending', case when new.found_before_sending then true end)));
    return null;
  end if;
  insert into audit_event (case_id, event_type, details)
  values (new.case_id,
          case new.outcome when 'booked' then 'booked_in_datev'
                           when 'refused' then 'datev_booking_refused'
                           when 'not_sent' then 'datev_booking_not_sent'
                           else 'datev_booking_unclear' end,
          jsonb_strip_nulls(jsonb_build_object(
            'booking_id', new.id, 'reference', new.reference, 'refusal', new.refusal,
            'found_by_lookup', case when new.found_by_lookup then true end)));
  return null;
end $$;
drop trigger if exists datev_booking_audit on datev_booking;
create trigger datev_booking_audit after insert or update on datev_booking
  for each row execute function datev_booking_audit();

-- Approved to Booked only with a booked attempt carrying the same reference (BK-07). Named to
-- run after case_guard (triggers of one event run in name order), so a move that is not
-- allowed at all is refused with case_guard's own words first.
create or replace function case_in_datev_guard() returns trigger language plpgsql
set search_path = pg_catalog, public, pg_temp as $$
begin
  if old.status = 'approved' and new.status = 'booked'
     and new.kind in ('incoming_invoice', 'incoming_credit_note')
     and not exists (select 1 from datev_booking
                     where case_id = old.id and outcome = 'booked'
                       and reference = new.datev_booking_ref) then
    raise exception 'case % is booked only once DATEV confirmed its booking', old.id;
  end if;
  return new;
end $$;
drop trigger if exists case_in_datev_guard on invoice_case;
create trigger case_in_datev_guard before update on invoice_case
  for each row execute function case_in_datev_guard();

-- A blank tax key nobody confirmed ends only with a person's confirmation or a rejection.
create or replace function tax_key_unconfirmed_guard() returns trigger language plpgsql
set search_path = pg_catalog, public, pg_temp as $$
begin
  if tg_op = 'INSERT' then
    if new.reason::text = 'tax_key_unconfirmed'
       and (new.case_id is null or new.facts ->> 'proposal_id' is null) then
      raise exception 'a blank tax key to confirm belongs to a case and names its proposal';
    end if;
    return new;
  end if;
  if old.reason::text = 'tax_key_unconfirmed' and old.outcome is null
     and new.outcome is not null
     and new.outcome not in ('accepted_with_comment', 'rejected') then
    raise exception 'a blank tax key to confirm ends only as accepted_with_comment or rejected';
  end if;
  return new;
end $$;
drop trigger if exists tax_key_unconfirmed_guard on exception_item;
create trigger tax_key_unconfirmed_guard before insert or update on exception_item
  for each row execute function tax_key_unconfirmed_guard();

-- Like the other database events: only the triggers above write these.
create or replace function audit_datev_booking_events() returns trigger language plpgsql
set search_path = pg_catalog, public, pg_temp as $$
begin
  if pg_trigger_depth() = 1 and new.event_type in (
       'datev_booking_sent', 'booked_in_datev', 'datev_booking_refused',
       'datev_booking_not_sent', 'datev_booking_unclear') then
    raise exception 'event % is written by the database, not by the application', new.event_type;
  end if;
  return new;
end $$;
drop trigger if exists audit_datev_booking_events on audit_event;
create trigger audit_datev_booking_events before insert on audit_event
  for each row execute function audit_datev_booking_events();

grant select on datev_booking to argus_app;
grant insert (case_id, proposal_id, decision_id, vendor_account, gl_account, tax_key,
              document_number, document_date, net_minor, vat_minor, gross_minor, due_date,
              voucher_link, outcome, reference, found_by_lookup, found_before_sending)
  on datev_booking to argus_app;
grant update (outcome, reference, found_by_lookup, refusal) on datev_booking to argus_app;
"""

DOWNGRADE_HEAD = r"""
-- Booking attempts and confirmed blank tax keys are part of the audit trail (NF-01): with any
-- of them in the database everything stays. Code from before 0025 never touches them. The
-- enum keeps 'tax_key_unconfirmed' either way (see 0019 for why).
do $down$ begin
  if exists (select 1 from datev_booking)
     or exists (select 1 from account_proposal where no_tax_key_confirmed)
     or exists (select 1 from exception_item where reason::text = 'tax_key_unconfirmed') then
    raise notice 'booking attempts exist; their table and rules stay (NF-01)';
    return;
  end if;
  drop trigger audit_datev_booking_events on audit_event;
  drop function audit_datev_booking_events();
  drop trigger tax_key_unconfirmed_guard on exception_item;
  drop function tax_key_unconfirmed_guard();
  drop trigger case_in_datev_guard on invoice_case;
  drop function case_in_datev_guard();
  drop table datev_booking;
  drop function datev_booking_guard();
  drop function datev_booking_audit();
  drop function datev_booking_no_truncate();
  drop trigger account_proposal_after_approval on account_proposal;
  drop function account_proposal_after_approval();
  alter table account_proposal drop constraint account_proposal_no_tax_key_confirmed;
  alter table account_proposal drop column no_tax_key_confirmed;
  execute $sql$
"""

DOWNGRADE_TAIL = r"""
  $sql$;
end $down$;
"""


def upgrade() -> None:
    run_script(op.get_bind(), UPGRADE)


def downgrade() -> None:
    run_script(op.get_bind(), DOWNGRADE_HEAD + _proposal_audit_0021() + DOWNGRADE_TAIL)
