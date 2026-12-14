"""The summary to Benjamin before a payment run goes to Wise (#49).

Covers PY-09, NF-01, NF-03 and NF-04. On the hand over day, once the transfers of a run are
prepared (#48), the payment run job sends Benjamin one email with what is about to be paid. This
migration holds the rules the database keeps around that email:

- ``payment_run_summary``: one row per run, never two, never removed. It keeps the subject, the
  text, a SHA 256 of both (set by the database), whether it went out in shadow mode, and the
  live transfers it lists. The database checks that those are exactly the live transfers of the
  run and that every open item of the run is in one of them, so a summary is only recorded once
  the transfers exist. The status goes ``pending`` > ``sending`` > ``sent``, or back from
  ``sending`` to ``pending`` when Graph said the email did not go. A row left in ``sending``
  (the job stopped in the middle) is never sent again, so Benjamin never gets the summary of a
  run twice; the run then waits for a person. Only the payment run job writes, only while the
  run is not handed over, and the text never changes.
- **Summary first**: a run can only be handed over to Wise (#50) once its summary is ``sent``.
  In shadow mode the summary is still sent, marked at the top, the same as the daily digest
  (Arita, 16 Nov on #61); ``shadow`` must match the mode at the moment it is recorded.
- **Not sent by the end of the hand over day**: the job opens the new exception reason
  ``payment_summary_not_sent``. It belongs to the run, not to a case, email or statement, so it
  joins the two audit reasons of 0008 that may have no target, with a fingerprint per run.
- **The audit log**: ``payment_run_summary_recorded`` and ``payment_run_summary_sent``, with the
  run, the SHA 256, shadow or not and the number of transfers, written by the database only.
  No name, IBAN or amount goes into the audit log here (NF-03); they are in the email.
- **The vendor's name**: ``payment_transfer`` and ``payment_run_note`` get ``vendor_name``, the
  name DATEV holds when the job prepares the transfer, so the summary names each vendor without
  asking DATEV again.
- **Follow up from the review of PR 233**: ``payment_transfer_guard`` let any session withdraw a
  transfer by setting ``argus.payment_transfer_withdraw``. Now only the payment run job, or the
  database itself when a case leaves its run (a trigger, ``pg_trigger_depth() > 1``), may.

The new exception reason is compared as text, because a value added to an enum cannot be used
in the same transaction. Every statement can run twice. A downgrade keeps everything once a
summary exists, because it is part of the audit trail (NF-01).

Revision ID: 0033
Revises: 0032
Create Date: 2026-12-12
"""

from alembic import op

from argus.db import run_script

revision = "0033"
down_revision = "0032"
branch_labels = None
depends_on = None

