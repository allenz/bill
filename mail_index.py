#!/usr/bin/env python3
"""Build and maintain the mail index: the mail and mail_thread tables the
app.py /mail pages read, and the IMAP label cache. All of the account's
indexing lives in this one file, with two operations:

  python3 mail_index.py                maildir rebuild (the default)
  python3 mail_index.py --incremental  index only the files no previous
                                       run indexed (the routine run after
                                       a getmail sync)
  python3 mail_index.py --labels       refresh Gmail labels from IMAP
      [--full] [--dry-run]             (the --labels operation only)

The maildir rebuild: the mail table is created if missing (create_all is
checkfirst, so the other model tables are left alone), one row per
maildir message is upserted by key, and rows for messages no longer in
the maildir are removed. Idempotent; safe to re-run, and rerun after
each getmail sync to pick up new mail.

--incremental is the routine run after a getmail sync: it parses only
the files no previous run indexed - getmail adds files to new/ and never
removes one, so that is exactly the new mail - and resolves the threads
the new messages join from the mail_id_ref table (one row per message-id
graph node - a message's own Message-ID or its '!key' stand-in, its
In-Reply-To and References targets - mapped to the node's thread; every
full run rebuilds it, and a table an upgrade left empty is backfilled
from the files' headers before the first incremental run). A joined
thread's row is refreshed from its stored row plus the new members; a
message naming no known node starts a new thread. A message that would
merge two existing threads (rare) makes the run fall back to the full
rebuild, which re-ids the absorbed thread's messages; a database with
no full run behind it is started by one.

Each message row carries everything the /mail pages display, extracted
from the message file at index time (parsing all the files per request
was too slow): the subject, sender, To and Cc headers and the parsed
Date; the body (first text/plain part, falling back to text/html,
decoded to text); the HTML body (the first text/html part, decoded, its
cid: references rewritten to the /mail/<key>/cid/<idx> route so the
thread view's sandboxed iframe shows the body's embedded images, the
way Gmail does); and the attachment metadata - name, MIME type and
decoded size, in walk order and with the shared attachment filter
(attachment parts, plus filename-carrying inline parts the body does not
embed by Content-ID; only parts with a decodable payload), the same
walk the /mail/<key>/attach/<idx> download route (app.py) uses, so the
page's attachment list index is the route's idx.
The attachment payloads themselves are not stored: they are the bulk of
the maildir, and the download route reads them from the message files.

Labels: getmail stamps each delivered message with X-getmail-retrieved-
from-mailbox (the Gmail folder it came from) and, for Gmail servers,
X-GMAIL-LABELS (the message's other labels at delivery time). For every
file that carries either header, those labels are unioned into the mail
row's label column (lower-cased) - except a message fetched from a
safety-net folder that adds no label (IGNORED_LABEL_FOLDERS: [Gmail]/All
Mail, which delivers the messages no other mailbox does). The union is
purely additive: label changes on the server after delivery are invisible
in the file, so this removes nothing; --labels refreshes labels
authoritatively from the live account (it also covers files without
those headers). One exception: only the full form of a nested label is
stored - a flat label the set also carries nested ('b' alongside 'a/b')
is dropped, in the message's set and again in the thread's
(collapse_labels).

Threads: the Message-ID, In-Reply-To and References headers of every
message link the account's conversations together; a union-find over the
resulting message-id graph assigns each message a thread id (Mail.thread)
and builds the mail_thread table (one row per conversation: count,
oldest member's subject/sender, the members' To/Cc headers (the
thread's recipients, joined, for the /mail search), most recent date,
and labels, which
apply at the thread level: the union of the thread's messages' labels,
unioned in additively so hand-assigned thread labels survive the
rebuild). Replies that reference messages not in the maildir (sent from
another account) are still graph nodes, so a conversation split across
files stays one thread. A thread's id is its oldest member's Message-ID,
or '!key:<maildir key>' when that message has no Message-ID header, so a
thread that loses its oldest message gets a new id on the next run.

The --labels operation: Gmail reports each message's current label set
over IMAP as the X-GM-LABELS fetch attribute, and X-GM-MSGID (== the
X-GMAIL-MSGID header getmail stamps on the local files) is the stable
message id. Both come back in tiny per-message attribute lines, so even
a full rescan of all ~60k messages in [Gmail]/All Mail is just a few
hundred small queries - no headers, no bodies, nothing marked read. To
avoid re-querying unchanged messages on every run, state is cached in
the database:
  mail_imap_state - per mailbox: UIDVALIDITY, HIGHESTMODSEQ, max UID.
  mail_imap_msg   - per message (X-GM-MSGID): last known label set.
A routine run enables CONDSTORE and asks IMAP only for
  * UID SEARCH MODSEQ <last highestmodseq>  (messages that changed), and
  * UIDs above the last seen max (new messages),
then refreshes just those. A full rescan happens on the first run, with
--full, or when a mailbox's UIDVALIDITY changed (Gmail renumbered UIDs).
Requires IMAP_USER and IMAP_PASS (an app password) in the environment.

The schema migration of the mail tables (the msgid/thread/to/cc/body/
attach columns and their indices, and the mail_id_ref table the
--incremental operation reads) is raw SQL in ensure_schema, so the
production database (which predates them) is migrated by running this
script - create_all alone only makes missing tables.
"""
import email
import imaplib
import mailbox
import os
import re
import shlex
import sys
from datetime import datetime, timezone
from email.policy import default
from email.utils import parsedate_to_datetime

from sqlalchemy import create_engine, text as sa_text
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlmodel import SQLModel

from config import DATABASE_URL
from models import Mail, MailIdRef, MailImapMsg, MailImapState, MailThread

MAILDIR_PATH = "/srv/allen/large/mail"

# A file's thread headers (Message-ID, In-Reply-To, References) sit in
# its head: the head a backfill of the mail_id_ref table reads.
EDGE_HEAD_BYTES = 128 * 1024

# The --labels operation: the live Gmail account, fetched read-only.
IMAP_HOST, IMAP_PORT = "imap.gmail.com", 993
MAILBOX = "[Gmail]/All Mail"  # contains every message in the account
BATCH = 500  # UIDs per FETCH command

RE_MSGID = re.compile(r"X-GM-MSGID (\d+)")
# The X-GM-LABELS list ends where the UID data item starts; Gmail label
# names cannot contain ')' (Gmail restricts the label characters).
RE_LABELS = re.compile(r"X-GM-LABELS \((.*)\) UID \d+", re.S)


