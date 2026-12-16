"""Bring audit events back from the nightly copies after a database restore (#116, ADR 0011).

Covers NF-01 and NF-05. NF-04: nothing here pays.

A restore from a backup (#82) holds the audit log only up to the moment of that backup. The
events written after it still exist in the nightly copies (#83). This migration adds the one
way to put them back with their original chain number, time, content, previous hash and hash:

- ``audit_restore_events(events, copy_files, run_by, stopped_at)`` takes the copied events
  that come right after the last event in the database, in chain order. It refuses, and writes
  nothing, unless the caller is the owner of ``audit_event`` (never ``argus_app``), the log has
  no gap and no switched off trigger, the first event is the next chain number and points to
  the hash of the last event, every event points to the one before it, and every event has the
  hash ``audit_hash()`` gives for it. While it writes, it holds the table lock, so no other
  write sees the triggers switched off; they are on again before it returns. Then it checks the
  whole chain with ``audit_verify()`` and writes one event of its own,
  ``audit_events_restored``, through the normal trigger: which copy files, which chain
  numbers, who ran it and when the old database stopped.
- ``audit_events_restored`` may only be written by the owner, so the app cannot fake one.

Normal writes are unchanged: the trigger still gives them their chain number, time, actor and
hash. Nobody has execute rights on the function except its owner.

A downgrade removes the function and the guard. Events already brought back stay, because
they are part of the audit trail (NF-01).

Revision ID: 0037
Revises: 0030
Create Date: 2026-12-16
"""

from alembic import op

from argus.db import run_script

revision = "0037"
down_revision = "0030"
branch_labels = None
depends_on = None

