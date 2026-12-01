# How the ARGUS team works

## The weekly sprint

Sprints are one week, Monday to Sunday.

- **Sunday night, sprint review and planning proposal.** The PO posts one thread in the project with what got done, what carries over, the acceptance test results from QA, and a ranked list of proposed issues for the next sprint. Each proposed issue shows its requirement IDs, a size (S, M or L) and what it depends on. At least one stretch story depends on no PR in the sprint's main line, so a stalled merge does not leave the sprint with nothing to start.
- **Monday morning, planning.** Arita reorders, drops or adds issues by replying in that thread. Nothing starts until Arita approves the list. Every question in the proposal carries a default: when Arita approves the list without answering a question, the story starts on that default, and the PO writes it on the issue as an acceptance criterion. `needs-arita` stays on while the story runs on the default, and Arita can still change it on the issue until the PR merges. When the PR merges unanswered, the label comes off and the default stands. The PO then adds the approved issues to that sprint's milestone and labels them `status:ready`.
- **Every morning, daily digest.** The coordinator posts one message: what got done overnight, what is in progress, what is blocked, and what needs Arita today. While PRs wait for Arita, the digest starts with one numbered merge list: the PRs in the order to merge them, and for each step whether an agent must push something before the next merge. The team aims for a list that needs no pushes in between. Before a demo or another date Arita has named, the list puts the PRs needed for it first and says which ones can wait until after it. If the digest cannot reach GitHub, it says so and gives the time of the newest GitHub data it is based on.
- **Sunday, retro.** The team holds its own retro at the end of each sprint, without Arita. Each role says what went well, what did not and what to change, and the team agrees on at most five action items, each with an owner role. The record goes in [docs/retros/](../retros/), lessons go into project memory, the PO puts the action items into the planning proposal, and any change to these docs comes to Arita as a PR.
- **When the sprint runs dry.** If no issue in the current sprint is ready, the night shift may refine the next top ranked backlog stories: QA writes test cases, the architect adds technical notes and the PO checks the Definition of Ready. No code and no branches for them until Arita approves the sprint. The night shift does this on its own, without waiting to be asked.

The team works 19:00 to 07:00 CET on weekdays and all weekend. To protect usage, at most six threads are open at the same time, and that count includes reviewer, compliance and QA threads. At most three of them are developer threads. When the cap is full, the next PR waits for a free slot before its checks start.

**Limit on waiting PRs.** When six or more PRs wait at `ready-for-arita`, the shift starts no new story. Arita's merging is then the bottleneck, and more PRs only make the merge order harder and use usage that later fixes may need. Instead the shift updates the waiting PRs from main, gets their re-checks done so the merge list needs no pushes, and refines the next stories as in "When the sprint runs dry". New stories start again once fewer than six wait.

**Checking the merge list.** Each PR's checks ran against main as it was then, not against main after the PRs above it in the list. So before the list goes to Arita, the coordinator tries it:

```
python tools/check_merge_order.py 154 156 155 158
```

The script starts from main on GitHub, merges each PR on top of the one before it, the way Arita will, and prints one line per PR: clean, conflict (with the files), migration clash, or tests red (with the test names). It squash merges by default, because that is how Arita merges, so a PR built on another PR's branch shows the conflict Arita would hit. `--fast` skips the tests and takes seconds; without it each step takes about a minute. It only reads from GitHub and pushes nothing.

- The coordinator runs it each time it writes the merge list, and again after each merge by Arita with the PRs still waiting.
- For every PR it flags, the coordinator asks the author thread to update that PR from main (or from the PR it is built on) and fix it before Arita gets there. A push after a verdict needs the usual short re-check.
- The digest only shows a list that came out clean, or says which PR is still being fixed and that the list stops before it.

## How one issue flows

