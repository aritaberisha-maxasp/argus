"""An invoice held after the hand over but still paid by Wise ends as Paid (#248).

Covers PY-11, PY-13, EX-01, EX-03, NF-01 and NF-05. NF-04: nothing here pays; ARGUS still only
reads transfers.

When a hold or a direct debit flag reaches a case after its payment run was handed to Wise, the
case waits in the exception queue as ``transfer_to_remove`` and Benjamin is asked to remove the
transfer in Wise (0027). If Wise sends the money anyway, 0039 rightly refuses "Removed in Wise,
back to the pool", and until now the case had no way out. Arita chose the default on 17 Dec
2026: ARGUS marks it Paid by itself and Benjamin hears of it once in the next daily digest.

- **A new automatic ending** ``paid_anyway``, on purpose, in the list of 0016. Only the payment
  job picks it (``system:payment-run``), only for a ``transfer_to_remove`` of a case that is
  still in the exception queue on its way through the run (resume status In payment run), whose
  transfer in that run Wise reports as sent and not bounced (``case_wise_sent``, 0039), and only
  when that exception is the case's last open one. No other exception takes this ending, and a
  person, intake or any other job is refused (``paid_anyway_guard``).
- **To Paid.** With that ending, and only with it, the case leaves the exception queue for Paid
  instead of In payment run (``exception_exit`` and ``case_paid_after_hold_guard``). The exit
  row is added by the first such ending, as 0027 does for its exit, because a new enum value
  cannot be used in the transaction that adds it. The move
  is the payment job's, as for any case paid through a run (0035). A case that ended this way
  goes nowhere else.
- **The trail.** The hold, who set it and why, and the exception stay as they are. The database
  adds ``paid_after_hold`` with the Wise transfer ID, the run (planned and hand over date) and
  why the case was stopped (held back or direct debit), next to the usual
  ``exception_resolved`` and ``status_changed``. Only the database writes that event.
- **The digest.** The same step writes a ``paid_after_hold`` line in ``payment_digest_line``
  (0040), once per case, so the next daily digest lists it once. The database fills in the
  invoice number, the amount, the run date and why it was stopped, never the IBAN.

A later bounce or refund of the transfer is handled as in 0039: the case is Paid with an open
run item, so it leaves Paid for ``payment_failed`` (an invoice) or Booked (a credit note).

``exception_ending_guard`` (as 0040 left it) and ``payment_digest_line_guard`` (as 0040 left
it) are replaced by the same functions with these exceptions added; nothing else in them
changes.

Every statement can run twice. A downgrade keeps everything once a case ended as paid anyway,
because it is part of the audit trail (NF-01).

Revision ID: 0042
Revises: 0041
Create Date: 2026-12-18
"""

import importlib.util
from pathlib import Path
from types import ModuleType

from alembic import op
from sqlalchemy import Connection, text

from argus.db import run_script

revision = "0042"
down_revision = "0041"
branch_labels = None
depends_on = None