UPGRADE = r"""
-- True when the current role may act as the owner of audit_event: the person doing a restore,
-- never argus_app.
create or replace function audit_owner_acting() returns boolean language sql stable
set search_path = pg_catalog, public, pg_temp as $$
  select pg_has_role(current_user,
                     (select relowner from pg_class where oid = 'public.audit_event'::regclass),
                     'MEMBER')
$$;

create or replace function audit_restore_event_guard() returns trigger language plpgsql
set search_path = pg_catalog, public, pg_temp as $$
begin
  if new.event_type = 'audit_events_restored' and not audit_owner_acting() then
    raise exception 'event audit_events_restored is written only by the restore of audit events';
  end if;
  return new;
end $$;
drop trigger if exists audit_restore_events_only on audit_event;
create trigger audit_restore_events_only before insert on audit_event
  for each row execute function audit_restore_event_guard();

create or replace function audit_restore_events(
  events jsonb, copy_files text[], run_by text, stopped_at timestamptz
) returns bigint language plpgsql
set search_path = pg_catalog, public, pg_temp as $$
declare
  e jsonb;
  r audit_event;
  last_seq bigint;
  last_hash bytea;
  held bigint;
  first_seq bigint;
  expected_seq bigint;
  expected_prev bytea;
  written bigint := 0;
  broken bigint;
begin
  if not audit_owner_acting() then
    raise exception 'only the owner of audit_event may bring back audit events, not %',
      current_user;
  end if;
  if run_by is null or run_by !~ '^\S+$' then
    raise exception 'say who runs the restore, as one word with no spaces';
  end if;
  if stopped_at is null then
    raise exception 'say when the old database stopped';
  end if;
  if events is null or jsonb_typeof(events) <> 'array' or jsonb_array_length(events) = 0 then
    raise exception 'there are no events to bring back';
  end if;
  if copy_files is null or cardinality(copy_files) = 0 then
    raise exception 'name the copy files the events come from';
  end if;

  -- Nobody else writes while the triggers are off: normal writes wait for this lock.
  lock table audit_event in access exclusive mode;

  if exists (select 1 from pg_trigger
             where tgrelid = 'public.audit_event'::regclass and not tgisinternal
               and tgenabled <> 'O') then
    raise exception 'a trigger on audit_event is switched off; switch it on before a restore';
  end if;
  select count(*), coalesce(max(chain_seq), 0) into held, last_seq from audit_event;
  if held <> last_seq then
    raise exception 'the audit log has gaps (% events, last chain number %)', held, last_seq;
  end if;
  select hash into last_hash from audit_event where chain_seq = last_seq;
  first_seq := last_seq + 1;
  expected_seq := first_seq;
  expected_prev := coalesce(last_hash, '\x00'::bytea);

  alter table audit_event disable trigger user;
  for e in select value from jsonb_array_elements(events) loop
    r.id := (e->>'id')::bigint;
    r.chain_seq := (e->>'chain_seq')::bigint;
    r.hash_version := (e->>'hash_version')::smallint;
    r.occurred_at := (e->>'occurred_at')::timestamptz;
    r.case_id := (e->>'case_id')::bigint;
    r.email_id := (e->>'email_id')::bigint;
    r.statement_id := (e->>'statement_id')::bigint;
    r.exception_id := (e->>'exception_id')::bigint;
    r.payment_run_id := (e->>'payment_run_id')::bigint;
    r.event_type := e->>'event_type';
    r.actor_type := e->>'actor_type';
    r.actor := e->>'actor';
    r.from_status := (e->>'from_status')::case_status;
    r.to_status := (e->>'to_status')::case_status;
    r.details := e->'details';
    r.prev_hash := decode(e->>'prev_hash', 'hex');
    r.hash := decode(e->>'hash', 'hex');
    if r.chain_seq is distinct from expected_seq then
      raise exception 'event % does not fit: the next chain number is %', r.chain_seq, expected_seq;
    end if;
    if r.prev_hash is distinct from expected_prev then
      raise exception 'event % does not point to the hash of event %', r.chain_seq,
        r.chain_seq - 1;
    end if;
    if r.hash is distinct from audit_hash(r) then
      raise exception 'event % does not match its own hash', r.chain_seq;
    end if;
    insert into audit_event (id, chain_seq, hash_version, occurred_at, case_id, email_id,
                             statement_id, exception_id, payment_run_id, event_type,
                             actor_type, actor, from_status, to_status, details, prev_hash, hash)
    overriding system value
    values (r.id, r.chain_seq, r.hash_version, r.occurred_at, r.case_id, r.email_id,
            r.statement_id, r.exception_id, r.payment_run_id, r.event_type,
            r.actor_type, r.actor, r.from_status, r.to_status, r.details, r.prev_hash, r.hash);
    expected_seq := expected_seq + 1;
    expected_prev := r.hash;
    written := written + 1;
  end loop;
  alter table audit_event enable trigger user;

  -- The restore set the ID counter back to the backup. New events must not reuse an ID.
  perform setval(pg_get_serial_sequence('public.audit_event', 'id'),
                 (select max(id) from audit_event));
  select broken_at into broken from audit_verify();
  if broken is not null then
    raise exception 'the chain breaks at event % after bringing the events back', broken;
  end if;

  -- Its own event, through the normal trigger, right after the range it brought back.
  perform set_config('argus.actor', 'user:' || run_by, true);
  insert into audit_event (event_type, details)
  values ('audit_events_restored', jsonb_build_object(
    'copy_files', to_jsonb(copy_files),
    'first_seq', first_seq,
    'last_seq', expected_seq - 1,
    'event_count', written,
    'restored_up_to', last_seq,
    'old_database_stopped_at', stopped_at,
    'database_role', session_user));
  return written;
end $$;
revoke all on function audit_restore_events(jsonb, text[], text, timestamptz) from public;
"""

DOWNGRADE = r"""
drop function if exists audit_restore_events(jsonb, text[], text, timestamptz);
drop trigger if exists audit_restore_events_only on audit_event;
drop function if exists audit_restore_event_guard();
drop function if exists audit_owner_acting();
"""


def upgrade() -> None:
    run_script(op.get_bind(), UPGRADE)


def downgrade() -> None:
    run_script(op.get_bind(), DOWNGRADE)