def ensure_schema(engine) -> None:
    """Create the missing tables and columns of the mail index. The
    production database predates the added mail columns, so each is
    ALTERed into place with raw SQL (create_all only makes missing
    tables). Idempotent; safe to run from both operations."""
    with engine.begin() as conn:
        conn.execute(sa_text("ALTER TABLE mail ADD COLUMN IF NOT EXISTS msgid TEXT"))
        conn.execute(sa_text("CREATE INDEX IF NOT EXISTS ix_mail_msgid ON mail (msgid)"))
        conn.execute(sa_text("ALTER TABLE mail ADD COLUMN IF NOT EXISTS thread TEXT"))
        conn.execute(sa_text("CREATE INDEX IF NOT EXISTS ix_mail_thread ON mail (thread)"))
        # "to" is a reserved Postgres word: quote it in raw SQL.
        conn.execute(sa_text('ALTER TABLE mail ADD COLUMN IF NOT EXISTS "to" TEXT'))
        conn.execute(sa_text("ALTER TABLE mail ADD COLUMN IF NOT EXISTS cc TEXT"))
        conn.execute(sa_text("ALTER TABLE mail ADD COLUMN IF NOT EXISTS body TEXT"))
        conn.execute(sa_text("ALTER TABLE mail ADD COLUMN IF NOT EXISTS attach JSONB"))
        conn.execute(sa_text("ALTER TABLE mail ADD COLUMN IF NOT EXISTS body_html TEXT"))
        conn.execute(sa_text("ALTER TABLE mail_thread ADD COLUMN IF NOT EXISTS has_attach BOOLEAN NOT NULL DEFAULT FALSE"))
        # The thread's recipients (searched by the /mail page's box, as
        # the messages' To/Cc are); "to" is a reserved Postgres word:
        # quote it in raw SQL.
        conn.execute(sa_text('ALTER TABLE mail_thread ADD COLUMN IF NOT EXISTS "to" TEXT'))
        conn.execute(sa_text("ALTER TABLE mail_thread ADD COLUMN IF NOT EXISTS cc TEXT"))
        conn.execute(sa_text(
            "CREATE TABLE IF NOT EXISTS mail_id_ref "
            "(id TEXT PRIMARY KEY, thread TEXT NOT NULL)"))
        conn.execute(sa_text(
            "CREATE INDEX IF NOT EXISTS ix_mail_id_ref_thread "
            "ON mail_id_ref (thread)"))
    SQLModel.metadata.create_all(engine)


def collapse_labels(labels) -> list[str]:
    """Sorted labels, with only the full form of a nested label kept: a
    flat label that another label in the set already spells out nested
    ('b' alongside 'a/b') is dropped, so a label is stored once, in its
    full form - the label tree then shows it only in its nested
    position. Ancestor labels ('a' alongside 'a/b') are distinct labels
    and stay."""
    tails = {l.rsplit("/", 1)[-1] for l in labels if "/" in l}
    return sorted(l for l in set(labels) if l not in tails)


# --- maildir rebuild (the default operation) ------------------------------


def _folder(mbox: mailbox.Maildir, key: str) -> str:
    """Which subfolder (new/cur/tmp) a message key lives in."""
    sub = mbox._lookup(key)  # full path inside new/, cur/, or tmp/
    parts = os.path.normpath(sub).split(os.sep)
    for folder in ("new", "cur", "tmp"):
        if folder in parts:
            return folder
    return "unknown"


def _msg_date(msg) -> datetime | None:
    """Parsed message Date header as an aware datetime (UTC); None when the
    header is missing or unparseable."""
    raw = msg.get("date")
    if not raw:
        return None
    try:
        dt = parsedate_to_datetime(raw)
    except (TypeError, ValueError):
        return None
    if dt.tzinfo is None:  # a "-0000" offset means "no timezone given"
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


# X-getmail-retrieved-from-mailbox folder name -> label. Special mailboxes
# map to their canonical label; anything else (user labels) is the folder
# name, lower-cased. IGNORED_LABEL_FOLDERS are fetched as a safety net for
# messages no other mailbox delivers ([Gmail]/All Mail holds every message
# in the account) - their name is not a label of the messages delivered
# from them, so fetching from one adds no label.
FOLDER_LABEL = {
    "INBOX": "inbox",
    "[Gmail]/Sent Mail": "sent",
    "[Gmail]/Important": "important",
    "[Gmail]/Spam": "spam",
    "[Gmail]/Trash": "trash",
    "[Gmail]/Drafts": "drafts",
    "[Gmail]/Starred": "starred",
    "[Gmail]/Snoozed": "snoozed",
}
IGNORED_LABEL_FOLDERS = {"[Gmail]/All Mail"}


def folder_label(folder: str) -> str | None:
    """The label a folder fetched from stands for; None for folders that
    add no label (IGNORED_LABEL_FOLDERS)."""
    if folder in IGNORED_LABEL_FOLDERS:
        return None
    return FOLDER_LABEL.get(folder,
                            folder.split("/")[-1].lower().replace("\\", ""))


def _local_labels(msg) -> set[str] | None:
    """Gmail labels recoverable from the file's own getmail headers: the
    folder the message was fetched from (except a safety-net folder that
    adds no label, folder_label) plus X-GMAIL-LABELS (the other labels the
    server reported at delivery time). Empty/None when the file carries
    neither header (pre-getmail mail or non-Gmail sources) - in that case
    the row's label is left alone."""
    labels: set[str] = set()
    folder = msg.get("x-getmail-retrieved-from-mailbox")
    if folder:
        lbl = folder_label(folder)
        if lbl is not None:
            labels.add(lbl)
    raw = msg.get("x-gmail-labels")
    if raw:
        for part in shlex.split(raw):
            labels.add(part.lstrip("\\").strip('"').lower())
    return labels if labels else None


def _norm_msgid(mid):
    """Comparison form of a Message-ID (In-Reply-To and References entries
    use the same form): lower case, whitespace collapsed; None when empty
    — the RFC says message ids compare case-insensitively, so a reply
    written with different casing still matches."""
    if not mid:
        return None
    return " ".join(mid.split()).lower()


# A leading reply/forward prefix ("Re: ", "Fwd: ", "Fw: ", ...), any
# casing; the loop in _strip_re strips them one at a time, so a stack of
# them ("Fwd: Re: Re: hi") comes out as the bare subject.
RE_SUBJECT_PREFIX = re.compile(r"^\s*(?:re|fwd|fw|fwrd)\s*:\s*", re.I)


def _strip_re(subject) -> str | None:
    """The subject with its leading reply/forward prefixes stripped, so a
    thread's subject names the conversation rather than its last hop; None
    for a blank subject."""
    prev = None
    while prev != subject:
        prev = subject
        subject = RE_SUBJECT_PREFIX.sub("", subject, count=1).strip()
    return subject or None


def extract_body(msg) -> str | None:
    """The body the /mail/threads/<id> page shows: the first text/plain
    part (attachment parts skipped), falling back to the first text/html
    part, decoded to text; the literal "[No readable text part found]"
    when a multipart message has no text part at all. The page used to
    compute this from the message file on every request; it is stored in
    mail.body now. None when the message yields no content (or its parse
    failed)."""
    try:
        if msg.is_multipart():
            for part in msg.walk():
                if part.get_content_disposition() == "attachment":
                    continue
                if part.get_content_type() == "text/plain":
                    return str(part.get_content())
            for part in msg.walk():
                if part.get_content_disposition() == "attachment":
                    continue
                if part.get_content_type() == "text/html":
                    return str(part.get_content())
            return "[No readable text part found]"
        return str(msg.get_content())
    except Exception:
        return None


