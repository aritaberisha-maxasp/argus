# What needs Arita

Everything the team cannot do without Arita, in one place. Agents merge PRs that passed every check (Arita's decision of 14 Dec 2026, see [Merging](../process/workflow.md#merging)), so this page is how Arita stays in the loop.

**Kept current on every merge.** The merge thread updates this page each time it merges: it adds the "After you merge" steps for Arita, branches to delete and held PRs, and removes what is done. The coordinator also updates it when a new question, secret or access need comes up. The daily digest starts with the top of this page.

A runbook update only changes facts on this page, not rules. So the merge thread may merge its own update to this page once CI is green, without a review thread. Any change to a rule still goes through review.

Last updated: 17 Dec 2026, after merging PRs 250 and 251 (#242, bounce after sent and failed payment notes).

## 1. Questions that hold a PR

When a PR passed every check but waits for an answer from Arita, it is listed here with the question and the default.

- **PR 249 ([#117](https://github.com/aritaberisha-maxasp/argus/issues/117), take in the lost window again after a restore).** [The question](https://github.com/aritaberisha-maxasp/argus/issues/117) is what ARGUS does with cases from the hours after the newest nightly copy. Default (option 1, built): ARGUS prints that stretch and the person doing the restore checks Outlook sent items, DATEV and Wise for it by hand. Option 2: also put every open case from that stretch in the exception queue. Reply on #117 with 1 or 2. Without an answer the team keeps option 1, but PR 249 does not merge while the question is open.

Answered on 14 Dec 2026, defaults kept: no wait before the Wise hand over (PR 237, #50); bounce after sent goes to a follow up story (PR 238, #51); VAT on invoices in another currency is booked at the Wise rate (PR 234, #44).

## 2. Other open questions

- [#228](https://github.com/aritaberisha-maxasp/argus/issues/228) still carries `needs-arita`, but you approved its default on 12 Dec (a person checks DATEV before ARGUS sends a booking again). The PO removes the label when the story starts. Nothing to do.

## 3. Steps after a merge

- **Demo mailbox is empty again.** Each merge deploys (last on 17 Dec, PRs 250 and 251), and every deploy empties it. Before the next demo, reset and seed it as in section 6.
- **Wise sandbox run (PR 237, PR 238).** Once `WISE_SANDBOX_TOKEN` and `WISE_SANDBOX_PROFILE_ID` are set (section 4), ask the coordinator for a thread to run `pytest tests/integration/test_wise_paid.py -k sandbox` and the AC-4 sandbox test, and post the results on PRs 237 and 238.
- **Payment run summary (PR 236).** Confirm `ARGUS_REMINDER_FORWARD_TO` is set in Azure (section 4).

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

- `feat/42-voucher-link`: a copy of PR 235, which is merged. Safe to delete.
- `test/230-ac3-eur-5000-boundary`, `docs/187-189-iban-notes`, `feat/180-exception-endings`, `sprint-0/team-foundations`: nothing that is not on main.
- `fix/90-mailbox-go-live-checks`: its PR 119 merged on 11 Nov.
- `feat/133-entra-settings-azure` and `fix/106-own-vat-id-issuer`: one commit each that never had a PR. Have a look before deleting.

## 6. Demos

Arita schedules demos. Tell the coordinator the date and what Benjamin should see. The day before, the team merges the PRs the demo needs and checks the [demo runbook](demo.md).

Every deploy empties the demo mailbox, and every merge deploys. Before a demo: wait for Deploy to be green, run Actions > Demo > reset and seed (a new run, not Re-run), switch to live mode on the queue page and run the sweep job, as in the demo runbook.

## 7. Before go live

The [go live runbook](go-live.md) lists what Max ASP must provide and the checks before ARGUS works on the real mailbox, DATEV and Wise.