UPGRADE = r"""
alter table exception_item drop constraint if exists exception_item_outcome_check;
alter table exception_item add constraint exception_item_outcome_check
  check (outcome in ('fixed_in_datev', 'data_corrected', 'retried', 'confirmed_duplicate',
                    'not_a_duplicate', 'rejected', 'accepted_with_comment', 'answered',
                    'rule_saved', 'category_chosen', 'put_back_in_pool',
                    'sent_back_for_approval',
                    'paid_anyway'));

-- Who may end an exception as paid anyway, and when (#248).
create or replace function paid_anyway_guard() returns trigger language plpgsql
set search_path = pg_catalog, public, pg_temp as $$
declare
  c record;
begin
  if old.outcome is not null or new.outcome is distinct from 'paid_anyway' then
    return new;
  end if;
  if old.reason::text <> 'transfer_to_remove' or old.case_id is null then
    raise exception 'only a transfer to remove after a hold ends as paid anyway, not '
      'exception %', old.id;
  end if;
  perform payment_job_only('the ending paid anyway');
  select status, resume_status into c from invoice_case where id = old.case_id;
  if c.status is distinct from 'exception' or c.resume_status is distinct from 'in_payment_run'
  then
    raise exception 'case % is not waiting in the exception queue on its way through a payment '
      'run', old.case_id;
  end if;
  if not case_wise_sent(old.case_id) then
    raise exception 'Wise has not sent the payment for case %, so it is not paid anyway',
      old.case_id;
  end if;
  if exists (select 1 from exception_item
             where case_id = old.case_id and resolved_at is null and id <> old.id) then
    raise exception 'case % has another open exception; it is paid anyway once that one ends',
      old.case_id;
  end if;
  return new;
end $$;
drop trigger if exists paid_anyway_guard on exception_item;
create trigger paid_anyway_guard before update on exception_item
  for each row execute function paid_anyway_guard();

-- Paid anyway means Paid, and only paid anyway gets there from the exception queue of a case in
-- a payment run. Named to run after case_guard (triggers of one event run in name order).
create or replace function case_paid_after_hold_guard() returns trigger language plpgsql
set search_path = pg_catalog, public, pg_temp as $$
declare
  paid_anyway boolean;
begin
  if old.status <> 'exception' or old.resume_status is distinct from 'in_payment_run'
     or new.status is not distinct from old.status then
    return new;
  end if;
  paid_anyway := exists (select 1 from exception_item
                         where case_id = old.id and outcome = 'paid_anyway'
                           and resolved_at >= old.exception_since);
  if new.status = 'paid' then
    if not paid_anyway then
      raise exception 'case % goes from the exception queue to Paid only when Wise paid it '
        'anyway after a hold', old.id;
    end if;
    perform payment_job_only('a paid status');
    if not case_wise_sent(old.id) then
      raise exception 'case % is paid only once Wise reports its transfer as sent', old.id;
    end if;
  elsif paid_anyway then
    raise exception 'Wise paid case % anyway after the hold, so it goes to Paid', old.id;
  end if;
  return new;
end $$;
drop trigger if exists case_paid_after_hold_guard on invoice_case;
create trigger case_paid_after_hold_guard before update on invoice_case
  for each row execute function case_paid_after_hold_guard();

-- The digest line about a case Wise paid anyway after a hold: once per case and transfer.
alter table payment_digest_line add column if not exists case_id bigint
  references invoice_case(id);
alter table payment_digest_line drop constraint if exists payment_digest_line_kind_check;
alter table payment_digest_line add constraint payment_digest_line_kind_check
  check (kind in ('unfunded_batch', 'unknown_wise_status', 'paid_after_hold'));
alter table payment_digest_line drop constraint if exists payment_digest_line_case_check;
alter table payment_digest_line add constraint payment_digest_line_case_check
  check ((kind = 'paid_after_hold') = (case_id is not null)
         and (kind <> 'paid_after_hold' or wise_status is null));
create unique index if not exists payment_digest_line_paid_after_hold
  on payment_digest_line (case_id, wise_payment_id) where kind = 'paid_after_hold';

-- The exit to Paid, the event on the trail and the digest line, in the same step as the ending.
create or replace function paid_after_hold_noted() returns trigger language plpgsql
security definer
set search_path = pg_catalog, public, pg_temp as $$
declare w wise_payment; t payment_transfer;
begin
  select * into w from wise_payment where id = case_paying_wise_payment(new.case_id);
  select * into t from payment_transfer where id = w.transfer_id;
  -- The exit to Paid, added here because the reason's enum value may be new in the same
  -- transaction as this migration (see 0027).
  insert into exception_exit (reason, resume_status, to_status)
  values ('transfer_to_remove', 'in_payment_run', 'paid') on conflict do nothing;
  insert into audit_event (case_id, payment_run_id, exception_id, event_type, details)
  values (new.case_id, w.run_id, new.id, 'paid_after_hold',
          payment_transfer_facts(t) || jsonb_build_object(
            'wise_transfer_id', w.wise_transfer_id,
            'why', old.facts ->> 'why'));
  insert into payment_digest_line (kind, run_id, wise_payment_id, case_id)
  values ('paid_after_hold', w.run_id, w.id, new.case_id)
  on conflict do nothing;
  return null;
end $$;
drop trigger if exists paid_after_hold_noted on exception_item;
create trigger paid_after_hold_noted after update on exception_item
  for each row when (new.outcome = 'paid_anyway' and old.outcome is null)
  execute function paid_after_hold_noted();

-- Like the other database events: only the trigger above writes it.
create or replace function audit_paid_after_hold_events() returns trigger language plpgsql
set search_path = pg_catalog, public, pg_temp as $$
begin
  if pg_trigger_depth() = 1 and new.event_type = 'paid_after_hold' then
    raise exception 'event % is written by the database, not by the application', new.event_type;
  end if;
  return new;
end $$;
drop trigger if exists audit_paid_after_hold_events on audit_event;
create trigger audit_paid_after_hold_events before insert on audit_event
  for each row execute function audit_paid_after_hold_events();

revoke execute on function paid_after_hold_noted() from public;
"""

DOWNGRADE_CHECK = r"""
-- A case paid anyway is part of the audit trail (NF-01): once one exists, everything stays.
do $$ begin
  if exists (select 1 from exception_item where outcome = 'paid_anyway') then
    raise notice 'cases were paid anyway after a hold; 0042 stays (NF-01)';
  end if;
end $$;
"""

