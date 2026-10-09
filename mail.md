# Mail

The mail pages serve the Gmail account's maildir at `/srv/allen/large/mail`
(getmail sync). The list pages read only database tables, built offline;
only the message detail pages parse message files.

# Data flow

```
Gmail --getmail (SkipKnown filter)--> maildir /srv/allen/large/mail
        --mail_index.py --incremental--> mail, mail_thread tables
        --mail_index.py (full rebuild)--> mail, mail_thread tables
        --app.py /mail pages
        --mail_imap_labels.py--> mail.label (live refresh)
```

## getmail
Syncs the account into the maildir (new/cur/tmp subfolders; a message's
key is its maildir filename). `getmail_skipknown.py` is registered as a
getmail6 filter (`type = SkipKnown`): at startup it collects every
Message-ID in the maildir (first ~16KB of each file) and drops messages
already present, so fetching several overlapping mailboxes (INBOX plus
label folders plus [Gmail]/All Mail — the safety net for messages no
label folder holds, e.g. unlabeled mail archived out of INBOX) delivers
each message only once.
The installed getmail (/opt/anaconda3/bin/getmail, backup of the
unmodified script: getmail.bak-20261128 next to it) carries a local
patch: before a message's body is downloaded, the filters first see a
header-only copy, so a filter that decides on headers alone (SkipKnown)
stops the retrieval early - messages it drops cost one header fetch,
never a body download (this is what makes the one-time [Gmail]/All Mail
backfill of a ~60k-message account cheap). The unpatched binary fetches
the full message and only then runs the filters.

## mail_index.py
Offline full rebuild (idempotent, safe to re-run; ~12 minutes for the
~60k messages the maildir holds now):

```
python3 mail_index.py
```

- Parses every message file and upserts **mail**, one row per message:
  key (maildir filename, PK), folder (new/cur/tmp), subject, sender,
  date (parsed Date header), size, mtime, indexed, msgid (the
  X-GMAIL-MSGID header getmail stamps), label.
- Labels from the file's getmail headers (X-getmail-retrieved-from-mailbox
  folder, mapped to its canonical name — except the safety-net folder
  [Gmail]/All Mail, which adds none — plus X-GMAIL-LABELS) are
  *unioned* into the row's label column: additive, so label changes on
  the server after delivery are invisible in the file; removals are left
  to mail_imap_labels.py. Only the full form of a nested label is
  stored: a flat label the set also carries nested (b alongside a/b) is
  dropped.
- Threads (below) are computed in the same run; the mail upsert carries
  each row's thread id.
- Rows for messages no longer in the maildir (and thread rows for
  threads that no longer exist) are removed. All writes commit in one
  transaction, so the running app never sees a half-rebuilt table.

Threads: a union-find over the message-id graph. Each message's edges
are its Message-ID, its In-Reply-To target and its References chain (the
list is cumulative, so its ids are unioned too); ids naming messages
that are not in the maildir (sent from another account) are still
nodes, and a message without a Message-ID header stands in for itself
as `!key:<maildir key>`. Each connected component is one thread, stored
in **mail_thread** (one row per conversation) and as **mail.thread**:

- id: the thread's oldest member's Message-ID (or `!key:<key>` when that
  message has none) — a reply landing in the maildir leaves existing
  thread ids alone; a thread whose oldest message is deleted gets a new
  id (the old rows are stale and removed on the next run).
