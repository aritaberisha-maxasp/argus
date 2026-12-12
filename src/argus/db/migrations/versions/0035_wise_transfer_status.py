"""Mark invoices as paid once Wise has sent the money (#51).

Covers PY-11, NF-01 and NF-05. After Benjamin funds and releases a batch in Wise, Wise sends the
money. The payment run job reads the status of every transfer it handed over (#50) and records
each new status Wise reports. This migration holds the rules the database keeps around that:

- ``wise_transfer_status``: one row per status change of a Wise transfer, in the order ARGUS saw
  them. Rows are never changed or removed. Only the payment run job writes one, only for a
  Wise payment that has its Wise transfer ID and whose run was handed over, and only when the
  status differs from the last one. Once Wise reports the transfer as sent, cancelled, refunded
  or bounced back, nothing more is recorded for it (``wise_transfer_final``).
- ``wise_status_kind`` sorts a Wise status into sent, failed, waiting or unknown. The job uses
  the same list (``argus.payments.paid.status_kind``); a test compares them. A status ARGUS does
  not know is recorded and logged, never guessed: the case stays as it is.
- **Paid only by Wise's word**: a case that is in a payment run (it has an open run item) can
  move from In payment run to Paid only by the payment run job, and only once Wise reported its
  transfer as ``outgoing_payment_sent``. Cases that are in no run (older tests walk them there
  directly) keep the rules of 0002.
- **Back in the pool after the hand over**: a case whose transfer failed, or that Benjamin
  removed in Wise (#47), leaves its run and a later run takes it. The rule "no case in two live
  transfers" of 0032 now counts only transfers of a run the case is still in, because a
  transfer handed over to Wise is never withdrawn.
- **The audit log** (NF-01, NF-05): ``wise_transfer_status_changed`` on the trail of every case
  of the transfer, with the Wise transfer ID, the old and the new status and the kind. Written
  by the database only.

A failed transfer opens ``payment_failed`` on each of its invoices (the job does that, in the
same transaction); its exit back to Booked exists since 0002. Every statement can run twice.
A downgrade keeps everything once a status was recorded, because it is part of the audit trail
(NF-01).

Revision ID: 0035
Revises: 0034
Create Date: 2026-12-12
"""

from alembic import op

from argus.db import run_script

revision = "0035"
down_revision = "0034"
branch_labels = None
depends_on = None

