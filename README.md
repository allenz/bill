# Webapp

Restart: systemctl restart bill-app

app.py
- /login
  - unauthenticated page visits redirect here with the page they came from
    as /login?next=/path?args; a successful login sends them back there
    (only local paths are honored, so a hand-crafted next can't redirect
    off-site), falling back to /report with no next (e.g. a direct visit)
- /ws/report
  - REPORT_WEBSOCKETS (live websocket connections) and REPORT_VIEWERS (list of viewers)
  - JSON messages to every connected tab:
    - {"type": "online", "viewers": ["alice", "alice", "bob"]} on every join/leave
    - {"type": "cell_update", "encounter", "field", "value"}
      after /api/update saves an edit
- /doc -> templates/doc.html, /ws/doc, POST /api/doc {"body": "..."}
  - the shared notepad: one row in the doc table (id = 1) that all logged-in
    users can edit. The page autosaves (debounced, retries on failure) and
    shows the last update age/author; the textarea is locked while the
    browser is offline
  - /ws/doc pushes {"type": "doc_update", "body", "updated_by"} to every
    connected tab after /api/doc saves, so the other open tabs update in
    place (a tab never clobbers text it is currently typing)
  - edits are assumed infrequent and from one user at a time: a save is a
    plain overwrite of the row, stamping updated/updated_by
- /api/claim_info?claim=N
  - JSON from claim_info.claim_info() for one claim number
- /api/lab_result?id=N
  - lab.result JSON for one lab report id
- POST /api/patient_note {"mrn": N}
  - refreshes the yellow sticky note (db.update_patient_note):
    re-fetches it from ECW and returns the new note plus the
    "Sticky updated ..." age/tooltip; the /patient page's refresh button
    updates the sticky and that line in place
- POST /api/patient_note_edit {"mrn": N, "original": "...", "new": "..."}
  - saves the /patient page's in-place sticky edit. original is the note
    the page loaded (a string, possibly empty; a NULL note has no editable
    sticky so the page never sends one); the server checks the sticky
    against ECW (source of truth) and writes to ECW only if it is still
    unchanged (409 otherwise), then re-fetches and stores the note
    (yellow_note, yellow_updated)
- GET /lab: templates/lab.html
  - the type column shows "lab" (stored 0) or "im" (stored 1)
  - unreviewed rows (status 0) are bold
  - rows with a non-empty result show a "view" link in the result column
    that pops up the result details (fetches /api/lab_result;
    click again, the x, or Esc closes it)
- GET /dbean: templates/dbean.html, /api/dbean
  - the review documents table (jellybean D, the **review_doc** rows), a
    server-side DataTable like /lab, with an Outstanding toggle (the
    review = 0 rows, which also render bold); the patient column links to
    /patient when the row has an MRN
  - the doc column shows the document's custom_name (the ECW DocId when it
    has none, which then goes on hover); the type column shows the file
    format from file_name's extension, the raw doc_type code on hover
    (doc_type is an opaque ECW code that does not track the format: types
    3 and 5 are both scanned TIFFs, 1 and 104 both PDFs)
  - a doc whose file is available links to /dbean/file in a new tab
- GET /dbean/file?id=DOC_ID
  - serves the doc's file inline (no Content-Disposition, so a PDF opens
    in the browser's built-in viewer instead of downloading). A TIFF with
    a converted PDF (review_doc.pdf_path, from tiff_to_pdf.py) is served
    as that PDF -- browsers can't display TIFF inline; the original file
    otherwise (a TIFF without a conversion just downloads)
- /mail, /api/mail, /mail/threads/<id>, /mail/<key> -> the Gmail maildir
  at /srv/allen/large/mail (getmail), /mail listing conversation threads
  built offline by mail_index.py; see mail.md

/report -> report.py
- open ws(s)://host/ws/report and updates the badge on every online message
  - shows Online: (disconnected)
- on cell_update, refresh every input for that encounter+field
  (skips the focused input and inputs that already hold the value)
- clicking a claim number opens a bottom pane with the claim details
  (fetches /api/claim_info; click again, the x, or Esc closes it)

# Data update

models.py: definitions for most tables

## db.py
Write helpers:
- upsert(): DELETE + REPLACE INTO per row. Missing columns are set to NULL.
- true_upsert(): sparse upsert of one row by id via a SQLModel Session (session.get + setattr). Only the given columns are written, so other columns (e.g. lab.result) keep their existing value.

