"""Payment runs: which booked invoices go into each run, holds and manual adds (#47).

Covers PY-04, PY-05, PY-06, PY-10, PY-13, NF-01 and NF-04. On each hand over day (#46) ARGUS
builds the payment run from the pool. This migration holds the rules the database keeps, so no
code path can get round them. It prepares a run and nothing else: no table here can release a
payment, and nothing calls Wise (NF-04).

- ``payment_run``: one row per run of the calendar, built once. The planned date and the hand
  over date are each unique, so a second start on the same day cannot build a second run.
  ``due_line`` is the hand over date of the following run (PY-04; Arita, 30 Nov). Only a job
  builds a run, and the database sets when and which job. ``handed_over_at`` is set once, by a
  job, when the run goes to Wise (#50); nothing else in a run ever changes, and no run is ever
  removed.
- ``payment_run_item``: one row per case taken into a run, with why (due, discount, overdue,
  reminder, no due date, credit note, added by hand) and the due and discount dates it was
  taken on. Only a job inserts one; a person's add goes in only through their choice and its
  reason. Inserting the row is what moves the case from Booked to In payment run, in the same
  statement. The database refuses it when the case is not a Booked incoming invoice or credit
  note, is held back, is paid by direct debit (the case's own flag or the vendor's flag in the
  approver table, the same check as the pool of #46), or the run was already handed over. A
  case is in at most one run at a time: a unique index over the rows not taken out. A row is
  never removed; when its case leaves the run before the hand over, or goes back to the pool
  later, the database marks it taken out with who and why.
  A credit note taken in to be offset leaves the run with its vendor's last invoice.
- ``payment_choice`` (PY-10): a person holds an invoice back, releases the hold, or adds it to
  the next run by hand, always with a reason of at least three characters. Only a person makes
  a choice (a ``user:`` actor with a name); a job never does. The database records who, the
  person's name and sign in address at that moment (ADR 0008), and when. Inserting the row is
  what changes the case: ``payment_hold`` on ``invoice_case`` now only changes together with
  such a row in the same transaction. Only finance may choose (never admin, never an
  approver); the page checks the role.
- **The vendor flag in the guard** (review notes of PR 219): moving a case into In payment run
  is now also refused when its vendor is flagged for direct debit in the approver table, not
  only for the case's own flags (0002).
- **Taking a case back out** (PY-10, PY-13): when a hold or a direct debit flag is set on an
  invoice that is in a run, on the case or on its vendor, and the run was not handed over yet,
  the database takes the case out of the run and back to Booked (the pool) in the same
  transaction, and logs who did it. When the run was already handed over, ARGUS cannot pull
  the transfer back (NF-04; Arita, 28 Oct): the case goes to the exception queue with the new
  reason ``transfer_to_remove`` and a notice to Benjamin is queued in ``payment_stop_notice``,
  which the sweep sends right away. Benjamin ends the exception once he has removed the transfer
  in Wise, as ``put_back_in_pool``; the case then goes back to Booked.
- **The audit log**: ``payment_run_built``, ``payment_run_handed_over``,
  ``payment_run_case_added``, ``payment_run_case_removed``, ``payment_choice_made`` and
  ``payment_stop_notice_sent`` or ``payment_stop_notice_not_sent`` are written by the database
  only, each with the run (``payment_run_id``) where there is one. The run itself writes
  ``payment_run_case_left_out`` for each case of the pool it did not take, with why (direct
  debit, held back, due later, credit note waiting for an invoice).

The new reason is compared as text, because a value added to an enum cannot be used in the
same transaction. For the same reason its exit from exception (back to Booked) is added by
``payment_run_take_out`` the first time it opens one, not here.

Every statement can run twice. A downgrade keeps everything when a run or a choice exists,
because they are part of the audit trail (NF-01).

Revision ID: 0027
Revises: 0022
Create Date: 2026-11-30
"""

from alembic import op

from argus.db import run_script

revision = "0027"
# Rechain to "0024" once PR 210 (0023) and PR 212 (0024) are merged, see the PR description.
down_revision = "0022"
branch_labels = None
depends_on = None