UPGRADE = r"""
alter type exception_reason add value if not exists 'payment_summary_not_sent';

alter table exception_item drop constraint if exists exception_item_target;
alter table exception_item add constraint exception_item_target check (
  num_nonnulls(case_id, email_id, statement_id) = 1
  or (num_nonnulls(case_id, email_id, statement_id) = 0
      and reason::text in ('audit_copy_failed', 'audit_check_failed', 'payment_summary_not_sent')
      and jsonb_typeof(facts -> 'fingerprint') = 'string'));

alter table payment_transfer add column if not exists vendor_name text
  check (vendor_name is null or length(vendor_name) between 1 and 200);
alter table payment_run_note add column if not exists vendor_name text
  check (vendor_name is null or length(vendor_name) between 1 and 200);

create table if not exists payment_run_summary (
  id bigint generated always as identity primary key,
  run_id bigint not null unique references payment_run(id),
  shadow boolean not null,
  subject text not null check (length(subject) between 1 and 200),
  body text not null check (length(body) between 1 and 500000),
  sha256 text not null,                                     -- set by the database
  transfer_ids bigint[] not null,                           -- the live transfers it lists
  status text not null check (status in ('pending','sending','sent')),
  attempts integer not null,                                -- set by the database
  recorded_at timestamptz not null,                         -- set by the database
  recorded_by text not null,                                -- set by the database
  sent_at timestamptz,                                      -- set by the database
  check ((status = 'sent') = (sent_at is not null))
);

-- Withdrawing a transfer: the payment run job, or the database when a case leaves its run.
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
  -- Depth 1 is a statement from a session. Deeper is payment_run_item_left, a trigger.
  if pg_trigger_depth() <= 1 then
    perform payment_job_only('a payment transfer');
  end if;
  perform payment_run_open(old.run_id);
  if old.withdrawn_at is not null or new.withdrawn_why is null
     or (new.run_id, new.vendor_account, new.vendor_name, new.currency, new.amount_minor,
         new.iban, new.reference, new.invoice_numbers, new.prepared_at, new.prepared_by)
        is distinct from
        (old.run_id, old.vendor_account, old.vendor_name, old.currency, old.amount_minor,
         old.iban, old.reference, old.invoice_numbers, old.prepared_at, old.prepared_by) then
    raise exception 'payment transfer % can only be withdrawn once, nothing else changes', old.id;
  end if;
  new.withdrawn_at := clock_timestamp();
  return new;
end $$;

create or replace function payment_run_item_left() returns trigger language plpgsql
security definer
set search_path = pg_catalog, public, pg_temp as $$
begin
  -- After the hand over the transfer is with Wise and stays as it was (NF-04, #47).
  if (select handed_over_at from payment_run where id = new.run_id) is not null then
    return null;
  end if;
  update payment_transfer t set withdrawn_why = 'case_left_run'
  where t.run_id = new.run_id and t.withdrawn_at is null
    and exists (select 1 from payment_transfer_case l
                where l.transfer_id = t.id and l.case_id = new.case_id);
  return null;
end $$;

-- The summary: recorded by the job once the transfers exist, sent once, never changed.
create or replace function payment_run_summary_guard() returns trigger language plpgsql
set search_path = pg_catalog, public, pg_temp as $$
declare a text[] := current_actor(); live bigint[];
begin
  if tg_op = 'DELETE' then
    raise exception 'the summary of payment run % is part of the audit trail', old.run_id;
  end if;
  perform payment_job_only('a payment run summary');
  if tg_op = 'INSERT' then
    perform payment_run_open(new.run_id);
    if new.shadow is distinct from (intake_mode_now() <> 'live') then
      raise exception 'the summary of payment run % must say whether ARGUS is in shadow mode',
        new.run_id;
    end if;
    select coalesce(array_agg(t.id order by t.id), '{}') into live
    from payment_transfer t where t.run_id = new.run_id and t.withdrawn_at is null;
    if (select coalesce(array_agg(x order by x), '{}') from unnest(new.transfer_ids) x)
       is distinct from live
       or exists (select 1 from payment_run_item i
                  where i.run_id = new.run_id and i.removed_at is null
                    and not exists (select 1 from payment_transfer_case l
                                    join payment_transfer t on t.id = l.transfer_id
                                    where t.run_id = new.run_id and t.withdrawn_at is null
                                      and l.case_id = i.case_id)) then
      raise exception 'the summary of payment run % must list exactly its live transfers',
        new.run_id;
    end if;
    new.sha256 := encode(sha256(convert_to(new.subject || E'\n\n' || new.body, 'UTF8')), 'hex');
    new.status := 'pending';
    new.attempts := 0;
    new.recorded_at := clock_timestamp();
    new.recorded_by := a[1] || ':' || a[2];
    new.sent_at := null;
    return new;
  end if;
  perform payment_run_open(old.run_id);
  if (new.id, new.run_id, new.shadow, new.subject, new.body, new.sha256, new.transfer_ids,
      new.recorded_at, new.recorded_by)
     is distinct from
     (old.id, old.run_id, old.shadow, old.subject, old.body, old.sha256, old.transfer_ids,
      old.recorded_at, old.recorded_by)
     or (old.status, new.status) not in (('pending','sending'), ('sending','pending'),
                                         ('sending','sent')) then
    raise exception 'the summary of payment run % goes pending, sending, sent, once',
      old.run_id;
  end if;
  new.attempts := old.attempts + case when new.status = 'sending' then 1 else 0 end;
  new.sent_at := case when new.status = 'sent' then clock_timestamp() end;
  return new;
end $$;
drop trigger if exists payment_run_summary_guard on payment_run_summary;
create trigger payment_run_summary_guard before insert or update or delete
  on payment_run_summary for each row execute function payment_run_summary_guard();

create or replace function payment_run_summary_audit() returns trigger language plpgsql
security definer
set search_path = pg_catalog, public, pg_temp as $$
declare r payment_run;
begin
  select * into r from payment_run where id = new.run_id;
  if tg_op = 'INSERT' then
    insert into audit_event (payment_run_id, event_type, details)
    values (new.run_id, 'payment_run_summary_recorded',
            payment_run_facts(r) || jsonb_build_object(
              'sha256', new.sha256, 'shadow', new.shadow,
              'transfers', cardinality(new.transfer_ids)));
  elsif new.status = 'sent' and old.status <> 'sent' then
    insert into audit_event (payment_run_id, event_type, details)
    values (new.run_id, 'payment_run_summary_sent',
            payment_run_facts(r) || jsonb_build_object(
              'sha256', new.sha256, 'shadow', new.shadow, 'sent_at', new.sent_at,
              'attempts', new.attempts, 'transfers', cardinality(new.transfer_ids)));
  end if;
  return null;
end $$;
drop trigger if exists payment_run_summary_audit on payment_run_summary;
create trigger payment_run_summary_audit after insert or update on payment_run_summary
  for each row execute function payment_run_summary_audit();

-- #50 hands a run over only once Benjamin has its summary.
create or replace function payment_run_summary_first() returns trigger language plpgsql
set search_path = pg_catalog, public, pg_temp as $$
begin
  if new.handed_over_at is not null and old.handed_over_at is null
     and not exists (select 1 from payment_run_summary
                     where run_id = old.id and status = 'sent') then
    raise exception 'payment run % goes to Wise only after its summary was sent to Benjamin',
      old.id;
  end if;
  return new;
end $$;
drop trigger if exists payment_run_summary_first on payment_run;
create trigger payment_run_summary_first before update on payment_run
  for each row execute function payment_run_summary_first();

-- Only the payment run job opens payment_summary_not_sent, and only for a run.
create or replace function payment_summary_not_sent_guard() returns trigger language plpgsql
set search_path = pg_catalog, public, pg_temp as $$
begin
  if new.reason::text = 'payment_summary_not_sent' then
    perform payment_job_only('a payment summary exception');
    if num_nonnulls(new.case_id, new.email_id, new.statement_id) <> 0
       or not exists (select 1 from payment_run r
                      where r.id::text = new.facts ->> 'run_id' and r.handed_over_at is null)
       or new.facts ->> 'fingerprint' is distinct from 'payment_run:' || (new.facts ->> 'run_id')
    then
      raise exception 'a payment summary exception names a run that is not handed over';
    end if;
  end if;
  return new;
end $$;
drop trigger if exists payment_summary_not_sent_guard on exception_item;
create trigger payment_summary_not_sent_guard before insert on exception_item
  for each row execute function payment_summary_not_sent_guard();

-- Like the other database events: only the triggers above write these.
create or replace function audit_payment_summary_events() returns trigger language plpgsql
set search_path = pg_catalog, public, pg_temp as $$
begin
  if pg_trigger_depth() = 1 and new.event_type in (
       'payment_run_summary_recorded','payment_run_summary_sent') then
    raise exception 'event % is written by the database, not by the application', new.event_type;
  end if;
  return new;
end $$;
drop trigger if exists audit_payment_summary_events on audit_event;
create trigger audit_payment_summary_events before insert on audit_event
  for each row execute function audit_payment_summary_events();

grant select on payment_run_summary to argus_app;
grant insert (run_id, shadow, subject, body, transfer_ids) on payment_run_summary to argus_app;
grant update (status) on payment_run_summary to argus_app;
grant insert (vendor_name) on payment_transfer to argus_app;
grant insert (vendor_name) on payment_run_note to argus_app;
"""