def iter_cid_parts(msg):
    """The message's content-id parts in walk order (the inline parts a
    text/html body can embed by cid: reference - the images Gmail
    uploads when one is pasted into the compose box), skipping parts
    without a decodable payload. The single shared walk of
    extract_html_body's cid: rewrite and app.py's /mail/<key>/cid/<idx>
    route (which imports this function), so a rewritten reference's idx
    is the route's."""
    for part in msg.walk():
        if not (part.get("content-id") or "").strip():
            continue
        if not part.get_payload(decode=True):
            continue
        yield part


def extract_html_body(msg, key: str) -> str | None:
    """The message's HTML body as the /mail/threads/<id> page renders
    it: the first text/html part (attachment parts skipped) decoded to
    text, every cid: reference rewritten to the /mail/<key>/cid/<idx>
    route - the idx of the referenced part in iter_cid_parts' walk
    order (the longest cids are replaced first, so one cid that is a
    prefix of another can't steal its tail) - so the body's embedded
    images load from the maildir the way the attachment downloads do.
    None when the message has no readable text/html part (or its parse
    failed). key is the message's maildir key, which the rewritten
    route's URL carries."""
    for part in msg.walk():
        if part.get_content_disposition() == "attachment":
            continue
        if part.get_content_type() != "text/html":
            continue
        try:
            html = str(part.get_content())
        except Exception:
            return None
        if not html.strip():
            return None
        cids = []
        for i, cpart in enumerate(iter_cid_parts(msg)):
            cid = (cpart.get("content-id") or "").strip()
            if cid[:1] == "<" and cid[-1:] == ">":
                cid = cid[1:-1].strip()
            if cid:
                cids.append((len(cid), cid, i))
        for _, cid, i in sorted(cids, reverse=True):
            html = re.sub(r"cid:\s*<?\s*" + re.escape(cid) + r"\s*>?",
                          f"/mail/{key}/cid/{i}", html, flags=re.I)
        return html
    return None


def _body_embedded_cids(msg) -> str:
    """The message's HTML body parts, decoded, lower-cased and joined:
    the text an inline part's Content-ID is searched in, to decide
    whether the part is embedded in the body (shown there, not an
    attachment). The empty string when the message has no readable HTML
    part (then no inline part is treated as embedded)."""
    out = []
    for part in msg.walk():
        if part.get_content_type() != "text/html":
            continue
        try:
            out.append(str(part.get_content()).lower())
        except Exception:
            pass
    return " ".join(out)


def is_attachment_part(part, body_html: str) -> bool:
    """Whether a message part is a standalone attachment: a part whose
    Content-Disposition is attachment, or an inline part that carries a
    filename (e.g. the photos Yahoo's web client sends as
    Content-Disposition: inline) and that no HTML body part embeds by
    Content-ID - an image the body shows is not a separate attachment.
    body_html is _body_embedded_cids' join; the part's content-id is
    matched in it case-insensitively, angle brackets stripped."""
    disp = part.get_content_disposition()
    if disp == "attachment":
        return True
    if disp != "inline" or not part.get_filename():
        return False
    cid = (part.get("content-id") or "").strip()
    if cid[:1] == "<" and cid[-1:] == ">":
        cid = cid[1:-1].strip()
    if cid and cid.lower() in body_html:
        return False
    return True


def iter_attachment_parts(msg):
    """The message's attachment parts in walk order: is_attachment_part
    per part, skipping parts without a decodable payload (a part whose
    payload does not decode is not downloadable). The single shared
    walk of the mail.attach index and app.py's /mail/<key>/attach/<idx>
    route (which imports this function), so the page's attachment list
    order - and the idx it hands to the route - stay in lockstep."""
    body_html = _body_embedded_cids(msg)
    for part in msg.walk():
        if not is_attachment_part(part, body_html):
            continue
        if not part.get_payload(decode=True):
            continue
        yield part


def attachment_meta(msg) -> list[dict]:
    """The message's attachment metadata, in the shared walk order of
    iter_attachment_parts (the same order the /mail/<key>/attach/<idx>
    download route walks, so the metadata stored in mail.attach lines up
    with the route's idx). One dict per attachment: name (the part's
    filename, or a placeholder), type (MIME) and size (decoded byte
    count - computed once here, at index time, so the page need not
    re-decode every payload per view just to format the sizes)."""
    out: list[dict] = []
    for part in iter_attachment_parts(msg):
        out.append({
            "name": part.get_filename() or f"attachment-{len(out) + 1}",
            "type": part.get_content_type(),
            "size": len(part.get_payload(decode=True)),
        })
    return out


class _UnionFind:
    """Union-find over the thread nodes of the message-id graph: the
    normalized Message-IDs of every message plus the referenced ids of
    messages that are not in the maildir at all (e.g. sent from another
    account), plus a '!key:<maildir key>' stand-in for a message that has
    no Message-ID header. In-Reply-To and References entries name
    messages, not files, which is what glues the local files of one
    conversation together."""

    def __init__(self):
        self.parent = {}

    def add(self, node):
        self.parent.setdefault(node, node)

    def find(self, node) -> str:
        root = node
        while self.parent[root] != root:
            root = self.parent[root]
        while self.parent[node] != root:  # path compression
            self.parent[node], node = root, self.parent[node]
        return root

    def union(self, a, b):
        ra, rb = self.find(a), self.find(b)
        if ra != rb:
            self.parent[ra] = rb


def parse_message(mbox: mailbox.Maildir, key: str):
    """One message's file-derived fields and thread edges, shared by the
    full and the incremental runs: the mail row's columns (minus key,
    folder and indexed, which the callers add), the edges (node, own,
    irto, refs: the message's own Message-ID or its '!key:<key>'
    stand-in, its own id, its In-Reply-To target and its References
    chain - all normalized, None/empty when a header is absent), the
    local label set from the getmail headers, and whether the parse
    failed (all fields None/empty then, as the full run's except branch
    has always produced)."""
    st = os.stat(os.path.join(MAILDIR_PATH, mbox._lookup(key)))
    try:
        msg = email.message_from_bytes(mbox.get_bytes(key), policy=default)
        subject, sender, date = msg.get("subject"), msg.get("from"), _msg_date(msg)
        mid = msg.get("x-gmail-msgid")
        msgid = mid.strip() if mid and mid.strip() else None
        lbls = _local_labels(msg)
        # The thread page's display fields, extracted once per file
        # here instead of per request in the app.
        to_h, cc_h = msg.get("to"), msg.get("cc")
        body = extract_body(msg)
        body_html = extract_html_body(msg, key)
        attach = attachment_meta(msg) or None
        own = _norm_msgid(msg.get("message-id"))
        irto = _norm_msgid(msg.get("in-reply-to"))
        refs = [_norm_msgid(r) for r in (msg.get("references") or "").split()]
        refs = [r for r in refs if r]
        error = False
    except Exception:
        (subject, sender, date, msgid, lbls,
         to_h, cc_h, body, body_html, attach,
         own, irto, refs) = (None,) * 11 + (None, None, [])
        error = True
    node = own or f"!key:{key}"
    return ({
        "subject": subject,
        "sender": sender,
        "date": date,
        "msgid": msgid,
        "size": st.st_size,
        "mtime": st.st_mtime,
        "to": to_h,
        "cc": cc_h,
        "body": body,
        "body_html": body_html,
        "attach": attach,
    }, (node, own, irto, refs), lbls, error)