update_all()
- process_schedule(): update **encounter** for a date range.
  - client.download_claims_overview()
  - client.get_doctors_schedule_list(date range): basic encounter data.
  - client.get_claim(encounter): full claim xml.
  - add_claim(date): calls getClaimsList() to get submitted claims.
- get_ins_payments(): get the latest payment IDs
  - TODO make incremental by saving the previous checked payments.
- SELECT new payments up to the highest payment
- add_payments(pay_ids)
  - client.get_pay(): update **pay** from getPayment.jsp
  - client.get_claims(): update **pay_claim**
    - getPaymentDetails.jsp for insurance payments, receivePayments.jsp for patient payments
  - `_get_cpts(pay_id, claim)`: update **pay_cpt**
    - POST /mobiledoc/jsp/webemr/webpm/paymentPostingMedicare.jsp
  - TODO update encounter.claim from pay_claim.claim?
- add_patients(): update **patient**
  - SELECT new mrn from encounter
- add_labs(date): update **lab** from client.labs(date), row by row via true_upsert()
  - one-off, not part of update_all(); called from __main__ with a specific date
  - preserves lab.result, which the list view does not include
- download_review_docs(): update **review_doc** and download the Review
  Documents screen's outstanding files (see below)
- update_lab_result(lab_id): set **lab**.result from client.lab_results_json(lab_id)
  - one-off, called from __main__ with a specific lab id
  - the JSON's LabDataDetailJSONArray also contains prior results for the same
    lab item on earlier encounters; every report id it contains is updated if in lab
- some payments have no pay_cpt rows at all (copay, no claim)
- Note: pay_claim has 60 rows where mrn = payor_id due to `_get_pt_claims()` 'mrn': pay['payor_id']
- Patient payments are often recorded at claim level, not cpt level (no pay_cpt row).

unreviewed_labs(date)
- The /lab "To be reviewed" tab refresh; not part of update_all().
  date defaults to today.
- Update **lab** from client.labs() over the year up to date: upserts the
  tab's rows, then fetches missing results per patient via
  update_patient_labs(unreviewed_only=True) (a failed patient is rolled
  back and warned, the rest continue).
- Refreshes the yellow sticky (update_patient_note) for the tab's
  patients whose note was last fetched over a day ago (yellow_updated
  older than 1 day, or never fetched), so /patient and /unreviewed show
  a current note next to the open labs; a failed patient is rolled back
  and warned, the rest continue.
- Labs with a result that are no longer in the tab are marked reviewed
  (status 1). result_date IS NOT NULL keeps out labs whose result has not
  arrived yet: those leave the tab too, but still need review.
- Records the tab's patient order (first-appearance order of each MRN,
  i.e. ECW's display order) on patient.unreviewed_order, which /unreviewed
  sorts by; a patient no longer in the tab (or an empty tab) drops its
  order.

claim_info.py: pull info from db needed to call insurance about a claim

download_review_docs(tab=3)
- The Review Documents screen (jellybean D), part of update_all(). Fetches the
  tab's documents with client.review_docs(), upserts each into **review_doc**, and
  downloads the files not downloaded yet with client.download_review_doc(), saved
  under /srv/allen/ecw/review_docs/ as <scandate>_<doc_id><ext> (path, size and
  the downloaded timestamp are recorded on the row).
