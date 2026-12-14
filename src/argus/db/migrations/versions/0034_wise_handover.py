"""Hand each payment run to Wise as unfunded batch groups (#50).

Covers PY-08, NF-04, VM-04, NF-01, NF-05 and AC-4. On the hand over day, once Benjamin has the
summary of the run (#49), the payment run job creates the run's transfers in Wise: one batch
group per source currency, one Wise transfer per prepared transfer (#48), then marks each batch
group completed and stops. Benjamin funds and releases the batch in Wise. Nothing in this
migration can fund or release a payment (NF-04). This migration holds the rules the database
keeps around that:

- ``wise_batch_group``: one row per run and source currency, with a name that is unique, so a
  lost answer from Wise can be found again by name. The Wise ID is recorded once, and the group
  is marked completed once, only after the run is handed over. The read back after completing
  is recorded once, with whether it matched.
- ``wise_payment``: one row per prepared transfer that goes to Wise, with the
  ``customerTransactionId`` ARGUS gives Wise. It is stored **before** the first call, so a
  retry sends the same ID and Wise never creates the payment twice. The recipient, quote and
  Wise transfer IDs are recorded once each.
- **Only listed cases** (compliance review of PR 222): a Wise payment can be recorded, and its
  Wise transfer ID set, only for a live transfer of a run that is not handed over, whose every
  case is listed in that run (``payment_run_item``, not taken out) and in status In payment
  run.
- **Only what Benjamin saw** (review of PR 236): nothing goes to Wise, and the run cannot be
  handed over, unless the summary was sent, every live transfer of the run is one it lists,
  and every open item of the run is in one of them (no invoice without a transfer, #48).
- **After the summary** (review of PR 237): an add by hand goes to the next run, not to a run
  whose summary is written. A hold (or a direct debit flag) takes the whole transfer of that
  vendor and currency out of the run, back to the pool, so the rest of the run still goes to
  Wise as Benjamin saw it, without that vendor. If a transfer is withdrawn after its batch
  group was opened in Wise, the run is not handed over and its batch groups are never
  completed.
- **Handed over**: ``payment_run.handed_over_at`` can only be set by the payment run job, once
  every live transfer of the run has its Wise transfer. The job sets it right before it marks
  the batch groups completed, so a hold that comes in while it completes them already follows
  the rule of #47 (Benjamin removes that transfer in Wise before funding).
- **A run that missed its hand over day** (review of PR 236): the job releases it. Every open
  item goes back to the pool (``run_released``), its transfers are withdrawn, and the run is
  marked ``released_at`` with why (``not_handed_over`` or ``shadow_mode``). A released run takes
  no transfer, note, summary or Wise payment and is never handed over. The job decides when the
  day has passed; the database only lets the job do it, once, and never after the hand over.
  A batch group that was opened in Wise but never completed cannot be funded.
- **The exception queue**: the new reason ``payment_handover_failed`` belongs to the run, like
  ``payment_summary_not_sent``: no case, a fingerprint per run and kind. Only the payment run
  job opens it.
- **The audit log** (NF-01, NF-05): ``wise_batch_group_created``, ``wise_recipient_created``,
  ``wise_transfer_added`` (on the trail of each case of the transfer),
  ``wise_batch_group_completed``, ``wise_batch_group_read_back`` and ``payment_run_released``
  are written by the database only. They hold the Wise IDs, the ``customerTransactionId``, the
  run and the last four characters of the IBAN, never a token. A failed Wise call is logged by
  the job as ``wise_call_failed``.

The new exception reason is compared as text, because a value added to an enum cannot be used
in the same transaction. Every statement can run twice. A downgrade keeps everything once a
Wise payment, a batch group or a released run exists, because they are part of the audit trail
(NF-01).

Revision ID: 0034
Revises: 0033
Create Date: 2026-12-12
"""

from alembic import op

from argus.db import run_script

revision = "0034"
down_revision = "0033"
branch_labels = None
depends_on = None