def index_maildir() -> None:
    """The default operation: rebuild the mail and mail_thread tables
    from the maildir at MAILDIR_PATH (see the module docstring)."""
    if not os.path.isdir(MAILDIR_PATH):
        raise SystemExit(f"maildir not found: {MAILDIR_PATH}")
    mbox = mailbox.Maildir(MAILDIR_PATH, factory=None, create=False)

    now = datetime.now(timezone.utc)
    rows, labels, edges, seen, n_errors = [], {}, {}, set(), 0
    uf = _UnionFind()
    keys = list(mbox.keys())
    for key in keys:
        # The thread's edges: the message's own Message-ID, its
        # In-Reply-To target and its References chain (the list is
        # cumulative, so it is a chain, and its ids are unioned with
        # the message's as well).
        row, (node, own, irto, refs), lbls, error = parse_message(mbox, key)
        if error:
            n_errors += 1
        # A message joins the thread of whatever it replies to and of the
        # whole References chain; ids naming messages not in the maildir
        # (sent from another account) are still nodes.
        uf.add(node)
        for r in refs:
            uf.add(r)
            uf.union(node, r)
        if irto:
            uf.add(irto)
            uf.union(node, irto)
        edges[key] = (node, own, irto, refs)
        if lbls:
            labels[key] = lbls
        seen.add(key)
        row.update({"key": key, "folder": _folder(mbox, key), "indexed": now})
        rows.append(row)

    # Threads: one per connected component of the graph above. The thread
    # id is the component's oldest member's Message-ID (or the '!key:<key>'
    # stand-in when that message has none), so a reply landing in the
    # maildir leaves existing thread ids alone; a thread whose oldest
    # message is deleted gets a new id (its old rows are stale below).
    thread_rows: dict[str, dict] = {}  # thread id -> mail_thread row
    thread_members: dict[str, list[str]] = {}  # thread id -> member keys
    info_of = {key: row for key, row in zip(keys, rows)}
    components: dict[str, list[str]] = {}
    for key in keys:
        components.setdefault(uf.find(edges[key][0]), []).append(key)
    for members in components.values():
        # Oldest member: earliest Date (messages without one go last, so a
        # reply with a broken Date header can't steal the thread id), key
        # breaking ties.
        def oldest(k):
            d = info_of[k]["date"]
            return (d is None, d.timestamp() if d else 0.0, k)
        root = min(members, key=oldest)
        tid = edges[root][1] or f"!key:{root}"
        thread_members[tid] = members
        # The thread's subject and sender come from its oldest member that
        # has one (the subject with its Re:/Fwd: stack stripped); date is
        # the thread's most recent message's date — its last activity,
        # which /mail orders newest-first.
        firsts = sorted(members, key=oldest)
        subject = _strip_re(next((info_of[k]["subject"] for k in firsts
                                  if info_of[k]["subject"]), None))
        sender = next((info_of[k]["sender"] for k in firsts
                       if info_of[k]["sender"]), None)
        dates = [info_of[k]["date"] for k in members if info_of[k]["date"]]
        # The /mail page's paperclip column: true when any message of the
        # thread has attachments.
        has_attach = any(info_of[k]["attach"] for k in members)
        # The thread's recipients for the /mail search: the members' To
        # and Cc headers (each as delivered), joined with "; ", exact
        # duplicates dropped.
        tos = [info_of[k]["to"] for k in members if info_of[k]["to"]]
        ccs = [info_of[k]["cc"] for k in members if info_of[k]["cc"]]
        thread_rows[tid] = {
            "id": tid,
            "count": len(members),
            "subject": subject,
            "sender": sender,
            "to": "; ".join(dict.fromkeys(tos)) or None,
            "cc": "; ".join(dict.fromkeys(ccs)) or None,
            "date": max(dates) if dates else None,
            "has_attach": has_attach,
            "indexed": now,
        }
        # The mail row's thread column (the upsert's set_ covers it, since
        # it refreshes every file-derived column except key and label).
        for k in members:
            info_of[k]["thread"] = tid

    engine = create_engine(DATABASE_URL)
    # Migrate the schema (raw SQL in ensure_schema), then create any
    # missing tables on a fresh database (checkfirst leaves the other
    # model tables alone).
    ensure_schema(engine)
    SQLModel.metadata.create_all(engine)
    with engine.begin() as conn:
        ins = pg_insert(Mail).values(rows)
        ins = ins.on_conflict_do_update(
            index_elements=["key"],
            # The upsert refreshes every file-derived column except key
            # and label; label is maintained separately below (unioned
            # with any hand-assigned values, full label nested form taking
            # precedence), and msgid joins the IMAP label cache (the
            # --labels operation).
            set_={c.name: getattr(ins.excluded, c.name)
                  for c in Mail.__table__.columns if c.name not in ("key", "label")},
        )
        conn.execute(ins)
        # Drop rows for messages that left the maildir.
        n_deleted = 0
        for key in conn.execute(sa_text("SELECT key FROM mail")).scalars():
            if key not in seen:
                conn.execute(sa_text("DELETE FROM mail WHERE key = :key"), {"key": key})
                n_deleted += 1

        # Maintain labels from the getmail headers for files that carry
        # them. Additive (union): labels the server gains or loses after
        # delivery are not visible in the file, so removals are left to
        # the --labels operation, which refreshes from the live account -
        # except that only the full form of a nested label is kept ('b'
        # alongside 'a/b' drops the flat label).
        n_labeled = 0
        stored = {r.key: (r.label or [])
                  for r in conn.execute(
                      sa_text("SELECT key, label FROM mail")).all()}
        updates = []
        for key, lbls in labels.items():
            if key not in stored:
                continue
            new = collapse_labels(set(stored[key]) | lbls)
            if new != sorted(stored[key]):
                updates.append((new, key))
        for i in range(0, len(updates), 1000):
            chunk = updates[i:i + 1000]
            vals = ", ".join(f"(:k{j}, :l{j})" for j in range(len(chunk)))
            params = {}
            for j, (new, key) in enumerate(chunk):
                params[f"k{j}"] = key
                params[f"l{j}"] = new
            conn.execute(sa_text(
                f"UPDATE mail SET label = v.label"
                f" FROM (VALUES {vals}) AS v(key, label)"
                f" WHERE mail.key = v.key"), params)
        n_labeled = len(updates)
        # Every key's final label set: the stored one, or this run's union
        # when it changed. Feeds the thread label unions below.
        final_labels = {k: (v or []) for k, v in stored.items()}
        for new, key in updates:
            final_labels[key] = new

        # Refresh the thread table: one row per thread of the maildir, as
        # computed above, and drop the threads that no longer exist. label
        # is maintained separately below (unioned with any hand-assigned
        # values), as mail.label is: the upsert refreshes every other
        # column.
        n_threads_deleted = 0
        if thread_rows:
            tins = pg_insert(MailThread).values(list(thread_rows.values()))
            tins = tins.on_conflict_do_update(
                index_elements=["id"],
                set_={c.name: getattr(tins.excluded, c.name)
                      for c in MailThread.__table__.columns
                      if c.name not in ("id", "label")},
            )
            conn.execute(tins)
        for tid in conn.execute(sa_text("SELECT id FROM mail_thread")).scalars():
            if tid not in thread_rows:
                conn.execute(sa_text("DELETE FROM mail_thread WHERE id = :id"), {"id": tid})
                n_threads_deleted += 1

        # Maintain thread labels: labels apply at the thread level, so the
        # thread's set is the union of its messages' final label sets, plus
        # any hand-assigned thread labels - unioned in additively (as
        # mail.label is, so hand-assigned values survive the rebuild and
        # stale Gmail labels are left to the --labels operation, which
        # refreshes the threads too), with only the full form of a nested
        # label kept.
        n_thread_labeled = 0
        stored_thread = {r.id: (r.label or [])
                         for r in conn.execute(
                             sa_text("SELECT id, label FROM mail_thread")).all()}
        tupdates = []
        for tid, members in thread_members.items():
            if tid not in stored_thread:
                continue
            derived = {lbl for k in members for lbl in final_labels.get(k, [])}
            new = collapse_labels(set(stored_thread[tid]) | derived)
            if new != sorted(stored_thread[tid]):
                tupdates.append((new, tid))
        for i in range(0, len(tupdates), 1000):
            chunk = tupdates[i:i + 1000]
            vals = ", ".join(f"(:k{j}, :l{j})" for j in range(len(chunk)))
            params = {}
            for j, (new, tid) in enumerate(chunk):
                params[f"k{j}"] = tid
                params[f"l{j}"] = new
            conn.execute(sa_text(
                f"UPDATE mail_thread SET label = v.label"
                f" FROM (VALUES {vals}) AS v(id, label)"
                f" WHERE mail_thread.id = v.id"), params)
        n_thread_labeled = len(tupdates)

        # Rebuild the message-id node -> thread map (mail_id_ref) the
        # --incremental operation reads: one row per node of the graph
        # above (a message's own Message-ID or its '!key' stand-in, its
        # In-Reply-To target, its References chain - ids naming messages
        # not in the maildir included, as in the union-find), mapped to
        # the node's thread. The full run is the map's ground truth:
        # TRUNCATE then re-add it, dropping the nodes of files that
        # since left the maildir.
        ref_rows = []
        have = set()
        for key in keys:
            node, _own, irto, refs = edges[key]
            tid = info_of[key]["thread"]
            for r in (node, irto, *refs):
                if r and r not in have:
                    have.add(r)
                    ref_rows.append({"id": r, "thread": tid})
        conn.execute(sa_text("TRUNCATE mail_id_ref"))
        if ref_rows:
            conn.execute(MailIdRef.__table__.insert(), ref_rows)
    print(f"indexed {len(rows)} messages from {MAILDIR_PATH} "
          f"({n_errors} unparseable, {len(thread_rows)} threads, "
          f"{n_deleted} stale rows removed, "
          f"{n_labeled} labels updated, "
          f"{n_thread_labeled} thread labels updated, "
          f"{n_threads_deleted} stale threads removed, "
          f"{len(ref_rows)} id refs)")


