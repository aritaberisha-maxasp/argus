"""Send an approved invoice back for approval when its G/L account is missing or changed (#229).

Covers AP-01, AP-04, BK-06, EX-03 and NF-01. NF-04: nothing here pays.

Before booking, the booking job checks that the case has a current G/L account and tax key
proposal and that it is the one the newest approval saw (#41). If not, it opens a
``booking_error`` with the problem ``no_account_proposal`` or ``account_not_approved``. Until
now only rejecting ended it, which closes the invoice for good, unbooked and unpaid. Now a
person can send it back for approval:

- **A new ending** ``sent_back_for_approval``. Only a person picks it, with a reason (0016's rule
  for every ending that lets the case carry on), and only for a ``booking_error`` the booking
  job opened with one of those two problems, while the case waits in the exception queue on
  its way to booking (resume status Approved) and has no other open exception.
- **Back to Received.** With that ending, and only with it, the case leaves the exception
  queue for Received instead of Approved (``exception_exit`` and ``case_sent_back_guard``).
  Not straight to Awaiting approval: 0020 writes an approval request only on the move from
  Received, so the normal passes do the work and no second path writes requests. From Received
  the approval steps run again: the approver check, the account proposal job (#37, only when
  the case has no proposal for its vendor account), a new first approval request to the
  vendor's approver (#191), the approval page where the approver sets or confirms the G/L
  account and tax key (#38), the second approval above EUR 5,000 (#39) and reminders (#40).
  Every rule there reads the newest request, so nothing of the old approval counts. The account
  proposal is open again because the case is no longer past approval (0025, 0023). The checks
  made when the invoice was read (duplicates, §14 UStG, sender, IBAN) do not run again: the
  document did not change. Picking the ending without that move is refused, and so is going
  back to Approved after it.

The audit event ``exception_resolved`` records who sent it back and when, with a SHA 256 of the
comment (0016); the comment stays on the exception and the case trail shows it.

Every statement can run twice. A downgrade keeps everything once an exception was sent back,
because it is part of the audit trail (NF-01).

Revision ID: 0036
Revises: 0037
Create Date: 2026-12-16
"""

from alembic import op

from argus.db import run_script

revision = "0036"
down_revision = "0037"
branch_labels = None
depends_on = None


UPGRADE = r"""
alter table exception_item drop constraint if exists exception_item_outcome_check;
alter table exception_item add constraint exception_item_outcome_check
  check (outcome in ('fixed_in_datev', 'data_corrected', 'retried', 'confirmed_duplicate',
                    'not_a_duplicate', 'rejected', 'accepted_with_comment', 'answered',
                    'rule_saved', 'category_chosen', 'put_back_in_pool',
                    'sent_back_for_approval'));

insert into exception_exit (reason, resume_status, to_status)
values ('booking_error', 'approved', 'received') on conflict do nothing;

-- Whether a person may send the case of this exception back for approval (#229).
create or replace function sent_back_guard() returns trigger language plpgsql
set search_path = pg_catalog, public, pg_temp as $$
declare
  c record;
begin
  if old.outcome is not null or new.outcome is distinct from 'sent_back_for_approval' then
    return new;
  end if;
  if old.reason::text <> 'booking_error' or old.case_id is null
     or coalesce(old.facts ->> 'problem', '') not in ('no_account_proposal',
                                                      'account_not_approved')
     or not exists (select 1 from audit_event
                    where exception_id = old.id and event_type = 'exception_opened'
                      and actor = 'datev-booking') then
    raise exception 'only a missing or changed G/L account found by the booking job is sent '
      'back for approval, not exception %', old.id;
  end if;
  select status, resume_status into c from invoice_case where id = old.case_id;
  if c.status is distinct from 'exception' or c.resume_status is distinct from 'approved' then
    raise exception 'case % is not waiting in the exception queue on its way to booking',
      old.case_id;
  end if;
  if exists (select 1 from exception_item
             where case_id = old.case_id and resolved_at is null and id <> old.id) then
    raise exception 'case % has another open exception; end it first', old.case_id;
  end if;
  return new;
end $$;
drop trigger if exists sent_back_guard on exception_item;
create trigger sent_back_guard before update on exception_item
  for each row execute function sent_back_guard();

-- Sent back means back to Received, and only sent back gets there from Approved. Named to run
-- after case_guard (triggers of one event run in name order).
create or replace function case_sent_back_guard() returns trigger language plpgsql
set search_path = pg_catalog, public, pg_temp as $$
declare
  sent_back boolean;
begin
  if old.status <> 'exception' or old.resume_status is distinct from 'approved'
     or new.status is not distinct from old.status then
    return new;
  end if;
  sent_back := exists (select 1 from exception_item
                       where case_id = old.id and outcome = 'sent_back_for_approval'
                         and resolved_at >= old.exception_since);
  if new.status = 'received' and not sent_back then
    raise exception 'case % goes back to Received only when a person sent it back for '
      'approval', old.id;
  end if;
  if sent_back and new.status <> 'received' then
    raise exception 'case % was sent back for approval and goes to Received', old.id;
  end if;
  return new;
end $$;
drop trigger if exists case_sent_back_guard on invoice_case;
create trigger case_sent_back_guard before update on invoice_case
  for each row execute function case_sent_back_guard();
"""

DOWNGRADE = r"""
-- A sent back exception is part of the audit trail (NF-01): with any in the database
-- everything stays. Code from before 0036 never writes one.
do $down$ begin
  if exists (select 1 from exception_item where outcome = 'sent_back_for_approval') then
    raise notice 'exceptions were sent back for approval; the rules stay (NF-01)';
    return;
  end if;
  drop trigger case_sent_back_guard on invoice_case;
  drop function case_sent_back_guard();
  drop trigger sent_back_guard on exception_item;
  drop function sent_back_guard();
  delete from exception_exit
  where (reason, resume_status, to_status) = ('booking_error', 'approved', 'received');
  alter table exception_item drop constraint exception_item_outcome_check;
  alter table exception_item add constraint exception_item_outcome_check
    check (outcome in ('fixed_in_datev', 'data_corrected', 'retried', 'confirmed_duplicate',
                    'not_a_duplicate', 'rejected', 'accepted_with_comment', 'answered',
                    'rule_saved', 'category_chosen', 'put_back_in_pool'));
end $down$;
"""


def upgrade() -> None:
    run_script(op.get_bind(), UPGRADE)


def downgrade() -> None:
    run_script(op.get_bind(), DOWNGRADE)
