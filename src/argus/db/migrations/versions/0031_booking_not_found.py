"""Never book an invoice twice when DATEV is slow to show a booking (#228).

Covers BK-01, BK-06, IN-10 and NF-01. NF-04: nothing here pays.

When DATEV's answer to a booking gets lost, ARGUS looks in DATEV before it sends again (0025,
#41). DATEV may have taken the booking and still not show it, for example while it works
through a batch. Until now the first lookup that found nothing ended the attempt as not sent,
and the next sweep sent it again, so the invoice could be booked twice. Now:

- **The attempt stays open while ARGUS looks.** Every lookup that finds nothing is recorded in
  ``datev_booking_lookup``, and the database writes the audit event ``datev_booking_not_found``
  for it. Only the booking job records one, and only for an attempt that is still open. A
  record never changes and is never removed. The open attempt keeps the one open attempt per
  case rule of 0025, so nothing else can send the case while ARGUS waits.

- **After one working day a person checks.** The booking job then ends the attempt as
  ``unclear`` and opens the new exception reason ``booking_not_found``. Only the booking job
  opens it, for the case's newest attempt, once that attempt has ended as unclear after at
  least one lookup that found nothing. It ends only as:

  - ``fixed_in_datev``: a person found the booking in DATEV. ARGUS looks again and takes it as
    booked. It never sends the case again by itself after this ending.
  - ``retried``: a person checked that DATEV does not hold it ("Not in DATEV, send it"). ARGUS
    sends it once more.
  - ``rejected``.

  Both carrying on endings need a person with a reason, as every ending does that is not on
  0016's list of automatic endings.

- **No new attempt without the person's "send it".** While the newest attempt of a case is the
  one a ``booking_not_found`` exception names, the database refuses a new attempt unless a
  person ended that exception as ``retried``. Recording a booking ARGUS found in DATEV before
  sending (``found_before_sending``) stays allowed, because nothing is sent then.

The new reason is compared as text, because a value added to an enum cannot be used in the
same transaction. Every statement can run twice. A downgrade keeps everything once a lookup or a
``booking_not_found`` exception exists, because they are part of the audit trail (NF-01), as
0019 to 0030 do.

Revision ID: 0031
Revises: 0030
Create Date: 2026-12-16
"""

from alembic import op

from argus.db import run_script

revision = "0031"
down_revision = "0030"
branch_labels = None
depends_on = None