# --- Incremental index (the --incremental operation) ---------------------


def _build_id_refs(conn, mbox, keys) -> None:
    """The one-time backfill of mail_id_ref (a full run rebuilds it from
    the whole graph instead): each file's thread headers (Message-ID,
    In-Reply-To, References - they sit in the file's head, like the
    SkipKnown filter reads them) mapped to the file's stored thread, so
    this run's lookups - and every later one - need no file re-reading.
    A file whose headers run past the head, or whose parse fails, simply
    misses the map: a new message referencing it starts a duplicate
    thread, and the next full run repairs it (the same divergence the
    full run itself has for such files)."""
    threads = {r.key: r.thread for r in conn.execute(
        sa_text("SELECT key, thread FROM mail WHERE thread IS NOT NULL")).all()}
    ref_rows, have = [], set()
    for key in keys:
        tid = threads.get(key)
        if not tid:
            continue
        try:
            with open(os.path.join(MAILDIR_PATH, mbox._lookup(key)), "rb") as fh:
                head = fh.read(EDGE_HEAD_BYTES)
        except OSError:
            continue
        try:
            msg = email.message_from_bytes(head, policy=default)
            own = _norm_msgid(msg.get("message-id"))
            irto = _norm_msgid(msg.get("in-reply-to"))
            refs = [_norm_msgid(r) for r in (msg.get("references") or "").split()]
            refs = [r for r in refs if r]
        except Exception:
            continue
        for r in (own or f"!key:{key}", irto, *refs):
            if r and r not in have:
                have.add(r)
                ref_rows.append({"id": r, "thread": tid})
    if ref_rows:
        conn.execute(MailIdRef.__table__.insert(), ref_rows)


