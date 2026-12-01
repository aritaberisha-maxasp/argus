# Go live runbook

Things that must be done before ARGUS works on the real accounts mailbox, the real DATEV books or real Wise payments. Each item names who does it and where it was decided. Tick an item only when it is really done.

## Data Max ASP must provide

- [ ] **Partner email domain list.** Max ASP sends one list of vendors and customers with their DATEV account number and the email domain they send from, for example `muster-buerobedarf.de`. ARGUS loads it once. Afterwards the exception queue tells a person when an invoice comes from a new domain, so it can be added. Without the list every partner counts as an unknown sender, which is safe but sends more invoices to manual checks. Decided by Arita on #70 (4 Nov 2026). Arita asks Max ASP for it.

- [ ] **Mail folder list for the shadow run.** The folders the person who sorts the accounts Inbox files emails into today, and what each one holds (incoming invoices, outgoing invoices, payment reminders, other). ARGUS uses it to see what the person did with each email during the two weeks (#72). Folder names may only use letters and spaces for now. Paths start at the top of the mailbox, so a subfolder of the Inbox is written with the Inbox's own name, for example `Posteingang/Rechnungen` in a German mailbox. Arita asks Max ASP for it.

- [ ] **Approvers know what ARGUS keeps about them (#34).** Before the approver table is filled, Max ASP tells every approver and deputy that ARGUS stores their name and work email address, and logs every change to them in the audit log for ten years (GDPR Art. 13). Asked for by the compliance review of PR 175. Arita asks Max ASP to send this note.

## Checks the team runs

- [ ] **Graph paging link on the sandbox mailbox (#90).** Graph lists the Inbox 50 emails at a time. The tests use the link shape of our fake Graph and a few shapes real Graph is known to write, but only the real service shows which one it uses. Once the sandbox mailbox is connected (#65), the team puts at least 60 synthetic test emails in its Inbox and runs one sweep. Pass: the log line `Mailbox sweep: N in Inbox` shows the same number as the Inbox in Outlook, and there is no `refused Graph paging link` error. If that error shows up, it names the link's path: a developer adds that shape to `argus.intake.graph` with a test, and this check runs again before ARGUS reads the real accounts mailbox. While the link is refused, each sweep stops after the first page, so ARGUS also stops moving emails into its folders until the fix is deployed.
- [ ] **One real Wise sandbox rate call (#39, PR 210, #216).** Must be done before the first live invoice in another currency than EUR. For such an invoice ARGUS asks Wise for the rate at the time of the first approval (`GET /v1/rates`), to see if it is above EUR 5,000 (AP-09). It sends the time as UTC to the second with no offset, for example `2026-11-26T19:03:12`. So far only the Wise stand in has seen that format, because no cloud session has a sandbox token (QA of PR 210). This check makes sure Wise accepts it and answers in the shape ARGUS reads.

  **Who.** Arita, or an agent session Arita gives the Wise sandbox token to as the environment variable `WISE_SANDBOX_TOKEN` (for example a secret in the cloud environment settings). The token never goes into the repository, an issue, a PR, a thread or a log. The sandbox token is separate from the live one, and a read only token is enough.

  **How.** Once PR 210 is merged, from a checkout of `main` with ARGUS installed (`pip install -e .`), run the code ARGUS itself uses:

  ```bash
  python - <<'EOF'
  import os
  from datetime import UTC, datetime, timedelta
  from pydantic import SecretStr
  from argus.intake.approvals import _rate_of, wise_time
  from argus.wise.client import WiseClient

  # A first approval 30 minutes ago. The rate call needs no profile, so 1 is a placeholder.
  decided_at = datetime.now(UTC).replace(microsecond=0) - timedelta(minutes=30)
  client = WiseClient(SecretStr(os.environ["WISE_SANDBOX_TOKEN"]), 1, "https://api.wise-sandbox.com")
  answer = client.get_rate("USD", "EUR", at=wise_time(decided_at))
  print("Wise answered:", answer)
  rate, at = _rate_of(answer, "USD", decided_at)
  print("ARGUS reads rate", rate, "at", at, "for", wise_time(decided_at))
  EOF
  ```

  Without Python, this shows at least whether Wise accepts the time format (put in a time from the last hour):

  ```bash
  curl -s -w '\nHTTP %{http_code}\n' -H "Authorization: Bearer $WISE_SANDBOX_TOKEN" \
    "https://api.wise-sandbox.com/v1/rates?source=USD&target=EUR&time=2026-11-26T19:03:12"
  ```

  **A good answer.** The script prints two lines. The first is Wise's answer with one rate, shaped like `{'rate': 0.94, 'source': 'USD', 'target': 'EUR', 'time': '2026-11-26T19:00:00+0000'}` (the sandbox rate need not be the real one). The second starts with `ARGUS reads rate`, with a time at most an hour before the time asked for. curl prints the same answer as a list in brackets, then `HTTP 200`.

  **If it fails.** No invoice in another currency than EUR goes live until a fix is merged and this check passes. Until then such invoices only wait after the first approval; nothing is paid or booked wrong.
  - `failed with 401`: the token is wrong or expired. Get a new sandbox token and try again; this says nothing about ARGUS yet.
  - `failed with 400` (or any other 4xx): Wise refuses the time format. Try the curl call with `2026-11-26T19:03:12%2B0000`, `2026-11-26T19:03:12Z` and `2026-11-26T19:03`, and note which one Wise answers. In a typed URL the `+` of `+0000` must be written as `%2B`, or Wise gets a space instead. ARGUS's own client encodes it by itself, so `wise_time` uses the plain `+0000`. A developer then changes `wise_time` in `src/argus/intake/approvals.py` to that format, with a test, and this check runs again.
  - `RateUnreadable` (Wise answered, but ARGUS cannot use the answer): the answer has another shape or time than ARGUS expects. A developer changes `_rate_of` in the same file to read it, with a test that uses the answer Wise really gave (without any account detail), and this check runs again.

  Note the result as a comment on #39 (or the go live issue that follows it): date, the time format sent and whether Wise answered, never the token. Then tick this item.
- [ ] Two weeks of shadow mode before ARGUS routes anything (#72). ARGUS starts in shadow mode on its own. See [docs/design/shadow-mode.md](../design/shadow-mode.md).
  - [ ] The folder list below is set as `ARGUS_SHADOW_FOLDERS` before the two weeks start.
  - [ ] After two weeks Arita opens the shadow report (`GET /intake/shadow-report`). Both lists of emails ARGUS would have sent to Other (`invoices_to_other` and `not_listed_to_other`) must be empty, and `warnings` must be empty too: a warning means a list may be empty for the wrong reason, for example because the folder list is missing or incomplete. If not, the thresholds (`ARGUS_SORTING_THRESHOLD_*`) are raised and the run goes on.
  - [ ] Arita switches to live mode with the switch on the queue page (#134), giving as reason which report it was and what it showed. The page calls `PUT /intake/mode`. Only the admin role can, and the switch lands in the audit log.

## Settings in production

- [ ] **Invoice reading is switched on in the sweep.** The sweep reads the invoices of an email only when `Sorting.invoicing` is set; it is off by default. Without it no case is opened, and the safety gates that need the invoice data (failed plausibility checks, a PDF that disagrees with its XML, an e-invoice that cannot be read safely, an unreadable document) never fire. Flagged by the compliance review of PR 108 (#71). The team sets it in the production wiring and checks it in the shadow run (#72).
- [ ] **Max ASP's own VAT IDs are set once for both sorting and reading.** `SortingConfig.own_vat_ids` and `Invoicing.own_vat_ids` hold every VAT ID Max ASP prints on documents. The sweep refuses to start when the two lists differ. If the list is empty, supplier invoices that print Max ASP's VAT ID above their own go to a person instead of opening a case (#106).

- [ ] **The sweep reaches DATEV, so invoices are matched to vendor accounts (#35).** `ARGUS_DATEV_URL` (DATEVconnect) and `ARGUS_DATEV_CLIENT` (the DATEV client, Mandant) are set for the intake jobs. Without them the sweep still opens cases, but matches none of them to a vendor account and opens no exception, so live invoices wait in Received where nobody sees them. After the first live sweep, check that the sweep log line shows `matched to a vendor` above 0, or that new cases have a vendor account on the invoices page. See [docs/design/vendor-match.md](../design/vendor-match.md).
- [ ] **The chart of accounts is right (#37, #18).** ARGUS proposes the G/L account and tax key from the vendor's booking history, and counts only accounts an invoice is booked to, which depend on the chart. It assumes SKR03 (Arita's default on #18). If Max ASP books with SKR04, set `ARGUS_CHART_OF_ACCOUNTS=SKR04` for the web app and the intake jobs before the first live sweep. After the first live sweep, check on the invoices page that matched cases show a G/L account and that it matches what Benjamin would book. See [docs/design/account-proposal.md](../design/account-proposal.md).
- [ ] **The IBAN check is merged before the first live payment run (#36).** The vendor match (#35) finds a vendor by VAT ID even when the IBAN on the invoice differs, and by IBAN or name when there is no VAT ID. Only #36 blocks an invoice whose IBAN is not the one DATEV holds for the matched vendor, whichever rule matched it. No live payment run happens until #36 is merged. Asked for by the compliance review of PR 182.
- [ ] **No case slipped past the IBAN check (#189, #36).** The IBAN check runs at the moment ARGUS matches an invoice to its vendor. A case matched before PR 185 was deployed was never compared with DATEV, so before the first live payment run the team checks that none of them still waits. PR 185 was merged on 20 Nov 2026; its Deploy run on `main` is the cut off. If you cannot find that run, use `2026-11-21 00:00 UTC`: a later date only lists a few cases too many, never too few. Run this read only query on the production database:

  ```sql
  select c.id, c.status, c.partner_account, min(a.occurred_at) as first_matched
  from invoice_case c
  join audit_event a on a.case_id = c.id and a.event_type = 'vendor_matched'
  where c.kind in ('incoming_invoice', 'incoming_credit_note')
    and c.status not in ('in_payment_run', 'paid', 'closed')
  group by c.id, c.status, c.partner_account
  having min(a.occurred_at) < timestamptz '2026-11-21 00:00+00'
  order by c.id;
  ```

  Pass: no rows. Today there should be none, because nothing has run live and every demo reset empties the cases. If there are rows, none of those cases goes into a payment run until it is dealt with. ARGUS has no button that sends a case through the IBAN check again, and the invoices page can reject a case only while it has an open exception. So for each row Benjamin compares every IBAN on the invoice with DATEV by hand, as in the "IBAN holds" section of the [user guide](../user-guide.md), and Arita notes the case number and the result on the go live issue. If an IBAN differs, or there are too many rows to check by hand, the team writes a story for a one time recheck job before the payment run. Asked for by the code review of PR 185.
- [ ] **The approver table is filled before the first live sweep (#34, #35).** Every vendor account that sends invoices needs an approver row; otherwise each of its invoices waits in the exception queue as "The vendor has no approver".
- [ ] **Approvers get their emails, and nobody else (#191, ADR 0010).** Each approver row has the person's own work address at Max ASP's domain (`ARGUS_OWN_DOMAIN`), because the approval request goes exactly there and ARGUS sends none to any other domain: such an invoice waits in the exception queue as "The approver has an email address outside Max ASP" until the address is fixed. `ARGUS_APP_URL` is set for the intake jobs (infra sets it from the app's address); without it checked invoices wait in Received. Approval requests leave from the accounts mailbox, so Mail.Send must cover sending from it, as it already does for reminders. After the first live sweep, check on the invoices page that a checked invoice says "Sent to <name> for approval". Mark approvers who are away before go live, and give their vendors a deputy, or their invoices wait as "The approver is away and the vendor has no deputy".
- [ ] **Approval page is live before approval emails go out (#38).** The link in the email opens `/approvals/<case>`, which #38 builds. Until #38 is merged the link shows "not found", so ARGUS does not go live with #191 alone.

- [ ] **Who may send Wise statements, and which balances Max ASP holds (#56).** `ARGUS_STATEMENT_SENDERS` holds Benjamin's address (and anyone else Arita names), `ARGUS_WISE_BALANCES` every Wise balance currency, for example `EUR,USD`, and `ARGUS_REMINDER_FORWARD_TO` must be set, because the statement notices go to that address. Without `ARGUS_STATEMENT_SENDERS` only the agreed folder counts (`ARGUS_STATEMENT_FOLDER`, default `ARGUS/Kontoauszüge`). See [docs/design/bank-import.md](../design/bank-import.md).
- [ ] **The statement folder exists (#166).** In live mode the sweep creates `ARGUS/Kontoauszüge` itself. In shadow mode ARGUS creates no folders, so if people should already use it during shadow mode, Arita creates it by hand in the accounts mailbox under `ARGUS`.
- [ ] **No mailbox rule moves mail into the statement folder (#166).** Everything in `ARGUS/Kontoauszüge` is imported with no sender check, so an Outlook rule such as "mail from Benjamin goes to Kontoauszüge" would import a forged outside email with his address. Arita checks the rules of the accounts mailbox once and confirms none targets that folder. ARGUS's own filing never moves mail there.
- [ ] **Only statement emails go into the statement folder (#166).** Everything in it is stored in the 10 year locked store, so staff drop only Wise statement emails there (GDPR data minimisation). An email there without a CSV file opens an exception.
- [ ] **Mailbox auditing records moves (#166).** ARGUS cannot see who moved an email into the statement folder. Max ASP's IT confirms that mailbox auditing on the accounts mailbox records `Move` and `MoveToDeletedItems` for owners and delegates, and how long Purview keeps that log, so the person can be found later.
- [ ] **A real statement email from Benjamin is tried once (#166).** Benjamin sends one statement to the accounts mailbox. If it is imported, his emails pass the strict sender check. If it lands in the exception queue with "Absenderprüfung nicht bestanden", mail from inside the tenant carries no SPF, DKIM or DMARC result for his domain; then his statements are imported by moving each email into `ARGUS/Kontoauszüge`, and a person closes the exception in the queue with a reason. Either way works; this check only tells Benjamin which one to expect. `ARGUS_STATEMENT_SENDERS` is set in demo mode only so far; passing it in live through the deploy goes with #167.
- [ ] **Max ASP's domain publishes a strict DMARC policy (#56).** Its DMARC record has `p=quarantine` or `p=reject`, so Exchange marks an outside email that forges a Max ASP address, such as Benjamin's, as failed. Arita checks it with Max ASP's IT. Asked for by the compliance review of PR 162.
- [ ] **Only finance staff can drop emails into the statements folder (#56).** The folder `ARGUS/Kontoauszüge` has no sender check by design, so anyone with access to the accounts mailbox can feed a statement. Arita confirms with Max ASP who has access to that mailbox and that it is finance staff only.
- [ ] **The first Wise statement of each balance is checked by a person (#56).** The first imported month of a currency has nothing to compare its opening balance with, so it becomes the starting point. Benjamin compares its opening balance with Wise once.

## One time steps for Arita in Azure

- [ ] **Switch demo mode off** (#124, [ADR 0009](../adr/0009-demo-mode-with-stand-ins.md)). In this order, because the stand ins run as the app identity, which can read every Key Vault secret:
  1. Delete by hand the container apps `ca-argus-standin-graph`, `ca-argus-standin-datev`, `ca-argus-standin-wise` and the job `caj-argus-demo-seed`. **Before** any real secret goes into Key Vault.
  2. One PR that sets `param demo = false` in `infra/main.bicepparam`. ARGUS refuses to start with both demo mode and real settings. After its deploy, delete the database `argus_demo`, the storage account tagged `role=demo` and the Key Vault secrets `argus-demo-documents-connection-string` (it holds that account's key), `argus-graph-standin-token` and `argus-wise-standin-token`.
  3. Only then the real Microsoft 365, DATEV and Wise secrets into Key Vault, and a PR with the real addresses and `manualSecrets`.

  Steps in [docs/runbooks/demo.md](demo.md).

- [ ] The one time setup in [docs/operations/deploy.md](../operations/deploy.md), up to a first green deploy (#81).
- [ ] **Who Max ASP is, for the intake jobs** (#125). The GitHub variables `ARGUS_OWN_DOMAIN`, `ARGUS_INVOICING_AGENT`, `ARGUS_OWN_VAT_IDS`, `ARGUS_VENDOR_DOMAINS` and `ARGUS_CUSTOMER_DOMAINS` from [deploy.md](../operations/deploy.md), step 7. With demo mode off, the sweep refuses to start until the first three are set, and the alert says so.
- [ ] **The daily digest, the reminder forward and the statement notices go to Benjamin** (#167, #61, #27, #56). Arita sets these as GitHub **secrets** (Settings, Secrets and variables, Actions, tab **Secrets**). They are not credentials, but they are personal data: a secret shows as `***` in every run log, a variable would be printed in every step header. They never go in the repository, and the deploy stops while one of them is stored as a variable:
  - `ARGUS_DIGEST_TO`: Benjamin's address, exactly one. The daily email with every open exception goes there (EX-03).
  - `ARGUS_REMINDER_FORWARD_TO`: Benjamin's address, exactly one. Payment reminders are forwarded there, and the notices about a missing or blocked Wise statement go there too (BA-08).
  - `ARGUS_STATEMENT_SENDERS`: Benjamin's address, plus anyone else who may email Wise statements, comma separated. May stay empty: then only the statement folder counts.

  Who gets the exception digest and the payment reminders, and who may send statements, is a control, but GitHub keeps no history of variable changes. So Arita notes every change of these three secrets as a comment on #167 (or the go live issue that follows it): who changed which secret, when and why, never the address itself. Asked for by the compliance review of PR 178.

  Set them **before** `demo` is switched to `false` in `infra/main.bicepparam`. The deploy passes them into the scheduled jobs (`notifySettings` in `infra/main.bicepparam`); in demo mode the jobs keep the synthetic `.example` addresses. With demo off, the CI check "Infrastructure code" fails while `ARGUS_DIGEST_TO` or `ARGUS_REMINDER_FORWARD_TO` is empty or holds more than one address, so the pull request that switches demo off stays red until both are set. If one is removed later, the digest job logs `argus-job failed digest` with the reason `set ARGUS_DIGEST_TO`, sends nothing, and its alert emails Arita; without `ARGUS_REMINDER_FORWARD_TO` payment reminders wait in the Inbox. The Exchange scope of the ARGUS app must let it send from the accounts mailbox, which the reminder forward needs anyway.
- [ ] **Operations alerts reach Arita** (#125). `ARGUS_ALERT_EMAIL` is set as a GitHub secret (not a variable, #167), and **Test action group** on `ag-argus-ops` delivered an email.
- [ ] **The sweep signs in to the real mailbox** (#125, ADR 0003). The intake jobs need a Microsoft 365 sign in for the real mailbox before they can run live; until then they fail with "not set up" and the sweep alert fires. Keep `intakeJobs` on in `main.bicepparam` only once that is in.
- [ ] Start the long term database backup: two roles for the backup vault, then `databaseBackupProtected = true` ([docs/operations/backup-and-restore.md](../operations/backup-and-restore.md), #82).
- [ ] **The backup alerts are live** (#115). After the deploy with `databaseBackupProtected = true`: the alert processing rule `apr-bvault-...-to-ops` and the log alert `alert-bvault-...-no-backup` exist in `rg-argus`, the vault has the diagnostic setting `argus-backup-jobs`, and **Test action group** on `ag-argus-ops` delivered an email to Arita. After the first Sunday, Backup jobs shows a completed job and the Log Analytics table `AddonAzureBackupJobs` has its record with `JobOperation` = `Backup` and a `JobStatus` that starts with `Completed`, the values the "no backup" alert looks for. If Azure writes other values, the alert would fire every Monday: fix the query in `infra/modules/backup-alerts.bicep`.
- [ ] One real restore of a long term backup, checked with `tools/restore_check.py` and written into the restore record of that runbook (#82).
- [ ] Sign in with Microsoft: the ARGUS app registration, the three groups and the five settings in [docs/operations/sign-in.md](../operations/sign-in.md) (#23). The demo already needs them, so they are set up in step 7a of [deploy.md](../operations/deploy.md) (#133). At go live, check that the right people are in each group and that the approval page (#38) has its own redirect address.
- [ ] The retention lock switch in [infra/README.md](../../infra/README.md), after the tax advisor confirms the period. It locks the backup vault too (ADR 0007).