- count, subject (oldest member that has one, leading `Re:/Fwd:`
  prefixes stripped), sender, date (most recent message's date — the
  thread's last activity, which the page orders newest-first), labels —
  which apply at the thread level: the union of the thread's messages'
  labels plus any hand-assigned thread labels, unioned in additively so
  hand-assigned values survive the rebuild (stale Gmail labels are
  removed by mail_imap_labels.py, which refreshes the threads too), with
  only the full form of a nested label kept (as for the messages) —
  indexed.

## mail_index.py --incremental
The routine run after a getmail sync: index only the files no previous
run indexed - getmail adds files to new/ (messages always sit in new/;
getmail never removes one) and so the mail table's keys are a subset
of the maildir's, and their difference is exactly the new mail. A run
parses only those files (seconds instead of the full run's minutes) and
resolves the threads the new messages join from the **mail_id_ref**
table: one row per message-id graph node (a message's own Message-ID or
its `!key:<key>` stand-in, its In-Reply-To target, its References chain
- ids naming messages not in the maildir included, as in the full run's
union-find) mapped to the node's thread. Every full run rebuilds the
table as ground truth (TRUNCATE, re-add); a table an upgrade left empty
is backfilled from the files' headers before the first incremental run.

A new message that names a node of one existing thread joins it: the
thread's row is refreshed from its stored row plus the new members
(count, most recent date, the members' To/Cc headers appended,
has_attach, labels unioned additively, subject/sender from the new
members only when the thread had none) and the messages' rows carry
the thread id. A message naming no known node starts a new thread (the
full run's rule: the thread id is the component's oldest member's
Message-ID or its `!key` stand-in). Two new messages that share a node
only they reference are one thread, as a full run would make them. A
message that would merge two existing threads (rare) makes the run fall
back to a full rebuild, which re-ids the absorbed thread's messages.
Rows for files that left the maildir (a manual deletion) are removed,
with a thread that loses its last member and the thread's nodes in
mail_id_ref; a thread that keeps some of its members keeps its stored
row until the next full run. A database with no full run behind it is
started by a full run (the incremental run bails out on an empty mail
table).

## mail_imap_labels.py
Refreshes **mail.label** from the live Gmail account, incrementally:

```
IMAP_USER=office@... IMAP_PASS='...' python3 mail_imap_labels.py [--full] [--dry-run]
```

- Gmail reports each message's current label set as X-GM-LABELS and its
  stable id as X-GM-MSGID (== the local X-GMAIL-MSGID header), both as
  tiny per-message attribute lines, so even a full rescan of
  [Gmail]/All Mail is a few hundred small queries (no headers, no
  bodies, nothing marked read).
- State is cached in **mail_imap_state** (per mailbox: uidvalidity,
  highestmodseq, max uid) and **mail_imap_msg** (msgid -> last known
  label set). A routine run enables CONDSTORE and refreshes only
  messages changed (MODSEQ) or new (uid) since the last run; a full
  rescan happens on the first run, with --full, or when UIDVALIDITY
  changed.
- Labels are merged into mail.label by joining on msgid: labels that
  are current Gmail labels of the account are treated as IMAP-derived
  and *replaced* by the message's current set; anything else is kept
  (hand-assigned). Rows whose msgid is unknown or no longer in the
  account are left alone. The threads of the refreshed messages get the
  same treatment: mail_thread.label becomes the union of the thread's
  messages' (refreshed or stored) label sets, minus the account's
  current Gmail labels, plus any hand-assigned thread labels — so the
  /mail thread list's labels stay current between mail_index.py runs. In
  both, only the full form of a nested label is kept: a flat label the
  set also carries nested (b alongside a/b) is dropped.

# Web (app.py)

- /mail -> templates/mail.html: the thread table (mail_thread) — one
  row per conversation. DataTables fetches /api/mail server-side
  (100 rows per page, API cap 1000): sender, subject, date (last
  activity). A thread with more than one message appends its message
  count as a gray number after the sender; the subject cell renders the
  thread's label chips ("important" as a blue chevron), then the subject
  ('(no subject)' when blank). Clicking a row opens /mail/threads/<id>. Ordered by last
  activity, newest first.
  - The page's own search box (the stock DataTables one is hidden)
    posts search[value]; mail_search.where_for parses it:
    label:NAME tokens are exact label filters (labels with spaces are
    double-quoted, label:"new pt form") served from the GIN index
    (`label @> ARRAY[...]`); before:/after:YYYY/M/D tokens bound the
    thread's date to the start of that day in America/Los_Angeles
    (before: strict, after: inclusive); everything else is a literal
    substring, case-insensitive, against the thread's subject, sender,
    recipients (the To/Cc headers of its messages, joined in the thread
    row) and labels. The conditions AND together; recordsFiltered differs
    from recordsTotal only while a filter is active.
  - The left sidebar is the account-wide label tree (distinct labels
  from the thread table — labels apply at the thread level — cached
  for the process lifetime, so new labels appear after an app
  restart); since only the full form of a nested label is stored, a
  nested label appears in the tree only in its nested position.
  Entries are in tree order (each label directly followed by the labels
  nested under it, shown by their last segment, indented one level per
  path segment), so a nested label is not interleaved among its
  parent's siblings by plain sorting (landley/landley claim lists under
  landley, not after landley pt).
  Clicking a label adds/removes its label: token in the
  search box and highlights the sidebar entry; on the detail pages the
  same links just navigate to the filtered list.
- /mail/threads/<id> -> templates/mail_thread.html: the thread's
  messages oldest first (messages without a Date header last) — the
  thread view is the only message view (there is no per-message page).
  The thread's labels apply at the thread level: they are shown once,
  as links under the heading (like the sidebar chips), not per message.
  Each message shows its meta line (date/time, sender, size); expanded
  below it are the attachments (name, type, size; the list's order is
  the /mail/<key>/attach/<idx> download route's) and the body (read
  from the maildir file in a worker thread; first text/plain part, else
  text/html, attachments skipped). The subject is not its own line:
  the meta line's hover popup carries it (as plain text) alongside the
  recipient name(s)/address(es) (To, and Cc when present). The expanded
  meta line shows the sender in full (name and address, e.g. "Susanti
  Sutiono <ssmmgo@gmail.com>"); collapsed, the bare display name.
  Clicking the meta line collapses the message to sender, date/time and
  one line of its body (the body with newlines replaced by spaces,
  overflowing with an ellipsis).
- /mail/<key>/attach/<idx> -> downloads the idx-th attachment of a
  maildir message (same order as the thread view's attachment list).
- If the tables have not been built yet the pages say so (run
  mail_index.py).

test_mail.py runs the routes against the real database (Quart test
client; expectations computed from the DB, so it survives re-indexing):

```
python3 test_mail.py
```

# Tables (models.py)

- **mail** — one message. label is TEXT[] with a GIN index (array
  operators); msgid (btree) joins the IMAP label cache; thread (btree)
  joins mail_thread.
- **mail_thread** — one conversation thread. to/cc are the thread's
  recipients (its messages' To/Cc headers joined, exact duplicates
  dropped), so the search box matches an address in any message's
  recipients. label is the thread's
  label set (see above): TEXT[] with a GIN index, so /mail's label
  search and the sidebar tree work on the thread table directly.
- **mail_id_ref** — one row per message-id graph node (see the
  --incremental section above): the node (normalized Message-ID or
  `!key:<maildir key>`) mapped to its thread; the full run's ground
  truth, read by the incremental run and appended to by it.
- **mail_imap_state** / **mail_imap_msg** — the IMAP refresh cache
  (see mail_imap_labels.py).

The production database predates the msgid/thread columns and the
mail_thread table: mail_index.py (via mail_imap_labels.ensure_schema)
adds the columns/indices and creates the missing tables on first run.
