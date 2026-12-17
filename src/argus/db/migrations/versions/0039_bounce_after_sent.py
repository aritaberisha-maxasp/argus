"""Take back a Paid status when Wise reports a bounce after the money was sent (#242).

Covers PY-11, EX-01, EX-03, NF-01 and NF-05. NF-04: nothing here pays; ARGUS still only reads
transfers.

Until now ARGUS stopped reading a transfer once Wise said ``outgoing_payment_sent`` (0035). Real
Wise can report ``bounced_back`` later, when the vendor's bank sends the money back, and the
invoice then stayed Paid for good. Now:

- **Reads after sent.** The payment job keeps reading a sent transfer once a day for 30 days
  (``argus.payments.paid``). Each read without news is noted in ``wise_transfer_read``, only so
  the next read waits a day. It is not part of the audit trail: a new status is, as before.
- **A bounce after sent is recorded.** ``wise_transfer_status_guard`` still refuses anything
  after Wise's last word, with one exception: right after ``outgoing_payment_sent`` it takes
  ``bounced_back`` or ``funds_refunded``. Nothing comes after those. The status is logged on the
  trail of every case of the transfer with the Wise transfer ID, the old and the new status
  (0035); the earlier events, the Paid one included, stay as they are.
- **Leaving Paid.** ``case_bounce_guard`` lets a case paid through a payment run leave Paid
  only through the payment job, only when the transfer that paid it (its open item's run, a
  live transfer, a sent status) has a bounce or refund recorded after sent. An invoice goes to
  the exception queue, and only with an open ``payment_failed``; a credit note goes straight
  back to Booked (a new transition), so it is offset again in the next run. A person, intake
  or any other job is refused. A bounced case never goes back to Paid from the exception
  queue; its way out is Booked, the exit 0002 already lists (``payment_failed``, paid, booked).
  Booked marks its run item out, as for a failed payment before sent
  (``payment_run_back_to_pool`` now fires on Paid too). The rule covers the cases a Wise
  transfer paid, the same scope as ``case_paid_guard`` (0035): a case with an open run item.
  Nothing else in ARGUS marks a case Paid yet; the bank booking stories (#57 to #60) bring
  their own rule for direct debits and outgoing invoices.
- **Held after the hand over, then sent anyway.** A case whose transfer Wise has sent never goes
  back to the pool from the exception queue (for example "Removed in Wise, back to the pool"),
  because the vendor already got the money, unless it came back later (a bounce after sent).
  ``case_wise_sent`` answers it for the page as well.

A case that left the run before the bounce (removed in Wise, back in the pool, maybe in a later
run) is not touched: its open item is in another run, so the bounce of the old transfer says
nothing about it (same rule as the late status fix of PR 238).

Every statement can run twice. A downgrade drops the read notes, and keeps the rest once a
bounce after sent was recorded or a credit note went from Paid back to Booked, because both are
part of the audit trail (NF-01).

Revision ID: 0039
Revises: 0036
Create Date: 2026-12-17
"""

from alembic import op

from argus.db import run_script

revision = "0039"
down_revision = "0036"
branch_labels = None
depends_on = None