def index_maildir_incremental() -> None:
    """The --incremental operation: index the files no previous run
    indexed and touch nothing else (see the module docstring)."""
    if not os.path.isdir(MAILDIR_PATH):
        raise SystemExit(f"maildir not found: {MAILDIR_PATH}")
    mbox = mailbox.Maildir(MAILDIR_PATH, factory=None, create=False)
    now = datetime.now(timezone.utc)
    engine = create_engine(DATABASE_URL)
    ensure_schema(engine)
    SQLModel.metadata.create_all(engine)
    n_stale = 0
    bridge = False
    with engine.begin() as conn:
        keys = list(mbox.keys())
        seen = set(keys)
        stored_keys = set(conn.execute(sa_text("SELECT key FROM mail")).scalars())
        n_stale = len(stored_keys - seen)
        new_keys = sorted(seen - stored_keys)
        # An empty mail table: nothing to join into - a full run is the
        # way in. Otherwise an empty map (a fresh table an upgrade left
        # behind) is backfilled from the files' headers.
        if not stored_keys:
            print("incremental: the mail table is empty; run a full "
                  "rebuild (python3 mail_index.py) to start it")
            raise SystemExit(1)
        if not conn.execute(sa_text("SELECT count(*) FROM mail_id_ref")).scalar():
            _build_id_refs(conn, mbox, keys)
        # Rows for files that left the maildir (getmail never deletes;
        # a manual file removal), and a thread that loses its last
        # member, with the thread's nodes out of the id map (a new
        # message naming them starts a new thread, as a full run would
        # make it - the nodes' messages are gone). A thread that keeps
        # some of its members keeps its stored row until the next full
        # run recomputes it.
        if n_stale:
            stale_keys = sorted(stored_keys - seen)
            for i in range(0, len(stale_keys), 1000):
                chunk = stale_keys[i:i + 1000]
                vals = ", ".join(f":k{j}" for j in range(len(chunk)))
                params = {f"k{j}": k for j, k in enumerate(chunk)}
                conn.execute(sa_text(
                    f"DELETE FROM mail WHERE key IN ({vals})"), params)
            live = ("(SELECT DISTINCT thread FROM mail "
                    "WHERE thread IS NOT NULL)")
            conn.execute(sa_text(
                f"DELETE FROM mail_thread WHERE id NOT IN {live}"))
            conn.execute(sa_text(
                f"DELETE FROM mail_id_ref WHERE thread NOT IN {live}"))
        if not new_keys:
            if n_stale:
                print(f"incremental: {n_stale} stale rows removed, "
                      f"nothing new (a thread that kept some of its "
                      f"members is stale until a full run)")
            else:
                print(f"incremental: nothing new in {MAILDIR_PATH} "
                      f"({len(seen)} files, all indexed)")
            return
        # The new files' rows, the full run's extraction - this run
        # never reads an indexed file.
        rows, edges, labels, n_errors = [], {}, {}, 0
        for key in new_keys:
            row, edge, lbls, error = parse_message(mbox, key)
            if error:
                n_errors += 1
            edges[key] = edge
            if lbls:
                labels[key] = lbls
            row.update({"key": key, "folder": _folder(mbox, key),
                        "indexed": now})
            rows.append(row)
        row_of = {r["key"]: r for r in rows}

        def oldest(k):
            d = row_of[k]["date"]
            return (d is None, d.timestamp() if d else 0.0, k)

        # The existing threads the new messages' nodes name.
        rids_of = {}
        ids = set()
        for key in new_keys:
            node, _own, irto, refs = edges[key]
            rids = [r for r in (node, irto, *refs) if r]
            rids_of[key] = rids
            ids.update(rids)
        existing = {}
        if ids:
            existing = {r.id: r.thread for r in conn.execute(
                sa_text("SELECT id, thread FROM mail_id_ref "
                        "WHERE id = ANY(:ids)"),
                {"ids": sorted(ids)}).all()}
        # The new messages' components: union-find over their nodes, with
        # every existing thread a node names pre-merged into the run -
        # two new messages that share a node (a message id only they
        # reference) are one thread, as a full run would make them.
        uf = _UnionFind()
        for key in new_keys:
            node = edges[key][0]
            uf.add(node)
            for r in rids_of[key]:
                if r in existing:
                    uf.add(existing[r])
                    uf.union(node, existing[r])
        comps_members: dict[str, list[str]] = {}
        for key in new_keys:
            comps_members.setdefault(uf.find(edges[key][0]), []).append(key)
        comps, key_comp = [], {}
        for members in comps_members.values():
            # The component's existing threads (by id, not by the node
            # ids that name them: several of a thread's nodes all map to
            # the same thread, and only two or more distinct threads is
            # a bridge).
            threads = {existing[r] for key in members
                       for r in rids_of[key] if r in existing}
            if len(threads) > 1:
                # A merge of existing threads would re-id the absorbed
                # thread's messages: the full run recomputes the graph
                # and the map; this run has written nothing yet, so the
                # with block below rolls back a no-op.
                bridge = True
                break
            ckey = next(iter(threads)) if threads else None
            comps.append({"ckey": ckey, "members": members})
            for key in members:
                key_comp[key] = ckey
        if not bridge:
            # Each component's thread id: the joined thread's own, or
            # the full run's rule for a new one - its oldest member's
            # Message-ID, or the member's '!key' stand-in (a new id: an
            # existing one would have been in the map, hence in the
            # component's existing threads).
            tid_of = {}
            for comp in comps:
                if comp["ckey"] is not None:
                    tid_of[comp["ckey"]] = comp["ckey"]
                else:
                    root = min(comp["members"], key=oldest)
                    tid_of[comp["ckey"]] = edges[root][1] or f"!key:{root}"
            for key, ckey in key_comp.items():
                row_of[key]["thread"] = tid_of[ckey]
            # The new messages' rows (a pure insert: the keys are new;
            # the upsert keeps the shape of the full run's, so a
            # re-delivered file refreshes its row instead of failing).
            ins = pg_insert(Mail).values(list(row_of.values()))
            ins = ins.on_conflict_do_update(
                index_elements=["key"],
                set_={c.name: getattr(ins.excluded, c.name)
                      for c in Mail.__table__.columns
                      if c.name not in ("key", "label")},
            )
            conn.execute(ins)
            # The new threads' rows; the joined threads' rows are
            # refreshed from the stored row plus the new members (the
            # stored fields are the full run's computation over the
            # members it already knew).
            n_new = n_joined = 0
            new_thread_labels: dict[str, list[str]] = {}
            for comp in comps:
                members = sorted(comp["members"])
                tid = tid_of[comp["ckey"]]
                if comp["ckey"] is None:
                    firsts = sorted(members, key=oldest)
                    subject = _strip_re(next(
                        (row_of[k]["subject"] for k in firsts
                         if row_of[k]["subject"]), None))
                    sender = next((row_of[k]["sender"] for k in firsts
                                   if row_of[k]["sender"]), None)
                    dates = [row_of[k]["date"] for k in members
                             if row_of[k]["date"]]
                    has_attach = any(row_of[k]["attach"] for k in members)
                    tos = [row_of[k]["to"] for k in members
                           if row_of[k]["to"]]
                    ccs = [row_of[k]["cc"] for k in members
                           if row_of[k]["cc"]]
                    conn.execute(pg_insert(MailThread).values([{
                        "id": tid,
                        "count": len(members),
                        "subject": subject,
                        "sender": sender,
                        "to": "; ".join(dict.fromkeys(tos)) or None,
                        "cc": "; ".join(dict.fromkeys(ccs)) or None,
                        "date": max(dates) if dates else None,
                        "has_attach": has_attach,
                        "indexed": now,
                    }]))
                    derived = {lbl for k in members
                               for lbl in labels.get(k, ())}
                    if derived:
                        new_thread_labels[tid] = collapse_labels(derived)
                    n_new += 1
                else:
                    stored = conn.execute(sa_text(
                        'SELECT count, subject, sender, "to", cc, date, '
                        "has_attach, label FROM mail_thread "
                        "WHERE id = :id"), {"id": tid}).one()
                    dates = [d for d in ([stored.date]
                              + [row_of[k]["date"] for k in members
                                 if row_of[k]["date"]]) if d]
                    tos = [stored.to] if stored.to else []
                    tos += [row_of[k]["to"] for k in members
                            if row_of[k]["to"]]
                    ccs = [stored.cc] if stored.cc else []
                    ccs += [row_of[k]["cc"] for k in members
                            if row_of[k]["cc"]]
                    has_attach = stored.has_attach or any(
                        row_of[k]["attach"] for k in members)
                    # subject and sender: the stored ones, or the new
                    # members' when the thread had none (the full run's
                    # oldest-first pick over the members it already had
                    # yielded none).
                    subject, sender = stored.subject, stored.sender
                    if subject is None or sender is None:
                        firsts = sorted(members, key=oldest)
                        if subject is None:
                            subject = _strip_re(next(
                                (row_of[k]["subject"] for k in firsts
                                 if row_of[k]["subject"]), None))
                        if sender is None:
                            sender = next(
                                (row_of[k]["sender"] for k in firsts
                                 if row_of[k]["sender"]), None)
                    conn.execute(sa_text(
                        "UPDATE mail_thread SET count = :count, "
                        "subject = :subject, sender = :sender, "
                        '"to" = :to, cc = :cc, date = :date, '
                        "has_attach = :has_attach, label = :label, "
                        "indexed = :indexed WHERE id = :id"), {
                            "count": stored.count + len(members),
                            "subject": subject,
                            "sender": sender,
                            "to": "; ".join(dict.fromkeys(tos)) or None,
                            "cc": "; ".join(dict.fromkeys(ccs)) or None,
                            "date": max(dates) if dates else None,
                            "has_attach": has_attach,
                            "label": collapse_labels(
                                set(stored.label or [])
                                | {lbl for k in members
                                   for lbl in labels.get(k, ())})
                                or None,
                            "indexed": now,
                            "id": tid,
                        })
                    n_joined += 1
            # The new messages' labels from their getmail headers (the
            # full run's additive union over the rows' empty stored
            # sets).
            for key, lbls in labels.items():
                conn.execute(sa_text("UPDATE mail SET label = :l "
                                     "WHERE key = :k"),
                             {"l": collapse_labels(lbls), "k": key})
            for tid, lbls in new_thread_labels.items():
                conn.execute(sa_text("UPDATE mail_thread SET label = :l "
                                     "WHERE id = :id"),
                             {"l": lbls, "id": tid})
            # The new messages' nodes in the map. A node the table
            # already holds maps to this same thread (a node mapping to
            # another thread would be the bridge case above), so a
            # do-nothing upsert.
            ref_rows, have = [], set()
            for key in new_keys:
                node, _own, irto, refs = edges[key]
                tid = tid_of[key_comp[key]]
                for r in (node, irto, *refs):
                    if r and r not in have:
                        have.add(r)
                        ref_rows.append({"id": r, "thread": tid})
            if ref_rows:
                ins = pg_insert(MailIdRef).values(ref_rows)
                conn.execute(ins.on_conflict_do_nothing(
                    index_elements=["id"]))
    if bridge:
        print("incremental: a new message joins more than one existing "
              "thread; running a full rebuild instead")
        index_maildir()
    else:
        print(f"incremental: {len(new_keys)} new messages "
              f"({n_errors} unparseable), {n_joined} threads joined, "
              f"{n_new} new threads, {len(ref_rows)} id refs added, "
              f"{n_stale} stale rows removed")
        if n_stale:
            print("note: a thread that kept some of its members keeps "
                  "its stored row until the next full run")


