# What needs Arita

Everything the team cannot do without Arita, in one place. Agents merge PRs that passed every check (Arita's decision of 14 Dec 2026, see [Merging](../process/workflow.md#merging)), so this page is how Arita stays in the loop.

**Kept current on every merge.** The merge thread updates this page each time it merges: it adds the "After you merge" steps for Arita, branches to delete and held PRs, and removes what is done. The coordinator also updates it when a new question, secret or access need comes up. The daily digest starts with the top of this page.

A runbook update only changes facts on this page, not rules. So the merge thread may merge its own update to this page once CI is green, without a review thread. Any change to a rule still goes through review.

Last updated: 14 Dec 2026.

## 1. Questions that hold a PR

These PRs passed every check but are not merged, because a question is open. Answer in the project or on the issue. "Default is fine" is a valid answer.

| PR | Question | Default if you agree |
|---|---|---|
| [PR 237](https://github.com/aritaberisha-maxasp/argus/pull/237) (#50) | [Should ARGUS wait between the summary email and the hand over to Wise](https://github.com/aritaberisha-maxasp/argus/issues/50), so Benjamin has time to hold an invoice in ARGUS? | No wait. The hand over follows the summary in the same sweep. A hold after that still works by removing the transfer in Wise before funding. |
| [PR 238](https://github.com/aritaberisha-maxasp/argus/pull/238) (#51) | A payment that bounces back after Wise said "sent" stays Paid in ARGUS. Build the bounce check in this PR, or in a follow up story together with the 5 working day reminder, unknown status in the digest and rejecting a failed invoice? | Follow up story. PR 238 merges as it is. |
| [PR 234](https://github.com/aritaberisha-maxasp/argus/pull/234) (#44) | For an invoice in another currency, ARGUS books net, VAT and gross in EUR at the Wise rate. German VAT law (§16(6) UStG) names the monthly rate the Finance Ministry publishes, and allows a daily rate only with the tax office's consent. Is the Wise rate fine for the VAT amount? Please check with whoever files Max ASP's VAT return. | Wise rate for everything, as built. |

PR 235 (#42) is built on PR 234, so it waits with it.

## 2. Other open questions

- [#228](https://github.com/aritaberisha-maxasp/argus/issues/228) still carries `needs-arita`, but you approved its default on 12 Dec (a person checks DATEV before ARGUS sends a booking again). The PO removes the label when the story starts. Nothing to do.

## 3. Steps after a merge

None open right now. When a merged PR names a step for you under "After you merge", it is listed here with the PR.

## 4. Secrets, settings and access

| What | Why | Status |
|---|---|---|
| DATEV user for Arita ([#2](https://github.com/aritaberisha-maxasp/argus/issues/2)) | Real DATEV access, to replace the stand in. Holds #52, #57 and the stories that build on them, and the ADR in draft PR 12. | Arita asked Benjamin for an admin to create the user. |
| Wise API token from Benjamin | Live Wise access, read only to start. | Waiting on Benjamin. |
| `WISE_SANDBOX_TOKEN` and `WISE_SANDBOX_PROFILE_ID` in the cloud environment settings | Lets the team run the sandbox tests of #50 and #51 (`pytest tests/integration/test_wise_paid.py -k sandbox`) and the Wise rate check in the [go live runbook](go-live.md). Never in the repo, an issue or a thread. | Not set yet. |
| `ARGUS_REMINDER_FORWARD_TO` in Azure | Once PR 236 is merged, each payment run summary goes to this address (Benjamin). Until it is set, the summary waits, and so does the run. It is already used for payment reminders, so it is probably set: please confirm. | To confirm. |
| Register `Microsoft.AlertsManagement` in the subscription | Needed before backups are switched on (backup runbook). | Before switching backups on. |

## 5. Branches to delete

Our GitHub access cannot delete branches. These hold no open PR:

- `feat/42-voucher-link`: a copy of PR 235. Delete after PR 235 merges.
- `test/230-ac3-eur-5000-boundary`, `docs/187-189-iban-notes`, `feat/180-exception-endings`, `sprint-0/team-foundations`: nothing that is not on main.
- `fix/90-mailbox-go-live-checks`: its PR 119 merged on 11 Nov.
- `feat/133-entra-settings-azure` and `fix/106-own-vat-id-issuer`: one commit each that never had a PR. Have a look before deleting.

## 6. Demos

Arita schedules demos. Tell the coordinator the date and what Benjamin should see. The day before, the team merges the PRs the demo needs and checks the [demo runbook](demo.md).

Every deploy empties the demo mailbox, and every merge deploys. Before a demo: wait for Deploy to be green, run Actions > Demo > reset and seed (a new run, not Re-run), switch to live mode on the queue page and run the sweep job, as in the demo runbook.

## 7. Before go live

The [go live runbook](go-live.md) lists what Max ASP must provide and the checks before ARGUS works on the real mailbox, DATEV and Wise.