UPGRADE = r"""
-- A credit note whose transfer bounced after sent goes back to the pool.
insert into case_status_transition (kind, from_status, to_status)
values ('incoming_credit_note', 'paid', 'booked') on conflict do nothing;

-- The Wise payment that paid a case: the transfer of the case's open run item, live, with a
-- sent status. Null when Wise never sent it.
create or replace function case_paying_wise_payment(cid bigint) returns bigint
language sql stable
set search_path = pg_catalog, public, pg_temp as $$
  select w.id from payment_run_item i
  join payment_transfer_case l on l.case_id = i.case_id
  join payment_transfer t on t.id = l.transfer_id and t.run_id = i.run_id
                          and t.withdrawn_at is null
  join wise_payment w on w.transfer_id = t.id
  where i.case_id = cid and i.removed_at is null
    and exists (select 1 from wise_transfer_status s
                where s.wise_payment_id = w.id and s.status = 'outgoing_payment_sent')
  order by w.id desc limit 1
$$;

-- Whether the money of a sent transfer came back: its last status is a bounce or refund that
-- came after sent.
create or replace function wise_transfer_bounced(pid bigint) returns boolean
language sql stable
set search_path = pg_catalog, public, pg_temp as $$
  select coalesce(wise_transfer_last_status(pid) in ('bounced_back', 'funds_refunded'), false)
     and exists (select 1 from wise_transfer_status
                 where wise_payment_id = pid and status = 'outgoing_payment_sent')
$$;

-- Whether Wise sent the money for the case's transfer and it did not come back.
create or replace function case_wise_sent(cid bigint) returns boolean
language sql stable
set search_path = pg_catalog, public, pg_temp as $$
  select p is not null and not wise_transfer_bounced(p)
  from (select case_paying_wise_payment(cid) as p) x
$$;

-- As in 0035, plus a bounce or refund right after sent.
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
  if wise_transfer_final(w.id)
     and not (wise_transfer_last_status(w.id) = 'outgoing_payment_sent'
              and new.status in ('bounced_back', 'funds_refunded')) then
    raise exception 'Wise already gave its last word on transfer %', w.wise_transfer_id;
  end if;
  if new.status is not distinct from wise_transfer_last_status(w.id) then
    raise exception 'transfer % already has status %', w.wise_transfer_id, new.status;
  end if;
  new.seen_at := clock_timestamp();
  new.seen_by := a[1] || ':' || a[2];
  return new;
end $$;

-- When the payment job last read a sent transfer without news, so the next read waits a day.
-- A note for the job only: statuses are the audit trail (wise_transfer_status). The job gives
-- the time of the read, the same clock it compares with on the next pass; it only moves on.
create table if not exists wise_transfer_read (
  wise_payment_id bigint primary key references wise_payment(id),
  read_at timestamptz not null                              -- given by the payment job
);

create or replace function wise_transfer_read_guard() returns trigger language plpgsql
set search_path = pg_catalog, public, pg_temp as $$
declare w wise_payment;
begin
  if tg_op = 'DELETE' then
    raise exception 'a read of a Wise transfer is never deleted';
  end if;
  perform payment_job_only('a read of a Wise transfer');
  select * into w from wise_payment where id = new.wise_payment_id;
  if w.wise_transfer_id is null
     or (select handed_over_at from payment_run where id = w.run_id) is null then
    raise exception 'Wise payment % was not handed over to Wise', new.wise_payment_id;
  end if;
  if tg_op = 'UPDATE' and new.wise_payment_id <> old.wise_payment_id then
    raise exception 'a read of a Wise transfer keeps its transfer';
  end if;
  if tg_op = 'UPDATE' and new.read_at < old.read_at then
    raise exception 'a read of Wise transfer % does not go back in time', w.wise_transfer_id;
  end if;
  return new;
end $$;
drop trigger if exists wise_transfer_read_guard on wise_transfer_read;
create trigger wise_transfer_read_guard before insert or update or delete
  on wise_transfer_read for each row execute function wise_transfer_read_guard();

grant select on wise_transfer_read to argus_app;
grant insert (wise_payment_id, read_at), update (read_at) on wise_transfer_read to argus_app;

-- Who may move a case out of Paid, and where a bounced or sent case may go from the exception
-- queue. Named to run after case_guard (triggers of one event run in name order).
create or replace function case_bounce_guard() returns trigger language plpgsql
set search_path = pg_catalog, public, pg_temp as $$
declare
  paying bigint;
begin
  if new.status is not distinct from old.status then
    return new;
  end if;
  if old.status = 'paid'
     and exists (select 1 from payment_run_item where case_id = old.id and removed_at is null)
  then
    perform payment_job_only('a move out of Paid');
    paying := case_paying_wise_payment(old.id);
    if paying is null or not wise_transfer_bounced(paying) then
      raise exception 'case % leaves Paid only after Wise reports that its transfer bounced '
        'back or was refunded', old.id;
    end if;
    if new.status = 'exception' and not exists (
         select 1 from exception_item
         where case_id = old.id and resolved_at is null and reason = 'payment_failed') then
      raise exception 'case % leaves Paid for the exception queue only as a failed payment',
        old.id;
    end if;
    return new;
  end if;
  if old.status = 'exception' then
    paying := case_paying_wise_payment(old.id);
    if new.status = 'paid' and old.resume_status = 'paid' and paying is not null
       and wise_transfer_bounced(paying) then
      raise exception 'the money for case % came back from the vendor''s bank, so it is not '
        'paid', old.id;
    end if;
    if new.status = 'booked' and old.resume_status = 'in_payment_run' and paying is not null
       and not wise_transfer_bounced(paying) then
      raise exception 'Wise already sent the payment for case %, so it cannot go back to the '
        'pool', old.id;
    end if;
  end if;
  return new;
end $$;
drop trigger if exists case_bounce_guard on invoice_case;
create trigger case_bounce_guard before update on invoice_case
  for each row execute function case_bounce_guard();

-- A case that goes back to Booked from a run, or from Paid after a bounce, leaves the run, so
-- the next run can take it again (as in 0027, plus Paid).
drop trigger if exists payment_run_back_to_pool on invoice_case;
create trigger payment_run_back_to_pool after update on invoice_case
  for each row when (new.status = 'booked'
                     and old.status in ('in_payment_run', 'exception', 'paid'))
  execute function payment_run_back_to_pool();
"""

DOWNGRADE = r"""
-- The reads are a note for the job, not the audit trail: they always go.
drop table if exists wise_transfer_read;
drop function if exists wise_transfer_read_guard();

-- A bounce after sent and a credit note that left Paid are part of the audit trail (NF-01):
-- once one exists, the rules stay.
do $$ begin
  if exists (select 1 from wise_transfer_status s
             where s.status in ('bounced_back', 'funds_refunded')
               and exists (select 1 from wise_transfer_status o
                           where o.wise_payment_id = s.wise_payment_id
                             and o.status = 'outgoing_payment_sent' and o.id < s.id))
     or exists (select 1 from audit_event e join invoice_case c on c.id = e.case_id
                where e.event_type = 'status_changed' and e.from_status = 'paid'
                  and e.to_status = 'booked' and c.kind = 'incoming_credit_note') then
    raise notice 'a bounce after sent is recorded; the rules of 0039 stay (NF-01)';
    return;
  end if;
  drop trigger payment_run_back_to_pool on invoice_case;
  create trigger payment_run_back_to_pool after update on invoice_case
    for each row when (new.status = 'booked' and old.status in ('in_payment_run','exception'))
    execute function payment_run_back_to_pool();
  drop trigger case_bounce_guard on invoice_case;
  drop function case_bounce_guard();
  -- The rule of 0035.
  create or replace function wise_transfer_status_guard() returns trigger language plpgsql
  set search_path = pg_catalog, public, pg_temp as $f$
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
  end $f$;
  drop function case_wise_sent(bigint);
  drop function wise_transfer_bounced(bigint);
  drop function case_paying_wise_payment(bigint);
  delete from case_status_transition
  where (kind, from_status, to_status) = ('incoming_credit_note', 'paid', 'booked');
end $$;
"""


def upgrade() -> None:
    run_script(op.get_bind(), UPGRADE)


def downgrade() -> None:
    run_script(op.get_bind(), DOWNGRADE)