# --- IMAP label refresh (the --labels operation) --------------------------


def parse_attr_line(line: str) -> tuple[str, list[str]] | None:
    """One FETCH response line:
    '59304 (X-GM-MSGID 188... X-GM-LABELS ("\\Sent") UID 246500 MODSEQ (...))'
    -> (msgid, [label, ...])"""
    m = RE_MSGID.search(line)
    if not m:
        return None
    lm = RE_LABELS.search(line)
    labels: list[str] = []
    if lm and lm.group(1).strip():
        for part in shlex.split(lm.group(1).strip()):
            labels.append(part.strip('"').lstrip("\\").lower())
    return m.group(1), sorted(set(labels))


def uid_set(uids: list[int]) -> str:
    """Compact sorted UIDs into an IMAP sequence set: '1,5,9-12,20'."""
    parts, run_start, prev = [], None, None
    for uid in uids:
        if prev is not None and uid == prev + 1:
            prev = uid
            continue
        if run_start is not None:
            parts.append(f"{run_start}" if run_start == prev
                         else f"{run_start}:{prev}")
        run_start, prev = uid, uid
    if run_start is not None:
        parts.append(f"{run_start}" if run_start == prev
                     else f"{run_start}:{prev}")
    return ",".join(parts)


def parse_uids(data) -> list[int]:
    """UID list from a SEARCH response; Gmail may annotate it,
    e.g. b'12 34 (MODSEQ 5)' - keep the numeric tokens only."""
    if not (data and data[0]):
        return []
    return [int(t) for t in data[0].split() if t.isdigit()]


def fetch_labels(imap, uids: list[int]) -> dict[str, list[str]]:
    """X-GM-MSGID -> current label set. Attribute fetch only: per-message
    one-line responses, no headers or bodies, nothing marked read."""
    out: dict[str, list[str]] = {}
    for i in range(0, len(uids), BATCH):
        chunk = uids[i:i + BATCH]
        typ, data = imap.uid(
            "fetch", uid_set(chunk), "(X-GM-MSGID X-GM-LABELS)")
        if typ != "OK":
            raise SystemExit(f"UID FETCH failed ({data})")
        for item in data:
            if not isinstance(item, (bytes, bytearray)):
                continue
            parsed = parse_attr_line(bytes(item).decode("utf-8", "replace"))
            if parsed:
                out[parsed[0]] = parsed[1]
    return out


def label_map_with_cache(conn, fresh: dict[str, list[str]],
                         rebuild: bool = False) -> dict[str, list[str]]:
    """Current label set of every message in the account: the cached sets
    plus this run's refreshes (which win). With a full rebuild the cache
    is stale (UIDs renumbered / first run), so only the refresh counts."""
    labelmap: dict[str, list[str]] = {}
    if not rebuild:
        for msgid, labels in conn.execute(
                sa_text("SELECT msgid, labels FROM mail_imap_msg")).all():
            labelmap[msgid] = list(labels or [])
    labelmap.update(fresh)
    return labelmap