DOWNGRADE = r"""
drop trigger audit_paid_after_hold_events on audit_event;
drop function audit_paid_after_hold_events();
drop trigger paid_after_hold_noted on exception_item;
drop function paid_after_hold_noted();
drop index payment_digest_line_paid_after_hold;
alter table payment_digest_line drop constraint payment_digest_line_case_check;
alter table payment_digest_line drop constraint payment_digest_line_kind_check;
alter table payment_digest_line add constraint payment_digest_line_kind_check
  check (kind in ('unfunded_batch', 'unknown_wise_status'));
alter table payment_digest_line drop column case_id;
drop trigger case_paid_after_hold_guard on invoice_case;
drop function case_paid_after_hold_guard();
drop trigger paid_anyway_guard on exception_item;
drop function paid_anyway_guard();
delete from exception_exit
where (reason, resume_status, to_status) = ('transfer_to_remove', 'in_payment_run', 'paid');
alter table exception_item drop constraint exception_item_outcome_check;
alter table exception_item add constraint exception_item_outcome_check
  check (outcome in ('fixed_in_datev', 'data_corrected', 'retried', 'confirmed_duplicate',
                    'not_a_duplicate', 'rejected', 'accepted_with_comment', 'answered',
                    'rule_saved', 'category_chosen', 'put_back_in_pool',
                    'sent_back_for_approval'));
"""


def _earlier(prefix: str) -> ModuleType:
    """An earlier migration of this folder, to reuse its SQL instead of copying it."""
    (path,) = Path(__file__).parent.glob(f"{prefix}_*.py")
    spec = importlib.util.spec_from_file_location(f"argus_migration_{prefix}", path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"migration {prefix} cannot be read")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _function(script: str, name: str) -> str:
    """The text of one ``create ... function`` statement in a migration script."""
    start = script.index(f"create or replace function {name}()")
    end = script.index("end $$;", start) + len("end $$;")
    return script[start:end]


def _replaced(original: str, old: str, new: str, where: str) -> str:
    if original.count(old) != 1:
        raise RuntimeError(f"{where} no longer reads as expected")
    return original.replace(old, new)


# exception_ending_guard as 0040 left it, with the automatic ending of this migration.
OLD_LIST_END = """\
          and (select partner_account from invoice_case where id = old.case_id) is not null));"""
NEW_LIST_END = """\
          and (select partner_account from invoice_case where id = old.case_id) is not null)
      -- #248: the payment job, once Wise sent the money of a case held after the hand over
      -- (paid_anyway_guard holds the rest of the rule).
      or ((old.reason::text, new.outcome, a[2]) = ('transfer_to_remove', 'paid_anyway',
                                                   'payment-run')
          and case_wise_sent(old.case_id)));"""


def _ending_guard(*, widened: bool) -> str:
    original = str(_earlier("0040")._ending_guard(widened=True))
    if not widened:
        return original
    return _replaced(original, OLD_LIST_END, NEW_LIST_END, "exception_ending_guard of 0040")


# payment_digest_line_guard as 0040 left it, with the line of this migration.
OLD_LINE = """  else
    select * into w from wise_payment where id = new.wise_payment_id;"""
NEW_LINE = """  elsif new.kind = 'paid_after_hold' then
    -- Only for a case that ended as paid anyway, with the transfer that paid it (#248, 0042).
    -- Never the IBAN.
    select * into w from wise_payment where id = case_paying_wise_payment(new.case_id);
    if w.id is distinct from new.wise_payment_id or w.run_id is distinct from new.run_id
       or not exists (select 1 from exception_item
                      where case_id = new.case_id and reason::text = 'transfer_to_remove'
                        and outcome = 'paid_anyway') then
      raise exception 'case % was not paid anyway after a hold', new.case_id;
    end if;
    new.facts := (
      select jsonb_build_object(
               'planned_on', r.planned_on,
               'wise_transfer_id', w.wise_transfer_id,
               'kind', c.kind,
               'document_number', c.document_number,
               'gross_minor', c.gross_minor,
               'currency', c.currency,
               'why', (select e.facts ->> 'why' from exception_item e
                       where e.case_id = c.id and e.outcome = 'paid_anyway'
                       order by e.id desc limit 1))
      from invoice_case c where c.id = new.case_id);
  else
    select * into w from wise_payment where id = new.wise_payment_id;"""


def _line_guard(*, widened: bool) -> str:
    original = _function(_earlier("0040").UPGRADE, "payment_digest_line_guard")
    if not widened:
        return original
    return _replaced(original, OLD_LINE, NEW_LINE, "payment_digest_line_guard of 0040")


def _kept(bind: Connection) -> bool:
    return bool(
        bind.execute(
            text("select exists (select 1 from exception_item where outcome = 'paid_anyway')")
        ).scalar()
    )


def upgrade() -> None:
    run_script(
        op.get_bind(),
        UPGRADE + "\n" + _ending_guard(widened=True) + "\n" + _line_guard(widened=True),
    )


def downgrade() -> None:
    bind = op.get_bind()
    run_script(bind, DOWNGRADE_CHECK)
    if _kept(bind):
        return
    run_script(
        bind,
        DOWNGRADE + "\n" + _ending_guard(widened=False) + "\n" + _line_guard(widened=False),
    )
