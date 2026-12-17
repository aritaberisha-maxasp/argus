"""Benjamin hears of an unfunded batch and an unknown Wise status, and may reject a failed
invoice (#242, part 2).

Covers PY-11, EX-01, EX-03, NF-01 and NF-05. NF-04: nothing here pays; ARGUS still only reads
transfers.

- **Lines for the daily digest** (``payment_digest_line``). Two kinds, each listed once in the
  next daily digest and never again:

  - ``unfunded_batch``: a handed over run still has transfers waiting for funding in Wise
    5 working days after the hand over. The payment job writes it (it counts the working days,
    Baden-Württemberg holidays included); the database checks that the run was handed over and
    still has a transfer waiting, and fills in the run date, the number of transfers waiting
    and the total per currency. Once per run.
  - ``unknown_wise_status``: Wise reported a status ARGUS does not know. The database writes
    it itself when the status is recorded, with the run date, the invoice numbers and the Wise
    transfer ID. Once per transfer and status.

  Only the payment job writes a line, and only the digest job marks it listed, once, with the
  day of the digest. If that day's digest never went out (its draft was gone or changed), the
  line is listed again in a later digest. Nothing is deleted.
- **Reject a failed invoice.** Until now a case that was in a payment run could not be closed
  (0002, 0016). Now an incoming invoice may be closed as rejected from its ``payment_failed``
  exception, by a person with a reason, but only when the last transfer that held it has a final
  failed status (cancelled, refunded, bounced back) and it has no open item in any other run
  (``case_payment_failed_final``). Its run item is marked out with the reason ``rejected``.
  Closing any other case that was in a run stays refused. Rejecting does not touch DATEV.

``case_guard`` (as 0023 left it) and ``exception_ending_guard`` (as 0029 left it) are replaced
by the same functions with these exceptions added; nothing else in them changes. While a
transfer waits for funding, the payment job reads it at most once an hour and notes each read
in ``wise_transfer_read`` (0039).

Every statement can run twice. A downgrade keeps everything once a failed invoice was rejected
or a digest line exists, because both are part of the audit trail (NF-01).

Revision ID: 0040
Revises: 0039
Create Date: 2026-12-17
"""

import importlib.util
from pathlib import Path
from types import ModuleType

from alembic import op
from sqlalchemy import Connection, text

from argus.db import run_script

revision = "0040"
down_revision = "0039"
branch_labels = None
depends_on = None