UPGRADE = r"""
alter type exception_reason add value if not exists 'booking_not_found';

-- ------------------------------------------------------- lookups that found nothing

create table if not exists datev_booking_lookup (
  id bigint generated always as identity primary key,
  booking_id bigint not null references datev_booking(id),
  case_id bigint not null references invoice_case(id),   -- set by the database
  looked_from date not null,
  looked_to date not null,
  looked_by text not null,                                -- system:<job>, set by the database
  looked_at timestamptz not null,                         -- set by the database
  check (looked_to >= looked_from)
);
create index if not exists datev_booking_lookup_booking on datev_booking_lookup (booking_id);

create or replace function datev_booking_lookup_guard() returns trigger language plpgsql
set search_path = pg_catalog, public, pg_temp as $$
declare
  a text[] := current_actor();
  b record;
begin
  if tg_op <> 'INSERT' then
    raise exception 'a lookup in DATEV is part of the audit trail and never changes';
  end if;
  if a[1] <> 'system' or a[2] <> 'datev-booking' then
    raise exception 'only the booking job looks in DATEV, not %',
      current_setting('argus.actor', true);
  end if;
  select case_id, outcome into b from datev_booking where id = new.booking_id for update;
  if not found then
    raise exception 'booking attempt % does not exist', new.booking_id;
  end if;
  if b.outcome is not null then
    raise exception 'booking attempt % has ended; ARGUS only looks for an open one',
      new.booking_id;
  end if;
  new.case_id := b.case_id;
  new.looked_by := a[1] || ':' || a[2];
  new.looked_at := clock_timestamp();
  return new;
end $$;
drop trigger if exists datev_booking_lookup_guard on datev_booking_lookup;
create trigger datev_booking_lookup_guard before insert or update or delete
  on datev_booking_lookup for each row execute function datev_booking_lookup_guard();

create or replace function datev_booking_lookup_no_truncate() returns trigger language plpgsql
set search_path = pg_catalog, public, pg_temp as $$
begin raise exception 'lookups in DATEV are part of the audit trail and are never removed'; end $$;
drop trigger if exists datev_booking_lookup_no_truncate on datev_booking_lookup;
create trigger datev_booking_lookup_no_truncate before truncate on datev_booking_lookup
  execute function datev_booking_lookup_no_truncate();

-- Runs as the owner, like the other audit triggers. Numbers and dates, no names (NF-03).
create or replace function datev_booking_lookup_audit() returns trigger language plpgsql
security definer
set search_path = pg_catalog, public, pg_temp as $$
begin
  insert into audit_event (case_id, event_type, details)
  values (new.case_id, 'datev_booking_not_found',
          jsonb_build_object('booking_id', new.booking_id, 'looked_from', new.looked_from,
                             'looked_to', new.looked_to));
  return null;
end $$;
drop trigger if exists datev_booking_lookup_audit on datev_booking_lookup;
create trigger datev_booking_lookup_audit after insert on datev_booking_lookup
  for each row execute function datev_booking_lookup_audit();

-- Like the booking events of 0025: only the trigger above writes it.
create or replace function audit_datev_lookup_events() returns trigger language plpgsql
set search_path = pg_catalog, public, pg_temp as $$
begin
  if pg_trigger_depth() = 1 and new.event_type = 'datev_booking_not_found' then
    raise exception 'event % is written by the database, not by the application', new.event_type;
  end if;
  return new;
end $$;
drop trigger if exists audit_datev_lookup_events on audit_event;
create trigger audit_datev_lookup_events before insert on audit_event
  for each row execute function audit_datev_lookup_events();

grant select on datev_booking_lookup to argus_app;
grant insert (booking_id, looked_from, looked_to) on datev_booking_lookup to argus_app;

-- ------------------------------------------------ not found after a working day

create or replace function booking_not_found_guard() returns trigger language plpgsql
set search_path = pg_catalog, public, pg_temp as $$
declare
  a text[];
  b record;
begin
  if tg_op = 'INSERT' then
    if new.reason::text <> 'booking_not_found' then
      return new;
    end if;
    a := current_actor();
    if a[1] <> 'system' or a[2] <> 'datev-booking' then
      raise exception 'only the booking job says a booking is not found in DATEV';
    end if;
    if new.case_id is null then
      raise exception 'a booking not found in DATEV always belongs to a case';
    end if;
    select id, outcome into b from datev_booking
    where case_id = new.case_id order by id desc limit 1;
    if not found or b.id::text is distinct from new.facts ->> 'booking_id'
       or b.outcome is distinct from 'unclear'
       or not exists (select 1 from datev_booking_lookup where booking_id = b.id) then
      raise exception 'exception for case % must name its newest attempt, ended as unclear '
        'after a lookup that found nothing', new.case_id;
    end if;
    return new;
  end if;
  if old.reason::text <> 'booking_not_found' or new.outcome is null
     or old.outcome is not null then
    return new;
  end if;
  if new.outcome not in ('fixed_in_datev', 'retried', 'rejected') then
    raise exception 'a booking not found in DATEV ends only as fixed_in_datev, retried or '
      'rejected';
  end if;
  return new;
end $$;
drop trigger if exists booking_not_found_guard on exception_item;
create trigger booking_not_found_guard before insert or update on exception_item
  for each row execute function booking_not_found_guard();

-- A new attempt after "not found" only once a person said "Not in DATEV, send it". Named to
-- run after datev_booking_guard (triggers of one event run in name order).
create or replace function datev_booking_resend_guard() returns trigger language plpgsql
set search_path = pg_catalog, public, pg_temp as $$
declare
  newest bigint;
  x record;
begin
  if new.found_before_sending then
    return new;  -- nothing is sent
  end if;
  select max(id) into newest from datev_booking where case_id = new.case_id;
  if newest is null then
    return new;
  end if;
  select outcome, resolved_by into x from exception_item
  where case_id = new.case_id and reason::text = 'booking_not_found'
    and facts ->> 'booking_id' = newest::text
  order by id desc limit 1;
  if found and (x.outcome is distinct from 'retried' or x.resolved_by not like 'user:%') then
    raise exception 'case % is sent to DATEV again only after a person checked DATEV and '
      'picked "Not in DATEV, send it"', new.case_id;
  end if;
  return new;
end $$;
drop trigger if exists datev_booking_resend_guard on datev_booking;
create trigger datev_booking_resend_guard before insert on datev_booking
  for each row execute function datev_booking_resend_guard();
"""

DOWNGRADE = r"""
-- Lookups and not found exceptions are part of the audit trail (NF-01): with any of them in the
-- database everything stays. Code from before 0031 never writes them, and the upgrade picks the
-- rules up again. The enum keeps 'booking_not_found' either way (see 0019 for why).
do $down$ begin
  if exists (select 1 from datev_booking_lookup)
     or exists (select 1 from exception_item where reason::text = 'booking_not_found') then
    raise notice 'lookups in DATEV exist; their table and rules stay (NF-01)';
    return;
  end if;
  drop trigger datev_booking_resend_guard on datev_booking;
  drop function datev_booking_resend_guard();
  drop trigger booking_not_found_guard on exception_item;
  drop function booking_not_found_guard();
  drop trigger audit_datev_lookup_events on audit_event;
  drop function audit_datev_lookup_events();
  drop table datev_booking_lookup;
  drop function datev_booking_lookup_guard();
  drop function datev_booking_lookup_audit();
  drop function datev_booking_lookup_no_truncate();
end $down$;
"""


def upgrade() -> None:
    run_script(op.get_bind(), UPGRADE)


def downgrade() -> None:
    run_script(op.get_bind(), DOWNGRADE)
