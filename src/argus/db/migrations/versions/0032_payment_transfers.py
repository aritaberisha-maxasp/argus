"""Payment transfers: one transfer per vendor and currency in a run, net of credit notes (#48).

Covers PY-07, BK-05 (offset), VM-04, NF-01 and NF-04. The run of #47 lists the invoices and
credit notes to pay. The payment run job (``system:payment-run``) turns that list into
transfers, and this migration holds the rules the database keeps. A transfer is only prepared
here: nothing in this migration can release a payment, and nothing calls Wise (NF-04). The
hand over is #50, the summary to Benjamin #49.

- ``payment_transfer``: one row per vendor, currency and run. The amount is the vendor's
  invoices in that currency minus its credit notes in that currency, in minor units, always
  above zero. The IBAN is the one DATEV holds for the vendor when the transfer is prepared,
  never one read from an invoice (VM-04). ``reference`` is what Wise sends to the vendor's
  bank, shortened by the rule in ``argus.payments.transfers``; ``invoice_numbers`` keeps the
  full list. At most one live transfer per vendor, currency and run.
- ``payment_transfer_case``: which cases a transfer pays, each with its signed amount
  (invoice plus, credit note minus). Each case must be an open item of the same run, of the
  same vendor and currency. At commit the database checks that the amounts add up to the
  transfer and that no case is in two live transfers.
- ``payment_run_note``: what #49 tells Benjamin about a run. For now one kind:
  ``credit_exceeds_invoices``, when a vendor's credit notes in a currency are equal to or
  larger than its invoices, so nothing is paid to that vendor in that currency (default of
  the question on #48 until Arita answers it).
- **Only the payment run job writes**, and only while the run is not handed over. After the
  hand over nothing here changes again. Rows are never removed. Before the hand over the job
  may withdraw a transfer when its cases change (a hold, a manual add, a vendor flagged for
  direct debit), and prepares a new one. When a case leaves a run that is not handed over,
  the database withdraws the live transfer that holds it in the same transaction, so a stale
  transfer never stays live.
- **Leaving the run**: ``payment_run_leave`` lets the job take a case out of its run and back
  to Booked, with why (``payment_run_back_to_pool`` of 0027 now takes that why from the
  function, and still says ``back_to_pool`` otherwise): ``no_iban`` (DATEV holds no IBAN
  for the vendor, or could not say right now) or ``credit_exceeds_invoices``. For
  ``no_iban`` the job then opens the new exception reason ``vendor_iban_missing`` on the
  case; once a person ends it, the case is back in the pool for the next run.
- **The audit log**: ``payment_transfer_prepared`` and ``payment_transfer_withdrawn`` for each
  case of the transfer, and ``payment_run_noted`` for a note, all written by the database only.
  They hold IDs, amounts, the currency and the last four characters of the IBAN, no name.

The new exception reason is compared as text, because a value added to an enum cannot be used
in the same transaction. Every statement can run twice. A downgrade keeps everything once a
transfer or a note exists, because they are part of the audit trail (NF-01).

Revision ID: 0032
Revises: 0026
Create Date: 2026-12-12
"""

from alembic import op

from argus.db import run_script

revision = "0032"
down_revision = "0026"
branch_labels = None
depends_on = None