DOWNGRADE = r"""
-- A summary is part of the audit trail (NF-01): with any in the database everything stays.
-- The enum keeps 'payment_summary_not_sent' either way (see 0019 for why).
do $$ begin
  if exists (select 1 from payment_run_summary)
     or exists (select 1 from exception_item where reason::text = 'payment_summary_not_sent')
     or exists (select 1 from payment_transfer where vendor_name is not null)
     or exists (select 1 from payment_run_note where vendor_name is not null) then
    raise notice 'payment run summaries exist; their tables and rules stay (NF-01)';
    return;
  end if;
  drop trigger audit_payment_summary_events on audit_event;
  drop function audit_payment_summary_events();
  drop trigger payment_summary_not_sent_guard on exception_item;
  drop function payment_summary_not_sent_guard();
  drop trigger payment_run_summary_first on payment_run;
  drop function payment_run_summary_first();
  drop table payment_run_summary;
  drop function payment_run_summary_audit();
  drop function payment_run_summary_guard();
  alter table payment_transfer drop column vendor_name;
  alter table payment_run_note drop column vendor_name;
  alter table exception_item drop constraint exception_item_target;
  alter table exception_item add constraint exception_item_target check (
    num_nonnulls(case_id, email_id, statement_id) = 1
    or (num_nonnulls(case_id, email_id, statement_id) = 0
        and reason::text in ('audit_copy_failed', 'audit_check_failed')
        and jsonb_typeof(facts -> 'fingerprint') = 'string'));
  -- Back to the guard of 0032, session setting and all.
  create or replace function payment_transfer_guard() returns trigger language plpgsql
  set search_path = pg_catalog, public, pg_temp as $f$
  declare a text[] := current_actor();
  begin
    if tg_op = 'DELETE' then
      raise exception 'payment transfer % is part of the audit trail and is never removed',
        old.id;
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
       or (new.run_id, new.vendor_account, new.currency, new.amount_minor, new.iban,
           new.reference, new.invoice_numbers, new.prepared_at, new.prepared_by)
          is distinct from
          (old.run_id, old.vendor_account, old.currency, old.amount_minor, old.iban,
           old.reference, old.invoice_numbers, old.prepared_at, old.prepared_by) then
      raise exception 'payment transfer % can only be withdrawn once, nothing else changes',
        old.id;
    end if;
    new.withdrawn_at := clock_timestamp();
    return new;
  end $f$;
  create or replace function payment_run_item_left() returns trigger language plpgsql
  security definer
  set search_path = pg_catalog, public, pg_temp as $f$
  declare tid bigint;
  begin
    if (select handed_over_at from payment_run where id = new.run_id) is not null then
      return null;
    end if;
    for tid in select t.id from payment_transfer t
               join payment_transfer_case l on l.transfer_id = t.id
               where t.run_id = new.run_id and l.case_id = new.case_id
                 and t.withdrawn_at is null
    loop
      perform set_config('argus.payment_transfer_withdraw', 'on', true);
      update payment_transfer set withdrawn_why = 'case_left_run' where id = tid;
      perform set_config('argus.payment_transfer_withdraw', '', true);
    end loop;
    return null;
  end $f$;
end $$;
"""


def upgrade() -> None:
    run_script(op.get_bind(), UPGRADE)


def downgrade() -> None:
    run_script(op.get_bind(), DOWNGRADE)