UPGRADE = r"""
create or replace function wise_status_kind(s text) returns text language sql immutable
set search_path = pg_catalog, public, pg_temp as $$
  select case
    when s = 'outgoing_payment_sent' then 'sent'
    when s in ('cancelled', 'funds_refunded', 'bounced_back') then 'failed'
    when s in ('incoming_payment_waiting', 'incoming_payment_initiated', 'processing',
               'funds_converted', 'waiting_recipient_input_to_proceed') then 'waiting'
    else 'unknown' end
$$;

create table if not exists wise_transfer_status (
  id bigint generated always as identity primary key,
  wise_payment_id bigint not null references wise_payment(id),
  status text not null check (status ~ '^[a-z_]{1,60}$'),
  seen_at timestamptz not null,                             -- set by the database
  seen_by text not null                                     -- set by the database
);
create index if not exists wise_transfer_status_payment
  on wise_transfer_status (wise_payment_id, id);

-- The last status ARGUS recorded for a Wise payment, or null before the first.
create or replace function wise_transfer_last_status(pid bigint) returns text
language sql stable
set search_path = pg_catalog, public, pg_temp as $$
  select status from wise_transfer_status where wise_payment_id = pid order by id desc limit 1
$$;

-- Whether Wise has given its last word on a transfer: sent, or failed.
create or replace function wise_transfer_final(pid bigint) returns boolean
language sql stable
set search_path = pg_catalog, public, pg_temp as $$
  select coalesce(wise_status_kind(wise_transfer_last_status(pid)) in ('sent', 'failed'), false)
$$;

create or replace function wise_transfer_status_guard() returns trigger language plpgsql
set search_path = pg_catalog, public, pg_temp as $$
declare a text[] := current_actor(); w wise_payment;
begin
  if tg_op <> 'INSERT' then
    raise exception 'a Wise transfer status is part of the audit trail and never changes';
  end if;
  perform payment_job_only('a Wise transfer status');
  select * into w from wise_payment where id = new.wise_payment_id;
  if w.wise_transfer_id is null
     or (select handed_over_at from payment_run where id = w.run_id) is null then
    raise exception 'Wise payment % was not handed over to Wise', new.wise_payment_id;
  end if;
  if wise_transfer_final(w.id) then
    raise exception 'Wise already gave its last word on transfer %', w.wise_transfer_id;
  end if;
  if new.status is not distinct from wise_transfer_last_status(w.id) then
    raise exception 'transfer % already has status %', w.wise_transfer_id, new.status;
  end if;
  new.seen_at := clock_timestamp();
  new.seen_by := a[1] || ':' || a[2];
  return new;
end $$;
drop trigger if exists wise_transfer_status_guard on wise_transfer_status;
create trigger wise_transfer_status_guard before insert or update or delete
  on wise_transfer_status for each row execute function wise_transfer_status_guard();

create or replace function wise_transfer_status_audit() returns trigger language plpgsql
security definer
set search_path = pg_catalog, public, pg_temp as $$
declare w wise_payment; t payment_transfer; facts jsonb; cid bigint;
begin
  select * into w from wise_payment where id = new.wise_payment_id;
  select * into t from payment_transfer where id = w.transfer_id;
  facts := payment_transfer_facts(t) || jsonb_build_object(
    'wise_transfer_id', w.wise_transfer_id,
    'customer_transaction_id', w.customer_transaction_id,
    'old_status', (select status from wise_transfer_status
                   where wise_payment_id = w.id and id < new.id order by id desc limit 1),
    'new_status', new.status,
    'kind', wise_status_kind(new.status));
  for cid in select case_id from payment_transfer_case where transfer_id = w.transfer_id
             order by case_id loop
    insert into audit_event (case_id, payment_run_id, event_type, details)
    values (cid, w.run_id, 'wise_transfer_status_changed', facts);
  end loop;
  return null;
end $$;
drop trigger if exists wise_transfer_status_audit on wise_transfer_status;
create trigger wise_transfer_status_audit after insert on wise_transfer_status
  for each row execute function wise_transfer_status_audit();

-- A case in a payment run is paid only when Wise said its transfer was sent (PY-11). Fires
-- after case_guard (triggers run in name order).
create or replace function case_paid_guard() returns trigger language plpgsql
set search_path = pg_catalog, public, pg_temp as $$
begin
  if new.status = 'paid' and old.status = 'in_payment_run'
     and exists (select 1 from payment_run_item where case_id = old.id and removed_at is null)
  then
    perform payment_job_only('a paid status');
    if not exists (
         select 1 from payment_run_item i
         join payment_transfer_case l on l.case_id = i.case_id
         join payment_transfer t on t.id = l.transfer_id and t.run_id = i.run_id
                                 and t.withdrawn_at is null
         join wise_payment w on w.transfer_id = t.id
         where i.case_id = old.id and i.removed_at is null
           and wise_transfer_last_status(w.id) = 'outgoing_payment_sent') then
      raise exception 'case % is paid only once Wise reports its transfer as sent', old.id;
    end if;
  end if;
  return new;
end $$;
drop trigger if exists case_paid_guard on invoice_case;
create trigger case_paid_guard before update on invoice_case
  for each row execute function case_paid_guard();

-- Like the other database events: only the trigger above writes it.
create or replace function audit_wise_status_events() returns trigger language plpgsql
set search_path = pg_catalog, public, pg_temp as $$
begin
  if pg_trigger_depth() = 1 and new.event_type = 'wise_transfer_status_changed' then
    raise exception 'event % is written by the database, not by the application', new.event_type;
  end if;
  return new;
end $$;
drop trigger if exists audit_wise_status_events on audit_event;
create trigger audit_wise_status_events before insert on audit_event
  for each row execute function audit_wise_status_events();

-- A case that left a run after the hand over (Wise failed its transfer, or Benjamin removed it
-- in Wise, #47) is back in the pool. Its old transfer stays as it was handed over, so "one live
-- transfer per case" (0032) now counts only transfers of a run the case is still in.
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
             join payment_run_item i on i.run_id = t.run_id and i.case_id = o.case_id
                                     and i.removed_at is null
             where l.transfer_id = new.id)
     and (select withdrawn_at from payment_transfer where id = new.id) is null then
    raise exception 'a case of payment transfer % is in another live transfer', new.id;
  end if;
  return null;
end $$;

grant select on wise_transfer_status to argus_app;
grant insert (wise_payment_id, status) on wise_transfer_status to argus_app;
"""

DOWNGRADE = r"""
-- A recorded Wise status is part of the audit trail (NF-01): once one exists, everything stays.
do $$ begin
  if exists (select 1 from wise_transfer_status) then
    raise notice 'Wise transfer statuses exist; their table and rules stay (NF-01)';
    return;
  end if;
  drop trigger audit_wise_status_events on audit_event;
  drop function audit_wise_status_events();
  drop trigger case_paid_guard on invoice_case;
  drop function case_paid_guard();
  drop table wise_transfer_status;
  drop function wise_transfer_status_audit();
  drop function wise_transfer_status_guard();
  drop function wise_transfer_final(bigint);
  drop function wise_transfer_last_status(bigint);
  drop function wise_status_kind(text);
  -- The rule of 0032.
  create or replace function payment_transfer_check() returns trigger language plpgsql
  set search_path = pg_catalog, public, pg_temp as $f$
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
  end $f$;
end $$;
"""


def upgrade() -> None:
    run_script(op.get_bind(), UPGRADE)


def downgrade() -> None:
    run_script(op.get_bind(), DOWNGRADE)