- tab 3 (default) is All Outstanding (the screen's #ReviewDocsWebLink4ngR0 tab,
  the documents not reviewed yet; not date filtered); tab 2 is All
  (#ReviewDocsWebLink3ngR0), which is date filtered and defaults to 365 days
  back. Docs already downloaded are skipped, so reruns are incremental.
  CLI: `python db.py download_review_docs [TAB]`.

tiff_to_pdf.py
- Converts the review_doc table's TIFF files (possibly multi-page) to
  browser-viewable PDFs, saved next to the original under
  /srv/allen/ecw/review_docs/ with a .pdf suffix (the original stays),
  recorded in review_doc.pdf_path. img2pdf embeds the scanned Group 4 / CCITT
  pages losslessly (a multi-page TIFF becomes a multi-page PDF); a TIFF it
  can't embed (unsupported compression or mode) is re-encoded page by page
  with Pillow. The result's page count is checked against the source's, so a
  silently truncated conversion can't slip through.
- Incremental: a row is skipped when its pdf_path is set and the file
  exists, so a rerun (after download_review_docs() has added new files)
  converts only the new ones. Failures are warned and the rest continue.
  CLI: `python tiff_to_pdf.py [DOC_ID ...]` (no args: every TIFF row that
  needs converting).

## ecw_client.py
payment_posting_medicare(payment, payment_detail)
- payment_detail is the primary key for caching
- if not cached, we query server
- fill_payment_posting_medicare(payment)
  - get_pay(payment) -> dict pay
    - get_payment(pay) wraps getPayment.jsp: **pay**
  - get_claims(pay): **Payment**
    - `_get_ins_claims(pay)`
      - payment_details(payment) wraps getPaymentDetails.jsp
    - `_get_pt_claims(pay)`
      - receivePayments_json(payment) wraps receivePayments.jsp: html

download_claims_overview()
- get_lookup_count(): return encounter ids by date range.
- `_get_lookup_batch()`: get claim data for encounter ids and date range.
  - caches enc_claim(encounter) -> claim xml, supporting get_claim().
    - Don't know any direct API to look up this mapping.
  - not directly cached.
  - returns data which can directly update **encounter** (encounter, claim, paid), not currently used.

review_docs(tab=3)
- The Review Documents screen (jellybean D): POSTs getReviewDocs.jsp with
  tabOnId = tab (0 Outstanding, 1 Reviewed, 2 All = #ReviewDocsWebLink3ngR0,
  3 All Outstanding = #ReviewDocsWebLink4ngR0; see REVIEW_DOC_TABS) and
  paginates over the <Documents> rows.
- All and Reviewed are date filtered (fromDate/toDate, MM/DD/YYYY; default is
  365 days back -- the screen's today-only default would return nothing);
  the Outstanding queues ignore the date range.

download_review_doc(file_name, dir_path)
- One Review Documents file's raw bytes (TIFF/PDF) from
  /mobiledoc/ecwimage?filename=...&filepath=<dir_path>&operation=download.
  file_name/dir_path come from a review_docs() row. Must be a GET (like the
  fax inbox downloads in docs.py: a POST comes back as an 'Invalid Url' page);
  the response is asserted not to be an HTML/XML error page.

## ecw_session.py
Session is persisted in session.json (cookies, JS crypto state, csrf token).
- `ESession.__enter__` loads the saved session (or logs in if there is none); no up-front validity check. `post()` detects an expired session and calls `login()` on demand, retrying the request once. `__exit__` saves the session back to session.json.
- Expired-session detection: requests go out with `allow_redirects=False`. A logged-out session answers with a 302 whose Location is an *absolute* `http://` URL to login/newLogin.jsp (plain port 80, which hangs from this network if followed); code-protected endpoints instead answer 403 with a 'not authorized' page, and some answer 200 with a 'Sorry session' apology. `_request()` also uses a socket timeout to guard against the WAF accepting but never answering a throttled request.
- `login()` is fully unattended (RSA key exchange, verifyUname, processLoginRequest), so cron jobs can re-login without a human; it may demand a captcha (the `is_captcha` flag is printed; the captcha step is commented out and solved manually when needed).

## Scheduled jobs
User crontab (server time is PT); output goes to /srv/allen/ecw/cron.log.
- `30 2 * * *` update_billing.py: full update_all() plus generate_report()
  over the 30 days up to today. flock -n /tmp/update_billing.lock.
- `0 7-23 * * *` hourly_labs.py: refreshes the To-be-reviewed labs tab
  (db.unreviewed_labs()) every hour, except the 12am-7am quiet window.
  Cron fires on the hour; the job first sleeps a random 1-55 minutes so it
  never hits ECW exactly on the hour. The script itself also refuses to run
  during 12am-7am unless invoked with --force, and
  flock -n /tmp/unreviewed_labs.lock skips an hour if the previous run is
  still going. Usage: `python hourly_labs.py [DATE]`, DATE = MM/DD/YYYY,
  default today (a slim copy of update_billing.py: unreviewed_labs() then
  do_sticky(), the same close of the nightly run, which pushes each
  patient's open-lab summary onto the yellow sticky).

# Data model

## encounter

Encounters missing claims:
```sql
SELECT * FROM encounter
WHERE COALESCE(claim, '') = ''
AND COALESCE(visittype, '') != 'Self Pay'
AND date >= '2024'
AND mrn != 9129
ORDER BY date
LIMIT 5;
```

Update old claims. This is a one-off since we now call add_claim() daily. 
```py
mrn_claims = []
  for date in tqdm(date_range('2024-12-01', '2025-01-01')):
    mrn_claims += add_claim(con, client, date)
  add_claim_cpt(con, client, mrn_claims)
```

## pay
- pay_claim: "Claims Paid" when clicking on a pay entry.
  - payment_detail is a unique key.
  - (pay, claim) is not unique!
    - payment 79 has many rows with claim 36 in the ERA.
- pay_cpt: "Post CPT" when clicking on a pay_claim entry.
  - (payment_detail, cpt) is not unique: a detail can bill the same cpt on
    multiple lines (e.g. 90471 IMMUNIZATION ADMIN once per vaccine). Rows
    carry a surrogate id and are deleted/re-inserted per payment.
- Goal: the sum of the paid column reflects the total paid.
  - But pay.paid ≠ SUM(pay_claim.paid) on 789 payments

maybe drop pay columns:
posted_date TEXT,
payor_id TEXT,
payor_name TEXT,
payor_type TEXT,
posted_by TEXT,
era_detail TEXT,
payment_type TEXT

## review_doc
- One scanned document on the ECW Review Documents screen (jellybean D), one
  row per DocId, upserted by db.py download_review_docs() from the All
  Outstanding tab (the documents not reviewed yet).
- The list supplies the metadata (scandate, patient, reviewer, review flag,
  dir_path, file_name); path, size and downloaded are set once the file is
  downloaded (saved under /srv/allen/ecw/review_docs/), and rows with
  downloaded set are skipped on later runs.
- pdf_path is set by tiff_to_pdf.py once a (multi-page) TIFF is converted
  to a browser-viewable PDF, saved next to the original with a .pdf suffix
  (the original stays). The /dbean page's file link serves that PDF for a
  TIFF (browsers can't display TIFF inline) and the original for a native
  PDF.

## Phone browser (/phone-browser)

Watch (and lightly use) a real Chrome on this server from a phone: log in to
the app as usual, open `/phone-browser`, and you get a live screencast of a
headless Chrome (DevTools protocol, no GPU — coexists with the LLM workloads)
with tap/click, drag-scroll, an on-screen keyboard and a goto box.

The Chrome CDP connection is a shared `BrowserSession` (`browser_session.py`):
one long-lived session per app that keeps a screencast running and serializes
all input through a single queue.  Any number of clients can attach and
watch — the phone viewer over its websocket, and in-app code (a future app
agent) the same way — but only one client may hold *control* (ownership of
the input queue) at a time; serial interaction only.  The phone takes control
on its first tap; while another client controls it keeps watching and its
status line shows the controller (🔒).  In-app clients use the session like
this:

```python
from browser_session import get_session

s = get_session()
s.ensure_started()
while not s.acquire_control("agent"):      # wait for the serial lock
    await asyncio.sleep(1)
await s.wait_live()                         # wait for Chrome / screencast
s.send({"t": "goto", "url": "https://example.com"})
await s.wait_live()
jpeg = s.screenshot()                       # latest screencast frame
s.release_control("agent")
```

Chrome runs as a separate permanent service (`chrome-remote.service`, included in
this repo) so the browser survives bill-app restarts — the app only attaches
to its CDP port; if it is down, viewers see a wait message and the session
keeps retrying (no need to reconnect). Its profile lives in
`/srv/allen/ecw/chrome-remote` (the app data dir, `config.DIR`), so site
logins survive restarts. After the last client leaves, the session detaches
from Chrome after `PB_IDLE_TIMEOUT` seconds (default 120; 0 = stay attached).
`NoNewPrivileges` is safe for this unit (sandbox verified under NNP). Env
overrides: `PHONE_BROWSER_HOME` (home button URL), `PHONE_DEBUG_PORT`,
`PB_IDLE_TIMEOUT`.

## Service control from pi-web (bill-ctl)

pi-web runs as `a` with `NoNewPrivileges=true`, so sudo/pkexec are
kernel-blocked inside its sessions — `a` alone cannot restart the system
services above. `bill-ctl/` solves this with a tiny root daemon on
`/run/bill-ctl/bill-ctl.sock` (ACL: group `a`) that accepts exactly
`status`/`restart` on exactly `bill-app`/`chrome-remote`; from pi-web the
LLM just runs `bill-ctl <status|restart> <unit>` from the bash tool.
Install: `cd bill-ctl && sudo ./install.sh`. Full design, security model
and operations: `bill-ctl/README.md`.