UPGRADE = r"""
alter type exception_reason add value if not exists 'vendor_iban_missing';

alter table payment_run_item drop constraint if exists payment_run_item_removed_why_check;
alter table payment_run_item add constraint payment_run_item_removed_why_check
  check (removed_why in ('payment_hold','direct_debit','back_to_pool','no_iban',
                         'credit_exceeds_invoices'));

create table if not exists payment_transfer (
  id bigint generated always as identity primary key,
  run_id bigint not null references payment_run(id),
  vendor_account text not null,
  currency char(3) not null check (currency ~ '^[A-Z]{3}$'),
  amount_minor bigint not null check (amount_minor > 0),
  iban text not null check (iban ~ '^[A-Z]{2}[0-9]{2}[A-Z0-9]{8,30}$'),
  reference text not null check (length(reference) between 1 and 140),
  invoice_numbers text[] not null check (cardinality(invoice_numbers) >= 1),
  prepared_at timestamptz not null,                         -- set by the database
  prepared_by text not null,                                -- set by the database
  withdrawn_at timestamptz,                                 -- set by the database
  withdrawn_why text check (withdrawn_why in ('cases_changed','case_left_run')),
  check ((withdrawn_at is null) = (withdrawn_why is null))
);
create unique index if not exists payment_transfer_one_live
  on payment_transfer (run_id, vendor_account, currency) where withdrawn_at is null;

create table if not exists payment_transfer_case (
  transfer_id bigint not null references payment_transfer(id),
  case_id bigint not null references invoice_case(id),
  signed_minor bigint not null check (signed_minor <> 0),   -- invoice plus, credit note minus
  primary key (transfer_id, case_id)
);
create index if not exists payment_transfer_case_case on payment_transfer_case (case_id);

create table if not exists payment_run_note (
  id bigint generated always as identity primary key,
  run_id bigint not null references payment_run(id),
  kind text not null check (kind in ('credit_exceeds_invoices')),
  vendor_account text not null,
  currency char(3) not null,
  invoices_minor bigint not null check (invoices_minor >= 0),
  credits_minor bigint not null check (credits_minor >= invoices_minor),
  case_ids bigint[] not null,
  noted_at timestamptz not null,                            -- set by the database
  noted_by text not null,                                   -- set by the database
  unique (run_id, kind, vendor_account, currency)
);

create or replace function payment_job_only(what text) returns void language plpgsql
set search_path = pg_catalog, public, pg_temp as $$
declare a text[] := current_actor();
begin
  if a is distinct from array['system', 'payment-run'] then
    raise exception 'only the payment run job writes %, not %', what, a[1] || ':' || a[2];
  end if;
end $$;

create or replace function payment_run_open(rid bigint) returns void language plpgsql
set search_path = pg_catalog, public, pg_temp as $$
begin
  if (select handed_over_at from payment_run where id = rid) is not null then
    raise exception 'payment run % was already handed over to Wise', rid;
  end if;
end $$;

-- Transfers: prepared by the job, withdrawn by it (or when a case leaves its run) before the
-- hand over, otherwise never changed and never removed.
create or replace function payment_transfer_guard() returns trigger language plpgsql
set search_path = pg_catalog, public, pg_temp as $$
declare a text[] := current_actor();
begin
  if tg_op = 'DELETE' then
    raise exception 'payment transfer % is part of the audit trail and is never removed', old.id;
  end if;
  if tg_op = 'INSERT' then
    perform payment_job_only('a payment transfer');
    perform payment_run_open(new.run_id);
    new.prepared_at := clock_timestamp();
    new.prepared_by := a[1] || ':' || a[2];
    new.withdrawn_at := null;
    new.withdrawn_why := null;
    return new;
  end if;
  if current_setting('argus.payment_transfer_withdraw', true) is distinct from 'on' then
    perform payment_job_only('a payment transfer');
  end if;
  perform payment_run_open(old.run_id);
  if old.withdrawn_at is not null or new.withdrawn_why is null
     or (new.run_id, new.vendor_account, new.currency, new.amount_minor, new.iban, new.reference,
         new.invoice_numbers, new.prepared_at, new.prepared_by)
        is distinct from
        (old.run_id, old.vendor_account, old.currency, old.amount_minor, old.iban, old.reference,
         old.invoice_numbers, old.prepared_at, old.prepared_by) then
    raise exception 'payment transfer % can only be withdrawn once, nothing else changes', old.id;
  end if;
  new.withdrawn_at := clock_timestamp();
  return new;
end $$;
drop trigger if exists payment_transfer_guard on payment_transfer;
create trigger payment_transfer_guard before insert or update or delete on payment_transfer
  for each row execute function payment_transfer_guard();

-- At commit: the cases add up to the transfer, it pays at least one invoice, and no case is in
-- two live transfers.
create or replace function payment_transfer_check() returns trigger language plpgsql
set search_path = pg_catalog, public, pg_temp as $$
declare total bigint; invoices bigint;
begin
  select coalesce(sum(signed_minor), 0), count(*) filter (where signed_minor > 0)
  into total, invoices
  from payment_transfer_case where transfer_id = new.id;
  if total <> new.amount_minor or invoices = 0 then
    raise exception 'payment transfer % does not add up to its invoices minus credit notes',
      new.id;
  end if;
  if exists (select 1 from payment_transfer_case l
             join payment_transfer_case o
               on o.case_id = l.case_id and o.transfer_id <> l.transfer_id
             join payment_transfer t on t.id = o.transfer_id and t.withdrawn_at is null
             where l.transfer_id = new.id)
     and (select withdrawn_at from payment_transfer where id = new.id) is null then
    raise exception 'a case of payment transfer % is in another live transfer', new.id;
  end if;
  return null;
end $$;
drop trigger if exists payment_transfer_adds_up on payment_transfer;
create constraint trigger payment_transfer_adds_up after insert on payment_transfer
  deferrable initially deferred for each row execute function payment_transfer_check();

create or replace function payment_transfer_case_guard() returns trigger language plpgsql
set search_path = pg_catalog, public, pg_temp as $$
declare t payment_transfer; c invoice_case;
begin
  if tg_op <> 'INSERT' then
    raise exception 'the cases of a payment transfer are part of the audit trail and never change';
  end if;
  perform payment_job_only('a payment transfer');
  select * into t from payment_transfer where id = new.transfer_id;
  if t.withdrawn_at is not null then
    raise exception 'payment transfer % is withdrawn', t.id;
  end if;
  perform payment_run_open(t.run_id);
  select * into c from invoice_case where id = new.case_id;
  if not exists (select 1 from payment_run_item
                 where run_id = t.run_id and case_id = new.case_id and removed_at is null) then
    raise exception 'case % is not in payment run %', new.case_id, t.run_id;
  end if;
  if c.partner_account is distinct from t.vendor_account or c.currency is distinct from t.currency
     or (c.kind = 'incoming_invoice' and new.signed_minor <> abs(c.gross_minor))
     or (c.kind = 'incoming_credit_note' and new.signed_minor <> -abs(c.gross_minor)) then
    raise exception 'case % does not belong in payment transfer % with this amount',
      new.case_id, t.id;
  end if;
  return new;
end $$;
drop trigger if exists payment_transfer_case_guard on payment_transfer_case;
create trigger payment_transfer_case_guard
  before insert or update or delete on payment_transfer_case
  for each row execute function payment_transfer_case_guard();

create or replace function payment_transfer_facts(t payment_transfer) returns jsonb
language sql stable
set search_path = pg_catalog, public, pg_temp as $$
  select payment_run_facts(r) || jsonb_build_object(
           'transfer_id', t.id, 'vendor_account', t.vendor_account, 'currency', t.currency,
           'amount_minor', t.amount_minor, 'iban_last4', right(t.iban, 4),
           'invoices', cardinality(t.invoice_numbers))
  from payment_run r where r.id = t.run_id
$$;

create or replace function payment_transfer_case_added() returns trigger language plpgsql
security definer
set search_path = pg_catalog, public, pg_temp as $$
declare t payment_transfer;
begin
  select * into t from payment_transfer where id = new.transfer_id;
  insert into audit_event (case_id, payment_run_id, event_type, details)
  values (new.case_id, t.run_id, 'payment_transfer_prepared',
          payment_transfer_facts(t) || jsonb_build_object('case_minor', new.signed_minor));
  return null;
end $$;
drop trigger if exists payment_transfer_case_added on payment_transfer_case;
create trigger payment_transfer_case_added after insert on payment_transfer_case
  for each row execute function payment_transfer_case_added();

create or replace function payment_transfer_withdrawn() returns trigger language plpgsql
security definer
set search_path = pg_catalog, public, pg_temp as $$
declare cid bigint;
begin
  for cid in select case_id from payment_transfer_case where transfer_id = new.id
             order by case_id loop
    insert into audit_event (case_id, payment_run_id, event_type, details)
    values (cid, new.run_id, 'payment_transfer_withdrawn',
            payment_transfer_facts(new) || jsonb_build_object('why', new.withdrawn_why));
  end loop;
  return null;
end $$;
drop trigger if exists payment_transfer_withdrawn on payment_transfer;
create trigger payment_transfer_withdrawn after update on payment_transfer
  for each row when (new.withdrawn_at is not null and old.withdrawn_at is null)
  execute function payment_transfer_withdrawn();

-- A case left its run (hold, direct debit, back to the pool): its live transfer is stale, so it
-- is withdrawn in the same transaction. The job prepares a new one for the rest.
create or replace function payment_run_item_left() returns trigger language plpgsql
security definer
set search_path = pg_catalog, public, pg_temp as $$
declare tid bigint;
begin
  -- After the hand over the transfer is with Wise and stays as it was (NF-04, #47).
  if (select handed_over_at from payment_run where id = new.run_id) is not null then
    return null;
  end if;
  for tid in select t.id from payment_transfer t
             join payment_transfer_case l on l.transfer_id = t.id
             where t.run_id = new.run_id and l.case_id = new.case_id and t.withdrawn_at is null
  loop
    perform set_config('argus.payment_transfer_withdraw', 'on', true);
    update payment_transfer set withdrawn_why = 'case_left_run' where id = tid;
    perform set_config('argus.payment_transfer_withdraw', '', true);
  end loop;
  return null;
end $$;
drop trigger if exists payment_run_item_left on payment_run_item;
create trigger payment_run_item_left after update on payment_run_item
  for each row when (new.removed_at is not null and old.removed_at is null)
  execute function payment_run_item_left();

-- Notes for the run summary (#49): written by the job, never changed.
create or replace function payment_run_note_guard() returns trigger language plpgsql
set search_path = pg_catalog, public, pg_temp as $$
declare a text[] := current_actor();
begin
  if tg_op <> 'INSERT' then
    raise exception 'a payment run note is part of the audit trail and never changes';
  end if;
  perform payment_job_only('a payment run note');
  perform payment_run_open(new.run_id);
  new.noted_at := clock_timestamp();
  new.noted_by := a[1] || ':' || a[2];
  return new;
end $$;
drop trigger if exists payment_run_note_guard on payment_run_note;
create trigger payment_run_note_guard before insert or update or delete on payment_run_note
  for each row execute function payment_run_note_guard();

create or replace function payment_run_note_audit() returns trigger language plpgsql
security definer
set search_path = pg_catalog, public, pg_temp as $$
begin
  insert into audit_event (payment_run_id, event_type, details)
  values (new.run_id, 'payment_run_noted',
          jsonb_build_object('kind', new.kind, 'vendor_account', new.vendor_account,
                             'currency', new.currency, 'invoices_minor', new.invoices_minor,
                             'credits_minor', new.credits_minor, 'case_ids', new.case_ids));
  return null;
end $$;
drop trigger if exists payment_run_note_audit on payment_run_note;
create trigger payment_run_note_audit after insert on payment_run_note
  for each row execute function payment_run_note_audit();

-- As in 0027, but the item is marked out with the why payment_run_leave gives, if any.
create or replace function payment_run_back_to_pool() returns trigger language plpgsql
security definer
set search_path = pg_catalog, public, pg_temp as $$
begin
  perform payment_run_mark_out(
    new.id, coalesce(nullif(current_setting('argus.payment_run_leave_why', true), ''),
                     'back_to_pool'));
  return null;
end $$;

-- The job takes a case out of its run and back to Booked: no IBAN in DATEV, or the vendor's
-- credit notes are not smaller than its invoices in that currency.
create or replace function payment_run_leave(cid bigint, why text) returns void
language plpgsql security definer
set search_path = pg_catalog, public, pg_temp as $$
declare it payment_run_item;
begin
  perform payment_job_only('a case out of a payment run');
  if why not in ('no_iban', 'credit_exceeds_invoices') then
    raise exception 'the payment run job takes a case out only for no_iban or %',
      'credit_exceeds_invoices';
  end if;
  select * into it from payment_run_item where case_id = cid and removed_at is null for update;
  if not found or (select status from invoice_case where id = cid) <> 'in_payment_run' then
    raise exception 'case % is not in a payment run', cid;
  end if;
  perform payment_run_open(it.run_id);
  -- Back to Booked; payment_run_back_to_pool marks the item out with this why, from a trigger,
  -- so the audit event is written by the database as 0027 demands.
  perform set_config('argus.payment_run_leave_why', why, true);
  update invoice_case set status = 'booked' where id = cid;
  perform set_config('argus.payment_run_leave_why', '', true);
end $$;
revoke execute on function payment_run_leave(bigint, text) from public;
grant execute on function payment_run_leave(bigint, text) to argus_app;

-- Only the payment run job opens a vendor_iban_missing exception.
create or replace function vendor_iban_missing_guard() returns trigger language plpgsql
set search_path = pg_catalog, public, pg_temp as $$
begin
  if new.reason::text = 'vendor_iban_missing' then
    perform payment_job_only('a missing IBAN exception');
    if new.case_id is null then
      raise exception 'a missing IBAN exception belongs to a case';
    end if;
  end if;
  return new;
end $$;
drop trigger if exists vendor_iban_missing_guard on exception_item;
create trigger vendor_iban_missing_guard before insert on exception_item
  for each row execute function vendor_iban_missing_guard();

-- Like the other database events: only the triggers above write these.
create or replace function audit_payment_transfer_events() returns trigger language plpgsql
set search_path = pg_catalog, public, pg_temp as $$
begin
  if pg_trigger_depth() = 1 and new.event_type in (
       'payment_transfer_prepared','payment_transfer_withdrawn','payment_run_noted') then
    raise exception 'event % is written by the database, not by the application', new.event_type;
  end if;
  return new;
end $$;
drop trigger if exists audit_payment_transfer_events on audit_event;
create trigger audit_payment_transfer_events before insert on audit_event
  for each row execute function audit_payment_transfer_events();

grant select on payment_transfer, payment_transfer_case, payment_run_note to argus_app;
grant insert (run_id, vendor_account, currency, amount_minor, iban, reference, invoice_numbers)
  on payment_transfer to argus_app;
grant update (withdrawn_why) on payment_transfer to argus_app;
grant insert (transfer_id, case_id, signed_minor) on payment_transfer_case to argus_app;
grant insert (run_id, kind, vendor_account, currency, invoices_minor, credits_minor, case_ids)
  on payment_run_note to argus_app;
"""