def refresh_labels(dry: bool = False, full: bool = False) -> None:
    """The --labels operation: refresh the messages' Gmail labels from the
    live account (see the module docstring). dry: report what would
    change without writing; full: rescan every message."""
    user = os.environ.get("IMAP_USER")
    pw = os.environ.get("IMAP_PASS")
    if not user or not pw:
        raise SystemExit("set IMAP_USER and IMAP_PASS (app password)")

    engine = create_engine(DATABASE_URL)
    ensure_schema(engine)

    imap = imaplib.IMAP4_SSL(IMAP_HOST, IMAP_PORT)
    imap.login(user, pw)
    # imaplib.enable() consults a stale capability cache; send raw ENABLE.
    imap._simple_command("ENABLE", "CONDSTORE")
    typ, data = imap.select(f'"{MAILBOX}"', readonly=True)
    if typ != "OK":
        raise SystemExit(f"select {MAILBOX} failed: {data}")
    ur = imap.untagged_responses
    uidvalidity = int(ur["UIDVALIDITY"][0])
    highestmodseq = int(ur["HIGHESTMODSEQ"][0])

    state = None
    if not dry:
        with engine.connect() as conn:
            state = conn.execute(
                sa_text("SELECT mailbox, uidvalidity, highestmodseq, max_uid "
                        "FROM mail_imap_state WHERE mailbox = :m"),
                {"m": MAILBOX}).first()

    rebuild = full or state is None or state.uidvalidity != uidvalidity
    if rebuild:
        typ, data = imap.uid("search", None, "ALL")
        uids = parse_uids(data)
        uids.sort()
        mode = "full rescan" + ("" if full else " (first run or UIDVALIDITY change)")
    else:
        # Incremental: only messages changed (MODSEQ) or new (UID) since
        # the last run. Both searches run server-side; no message data.
        # (A sequence-set-only search is rejected/mis-parsed by Gmail with
        # CONDSTORE enabled, so new UIDs come from SEARCH ALL + filter.)
        typ, data = imap.uid("search", None, f"MODSEQ {state.highestmodseq}")
        changed = parse_uids(data)
        typ, data = imap.uid("search", None, "ALL")
        new = [u for u in parse_uids(data) if u > state.max_uid]
        uids = sorted(set(changed) | set(new))
        mode = f"incremental ({len(changed)} changed, {len(new)} new)"
    print(f"{mode}: {len(uids)} messages to refresh")

    fresh = fetch_labels(imap, uids) if uids else {}
    imap.logout()

    now = datetime.now(timezone.utc)
    if dry:
        # No writes: overlay the refresh on the cached sets and report.
        with engine.connect() as conn:
            labelmap = label_map_with_cache(conn, fresh, rebuild)
            updates = diff_label_rows(conn, labelmap)
        for new, key in updates[:10]:
            print(f"  {key}: {new}")
        print(f"dry-run: {len(updates)} rows would change")
        return

    with engine.begin() as conn:
        if rebuild:
            # UID renumbering (or first run): the cached per-message sets
            # are stale, rebuild from this full rescan.
            conn.execute(sa_text("DELETE FROM mail_imap_msg"))
        if uids:
            ins = pg_insert(MailImapMsg).values(
                [{"msgid": m, "labels": l, "updated": now}
                 for m, l in fresh.items()])
            ins = ins.on_conflict_do_update(
                index_elements=["msgid"],
                set_={"labels": ins.excluded.labels,
                      "updated": ins.excluded.updated})
            conn.execute(ins)
        ins = pg_insert(MailImapState).values({
            "mailbox": MAILBOX,
            "uidvalidity": uidvalidity,
            "highestmodseq": highestmodseq,
            "max_uid": max(uids) if uids else state.max_uid,
            "checked": now,
        })
        ins = ins.on_conflict_do_update(
            index_elements=["mailbox"],
            set_={"uidvalidity": ins.excluded.uidvalidity,
                  "highestmodseq": ins.excluded.highestmodseq,
                  "max_uid": ins.excluded.max_uid,
                  "checked": ins.excluded.checked})
        conn.execute(ins)
        labelmap = label_map_with_cache(conn, fresh, rebuild)
        updates = diff_label_rows(conn, labelmap)
        for i in range(0, len(updates), 1000):
            chunk = updates[i:i + 1000]
            vals = ", ".join(f"(:k{j}, :l{j})" for j in range(len(chunk)))
            params = {}
            for j, (new, key) in enumerate(chunk):
                params[f"k{j}"] = key
                params[f"l{j}"] = new
            conn.execute(sa_text(
                f"UPDATE mail SET label = v.label"
                f" FROM (VALUES {vals}) AS v(key, label)"
                f" WHERE mail.key = v.key"), params)
        # The threads of the refreshed messages pick up the new labels
        # (labels apply at the thread level; see diff_thread_label_rows).
        tupdates = diff_thread_label_rows(
            conn, labelmap, {key: new for new, key in updates})
        for i in range(0, len(tupdates), 1000):
            chunk = tupdates[i:i + 1000]
            vals = ", ".join(f"(:k{j}, :l{j})" for j in range(len(chunk)))
            params = {}
            for j, (new, tid) in enumerate(chunk):
                params[f"k{j}"] = tid
                params[f"l{j}"] = new
            conn.execute(sa_text(
                f"UPDATE mail_thread SET label = v.label"
                f" FROM (VALUES {vals}) AS v(id, label)"
                f" WHERE mail_thread.id = v.id"), params)
    print(f"updated {len(updates)} rows and {len(tupdates)} threads "
          f"({len(fresh)} messages refreshed this run)")


def diff_label_rows(conn, labelmap: dict[str, list[str]]) -> list:
    """(new_label, key) for every indexed message whose label should
    change: IMAP-derived labels (anything that is also a current Gmail
    label of the account) are replaced by the message's current set;
    hand-assigned labels are kept; then only the full form of a nested
    label is kept (collapse_labels). Rows whose message is no longer in
    the account (or has no msgid) are left alone."""
    vocab = set()
    for labels in labelmap.values():
        vocab.update(labels)
    updates = []
    rows = conn.execute(sa_text(
        "SELECT key, msgid, label FROM mail WHERE msgid IS NOT NULL")).all()
    for key, msgid, label in rows:
        if msgid not in labelmap:
            continue  # deleted from the account or never seen by IMAP
        hand = [l for l in (label or []) if l.lower() not in vocab]
        new = collapse_labels(set(hand) | set(labelmap[msgid]))
        if new != sorted(label or []):
            updates.append((new, key))
    return updates


def diff_thread_label_rows(conn, labelmap: dict[str, list[str]],
                           final_of: dict[str, list[str]]) -> list:
    """(new_label, thread_id) for every thread of a just-refreshed message
    whose label should change: the union of the thread's messages' label
    sets (final_of for the refreshed ones, their stored labels for the
    rest), with the same merge as diff_label_rows - the account's current
    Gmail labels (vocab) are IMAP-derived and replaced, anything else is
    kept as a hand-assigned thread label, and only the full form of a
    nested label is kept. Threads whose messages were all
    left alone keep their stored labels."""
    if not final_of:
        return []
    vocab = set()
    for labels in labelmap.values():
        vocab.update(labels)
    threads = {r.thread for r in conn.execute(sa_text(
        "SELECT DISTINCT thread FROM mail "
        "WHERE thread IS NOT NULL AND key = ANY(:keys)"),
        {"keys": list(final_of)}).all()}
    if not threads:
        return []
    members: dict[str, dict[str, list[str]]] = {}
    stored: dict[str, list[str]] = {}
    for tid, key, label in conn.execute(sa_text(
            "SELECT thread, key, label FROM mail "
            "WHERE thread = ANY(:threads)"), {"threads": list(threads)}).all():
        members.setdefault(tid, {})[key] = label or []
    for tid, label in conn.execute(sa_text(
            "SELECT id, label FROM mail_thread "
            "WHERE id = ANY(:threads)"), {"threads": list(threads)}).all():
        stored[tid] = label or []
    for tid, m in members.items():
        for key, new in final_of.items():
            if key in m:
                m[key] = new
    updates = []
    for tid, m in members.items():
        union = set()
        for labels in m.values():
            union.update(labels)
        hand = [l for l in stored.get(tid, []) if l.lower() not in vocab]
        new = collapse_labels(set(hand) | union)
        if new != sorted(stored.get(tid, [])):
            updates.append((new, tid))
    return updates


def main() -> None:
    args = sys.argv[1:]
    if "--labels" in args:
        refresh_labels(dry="--dry-run" in args, full="--full" in args)
    elif "--incremental" in args:
        index_maildir_incremental()
    else:
        index_maildir()


if __name__ == "__main__":
    main()