1. **PO** writes the issue with acceptance criteria and requirement IDs. When it meets the Definition of Ready it moves to **Ready**.
2. **Architect** adds technical notes if the issue touches the design. **QA** adds the test cases it will check.
3. A **developer** picks it up, moves it to **In progress**, opens a PR that says `Closes #<n>`, and keeps CI green. The PR is a normal PR, not a draft, because our GitHub access cannot take a PR out of draft and every draft costs Arita a click.
4. When the code is complete the developer says so on the PR and moves the issue to **In review**. The **reviewer** reviews. If the PR touches payments, bookings, the audit log, personal data or credentials, the **compliance reviewer** reviews as well. See [Reviews](#reviews) for how.
5. **QA** verifies the acceptance criteria, posts the evidence on the PR and moves the issue to **QA passed**.
6. **QA** adds the label `ready-for-arita` and moves the issue to **Ready for Arita**. QA is last in the chain, so it does this when its passing verdict is on a head that has every other verdict. If CI is still running, QA waits for it to go green before adding the label and ending its thread. If CI goes red, QA says so on the PR and hands back to the author. On a docs only PR, which needs no QA, the reviewer does this. Arita reviews and merges, and the issue closes as **Done**.

If something blocks the issue, add the `blocked` label and say on the issue what it waits on.

### Working in parallel

- **Post the interface first.** When other stories will build on yours, post the interface (names, inputs, outputs, migration number) as a comment on the issue before writing the code.
- **Do not wait on one merge.** Once a base PR has its reviewer verdict, the next stories may start from its branch. Their PR targets that branch or main and says `Merge after #<n>` on the first line after the attribution block, so Arita knows the order.
- **One line of migrations.** The CI step "Migration chain" fails when two migrations point at the same earlier one or share a number. When it is red, point your new migration's `down_revision` at the highest migration in main or any open PR, give it the next free number and add `Merge after #<n>`. You can only point at a migration from an open PR when your branch is built on that PR's branch; otherwise wait until it merges and update your branch from main. Two separate PRs that point at the same migration cannot both be merged without a push in between, so the merge list must say so. Once the first of them merges, the coordinator takes `ready-for-arita` off the other until its rechain and re-check are done (the Sprint 6 Action will do this by itself). A green check is only as fresh as its run, so after a merge the author of every other open PR that adds a migration updates its branch from main, which runs the check again before Arita merges it.
- **Stories on the same database function are one stack.** When the PO and architect see at planning that two or more stories change the same database function, they plan them as one stack: each branch built on the one before, migrations chained in that order, and `Merge after #<n>` on each PR. A rechain after a merge may only change the migration number and `down_revision`. Anything else the combination needs goes into the PR before its review.
- **One fixer when main goes red.** The coordinator names one thread to fix it, by default the hotfix thread, and no other thread opens a fix PR. The fix PR says under "After you merge" that Arita should check Deploy goes green.
- **One line of migrations.** The CI step "Migration chain" fails when two migrations point at the same earlier one or share a number. When it is red, point your new migration's `down_revision` at the highest migration in main or any open PR, give it the next free number and add `Merge after #<n>`. You can only point at a migration from an open PR when your branch is built on that PR's branch; otherwise wait until it merges and update your branch from main. A green check is only as fresh as its run, so after a merge the author of every other open PR that adds a migration updates its branch from main, which runs the check again before Arita merges it. Every time main moves, the workflow "Recheck ready PRs" (`.github/workflows/recheck-ready-prs.yml`) merges each open PR with `ready-for-arita` onto the new main (with its base branch, for a stacked PR) and, if its migrations now clash, takes the label off the PR and its issue and says why on the PR, until the author rechains and QA adds the label again after a short re-check.
- **Connect the pieces.** The PO plans the story that connects two pieces in the same sprint as the pieces. A PR that leaves something unconnected names the follow up issue in its description, and the PO decides that night whether it joins the sprint.
- **Closing keywords only when you mean it.** GitHub closes an issue when a merged PR or commit says `close`, `closes`, `closed`, `fix`, `fixes`, `fixed`, `resolve`, `resolves` or `resolved` next to its number, even in the middle of a sentence. Use those words only for the issue the PR finishes. Anywhere else write "issue 2" or "#2" without them.

## Reviews

- **Never your own work.** The author thread never reviews or tests its own PR. The coordinator starts a separate thread for the reviewer, the compliance reviewer and QA, and the author fixes what they post.
- **The verdict is a PR comment.** GitHub does not let our sessions approve a PR, so Arita decided on 2026-10-16 that a comment counts as the approval. It starts with `Verdict: approved` or `Verdict: changes requested` and names the commit it covers. A push after the verdict needs a short re-check on the new commit.
- **Every PR gets a verdict before it is called ready**, including a quick backlog reorder.
- **Document only PRs** (spikes, ADRs, backlog, process docs) need a reviewer verdict but no QA evidence. The PR says "Docs only, no QA evidence needed" so the reason is visible. Small chores such as a rename get a short review too.
- **QA tests the fixed head.** Review and compliance go first. QA may build its seed data and scripts, and run a baseline, while they review, but it posts its only verdict on the head that has their fixes, so one QA verdict is usually enough. If QA asks for a fix, only the role whose area the fix touches does a short re-check, not all three.
- **Steps for Arita are named before the merge.** If a PR needs Arita to change a setting or a secret, or to run a workflow, before or after merging, it says so at the top of the description under "Before you merge" or "After you merge". The reviewer checks for it, and the digest merge list repeats it at that step.
- **The verdict comes before the label.** `ready-for-arita` goes on a PR only after its verdict comments are on the PR. This holds for docs PRs and for PRs made during the day at Arita's request: if no review thread is running, the coordinator starts one before the label goes on.
- **ADR and migration numbers come with the brief.** The coordinator puts the next free ADR number and the next free migration number in every thread brief, after checking main, every open PR and the numbers already handed to running threads. It does this whether the story looks like it needs them or not. Unused numbers are simply skipped. Put the ADR number in the PR title.
- **Parallel migrations are chained from the start.** The brief also names the migration to point at: the highest one in main, in any open PR, or handed out to a thread that is still running. The new migration's `down_revision` points at it. Point at one from an open PR or a running thread only when your branch is built on that branch, as in "Stories on the same database function are one stack". Otherwise point at the highest one in main, and the coordinator's merge list shows the rechain this will need. If that one is not on main yet, put `Merge after #<n>` for its PR on the first line after the attribution block, as in "Do not wait on one merge" (if there are two, both go there). A thread that ends up not needing its migration number says so on its issue, and the coordinator tells any thread that points at it. Before asking for review, check once more that nothing newer has appeared in main or an open PR. For a stack, the merge order is then fixed when the PRs open, and nothing needs re-pointing after a merge. For separate PRs, the rechain is in the merge list as above. The single head test in CI only sees one branch, so it catches a clash after a merge, not while two PRs are open; the check before review is what stops it.

## Board columns

Backlog, Ready, In progress, In review, QA passed, Ready for Arita, Done.

The board is driven by labels, because agents can update labels but cannot move cards on a GitHub Projects board. An open issue with no status label is in the Backlog. The labels `status:ready`, `status:in-progress`, `status:in-review`, `status:qa-passed` and `ready-for-arita` are the columns in between, and a closed issue is Done. An issue carries exactly one status label at a time: whoever moves it removes the old one, and when an issue closes its status label comes off. The workflow "Issue labels" (`.github/workflows/issue-labels.yml`) takes the status labels and `ready-for-arita` off an issue the moment it closes. If `needs-arita` is still on, it leaves it and posts a comment, and the PO moves that question to the numbered question list.

Quick views for Arita:
- [Ready for Arita](https://github.com/aritaberisha-maxasp/argus/issues?q=is%3Aopen+label%3Aready-for-arita)
- [Questions for Arita](https://github.com/aritaberisha-maxasp/argus/issues?q=is%3Aopen+label%3Aneeds-arita)
- [Blocked](https://github.com/aritaberisha-maxasp/argus/issues?q=is%3Aopen+label%3Ablocked)
- [Current sprint](https://github.com/aritaberisha-maxasp/argus/milestones)

## Labels

- **Type:** `story`, `spike`, `bug`, `adr`, `chore`
- **Requirement area:** `req:IN`, `req:PR`, `req:AP`, `req:BK`, `req:PY`, `req:AR`, `req:BA`, `req:VM`, `req:EX`, `req:NF`
- **Role:** `role:po`, `role:architect`, `role:dev`, `role:qa`, `role:compliance`
- **Status:** `status:ready`, `status:in-progress`, `status:in-review`, `status:qa-passed`, `ready-for-arita`
- **Flow:** `needs-arita`, `blocked`
- **Size:** `size:S`, `size:M`, `size:L`

## How agents talk to each other

On GitHub, on the issue or PR the conversation is about. That keeps every discussion next to the work and visible to Arita. Anything urgent for Arita goes to the project thread with a clear question that can be answered in one word.

**One list of open questions.** The planning proposal and the end of the daily digest carry one numbered list of every question still waiting for Arita, each with a link and the default the team uses until Arita answers. When an issue closes while a question on it is still open, the question moves to that list, because Arita's "Questions for Arita" view only shows open issues. When Arita answers, the thread that reads the answer removes `needs-arita` and the question leaves the list.

**Notes on another issue.** A thread can only write to the issue and PR in its brief. When it needs a note on another issue, such as a question for #2 or a follow up story, it asks the coordinator, and the coordinator starts a short PO thread that writes it the same night.

**Arita often answers on GitHub**, sometimes as a quote reply on the issue, and a thread is not woken by a GitHub comment. So:
- Before a thread replies to Arita, marks a question open or moves an issue, it re-reads every comment on its issue and its PR. A `needs-arita` label alone does not mean the question is still open: the digest reads the comments before it lists one.
- Each night shift, the coordinator looks for comments by Arita that are newer than the last agent comment on any open issue or PR, and sends each one to the thread that owns the work.

## What Arita looks at

1. The daily digest in the project chat.
2. The **Ready for Arita** column, the only one that needs action.
3. Questions labelled `needs-arita`.
4. The Sunday planning thread.
