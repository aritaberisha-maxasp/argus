"""Show finance when the Wise rate for a foreign currency invoice does not come (#211).

Covers EX-01, EX-02, EX-03, AP-09 and NF-01. NF-04: nothing here books or pays.

Since #39 (migration 0023) an invoice in another currency than EUR waits in Awaiting approval
after its first approval until ARGUS reads the Wise rate at the time of that approval. When
Wise keeps failing, the invoice would wait forever and only the log would know. This migration
adds the exception that makes it visible:

- A new exception reason ``wise_rate_missing``. Only the approval request job
  (``system:approval-request``) opens it, only on a case that waits for approval, whose newest
  request is a first one with an approved decision, in another currency than EUR, with no Wise
  amount stored for that decision yet. At most one is open per case. The job opens it one
  working day after the decision (``argus.intake.approvals``); the database checks the rest.
- It ends in two ways only:

  - ``retried`` from ``system:approval-request``, and only once a Wise amount is stored for the
    case's newest first decision (``wise_rate_stored``). The job stores the rate and ends the
    exception in the same transaction, so the case goes back to Awaiting approval and carries
    on as in #39. This is a new row in the list of automatic endings of 0016
    (``exception_ending_guard``), added on purpose as that migration asks.
  - ``rejected`` by a person, with a comment, which closes the case as in #38.

  "Checked, carry on" and every other ending are refused: carrying on would not bring the rate,
  and the case would only come back the next day.

Nothing else changes. While the exception is open, the case sits in Exception with
``resume_status = 'awaiting_approval'``, so the lock on number, amount and currency from 0023
(``case_amount_after_decision``) keeps holding, and ``case_settled_by_decision`` still lets the
job move the case to Approved only once it is back in Awaiting approval.

The new reason is compared as text, because a value added to an enum cannot be used in the same
transaction. Every statement can run twice. A downgrade keeps the rules once any
``wise_rate_missing`` exception exists, because they are part of the audit trail (NF-01), as
0019 to 0025 do.

Revision ID: 0026
Revises: 0025
Create Date: 2026-12-01
"""

import importlib.util
from pathlib import Path
from types import ModuleType

from alembic import op
from sqlalchemy import Connection, text

from argus.db import run_script

revision = "0026"
down_revision = "0025"
branch_labels = None
depends_on = None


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


# The last row of 0016's list of automatic endings, and the same list with this story's row.
OLD_LIST_END = """        ('approver_address_outside', 'retried', 'approval-request'))"""
NEW_LIST_END = """        ('approver_address_outside', 'retried', 'approval-request'))
      -- #211: only once the Wise amount of the newest first approval is stored.
      or ((old.reason::text, new.outcome, a[2]) = ('wise_rate_missing', 'retried',
                                                   'approval-request')
          and wise_rate_stored(old.case_id))"""


def _ending_guard(*, widened: bool) -> str:
    original = _function(_earlier("0016").UPGRADE, "exception_ending_guard")
    if original.count(OLD_LIST_END) != 1:
        raise RuntimeError("exception_ending_guard of 0016 no longer ends its list as expected")
    return original.replace(OLD_LIST_END, NEW_LIST_END) if widened else original


UPGRADE = r"""
alter type exception_reason add value if not exists 'wise_rate_missing';

-- Whether ARGUS stored the Wise amount for the newest request of a case, a first one that a
-- person approved. Only then may the approval request job end wise_rate_missing.
create or replace function wise_rate_stored(case_id bigint) returns boolean
  language sql stable
set search_path = pg_catalog, public, pg_temp as $$
  select exists (
    select 1 from approval_request q
    join approval_decision d on d.request_id = q.id and d.decision = 'approved'
    join approval_amount m on m.decision_id = d.id
    where q.case_id = $1 and q.step = 'first'
      and q.id = (select max(id) from approval_request where approval_request.case_id = $1))
$$;

create or replace function wise_rate_missing_guard() returns trigger language plpgsql
set search_path = pg_catalog, public, pg_temp as $$
declare
  a text[];
  c record;
begin
  if tg_op = 'INSERT' then
    if new.reason::text <> 'wise_rate_missing' then
      return new;
    end if;
    a := current_actor();
    if a[1] <> 'system' or a[2] <> 'approval-request' then
      raise exception 'only the approval request job opens a missing Wise rate exception';
    end if;
    if new.case_id is null then
      raise exception 'a missing Wise rate exception always belongs to a case';
    end if;
    select status, upper(btrim(currency)) as currency into c
    from invoice_case where id = new.case_id;
    if c.status is distinct from 'awaiting_approval' or c.currency = 'EUR' then
      raise exception 'case % does not wait for a Wise rate', new.case_id;
    end if;
    if wise_rate_stored(new.case_id) or not exists (
         select 1 from approval_request q
         join approval_decision d on d.request_id = q.id and d.decision = 'approved'
         where q.case_id = new.case_id and q.step = 'first'
           and q.id = (select max(id) from approval_request where case_id = new.case_id)) then
      raise exception 'case % does not wait for a Wise rate', new.case_id;
    end if;
    if exists (select 1 from exception_item
               where case_id = new.case_id and reason::text = 'wise_rate_missing'
                 and resolved_at is null) then
      raise exception 'case % has a missing Wise rate exception open already', new.case_id;
    end if;
    return new;
  end if;
  if old.reason::text <> 'wise_rate_missing' or new.outcome is null
     or old.outcome is not null then
    return new;
  end if;
  if new.outcome not in ('retried', 'rejected') then
    raise exception 'exception % can only end as retried by ARGUS or rejected', old.id;
  end if;
  if new.outcome = 'retried' then
    a := current_actor();
    if a[1] <> 'system' or a[2] <> 'approval-request' then
      raise exception 'only the approval request job ends exception % as retried', old.id;
    end if;
    if not wise_rate_stored(old.case_id) then
      raise exception 'exception % ends as retried only once the Wise rate is stored', old.id;
    end if;
  end if;
  return new;
end $$;
drop trigger if exists wise_rate_missing_guard on exception_item;
create trigger wise_rate_missing_guard before insert or update on exception_item
  for each row execute function wise_rate_missing_guard();
"""

DOWNGRADE = r"""
-- A missing Wise rate exception is part of the audit trail (NF-01). With any in the database
-- everything stays, as 0019 to 0025 do: code from before 0026 never opens one, and the upgrade
-- picks the rules up again. The enum keeps 'wise_rate_missing' either way (see 0019 for why).
do $$ begin
  if exists (select 1 from exception_item where reason::text = 'wise_rate_missing') then
    raise notice 'missing Wise rate exceptions exist; their rules stay (NF-01)';
    return;
  end if;
  drop trigger wise_rate_missing_guard on exception_item;
  drop function wise_rate_missing_guard();
end $$;
"""


def _kept(bind: Connection) -> bool:
    """Whether the downgrade kept 0026's rules, because data stands on them."""
    found = bind.execute(text("select to_regprocedure('wise_rate_missing_guard()') is not null"))
    return bool(found.scalar_one())


def upgrade() -> None:
    run_script(op.get_bind(), UPGRADE + _ending_guard(widened=True))


def downgrade() -> None:
    bind = op.get_bind()
    run_script(bind, DOWNGRADE)
    if _kept(bind):
        return
    # 0016's guard as it was, then the helper it no longer names.
    run_script(bind, _ending_guard(widened=False))
    run_script(bind, "drop function wise_rate_stored(bigint);")
