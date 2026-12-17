"""Take in the emails of the lost window again after a database restore (#117, ADR 0011).

Covers NF-01 and NF-05. NF-04: nothing here pays.

After #116 brings the lost audit events back, those events point to cases, emails, exceptions,
statements and payment runs by IDs the restore lost. The restored ID counters are the ones of
the backup, so a new record could get the ID of a lost one, and its trail would show the other
record's history. This migration adds:

- ``audit_restore_reserve_ids()``: only the owner of ``audit_event`` may run it, like
  ``audit_restore_events`` (0037). It moves the ID counter of ``invoice_case``,
  ``mailbox_email``, ``bank_statement``, ``exception_item`` and ``payment_run`` past the
  highest ID the audit log names, never backwards, and logs ``audit_ids_reserved`` with the
  next free ID of each. ``restore-events`` calls it in the same transaction. Only the owner may
  write that event.
- The exception reason ``restored_lost_window``: a case or email of the lost window whose
  history shows an outward step, has no history, or was sorted differently before. A person
  checks what happened in the lost window.
- A reminder with that exception open cannot be forwarded: the database refuses the forward,
  whatever the code does.

A downgrade removes the functions and the forward rule. The exception reason stays, because
PostgreSQL cannot remove a value from a type, and exceptions with it stay part of the trail.

Revision ID: 0038
Revises: 0040
Create Date: 2026-12-16
"""

from alembic import op

from argus.db import run_script

revision = "0038"
down_revision = "0040"
branch_labels = None
depends_on = None

UPGRADE = r"""
alter type exception_reason add value if not exists 'restored_lost_window';

create or replace function audit_ids_reserved_guard() returns trigger language plpgsql
set search_path = pg_catalog, public, pg_temp as $$
begin
  if new.event_type = 'audit_ids_reserved' and not audit_owner_acting() then
    raise exception 'event audit_ids_reserved is written only by the restore of audit events';
  end if;
  return new;
end $$;
drop trigger if exists audit_ids_reserved_only on audit_event;
create trigger audit_ids_reserved_only before insert on audit_event
  for each row execute function audit_ids_reserved_guard();

create or replace function audit_restore_reserve_ids(run_by text) returns jsonb language plpgsql
set search_path = pg_catalog, public, pg_temp as $$
declare
  pair record;
  seq text;
  highest bigint;
  next_ids jsonb := '{}';
begin
  if not audit_owner_acting() then
    raise exception 'only the owner of audit_event may reserve the IDs of lost records, not %',
      current_user;
  end if;
  if run_by is null or run_by !~ '^\S+$' then
    raise exception 'say who runs the restore, as one word with no spaces';
  end if;
  for pair in select * from (values ('invoice_case', 'case_id'), ('mailbox_email', 'email_id'),
                                    ('bank_statement', 'statement_id'),
                                    ('exception_item', 'exception_id'),
                                    ('payment_run', 'payment_run_id')) p(tab, col) loop
    seq := pg_get_serial_sequence('public.' || pair.tab, 'id');
    execute format('select greatest((select max(id) from public.%I),'
                   ' (select max(%I) from public.audit_event), $1)', pair.tab, pair.col)
      into highest using coalesce(pg_sequence_last_value(seq::regclass), 0);
    if highest > 0 then
      perform setval(seq, highest);
    end if;
    next_ids := next_ids || jsonb_build_object(pair.tab, coalesce(highest, 0) + 1);
  end loop;
  perform set_config('argus.actor', 'user:' || run_by, true);
  insert into audit_event (event_type, details)
  values ('audit_ids_reserved', jsonb_build_object('next_ids', next_ids,
                                                   'database_role', session_user));
  return next_ids;
end $$;
revoke all on function audit_restore_reserve_ids(text) from public;

-- A reminder from the lost window that a person still has to check is never forwarded.
create or replace function reminder_forward_restored_guard() returns trigger language plpgsql
set search_path = pg_catalog, public, pg_temp as $$
begin
  if exists (select 1 from exception_item
             where email_id = new.email_id and reason::text = 'restored_lost_window'
               and resolved_at is null) then
    raise exception 'email % is from the lost window of a restore and waits for a person',
      new.email_id;
  end if;
  return new;
end $$;
drop trigger if exists reminder_forward_restored_guard on reminder_forward;
create trigger reminder_forward_restored_guard before insert on reminder_forward
  for each row execute function reminder_forward_restored_guard();
"""

DOWNGRADE = r"""
drop trigger if exists reminder_forward_restored_guard on reminder_forward;
drop function if exists reminder_forward_restored_guard();
drop function if exists audit_restore_reserve_ids(text);
drop trigger if exists audit_ids_reserved_only on audit_event;
drop function if exists audit_ids_reserved_guard();
"""


def upgrade() -> None:
    run_script(op.get_bind(), UPGRADE)


def downgrade() -> None:
    run_script(op.get_bind(), DOWNGRADE)