UPGRADE = r"""
alter type exception_reason add value if not exists 'transfer_to_remove';

-- The same rule as DIRECT_DEBIT_SQL in argus.payments.pool (#46): the case's own flag from the
-- e-invoice, or its vendor's flag in the approver table. A test checks that both agree.
create or replace function case_paid_by_direct_debit(c invoice_case) returns boolean
language sql stable
set search_path = pg_catalog, public, pg_temp as $$
  select c.direct_debit or coalesce((select v.direct_debit from vendor_approver v
                                     where v.vendor_account = c.partner_account), false)
$$;

create table if not exists payment_run (
  id bigint generated always as identity primary key,
  kind text not null check (kind in ('mid_month','month_end')),
  planned_on date not null unique,
  handover_on date not null unique check (handover_on <= planned_on),
  due_line date not null check (due_line > handover_on),  -- PY-04, the following run's hand over
  built_at timestamptz not null,                            -- set by the database
  built_by text not null,                                   -- the job, set by the database
  handed_over_at timestamptz                                -- #50, set once by the database
);

create table if not exists payment_choice (
  id bigint generated always as identity primary key,
  case_id bigint not null references invoice_case(id),
  choice text not null check (choice in ('hold','release','add')),
  reason text not null check (length(correction_trim(reason)) between 3 and 500),
  chosen_by text not null,                                  -- user:<Entra object ID>, database
  chosen_by_name text not null check (length(correction_trim(chosen_by_name)) between 1 and 200),
  chosen_by_address text,
  chosen_at timestamptz not null,                           -- set by the database
  txid bigint not null                                      -- set by the database
);
create index if not exists payment_choice_case on payment_choice (case_id, id);

create table if not exists payment_run_item (
  id bigint generated always as identity primary key,
  run_id bigint not null references payment_run(id),
  case_id bigint not null references invoice_case(id),
  reason text not null check (reason in ('due','discount','overdue','reminder','no_due_date',
                                         'credit_note','added_by_hand')),
  due_on date,                                              -- as read from the invoice
  discount_until date,
  choice_id bigint references payment_choice(id),           -- the "add" choice, by hand only
  added_at timestamptz not null,                            -- set by the database
  added_by text not null,                                   -- set by the database
  removed_at timestamptz,                                   -- set by the database only
  removed_by text,
  removed_why text check (removed_why in ('payment_hold','direct_debit','back_to_pool')),
  check ((reason = 'added_by_hand') = (choice_id is not null)),
  check ((removed_at is null) = (removed_why is null)
         and (removed_at is null) = (removed_by is null))
);
-- A case is in at most one run at a time (#47).
create unique index if not exists payment_run_item_one_open_run on payment_run_item (case_id)
  where removed_at is null;
create unique index if not exists payment_run_item_choice on payment_run_item (choice_id)
  where choice_id is not null;

create table if not exists payment_stop_notice (
  id bigint generated always as identity primary key,
  case_id bigint not null references invoice_case(id),
  exception_id bigint not null unique references exception_item(id),
  run_id bigint not null references payment_run(id),
  why text not null check (why in ('payment_hold','direct_debit')),
  status text not null default 'pending' check (status in ('pending','sent','not_sent_shadow')),
  queued_at timestamptz not null default clock_timestamp(),
  done_at timestamptz,
  check ((status = 'pending') = (done_at is null))
);

-- Runs: built by a job, handed over once, otherwise never changed or removed.
create or replace function payment_run_guard() returns trigger language plpgsql
set search_path = pg_catalog, public, pg_temp as $$
declare a text[] := current_actor();
begin
  if tg_op = 'DELETE' then
    raise exception 'payment run % is part of the audit trail and is never removed', old.id;
  end if;
  if a[1] <> 'system' then
    raise exception 'only a job of ARGUS builds or hands over a payment run, not %',
      a[1] || ':' || a[2];
  end if;
  if tg_op = 'INSERT' then
    if new.handed_over_at is not null then
      raise exception 'a new payment run is not handed over yet';
    end if;
    new.built_at := clock_timestamp();
    new.built_by := a[1] || ':' || a[2];
    return new;
  end if;
  if (new.kind, new.planned_on, new.handover_on, new.due_line, new.built_at, new.built_by)
     is distinct from
     (old.kind, old.planned_on, old.handover_on, old.due_line, old.built_at, old.built_by) then
    raise exception 'payment run % cannot change', old.id;
  end if;
  if old.handed_over_at is not null then
    raise exception 'payment run % was already handed over', old.id;
  end if;
  if new.handed_over_at is null then
    return new;
  end if;
  new.handed_over_at := clock_timestamp();
  return new;
end $$;
drop trigger if exists payment_run_guard on payment_run;
create trigger payment_run_guard before insert or update or delete on payment_run
  for each row execute function payment_run_guard();

create or replace function payment_run_audit() returns trigger language plpgsql security definer
set search_path = pg_catalog, public, pg_temp as $$
begin
  if tg_op = 'INSERT' then
    insert into audit_event (payment_run_id, event_type, details)
    values (new.id, 'payment_run_built',
            jsonb_build_object('kind', new.kind, 'planned_on', new.planned_on,
                               'handover_on', new.handover_on, 'due_line', new.due_line));
  elsif new.handed_over_at is not null and old.handed_over_at is null then
    insert into audit_event (payment_run_id, event_type, details)
    values (new.id, 'payment_run_handed_over',
            jsonb_build_object('planned_on', new.planned_on, 'handover_on', new.handover_on));
  end if;
  return null;
end $$;
drop trigger if exists payment_run_audit on payment_run;
create trigger payment_run_audit after insert or update on payment_run
  for each row execute function payment_run_audit();

-- What a run event says about its run, for the case trail.
create or replace function payment_run_facts(r payment_run) returns jsonb language sql stable
set search_path = pg_catalog, public, pg_temp as $$
  select jsonb_build_object('run_id', r.id, 'run_kind', r.kind, 'planned_on', r.planned_on,
                            'handover_on', r.handover_on)
$$;

-- Taking a case into a run moves it to In payment run in the same statement.
create or replace function payment_run_item_guard() returns trigger language plpgsql
set search_path = pg_catalog, public, pg_temp as $$
declare a text[] := current_actor(); c invoice_case; r payment_run;
begin
  if tg_op = 'DELETE' then
    raise exception 'a case taken into a payment run stays in the audit trail';
  end if;
  if tg_op = 'UPDATE' then
    -- Only payment_run_take_out and payment_run_back_to_pool mark a row taken out.
    if current_setting('argus.payment_run_take_out', true) is distinct from 'on'
       or (new.run_id, new.case_id, new.reason, new.due_on, new.discount_until, new.choice_id,
           new.added_at, new.added_by)
          is distinct from
          (old.run_id, old.case_id, old.reason, old.due_on, old.discount_until, old.choice_id,
           old.added_at, old.added_by)
       or old.removed_at is not null then
      raise exception 'case % in payment run % cannot change here', old.case_id, old.run_id;
    end if;
    return new;
  end if;
  -- A job builds the run. A person only adds a case by hand, through their choice and its
  -- reason (payment_choice_apply), never straight into a run (compliance review of PR 222).
  -- The choice must be made in this same transaction, so an old add from before a hold and a
  -- release cannot be used again (code review of PR 222).
  if a[1] <> 'system' and (new.reason <> 'added_by_hand' or new.choice_id is null
                           or not exists (select 1 from payment_choice
                                          where id = new.choice_id
                                            and txid = txid_current())) then
    raise exception 'a person adds case % to a payment run only with a choice and a reason',
      new.case_id;
  end if;
  select * into r from payment_run where id = new.run_id;
  select * into c from invoice_case where id = new.case_id for update;
  if r.handed_over_at is not null then
    raise exception 'payment run % was already handed over to Wise', new.run_id;
  end if;
  if c.kind not in ('incoming_invoice','incoming_credit_note') or c.status <> 'booked' then
    raise exception 'case % is not a booked incoming invoice or credit note', new.case_id;
  end if;
  if c.payment_hold or case_paid_by_direct_debit(c) then
    raise exception
      'case % is paid by direct debit or held back and cannot go into a payment run', c.id;
  end if;
  if new.choice_id is not null and not exists (
       select 1 from payment_choice
       where id = new.choice_id and case_id = new.case_id and choice = 'add') then
    raise exception 'choice % is not a manual add of case %', new.choice_id, new.case_id;
  end if;
  new.added_at := clock_timestamp();
  new.added_by := a[1] || ':' || a[2];
  new.removed_at := null;
  new.removed_by := null;
  new.removed_why := null;
  return new;
end $$;
drop trigger if exists payment_run_item_guard on payment_run_item;
create trigger payment_run_item_guard before insert or update or delete on payment_run_item
  for each row execute function payment_run_item_guard();

create or replace function payment_run_item_added() returns trigger language plpgsql
security definer
set search_path = pg_catalog, public, pg_temp as $$
declare r payment_run;
begin
  select * into r from payment_run where id = new.run_id;
  insert into audit_event (case_id, payment_run_id, event_type, details)
  values (new.case_id, new.run_id, 'payment_run_case_added',
          payment_run_facts(r) || jsonb_strip_nulls(jsonb_build_object(
            'reason', new.reason, 'due_on', new.due_on, 'discount_until', new.discount_until,
            'choice_id', new.choice_id)));
  update invoice_case set status = 'in_payment_run' where id = new.case_id;
  return null;
end $$;
drop trigger if exists payment_run_item_added on payment_run_item;
create trigger payment_run_item_added after insert on payment_run_item
  for each row execute function payment_run_item_added();

-- Mark the open run row of a case taken out, and log it. Returns the run, or null when the
-- case has no open row.
create or replace function payment_run_mark_out(cid bigint, why text) returns bigint
language plpgsql security definer
set search_path = pg_catalog, public, pg_temp as $$
declare a text[] := current_actor(); it payment_run_item; r payment_run;
begin
  select * into it from payment_run_item where case_id = cid and removed_at is null for update;
  if not found then
    return null;
  end if;
  select * into r from payment_run where id = it.run_id;
  perform set_config('argus.payment_run_take_out', 'on', true);
  update payment_run_item
  set removed_at = clock_timestamp(), removed_by = a[1] || ':' || a[2], removed_why = why
  where id = it.id;
  perform set_config('argus.payment_run_take_out', '', true);
  insert into audit_event (case_id, payment_run_id, event_type, details)
  values (cid, it.run_id, 'payment_run_case_removed',
          payment_run_facts(r) || jsonb_build_object('why', why));
  return it.run_id;
end $$;

-- A hold or a direct debit flag reached a case in a run (PY-10, PY-13). Before the hand over
-- the case goes back to the pool. After it, ARGUS cannot pull the transfer back (NF-04): the
-- case goes to the exception queue and Benjamin gets a notice to remove it in Wise.
create or replace function payment_run_take_out(cid bigint, why text) returns void
language plpgsql security definer
set search_path = pg_catalog, public, pg_temp as $$
declare c invoice_case; it payment_run_item; r payment_run; eid bigint; cn bigint;
begin
  select * into c from invoice_case where id = cid for update;
  if c.status is distinct from 'in_payment_run' then
    return;
  end if;
  select * into it from payment_run_item where case_id = cid and removed_at is null;
  if not found then
    return;
  end if;
  select * into r from payment_run where id = it.run_id;
  if r.handed_over_at is null then
    perform payment_run_mark_out(cid, why);
    update invoice_case set status = 'booked' where id = cid;
    -- A credit note went in only to be offset against an invoice of its vendor. When the
    -- vendor's last invoice leaves the run, its credit notes go back to the pool too (code
    -- review of PR 222).
    if c.kind = 'incoming_invoice' and not exists (
         select 1 from payment_run_item i join invoice_case o on o.id = i.case_id
         where i.run_id = r.id and i.removed_at is null and o.kind = 'incoming_invoice'
           and o.partner_account is not distinct from c.partner_account) then
      for cn in select i.case_id from payment_run_item i join invoice_case o on o.id = i.case_id
                where i.run_id = r.id and i.removed_at is null and i.reason = 'credit_note'
                  and o.status = 'in_payment_run'
                  and o.partner_account is not distinct from c.partner_account
                order by i.case_id loop
        perform payment_run_mark_out(cn, 'back_to_pool');
        update invoice_case set status = 'booked' where id = cn;
      end loop;
    end if;
    return;
  end if;
  -- Its exit back to Booked, added here because a new enum value cannot be used in the
  -- migration that adds it (see the module text).
  insert into exception_exit (reason, resume_status, to_status)
  values ('transfer_to_remove', 'in_payment_run', 'booked') on conflict do nothing;
  insert into exception_item (case_id, reason, detail, facts)
  values (cid, 'transfer_to_remove',
          'This invoice was '
          || case when why = 'payment_hold' then 'held back'
                  else 'marked as paid by direct debit' end
          || ' after its payment run (planned ' || to_char(r.planned_on, 'DD.MM.YYYY')
          || ') was handed over to Wise. ARGUS cannot take the transfer back. Remove the transfer'
          || ' for this invoice in Wise before you release the batch, then end this exception.',
          payment_run_facts(r) || jsonb_build_object('why', why))
  returning id into eid;
  update invoice_case set status = 'exception' where id = cid;
  insert into payment_stop_notice (case_id, exception_id, run_id, why)
  values (cid, eid, r.id, why);
end $$;

-- A case that goes back to Booked from a run (taken out, a failed payment, a transfer removed
-- after the hand over) leaves the run, so the next run can take it again.
create or replace function payment_run_back_to_pool() returns trigger language plpgsql
security definer
set search_path = pg_catalog, public, pg_temp as $$
begin
  perform payment_run_mark_out(new.id, 'back_to_pool');
  return null;
end $$;
drop trigger if exists payment_run_back_to_pool on invoice_case;
create trigger payment_run_back_to_pool after update on invoice_case
  for each row when (new.status = 'booked' and old.status in ('in_payment_run','exception'))
  execute function payment_run_back_to_pool();

-- The extra rules for invoice_case. Fires after case_guard (triggers run in name order).
create or replace function case_payment_guard() returns trigger language plpgsql
set search_path = pg_catalog, public, pg_temp as $$
begin
  -- The vendor's direct debit flag counts too, the same check as the pool (review of PR 219).
  if new.status = 'in_payment_run' and new.status is distinct from old.status
     and case_paid_by_direct_debit(new) then
    raise exception
      'case % is paid by direct debit or held back and cannot go into a payment run', old.id;
  end if;
  -- A hold only changes with a person's choice and reason in the same transaction (PY-10).
  if new.payment_hold is distinct from old.payment_hold and not exists (
       select 1 from payment_choice
       where case_id = old.id and txid = txid_current()
         and choice = case when new.payment_hold then 'hold' else 'release' end) then
    raise exception 'a hold on case % only changes with a person''s choice and reason', old.id;
  end if;
  return new;
end $$;
drop trigger if exists case_payment_guard on invoice_case;
create trigger case_payment_guard before update on invoice_case
  for each row execute function case_payment_guard();

create or replace function case_payment_stop() returns trigger language plpgsql
security definer
set search_path = pg_catalog, public, pg_temp as $$
begin
  if new.payment_hold and not old.payment_hold then
    perform payment_run_take_out(new.id, 'payment_hold');
  elsif new.direct_debit and not old.direct_debit then
    perform payment_run_take_out(new.id, 'direct_debit');
  end if;
  return null;
end $$;
drop trigger if exists case_payment_stop on invoice_case;
create trigger case_payment_stop after update on invoice_case
  for each row when ((new.payment_hold and not old.payment_hold)
                     or (new.direct_debit and not old.direct_debit))
  execute function case_payment_stop();

-- The vendor is flagged for direct debit in the approver table: every invoice of it in a run
-- comes out (PY-13).
create or replace function vendor_direct_debit_stop() returns trigger language plpgsql
security definer
set search_path = pg_catalog, public, pg_temp as $$
declare cid bigint;
begin
  for cid in select id from invoice_case
             where partner_account = new.vendor_account and status = 'in_payment_run'
             order by id loop
    perform payment_run_take_out(cid, 'direct_debit');
  end loop;
  return null;
end $$;
drop trigger if exists vendor_direct_debit_stop on vendor_approver;
create trigger vendor_direct_debit_stop after insert or update on vendor_approver
  for each row when (new.direct_debit)
  execute function vendor_direct_debit_stop();

-- A person's choice. The database fills in who and when, and the choice changes the case.
create or replace function payment_choice_guard() returns trigger language plpgsql
set search_path = pg_catalog, public, pg_temp as $$
declare a text[] := current_actor(); c invoice_case;
begin
  if tg_op <> 'INSERT' then
    raise exception 'a payment choice is part of the audit trail and never changes';
  end if;
  if a[1] <> 'user' then
    raise exception 'only a person can hold back or add an invoice, not %', a[1] || ':' || a[2];
  end if;
  select * into c from invoice_case where id = new.case_id;
  if not found or c.kind not in ('incoming_invoice','incoming_credit_note') then
    raise exception 'case % is not an incoming invoice or credit note', new.case_id;
  end if;
  if c.status in ('paid','closed') then
    raise exception 'case % is %, so it cannot be held back or added', c.id, c.status;
  end if;
  if new.choice = 'hold' and c.payment_hold then
    raise exception 'case % is already held back', c.id;
  end if;
  if new.choice = 'release' and not c.payment_hold then
    raise exception 'case % is not held back', c.id;
  end if;
  if new.choice = 'add' then
    if c.payment_hold then
      raise exception 'case % is held back; release the hold before adding it', c.id;
    end if;
    if case_paid_by_direct_debit(c) then
      raise exception
        'case % is paid by direct debit and cannot go into a payment run', c.id;
    end if;
    if c.status = 'in_payment_run' then
      raise exception 'case % is already in a payment run', c.id;
    end if;
  end if;
  new.chosen_by := a[1] || ':' || a[2];
  new.chosen_by_name := nullif(correction_trim(current_setting('argus.actor_name', true)), '');
  new.chosen_by_address :=
    nullif(correction_trim(current_setting('argus.actor_address', true)), '');
  if new.chosen_by_name is null then
    raise exception 'a payment choice needs the person''s name';
  end if;
  new.chosen_at := clock_timestamp();
  new.txid := txid_current();
  return new;
end $$;
drop trigger if exists payment_choice_guard on payment_choice;
create trigger payment_choice_guard before insert or update or delete on payment_choice
  for each row execute function payment_choice_guard();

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
  -- Added by hand: straight into a run that is built and not handed over yet, when the case is
  -- booked. Otherwise the next run takes it (argus.payments.run).
  select * into c from invoice_case where id = new.case_id;
  -- Only a run whose hand over day has not passed yet (Berlin time); otherwise the next run
  -- takes it (code review of PR 222).
  select * into r from payment_run
  where handed_over_at is null
    and handover_on >= (clock_timestamp() at time zone 'Europe/Berlin')::date
  order by handover_on limit 1;
  if c.status = 'booked' and r.id is not null then
    insert into payment_run_item (run_id, case_id, reason, choice_id)
    values (r.id, new.case_id, 'added_by_hand', new.id);
  end if;
  return null;
end $$;
drop trigger if exists payment_choice_apply on payment_choice;
create trigger payment_choice_apply after insert on payment_choice
  for each row execute function payment_choice_apply();

-- The notice to Benjamin is sent once, or recorded as not sent in shadow mode.
create or replace function payment_stop_notice_guard() returns trigger language plpgsql
set search_path = pg_catalog, public, pg_temp as $$
begin
  if tg_op <> 'UPDATE' or old.status <> 'pending' or new.status = 'pending'
     or (new.case_id, new.exception_id, new.run_id, new.why, new.queued_at)
        is distinct from (old.case_id, old.exception_id, old.run_id, old.why, old.queued_at) then
    raise exception 'a payment stop notice is queued by the database and marked done once';
  end if;
  new.done_at := clock_timestamp();
  return new;
end $$;
drop trigger if exists payment_stop_notice_guard on payment_stop_notice;
create trigger payment_stop_notice_guard before update or delete on payment_stop_notice
  for each row execute function payment_stop_notice_guard();

create or replace function payment_stop_notice_audit() returns trigger language plpgsql
security definer
set search_path = pg_catalog, public, pg_temp as $$
begin
  insert into audit_event (case_id, exception_id, payment_run_id, event_type, details)
  values (new.case_id, new.exception_id, new.run_id,
          case when new.status = 'sent' then 'payment_stop_notice_sent'
               else 'payment_stop_notice_not_sent' end,
          jsonb_build_object('why', new.why, 'status', new.status));
  return null;
end $$;
drop trigger if exists payment_stop_notice_audit on payment_stop_notice;
create trigger payment_stop_notice_audit after update on payment_stop_notice
  for each row execute function payment_stop_notice_audit();

-- Like the other database events: only the triggers above write these.
create or replace function audit_payment_run_events() returns trigger language plpgsql
set search_path = pg_catalog, public, pg_temp as $$
begin
  if pg_trigger_depth() = 1 and new.event_type in (
       'payment_run_built','payment_run_handed_over','payment_run_case_added',
       'payment_run_case_removed','payment_choice_made','payment_stop_notice_sent',
       'payment_stop_notice_not_sent') then
    raise exception 'event % is written by the database, not by the application', new.event_type;
  end if;
  return new;
end $$;
drop trigger if exists audit_payment_run_events on audit_event;
create trigger audit_payment_run_events before insert on audit_event
  for each row execute function audit_payment_run_events();

-- Only the triggers above call these; the application cannot.
revoke execute on function payment_run_take_out(bigint, text), payment_run_mark_out(bigint, text)
  from public;

grant select on payment_run, payment_run_item, payment_choice, payment_stop_notice to argus_app;
grant insert (kind, planned_on, handover_on, due_line) on payment_run to argus_app;
grant update (handed_over_at) on payment_run to argus_app;
grant insert (run_id, case_id, reason, due_on, discount_until, choice_id) on payment_run_item
  to argus_app;
grant insert (case_id, choice, reason) on payment_choice to argus_app;
grant update (status) on payment_stop_notice to argus_app;
"""