UPGRADE = r"""
alter type exception_reason add value if not exists 'payment_handover_failed';

alter table exception_item drop constraint if exists exception_item_target;
alter table exception_item add constraint exception_item_target check (
  num_nonnulls(case_id, email_id, statement_id) = 1
  or (num_nonnulls(case_id, email_id, statement_id) = 0
      and reason::text in ('audit_copy_failed', 'audit_check_failed', 'payment_summary_not_sent',
                           'payment_handover_failed')
      and jsonb_typeof(facts -> 'fingerprint') = 'string'));

alter table payment_run_item drop constraint if exists payment_run_item_removed_why_check;
alter table payment_run_item add constraint payment_run_item_removed_why_check
  check (removed_why in ('payment_hold','direct_debit','back_to_pool','no_iban',
                         'credit_exceeds_invoices','run_released'));

alter table payment_run add column if not exists released_at timestamptz;  -- by the database
alter table payment_run add column if not exists released_why text
  check (released_why in ('not_handed_over','shadow_mode'));
alter table payment_run drop constraint if exists payment_run_released;
alter table payment_run add constraint payment_run_released
  check ((released_at is null) = (released_why is null)
         and (released_at is null or handed_over_at is null));

create table if not exists wise_batch_group (
  id bigint generated always as identity primary key,
  run_id bigint not null references payment_run(id),
  source_currency char(3) not null check (source_currency ~ '^[A-Z]{3}$'),
  name text not null unique check (length(name) between 1 and 100),
  wise_id text check (wise_id ~ '^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$'),
  created_at timestamptz not null,                          -- set by the database
  created_by text not null,                                 -- set by the database
  wise_recorded_at timestamptz,                             -- set by the database
  completed_at timestamptz,                                 -- set by the database
  read_back_matches boolean,
  read_back_at timestamptz,                                 -- set by the database
  unique (run_id, source_currency),
  check ((wise_id is null) = (wise_recorded_at is null)),
  check (completed_at is null or wise_id is not null),
  check ((read_back_at is null) = (read_back_matches is null)),
  check (read_back_at is null or completed_at is not null)
);

create table if not exists wise_payment (
  id bigint generated always as identity primary key,
  transfer_id bigint not null unique references payment_transfer(id),
  run_id bigint not null references payment_run(id),
  batch_group_id bigint not null references wise_batch_group(id),
  customer_transaction_id uuid not null unique,             -- stored before the first call
  recipient_id bigint check (recipient_id > 0),
  quote_id text check (length(quote_id) between 1 and 100),
  wise_transfer_id bigint unique check (wise_transfer_id > 0),
  recorded_at timestamptz not null,                         -- set by the database
  recorded_by text not null,                                -- set by the database
  transfer_added_at timestamptz,                            -- set by the database
  check ((wise_transfer_id is null) = (transfer_added_at is null)),
  check (wise_transfer_id is null or (recipient_id is not null and quote_id is not null))
);
create index if not exists wise_payment_run on wise_payment (run_id);

-- A released run is closed like a handed over one: nothing more is prepared for it.
create or replace function payment_run_open(rid bigint) returns void language plpgsql
set search_path = pg_catalog, public, pg_temp as $$
declare r payment_run;
begin
  select * into r from payment_run where id = rid;
  if r.handed_over_at is not null then
    raise exception 'payment run % was already handed over to Wise', rid;
  end if;
  if r.released_at is not null then
    raise exception 'payment run % missed its hand over day and was released to the pool', rid;
  end if;
end $$;

-- No case joins a released run, nor a run whose summary is written. The add by hand of 0027,
-- now skipping both, and a check on every new item.
create or replace function payment_choice_apply() returns trigger language plpgsql
security definer
set search_path = pg_catalog, public, pg_temp as $$
declare c invoice_case; r payment_run;
begin
  insert into audit_event (case_id, event_type, details)
  values (new.case_id, 'payment_choice_made',
          jsonb_strip_nulls(jsonb_build_object(
            'choice', new.choice, 'choice_id', new.id, 'reason', new.reason,
            'name', new.chosen_by_name, 'sign_in_address', new.chosen_by_address)));
  if new.choice in ('hold','release') then
    update invoice_case set payment_hold = (new.choice = 'hold') where id = new.case_id;
    return null;
  end if;
  select * into c from invoice_case where id = new.case_id;
  -- Not a run whose summary is written: Benjamin saw it without this invoice, so the next
  -- run takes it (review of PR 237).
  select * into r from payment_run
  where handed_over_at is null and released_at is null
    and handover_on >= (clock_timestamp() at time zone 'Europe/Berlin')::date
    and not exists (select 1 from payment_run_summary s where s.run_id = payment_run.id)
  order by handover_on limit 1;
  if c.status = 'booked' and r.id is not null then
    insert into payment_run_item (run_id, case_id, reason, choice_id)
    values (r.id, new.case_id, 'added_by_hand', new.id);
  end if;
  return null;
end $$;

create or replace function payment_run_item_open_run() returns trigger language plpgsql
set search_path = pg_catalog, public, pg_temp as $$
begin
  perform payment_run_open(new.run_id);
  return new;
end $$;
drop trigger if exists payment_run_item_open_run on payment_run_item;
create trigger payment_run_item_open_run before insert on payment_run_item
  for each row execute function payment_run_item_open_run();

-- A case left a run that is not handed over: its live transfer is withdrawn (0033). Once the
-- summary is written, the rest of that transfer leaves the run too, back to the pool, so the
-- run goes on with the transfers Benjamin saw and never gets a new one he did not see
-- (review of PR 237). Before the summary the job prepares a new transfer for the rest.
create or replace function payment_run_item_left() returns trigger language plpgsql
security definer
set search_path = pg_catalog, public, pg_temp as $$
declare tid bigint; cid bigint; why text;
begin
  if (select handed_over_at from payment_run where id = new.run_id) is not null then
    return null;
  end if;
  for tid in select t.id from payment_transfer t
             where t.run_id = new.run_id and t.withdrawn_at is null
               and exists (select 1 from payment_transfer_case l
                           where l.transfer_id = t.id and l.case_id = new.case_id) loop
    update payment_transfer set withdrawn_why = 'case_left_run' where id = tid;
    if exists (select 1 from payment_run_summary where run_id = new.run_id) then
      for cid in select l.case_id from payment_transfer_case l
                 join payment_run_item i on i.case_id = l.case_id and i.run_id = new.run_id
                                        and i.removed_at is null
                 join invoice_case c on c.id = l.case_id and c.status = 'in_payment_run'
                 where l.transfer_id = tid order by l.case_id loop
        why := current_setting('argus.payment_run_leave_why', true);
        -- Leaving with the run (released) keeps that why; a hold says back to the pool.
        perform set_config('argus.payment_run_leave_why',
                           coalesce(nullif(why, ''), 'back_to_pool'), true);
        update invoice_case set status = 'booked' where id = cid;
        perform set_config('argus.payment_run_leave_why', coalesce(why, ''), true);
      end loop;
    end if;
  end loop;
  return null;
end $$;

-- What Benjamin saw is what goes to Wise: the summary was sent, every live transfer is one it
-- lists (a vendor held back after it may be missing, never one it does not list), and every
-- open item of the run is in a live transfer (review of PR 236, review of PR 237).
create or replace function payment_run_matches_summary(rid bigint) returns boolean
language sql stable
set search_path = pg_catalog, public, pg_temp as $$
  select exists (
           select 1 from payment_run_summary s
           where s.run_id = rid and s.status = 'sent'
             and (select coalesce(array_agg(t.id), '{}') from payment_transfer t
                  where t.run_id = rid and t.withdrawn_at is null) <@ s.transfer_ids)
     and not exists (
           select 1 from payment_run_item i
           where i.run_id = rid and i.removed_at is null
             and not exists (select 1 from payment_transfer_case l
                             join payment_transfer t on t.id = l.transfer_id
                             where t.run_id = rid and t.withdrawn_at is null
                               and l.case_id = i.case_id))
$$;

-- Every case of the transfer is listed in its run and In payment run (review of PR 222).
create or replace function payment_transfer_listed(tid bigint, rid bigint) returns boolean
language sql stable
set search_path = pg_catalog, public, pg_temp as $$
  select exists (select 1 from payment_transfer t
                 where t.id = tid and t.run_id = rid and t.withdrawn_at is null)
     and not exists (
           select 1 from payment_transfer_case l
           join invoice_case c on c.id = l.case_id
           where l.transfer_id = tid
             and (c.status <> 'in_payment_run'
                  or not exists (select 1 from payment_run_item i
                                 where i.run_id = rid and i.case_id = l.case_id
                                   and i.removed_at is null)))
$$;

-- The hand over and the release of a run. Replaces the rule of 0033, which it keeps.
create or replace function payment_run_summary_first() returns trigger language plpgsql
set search_path = pg_catalog, public, pg_temp as $$
begin
  if new.handed_over_at is not null and old.handed_over_at is null then
    if not exists (select 1 from payment_run_summary
                   where run_id = old.id and status = 'sent') then
      raise exception 'payment run % goes to Wise only after its summary was sent to Benjamin',
        old.id;
    end if;
    perform payment_job_only('a hand over to Wise');
    if old.released_at is not null or new.released_at is not null then
      raise exception 'payment run % was released to the pool and is never handed over', old.id;
    end if;
    if not payment_run_matches_summary(old.id) then
      raise exception 'payment run % changed since its summary, so it does not go to Wise',
        old.id;
    end if;
    if exists (select 1 from payment_transfer t
               where t.run_id = old.id and t.withdrawn_at is null
                 and not exists (select 1 from wise_payment w
                                 where w.transfer_id = t.id and w.wise_transfer_id is not null))
    then
      raise exception 'payment run % is handed over only once every transfer is in Wise', old.id;
    end if;
    -- A transfer withdrawn after its batch group was opened in Wise may be in that group: the
    -- group must never be completed (review of PR 237).
    if exists (select 1 from wise_payment w
               join payment_transfer t on t.id = w.transfer_id
               join wise_batch_group g on g.id = w.batch_group_id
               where w.run_id = old.id and t.withdrawn_at is not null and g.wise_id is not null)
    then
      raise exception 'payment run % changed while it was handed to Wise', old.id;
    end if;
  end if;
  if new.released_why is distinct from old.released_why then
    perform payment_job_only('a payment run release');
    if old.released_why is not null or new.released_why is null then
      raise exception 'payment run % is released once', old.id;
    end if;
    if old.handed_over_at is not null or new.handed_over_at is not null then
      raise exception 'payment run % was handed over to Wise and cannot be released', old.id;
    end if;
    if exists (select 1 from payment_run_item where run_id = old.id and removed_at is null) then
      raise exception 'payment run % still lists cases; release them first', old.id;
    end if;
    new.released_at := clock_timestamp();
  elsif new.released_at is distinct from old.released_at then
    raise exception 'payment run %: the database sets when it was released', old.id;
  end if;
  return new;
end $$;

create or replace function payment_run_released_audit() returns trigger language plpgsql
security definer
set search_path = pg_catalog, public, pg_temp as $$
begin
  insert into audit_event (payment_run_id, event_type, details)
  values (new.id, 'payment_run_released',
          payment_run_facts(new) || jsonb_build_object('why', new.released_why));
  return null;
end $$;
drop trigger if exists payment_run_released_audit on payment_run;
create trigger payment_run_released_audit after update on payment_run
  for each row when (new.released_at is not null and old.released_at is null)
  execute function payment_run_released_audit();

-- The job releases a run that missed its hand over day: every open item back to the pool,
-- then the run is marked released. Its transfers are withdrawn by payment_run_item_left.
create or replace function payment_run_release(rid bigint, why text) returns void
language plpgsql security definer
set search_path = pg_catalog, public, pg_temp as $$
declare cid bigint;
begin
  perform payment_job_only('a payment run release');
  perform payment_run_open(rid);
  for cid in select case_id from payment_run_item
             where run_id = rid and removed_at is null order by case_id loop
    if (select status from invoice_case where id = cid) = 'in_payment_run' then
      perform set_config('argus.payment_run_leave_why', 'run_released', true);
      update invoice_case set status = 'booked' where id = cid;
      perform set_config('argus.payment_run_leave_why', '', true);
    else
      -- A case that went to the exception queue from the run: only its listing ends here.
      perform payment_run_mark_out(cid, 'run_released');
    end if;
  end loop;
  update payment_run set released_why = why where id = rid;
end $$;
revoke execute on function payment_run_release(bigint, text) from public;
grant execute on function payment_run_release(bigint, text) to argus_app;

-- Batch groups: opened by the job for a run Benjamin has the summary of, recorded once,
-- completed once after the hand over, read back once.
create or replace function wise_batch_group_guard() returns trigger language plpgsql
set search_path = pg_catalog, public, pg_temp as $$
declare a text[] := current_actor();
begin
  if tg_op = 'DELETE' then
    raise exception 'Wise batch group % is part of the audit trail and is never removed', old.id;
  end if;
  perform payment_job_only('a Wise batch group');
  if tg_op = 'INSERT' then
    perform payment_run_open(new.run_id);
    if not payment_run_matches_summary(new.run_id) then
      raise exception 'payment run % changed since its summary, so it does not go to Wise',
        new.run_id;
    end if;
    new.created_at := clock_timestamp();
    new.created_by := a[1] || ':' || a[2];
    new.wise_id := null;
    new.wise_recorded_at := null;
    new.completed_at := null;
    new.read_back_matches := null;
    new.read_back_at := null;
    return new;
  end if;
  if (new.id, new.run_id, new.source_currency, new.name, new.created_at, new.created_by)
     is distinct from
     (old.id, old.run_id, old.source_currency, old.name, old.created_at, old.created_by)
     or (old.wise_id is not null and new.wise_id is distinct from old.wise_id)
     or (old.read_back_at is not null
         and new.read_back_matches is distinct from old.read_back_matches) then
    raise exception 'Wise batch group % only gets its Wise ID, completion and read back once',
      old.id;
  end if;
  if new.wise_id is not null and old.wise_id is null then
    perform payment_run_open(old.run_id);
    new.wise_recorded_at := clock_timestamp();
  end if;
  if new.completed_at is not null and old.completed_at is null then
    if (select handed_over_at from payment_run where id = old.run_id) is null then
      raise exception 'Wise batch group % is completed only after its run is handed over', old.id;
    end if;
    new.completed_at := clock_timestamp();
  elsif new.completed_at is distinct from old.completed_at then
    raise exception 'Wise batch group % is completed once', old.id;
  end if;
  if new.read_back_matches is not null and old.read_back_matches is null then
    if new.completed_at is null then
      raise exception 'Wise batch group % is read back after it is completed', old.id;
    end if;
    new.read_back_at := clock_timestamp();
  elsif new.read_back_at is distinct from old.read_back_at then
    raise exception 'Wise batch group %: the database sets when it was read back', old.id;
  end if;
  return new;
end $$;
drop trigger if exists wise_batch_group_guard on wise_batch_group;
create trigger wise_batch_group_guard before insert or update or delete on wise_batch_group
  for each row execute function wise_batch_group_guard();

create or replace function wise_batch_group_audit() returns trigger language plpgsql
security definer
set search_path = pg_catalog, public, pg_temp as $$
declare r payment_run; facts jsonb;
begin
  select * into r from payment_run where id = new.run_id;
  facts := payment_run_facts(r) || jsonb_build_object(
    'batch_group', new.id, 'wise_batch_group_id', new.wise_id,
    'source_currency', new.source_currency, 'outcome', 'done');
  if new.wise_id is not null and old.wise_id is null then
    insert into audit_event (payment_run_id, event_type, details)
    values (new.run_id, 'wise_batch_group_created', facts);
  end if;
  if new.completed_at is not null and old.completed_at is null then
    insert into audit_event (payment_run_id, event_type, details)
    values (new.run_id, 'wise_batch_group_completed',
            facts || jsonb_build_object('completed_at', new.completed_at,
                                        'transfers', (select count(*) from wise_payment
                                                      where batch_group_id = new.id)));
  end if;
  if new.read_back_at is not null and old.read_back_at is null then
    insert into audit_event (payment_run_id, event_type, details)
    values (new.run_id, 'wise_batch_group_read_back',
            facts || jsonb_build_object('outcome',
                       case when new.read_back_matches then 'matches' else 'differs' end));
  end if;
  return null;
end $$;
drop trigger if exists wise_batch_group_audit on wise_batch_group;
create trigger wise_batch_group_audit after update on wise_batch_group
  for each row execute function wise_batch_group_audit();

-- Wise payments: one per live transfer of a run, only for listed cases, IDs recorded once.
create or replace function wise_payment_guard() returns trigger language plpgsql
set search_path = pg_catalog, public, pg_temp as $$
declare a text[] := current_actor();
begin
  if tg_op = 'DELETE' then
    raise exception 'Wise payment % is part of the audit trail and is never removed', old.id;
  end if;
  perform payment_job_only('a Wise payment');
  if tg_op = 'INSERT' then
    perform payment_run_open(new.run_id);
    if not payment_run_matches_summary(new.run_id) then
      raise exception 'payment run % changed since its summary, so it does not go to Wise',
        new.run_id;
    end if;
    if not exists (select 1 from wise_batch_group g
                   where g.id = new.batch_group_id and g.run_id = new.run_id) then
      raise exception 'Wise batch group % is not of payment run %', new.batch_group_id,
        new.run_id;
    end if;
    if not payment_transfer_listed(new.transfer_id, new.run_id) then
      raise exception 'transfer % pays a case that is not listed in payment run %',
        new.transfer_id, new.run_id;
    end if;
    new.recipient_id := null;
    new.quote_id := null;
    new.wise_transfer_id := null;
    new.transfer_added_at := null;
    new.recorded_at := clock_timestamp();
    new.recorded_by := a[1] || ':' || a[2];
    return new;
  end if;
  if (new.id, new.transfer_id, new.run_id, new.batch_group_id, new.customer_transaction_id,
      new.recorded_at, new.recorded_by)
     is distinct from
     (old.id, old.transfer_id, old.run_id, old.batch_group_id, old.customer_transaction_id,
      old.recorded_at, old.recorded_by)
     or (old.recipient_id is not null and new.recipient_id is distinct from old.recipient_id)
     or (old.wise_transfer_id is not null
         and (new.wise_transfer_id, new.quote_id) is distinct from
             (old.wise_transfer_id, old.quote_id)) then
    raise exception 'Wise payment % only gets its Wise IDs once', old.id;
  end if;
  perform payment_run_open(old.run_id);
  if new.wise_transfer_id is not null and old.wise_transfer_id is null then
    if not payment_transfer_listed(old.transfer_id, old.run_id) then
      raise exception 'transfer % pays a case that is not listed in payment run %',
        old.transfer_id, old.run_id;
    end if;
    new.transfer_added_at := clock_timestamp();
  elsif new.transfer_added_at is distinct from old.transfer_added_at then
    raise exception 'Wise payment %: the database sets when the transfer was added', old.id;
  end if;
  return new;
end $$;
drop trigger if exists wise_payment_guard on wise_payment;
create trigger wise_payment_guard before insert or update or delete on wise_payment
  for each row execute function wise_payment_guard();

create or replace function wise_payment_audit() returns trigger language plpgsql
security definer
set search_path = pg_catalog, public, pg_temp as $$
declare t payment_transfer; g wise_batch_group; facts jsonb; cid bigint;
begin
  select * into t from payment_transfer where id = new.transfer_id;
  select * into g from wise_batch_group where id = new.batch_group_id;
  facts := payment_transfer_facts(t) || jsonb_build_object(
    'customer_transaction_id', new.customer_transaction_id,
    'wise_batch_group_id', g.wise_id, 'source_currency', g.source_currency,
    'wise_recipient_id', new.recipient_id, 'outcome', 'done');
  if new.recipient_id is not null and old.recipient_id is null then
    insert into audit_event (payment_run_id, event_type, details)
    values (new.run_id, 'wise_recipient_created', facts);
  end if;
  if new.wise_transfer_id is not null and old.wise_transfer_id is null then
    facts := facts || jsonb_build_object('wise_quote_id', new.quote_id,
                                         'wise_transfer_id', new.wise_transfer_id);
    for cid in select case_id from payment_transfer_case where transfer_id = new.transfer_id
               order by case_id loop
      insert into audit_event (case_id, payment_run_id, event_type, details)
      values (cid, new.run_id, 'wise_transfer_added', facts);
    end loop;
  end if;
  return null;
end $$;
drop trigger if exists wise_payment_audit on wise_payment;
create trigger wise_payment_audit after update on wise_payment
  for each row execute function wise_payment_audit();

-- Only the payment run job opens payment_handover_failed, and only for a run.
create or replace function payment_handover_failed_guard() returns trigger language plpgsql
set search_path = pg_catalog, public, pg_temp as $$
begin
  if new.reason::text = 'payment_handover_failed' then
    perform payment_job_only('a payment hand over exception');
    if num_nonnulls(new.case_id, new.email_id, new.statement_id) <> 0
       or not exists (select 1 from payment_run r where r.id::text = new.facts ->> 'run_id')
       or new.facts ->> 'fingerprint' not like
          'payment_handover:' || (new.facts ->> 'run_id') || ':%' then
      raise exception 'a payment hand over exception names its run';
    end if;
  end if;
  return new;
end $$;
drop trigger if exists payment_handover_failed_guard on exception_item;
create trigger payment_handover_failed_guard before insert on exception_item
  for each row execute function payment_handover_failed_guard();

-- Like the other database events: only the triggers above write these.
create or replace function audit_wise_handover_events() returns trigger language plpgsql
set search_path = pg_catalog, public, pg_temp as $$
begin
  if pg_trigger_depth() = 1 and new.event_type in (
       'wise_batch_group_created','wise_recipient_created','wise_transfer_added',
       'wise_batch_group_completed','wise_batch_group_read_back','payment_run_released') then
    raise exception 'event % is written by the database, not by the application', new.event_type;
  end if;
  return new;
end $$;
drop trigger if exists audit_wise_handover_events on audit_event;
create trigger audit_wise_handover_events before insert on audit_event
  for each row execute function audit_wise_handover_events();

grant select on wise_batch_group, wise_payment to argus_app;
grant insert (run_id, source_currency, name) on wise_batch_group to argus_app;
grant update (wise_id, completed_at, read_back_matches) on wise_batch_group to argus_app;
grant insert (transfer_id, run_id, batch_group_id, customer_transaction_id)
  on wise_payment to argus_app;
grant update (recipient_id, quote_id, wise_transfer_id) on wise_payment to argus_app;
"""

