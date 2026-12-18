"""Tell a person when DATEV cannot be reached while ARGUS checks a booking (#245).

Covers BK-06, EX-01 and IN-10. NF-04: nothing here pays.

After DATEV's answer to a booking gets lost, ARGUS looks in DATEV for one working day before a
person checks (0031, #228). Until now a lookup that could not reach DATEV (DATEV down, network
or sign in failure) was only logged. With DATEV down all day the attempt stayed open for good,
the case never reached the exception queue, and the invoice waited unbooked and unpaid without
anybody knowing. Now:

- **A lookup that does not reach DATEV is recorded too.** ``datev_booking_lookup`` gets the
  column ``reached``. The booking job sets it to false when DATEV could not be asked, and the
  database writes the audit event ``datev_unreachable`` for it instead of
  ``datev_booking_not_found``. Failed lookups count for the hourly limit of PR 244, so an outage
  adds at most one line per hour to the case trail, as a slow DATEV does.

- **After a working day a person checks.** When no lookup reached DATEV, the booking job ends
  the attempt as ``unclear`` and opens ``booking_not_found`` with the problem
  ``datev_unreachable``. It is the same exception as in #228, so it has the same two choices
  ("Fixed in DATEV, carry on" and "Not in DATEV, send it"), and ``datev_booking_resend_guard``
  still refuses a new attempt without the person's "send it". The database opens it only for
  the case's newest attempt, ended as unclear, whose lookups all failed to reach DATEV and whose
  last lookup was at least a day after it was sent (ARGUS counts the working days with the
  Baden-Württemberg holidays; a working day is never shorter than a day, as in 0024). The
  database writes the number of failed lookups and the time of the first and the last one into
  the exception's facts, so the ``exception_opened`` audit event carries them.

- **"Not found" needs a lookup that reached DATEV.** ``not_found_after_lost_answer`` says DATEV
  does not show the booking, so the database now asks for at least one lookup that reached
  DATEV for it.

Every statement can run twice. A downgrade keeps everything once a failed lookup exists,
because it is part of the audit trail (NF-01), as 0031 does.

Revision ID: 0041
Revises: 0038
Create Date: 2026-12-18
"""

from alembic import op

from argus.db import run_script

revision = "0041"
down_revision = "0038"
branch_labels = None
depends_on = None

UPGRADE = r"""
alter table datev_booking_lookup add column if not exists reached boolean not null default true;
grant insert (reached) on datev_booking_lookup to argus_app;

-- Numbers and dates, no names (NF-03). A failed lookup gets its own event.
create or replace function datev_booking_lookup_audit() returns trigger language plpgsql
security definer
set search_path = pg_catalog, public, pg_temp as $$
begin
  insert into audit_event (case_id, event_type, details)
  values (new.case_id,
          case when new.reached then 'datev_booking_not_found' else 'datev_unreachable' end,
          jsonb_build_object('booking_id', new.booking_id, 'looked_from', new.looked_from,
                             'looked_to', new.looked_to));
  return null;
end $$;

create or replace function audit_datev_lookup_events() returns trigger language plpgsql
set search_path = pg_catalog, public, pg_temp as $$
begin
  if pg_trigger_depth() = 1
     and new.event_type in ('datev_booking_not_found', 'datev_unreachable') then
    raise exception 'event % is written by the database, not by the application', new.event_type;
  end if;
  return new;
end $$;

create or replace function booking_not_found_guard() returns trigger language plpgsql
set search_path = pg_catalog, public, pg_temp as $$
declare
  a text[];
  b record;
  l record;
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
    select id, outcome, sent_at into b from datev_booking
    where case_id = new.case_id order by id desc limit 1;
    if not found or b.id::text is distinct from new.facts ->> 'booking_id'
       or b.outcome is distinct from 'unclear'
       or not exists (select 1 from datev_booking_lookup where booking_id = b.id) then
      raise exception 'exception for case % must name its newest attempt, ended as unclear '
        'after a lookup that found nothing', new.case_id;
    end if;
    select count(*) as lookups, count(*) filter (where reached) as reached,
           min(looked_at) filter (where not reached) as first_failed,
           max(looked_at) filter (where not reached) as last_failed,
           count(*) filter (where not reached) as failed
      into l
      from datev_booking_lookup where booking_id = b.id;
    if new.facts ->> 'problem' = 'datev_unreachable' then
      if l.reached > 0 then
        raise exception 'case % reached DATEV while ARGUS looked, so DATEV was not '
          'unreachable', new.case_id;
      end if;
      if l.last_failed < b.sent_at + interval '1 day' then
        raise exception 'ARGUS looks in DATEV for a working day before it says DATEV could not '
          'be reached for case %', new.case_id;
      end if;
      new.facts := new.facts || jsonb_build_object(
        'failed_lookups', l.failed, 'first_failed_at', l.first_failed,
        'last_failed_at', l.last_failed);
    elsif new.facts ->> 'problem' = 'not_found_after_lost_answer' and l.reached = 0 then
      raise exception 'case % is not "not found": no lookup reached DATEV', new.case_id;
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
"""

DOWNGRADE = r"""
-- Failed lookups are part of the audit trail (NF-01): with any of them in the database
-- everything stays. Code from before 0041 never writes them, and the upgrade picks the rules up
-- again.
do $down$ begin
  if exists (select 1 from datev_booking_lookup where not reached) then
    raise notice 'failed lookups in DATEV exist; their column and rules stay (NF-01)';
    return;
  end if;

  create or replace function booking_not_found_guard() returns trigger language plpgsql
  set search_path = pg_catalog, public, pg_temp as $f$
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
  end $f$;

  create or replace function audit_datev_lookup_events() returns trigger language plpgsql
  set search_path = pg_catalog, public, pg_temp as $f$
  begin
    if pg_trigger_depth() = 1 and new.event_type = 'datev_booking_not_found' then
      raise exception 'event % is written by the database, not by the application',
        new.event_type;
    end if;
    return new;
  end $f$;

  create or replace function datev_booking_lookup_audit() returns trigger language plpgsql
  security definer
  set search_path = pg_catalog, public, pg_temp as $f$
  begin
    insert into audit_event (case_id, event_type, details)
    values (new.case_id, 'datev_booking_not_found',
            jsonb_build_object('booking_id', new.booking_id, 'looked_from', new.looked_from,
                               'looked_to', new.looked_to));
    return null;
  end $f$;

  alter table datev_booking_lookup drop column reached;
end $down$;
"""


def upgrade() -> None:
    run_script(op.get_bind(), UPGRADE)


def downgrade() -> None:
    run_script(op.get_bind(), DOWNGRADE)