DOWNGRADE = r"""
-- Runs, choices and notices are part of the audit trail (NF-01): with any of them in the
-- database everything stays. Code from before 0027 never touches them. The enum keeps
-- 'transfer_to_remove' either way (see 0019 for why).
do $$ begin
  if exists (select 1 from payment_run) or exists (select 1 from payment_choice)
     or exists (select 1 from exception_item where reason::text = 'transfer_to_remove') then
    raise notice 'payment runs or choices exist; their tables and rules stay (NF-01)';
    return;
  end if;
  drop trigger audit_payment_run_events on audit_event;
  drop function audit_payment_run_events();
  drop trigger vendor_direct_debit_stop on vendor_approver;
  drop function vendor_direct_debit_stop();
  drop trigger case_payment_stop on invoice_case;
  drop function case_payment_stop();
  drop trigger case_payment_guard on invoice_case;
  drop function case_payment_guard();
  drop trigger payment_run_back_to_pool on invoice_case;
  drop function payment_run_back_to_pool();
  drop function payment_run_take_out(bigint, text);
  drop function payment_run_mark_out(bigint, text);
  drop function payment_run_facts(payment_run);
  drop table payment_stop_notice;
  drop table payment_run_item;
  drop table payment_choice;
  drop table payment_run;
  drop function payment_stop_notice_guard();
  drop function payment_stop_notice_audit();
  drop function payment_choice_guard();
  drop function payment_choice_apply();
  drop function payment_run_item_guard();
  drop function payment_run_item_added();
  drop function payment_run_guard();
  drop function payment_run_audit();
  drop function case_paid_by_direct_debit(invoice_case);
end $$;
"""


def upgrade() -> None:
    run_script(op.get_bind(), UPGRADE)


def downgrade() -> None:
    run_script(op.get_bind(), DOWNGRADE)