DOWNGRADE = r"""
-- Transfers and notes are part of the audit trail (NF-01): with any of them in the database
-- everything stays. Code from before 0032 never touches them. The enum keeps
-- 'vendor_iban_missing' either way (see 0019 for why).
do $$ begin
  if exists (select 1 from payment_transfer) or exists (select 1 from payment_run_note)
     or exists (select 1 from exception_item where reason::text = 'vendor_iban_missing')
     or exists (select 1 from payment_run_item
                where removed_why in ('no_iban', 'credit_exceeds_invoices')) then
    raise notice 'payment transfers or notes exist; their tables and rules stay (NF-01)';
    return;
  end if;
  drop trigger audit_payment_transfer_events on audit_event;
  drop function audit_payment_transfer_events();
  drop trigger vendor_iban_missing_guard on exception_item;
  drop function vendor_iban_missing_guard();
  drop function payment_run_leave(bigint, text);
  create or replace function payment_run_back_to_pool() returns trigger language plpgsql
  security definer
  set search_path = pg_catalog, public, pg_temp as $f$
  begin
    perform payment_run_mark_out(new.id, 'back_to_pool');
    return null;
  end $f$;
  drop trigger payment_run_item_left on payment_run_item;
  drop function payment_run_item_left();
  drop function payment_transfer_facts(payment_transfer);
  drop table payment_run_note;
  drop table payment_transfer_case;
  drop table payment_transfer;
  drop function payment_run_note_guard();
  drop function payment_run_note_audit();
  drop function payment_transfer_withdrawn();
  drop function payment_transfer_case_added();
  drop function payment_transfer_case_guard();
  drop function payment_transfer_check();
  drop function payment_transfer_guard();
  drop function payment_run_open(bigint);
  drop function payment_job_only(text);
  alter table payment_run_item drop constraint payment_run_item_removed_why_check;
  alter table payment_run_item add constraint payment_run_item_removed_why_check
    check (removed_why in ('payment_hold','direct_debit','back_to_pool'));
end $$;
"""


def upgrade() -> None:
    run_script(op.get_bind(), UPGRADE)


def downgrade() -> None:
    run_script(op.get_bind(), DOWNGRADE)