DOWNGRADE = r"""
-- Wise payments, batch groups and released runs are part of the audit trail (NF-01): with any
-- of them in the database everything stays. The enum keeps 'payment_handover_failed' either
-- way (see 0019 for why).
do $$ begin
  if exists (select 1 from wise_batch_group) or exists (select 1 from wise_payment)
     or exists (select 1 from payment_run where released_at is not null)
     or exists (select 1 from exception_item where reason::text = 'payment_handover_failed')
     or exists (select 1 from payment_run_item where removed_why = 'run_released') then
    raise notice 'Wise hand overs exist; their tables and rules stay (NF-01)';
    return;
  end if;
  drop trigger audit_wise_handover_events on audit_event;
  drop function audit_wise_handover_events();
  drop trigger payment_handover_failed_guard on exception_item;
  drop function payment_handover_failed_guard();
  drop table wise_payment;
  drop table wise_batch_group;
  drop function wise_payment_audit();
  drop function wise_payment_guard();
  drop function wise_batch_group_audit();
  drop function wise_batch_group_guard();
  drop function payment_run_release(bigint, text);
  drop trigger payment_run_item_open_run on payment_run_item;
  drop function payment_run_item_open_run();
  -- The add by hand of 0027.
  create or replace function payment_choice_apply() returns trigger language plpgsql
  security definer
  set search_path = pg_catalog, public, pg_temp as $f$
  declare c invoice_case; r payment_run;
  begin
    insert into audit_event (case_id, event_type, details)
    values (new.case_id, 'payment_choice_made',
            jsonb_strip_nulls(jsonb_build_object(
              'choice', new.choice, 'choice_id', new.id, 'reason', new.reason,
              'name', new.chosen_by_name, 'sign_in_address', new.chosen_by_address)));
    if new.choice in ('hold','release') then
      update invoice_case set payment_hold = (new.choice = 'hold') where id = new.case_id;
      return null;
    end if;
    select * into c from invoice_case where id = new.case_id;
    select * into r from payment_run
    where handed_over_at is null
      and handover_on >= (clock_timestamp() at time zone 'Europe/Berlin')::date
    order by handover_on limit 1;
    if c.status = 'booked' and r.id is not null then
      insert into payment_run_item (run_id, case_id, reason, choice_id)
      values (r.id, new.case_id, 'added_by_hand', new.id);
    end if;
    return null;
  end $f$;
  drop trigger payment_run_released_audit on payment_run;
  drop function payment_run_released_audit();
  -- Back to the rule of 0033.
  create or replace function payment_run_summary_first() returns trigger language plpgsql
  set search_path = pg_catalog, public, pg_temp as $f$
  begin
    if new.handed_over_at is not null and old.handed_over_at is null
       and not exists (select 1 from payment_run_summary
                       where run_id = old.id and status = 'sent') then
      raise exception 'payment run % goes to Wise only after its summary was sent to Benjamin',
        old.id;
    end if;
    return new;
  end $f$;
  drop function payment_transfer_listed(bigint, bigint);
  -- payment_run_item_left as in 0033.
  create or replace function payment_run_item_left() returns trigger language plpgsql
  security definer
  set search_path = pg_catalog, public, pg_temp as $f$
  begin
    if (select handed_over_at from payment_run where id = new.run_id) is not null then
      return null;
    end if;
    update payment_transfer t set withdrawn_why = 'case_left_run'
    where t.run_id = new.run_id and t.withdrawn_at is null
      and exists (select 1 from payment_transfer_case l
                  where l.transfer_id = t.id and l.case_id = new.case_id);
    return null;
  end $f$;
  drop function payment_run_matches_summary(bigint);
  create or replace function payment_run_open(rid bigint) returns void language plpgsql
  set search_path = pg_catalog, public, pg_temp as $f$
  begin
    if (select handed_over_at from payment_run where id = rid) is not null then
      raise exception 'payment run % was already handed over to Wise', rid;
    end if;
  end $f$;
  alter table payment_run drop constraint payment_run_released;
  alter table payment_run drop column released_why;
  alter table payment_run drop column released_at;
  alter table payment_run_item drop constraint payment_run_item_removed_why_check;
  alter table payment_run_item add constraint payment_run_item_removed_why_check
    check (removed_why in ('payment_hold','direct_debit','back_to_pool','no_iban',
                           'credit_exceeds_invoices'));
  alter table exception_item drop constraint exception_item_target;
  alter table exception_item add constraint exception_item_target check (
    num_nonnulls(case_id, email_id, statement_id) = 1
    or (num_nonnulls(case_id, email_id, statement_id) = 0
        and reason::text in ('audit_copy_failed', 'audit_check_failed',
                             'payment_summary_not_sent')
        and jsonb_typeof(facts -> 'fingerprint') = 'string'));
end $$;
"""


def upgrade() -> None:
    run_script(op.get_bind(), UPGRADE)


def downgrade() -> None:
    run_script(op.get_bind(), DOWNGRADE)