UPGRADE = r"""
-- Whether an invoice's money failed for good: the newest Wise transfer that held it has a final
-- failed status, and it has no open item in another run.
create or replace function case_payment_failed_final(cid bigint) returns boolean
language sql stable
set search_path = pg_catalog, public, pg_temp as $$
  select coalesce((
    select wise_status_kind(wise_transfer_last_status(w.id)) = 'failed'
           and not exists (select 1 from payment_run_item i
                           where i.case_id = cid and i.removed_at is null
                             and i.run_id <> w.run_id)
    from payment_transfer_case l
    join wise_payment w on w.transfer_id = l.transfer_id
    where l.case_id = cid and w.wise_transfer_id is not null
    order by w.id desc limit 1), false)
  and coalesce((select kind = 'incoming_invoice' from invoice_case where id = cid), false)
$$;


-- A rejected invoice leaves its run, like one that goes back to the pool.
alter table payment_run_item drop constraint if exists payment_run_item_removed_why_check;
alter table payment_run_item add constraint payment_run_item_removed_why_check
  check (removed_why in ('payment_hold','direct_debit','back_to_pool','no_iban',
                         'credit_exceeds_invoices','run_released','rejected'));

create or replace function payment_run_rejected() returns trigger language plpgsql
security definer
set search_path = pg_catalog, public, pg_temp as $$
begin
  perform payment_run_mark_out(new.id, 'rejected');
  return null;
end $$;
drop trigger if exists payment_run_rejected on invoice_case;
create trigger payment_run_rejected after update on invoice_case
  for each row when (new.status = 'closed' and old.status = 'exception')
  execute function payment_run_rejected();

-- Lines for the daily digest about payments.
create table if not exists payment_digest_line (
  id bigint generated always as identity primary key,
  kind text not null check (kind in ('unfunded_batch', 'unknown_wise_status')),
  run_id bigint not null references payment_run(id),
  wise_payment_id bigint references wise_payment(id),
  wise_status text check (wise_status ~ '^[a-z_]{1,60}$'),
  facts jsonb not null,                                     -- set by the database
  noted_at timestamptz not null,                            -- set by the database
  noted_by text not null,                                   -- set by the database
  listed_on date,                                           -- set once by the digest job
  listed_at timestamptz,                                    -- set by the database
  check ((kind = 'unfunded_batch') = (wise_payment_id is null and wise_status is null)),
  check ((listed_on is null) = (listed_at is null))
);
create unique index if not exists payment_digest_line_unfunded
  on payment_digest_line (run_id) where kind = 'unfunded_batch';
create unique index if not exists payment_digest_line_unknown
  on payment_digest_line (wise_payment_id, wise_status) where kind = 'unknown_wise_status';

-- Whether the digest of a day finished without going out (draft gone or changed).
create or replace function payment_digest_day_failed(d date) returns boolean
language sql stable
set search_path = pg_catalog, public, pg_temp as $$
  select exists (select 1 from audit_event
                 where event_type = 'exception_digest_sent'
                   and details ->> 'day' = d::text
                   and details ->> 'outcome' in ('draft_gone', 'draft_changed'))
$$;

create or replace function payment_digest_line_guard() returns trigger language plpgsql
set search_path = pg_catalog, public, pg_temp as $$
declare a text[] := current_actor(); r payment_run; w wise_payment;
begin
  if tg_op = 'DELETE' then
    raise exception 'a payment line of the digest is part of the audit trail and stays';
  end if;
  if tg_op = 'UPDATE' then
    if a is distinct from array['system', 'exception-digest'] then
      raise exception 'only the digest job marks a payment line listed, not %',
        a[1] || ':' || a[2];
    end if;
    -- Listed once. Again only when the digest of that day never went out (its draft was gone
    -- or changed), and then for a later day.
    if new.listed_on is null
       or (old.listed_on is not null
           and not (new.listed_on > old.listed_on
                    and payment_digest_day_failed(old.listed_on))) then
      raise exception 'payment line % is listed once', old.id;
    end if;
    if (new.kind, new.run_id, new.wise_payment_id, new.wise_status, new.facts, new.noted_at,
        new.noted_by) is distinct from (old.kind, old.run_id, old.wise_payment_id,
        old.wise_status, old.facts, old.noted_at, old.noted_by) then
      raise exception 'payment line % does not change', old.id;
    end if;
    new.listed_at := clock_timestamp();
    return new;
  end if;
  perform payment_job_only('a payment line of the digest');
  select * into r from payment_run where id = new.run_id;
  if r.handed_over_at is null then
    raise exception 'payment run % was not handed over to Wise', new.run_id;
  end if;
  if new.kind = 'unfunded_batch' then
    new.facts := (
      select jsonb_build_object(
               'planned_on', r.planned_on,
               'transfers', count(*),
               'totals', (select jsonb_object_agg(currency, total) from (
                            select t2.currency, sum(t2.amount_minor) as total
                            from wise_payment w2
                            join payment_transfer t2 on t2.id = w2.transfer_id
                            where w2.run_id = r.id and w2.wise_transfer_id is not null
                              and coalesce(wise_status_kind(wise_transfer_last_status(w2.id)),
                                           'waiting') = 'waiting'
                            group by t2.currency) x))
      from wise_payment wp
      where wp.run_id = r.id and wp.wise_transfer_id is not null
        and coalesce(wise_status_kind(wise_transfer_last_status(wp.id)), 'waiting') = 'waiting');
    if (new.facts ->> 'transfers')::int = 0 then
      raise exception 'payment run % has no transfer waiting for funding', new.run_id;
    end if;
  else
    select * into w from wise_payment where id = new.wise_payment_id;
    if w.run_id is distinct from new.run_id or wise_status_kind(new.wise_status) <> 'unknown'
       or not exists (select 1 from wise_transfer_status
                      where wise_payment_id = w.id and status = new.wise_status) then
      raise exception 'Wise transfer % has no unknown status %', w.wise_transfer_id,
        new.wise_status;
    end if;
    new.facts := jsonb_build_object(
      'planned_on', r.planned_on,
      'wise_transfer_id', w.wise_transfer_id,
      'invoice_numbers', (select to_jsonb(invoice_numbers) from payment_transfer
                          where id = w.transfer_id));
  end if;
  new.noted_at := clock_timestamp();
  new.noted_by := a[1] || ':' || a[2];
  new.listed_on := null;
  new.listed_at := null;
  return new;
end $$;
drop trigger if exists payment_digest_line_guard on payment_digest_line;
create trigger payment_digest_line_guard before insert or update or delete
  on payment_digest_line for each row execute function payment_digest_line_guard();

-- A status ARGUS does not know goes to the next digest, once per transfer and status.
create or replace function wise_unknown_status_line() returns trigger language plpgsql
set search_path = pg_catalog, public, pg_temp as $$
begin
  if wise_status_kind(new.status) = 'unknown' then
    insert into payment_digest_line (kind, run_id, wise_payment_id, wise_status)
    select 'unknown_wise_status', w.run_id, w.id, new.status
    from wise_payment w where w.id = new.wise_payment_id
    on conflict do nothing;
  end if;
  return null;
end $$;
drop trigger if exists wise_unknown_status_line on wise_transfer_status;
create trigger wise_unknown_status_line after insert on wise_transfer_status
  for each row execute function wise_unknown_status_line();

grant select on payment_digest_line to argus_app;
grant insert (kind, run_id, wise_payment_id, wise_status) on payment_digest_line to argus_app;
grant update (listed_on) on payment_digest_line to argus_app;
"""

