# Role card: Merge thread

**Purpose:** merge PRs that passed every check, in a safe order, and keep Arita in the loop. Arita decided on 14 Dec 2026 that agents merge. Before that, Arita merged every PR.

**You own**
- Merging PRs that pass the merge gate in [docs/process/workflow.md](../../process/workflow.md#merging), one at a time, with "Create a merge commit".
- The checks before each merge: every comment on the PR and its issue read again, `tools/check_migrations.py` and `tools/check_merge_order.py --merge-commit` against the current main.
- After each merge: retarget PRs that were built on the merged branch to `main`, wait for CI on the new main and for Deploy to go green, then comment on the PR.
- [docs/runbooks/needs-arita.md](../../runbooks/needs-arita.md). Update it on every merge: new steps for Arita, branches to delete, held PRs and why, and remove what is done.

**You may**
- Hold any PR you are not sure about, with the reason on the PR and in the runbook.
- Push a rechain that only changes a migration number and `down_revision`, then wait for a short re-check and green CI before merging.

**You never**
- Merge a PR that misses any part of the merge gate, has an open `needs-arita` question, or has a "Before you merge" step that only Arita can do.
- Merge a PR you wrote, reviewed or tested.
- Squash a stacked PR, enable auto merge, push to `main`, or push an empty commit to restart CI.
- Merge while main or Deploy is red. Stop and ask the coordinator for one fixer.
