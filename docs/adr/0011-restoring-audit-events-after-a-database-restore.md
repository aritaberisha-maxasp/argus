# 0011: Bringing audit events back after a database restore

Status: proposed
Requirements: NF-01, NF-03, NF-04, NF-05

Issue #116. Builds on ADR 0005 (the audit log and its hash chain), ADR 0007 (database backups) and the nightly audit copies from #83. Compliance asked for it in the review of PR 114.

## Context

A restore from a backup holds the audit log only up to the moment of that backup. The events written after it are still in the nightly copies, which nobody can change or delete. Without them the trail has a hole, and the nightly check reports the range as missing, and later as changed once new events reuse those chain numbers. For GoBD the trail must be complete and explainable.

What constrains us:

- The audit log is append only. The trigger gives every event its chain number, time, actor and hash, and the app (`argus_app`) cannot set any of them. That must not change for the app.
- Twenty triggers on `audit_event` refuse event types that only the database may write (case changes, documents, bookings and so on). Brought back events include those types.
- The restored ID counter is the one from the backup. New events must not reuse an ID.

## Options

1. **Put the copied events back with their original chain number and hashes.** Pro: the chain in the database is whole and matches the copies again, the nightly check stays clean. Con: a second way to write the log, which must be safe.
2. **Leave the hole and continue after the highest copied number**, with one event that names the copy files holding the missing range. Pro: the trigger stays untouched. Con: the nightly check flags the range for good, and the trail in the database is never whole again.

## Decision

Option 1, as the issue asks.

- **A database function, owner only.** Migration 0037 adds `audit_restore_events(events, copy_files, run_by, stopped_at)`. Nobody has execute rights except the owner, and it also refuses any caller that is not a member of the role that owns `audit_event`. `argus_app` can never run it.
- **The database checks every event itself.** It takes the table lock, so no other write runs meanwhile. It refuses a log with a gap or with a trigger already switched off. The first event must be the next chain number and point to the hash of the last restored event, every event must point to the one before it, and every hash must equal `audit_hash()` of the event. Only then does it switch the user triggers off, write the events with their original values, switch the triggers on again, move the ID counter past the highest ID and check the whole chain with `audit_verify()`. Any failure rolls everything back, triggers included: no other session ever sees them off.
- **Its own event.** In the same transaction it writes `audit_events_restored` through the normal trigger: the copy files, the chain numbers, how many, where the restore ended, when the old database stopped, the database role and the person (`--by`). A new guard refuses that event type from anyone but the owner, so the app cannot fake one.
- **The command checks first and explains.** `python -m argus.audit restore-events` reads the copy files, checks they follow each other, compares every event the restore and the copies share, and refuses with the chain number when they do not fit. It refuses when the database holds events that are not in the copies, because then ARGUS ran on the restored database before the step. `--dry-run` checks and prints without writing.
- **Only numbers in the output.** It prints counts, chain numbers, times, hashes and file names, never event content (NF-03), and the database's own short message on a refusal, never the statement.
- **The lost window.** It prints the time from the last restored event to the time the old database stopped (given by the person), and the part after the newest copied event, where even the history is gone.

## Consequences

- Normal writes are unchanged: the trigger still numbers and hashes every event of the app.
- The restore runbook uses the command in place of the old step 4, and the restore record asks for its output.
- Brought back events still point to cases, emails and documents that the restore lost. They stay history only. #117 takes the emails and documents of the lost window in again; it must treat `audit_events_restored` as the start of that work and must not send anything again that the brought back events show as sent.
- A copy whose event content does not give back the exact hash (for example a number in `details` written as `12.50` that a copy holds as `12.5`) is refused by the hash check, and nothing is written. ARGUS writes amounts as text in `details`, so this should not happen; if it does, the record must say so and the range stays missing.
- The person doing the restore must be the owner of the tables. After a restore from a long term backup that is the person who ran `pg_restore`; after a point in time restore it is the admin the deploy runs the migrations as. This is untested in Azure until the first real restore.