DOWNGRADE_CHECK = r"""
-- A rejected failed invoice and a digest line are part of the audit trail (NF-01): once one
-- exists, everything stays.
do $$ begin
  if exists (select 1 from payment_digest_line)
     or exists (select 1 from exception_item
                where reason = 'payment_failed' and outcome = 'rejected') then
    raise notice 'payment digest lines or rejected failed invoices exist; 0040 stays (NF-01)';
  end if;
end $$;
"""

DOWNGRADE = r"""
drop trigger wise_unknown_status_line on wise_transfer_status;
drop function wise_unknown_status_line();
drop table payment_digest_line;
drop function payment_digest_line_guard();
drop function payment_digest_day_failed(date);
drop trigger payment_run_rejected on invoice_case;
drop function payment_run_rejected();
alter table payment_run_item drop constraint payment_run_item_removed_why_check;
alter table payment_run_item add constraint payment_run_item_removed_why_check
  check (removed_why in ('payment_hold','direct_debit','back_to_pool','no_iban',
                         'credit_exceeds_invoices','run_released'));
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


def _replaced(original: str, old: str, new: str, where: str) -> str:
    if original.count(old) != 1:
        raise RuntimeError(f"{where} no longer reads as expected")
    return original.replace(old, new)


# case_guard as 0023 left it, with the one exception of this migration.
OLD_CLOSE = (
    """      if new.status = 'closed' and old.resume_status in ('in_payment_run','paid') then"""
)
NEW_CLOSE = """\
      -- Except an invoice a person rejected after its payment failed for good (#242, 0040).
      if new.status = 'closed' and old.resume_status in ('in_payment_run','paid')
         and not (new.closed_reason is not distinct from 'rejected'
                  and case_payment_failed_final(old.id)
                  and exists (select 1 from exception_item
                              where case_id = old.id and reason = 'payment_failed'
                                and outcome = 'rejected'
                                and resolved_at >= old.exception_since)) then"""


def _case_guard(*, widened: bool) -> str:
    original = _earlier("0023")._case_guard(widened=True)
    if not widened:
        return str(original)
    return _replaced(original, OLD_CLOSE, NEW_CLOSE, "case_guard of 0023")


# exception_ending_guard as 0029 left it, with the exceptions of this migration.
OLD_CLOSING = """  -- Closing the case only where no booking and no money has moved yet."""
NEW_CLOSING = """\
  -- Rejecting a failed payment closes an invoice that was in a payment run: a person decides,
  -- with a reason (#242, 0040).
  if old.reason::text = 'payment_failed' and new.outcome = 'rejected' then
    if a[1] <> 'user' then
      raise exception 'only a person can reject the invoice of exception %', old.id;
    end if;
    if coalesce(length(correction_trim(new.resolution)), 0) = 0 then
      raise exception 'rejecting the invoice of exception % needs a reason', old.id;
    end if;
  end if;

  -- Closing the case only where no booking and no money has moved yet, or where the money for
  -- an invoice in a payment run failed for good (0040)."""
OLD_TOO_FAR = """    if c.resume_status in ('booked', 'in_payment_run', 'paid') then"""
NEW_TOO_FAR = """    if c.resume_status in ('booked', 'in_payment_run', 'paid')
       and not (old.reason::text = 'payment_failed' and new.outcome = 'rejected'
                and case_payment_failed_final(old.case_id)) then"""


def _ending_guard(*, widened: bool) -> str:
    original = str(_earlier("0029")._ending_guard(widened=True))
    if not widened:
        return original
    changed = _replaced(original, OLD_CLOSING, NEW_CLOSING, "exception_ending_guard of 0029")
    return _replaced(changed, OLD_TOO_FAR, NEW_TOO_FAR, "exception_ending_guard of 0029")


def _kept(bind: Connection) -> bool:
    return bool(
        bind.execute(
            text(
                "select exists (select 1 from payment_digest_line)"
                " or exists (select 1 from exception_item"
                "            where reason = 'payment_failed' and outcome = 'rejected')"
            )
        ).scalar()
    )


def upgrade() -> None:
    run_script(
        op.get_bind(),
        UPGRADE + "\n" + _case_guard(widened=True) + "\n" + _ending_guard(widened=True),
    )


def downgrade() -> None:
    bind = op.get_bind()
    run_script(bind, DOWNGRADE_CHECK)
    if _kept(bind):
        return
    run_script(
        bind,
        DOWNGRADE
        + _case_guard(widened=False)
        + "\n"
        + _ending_guard(widened=False)
        + "\ndrop function case_payment_failed_final(bigint);\n",
    )
