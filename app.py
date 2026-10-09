import asyncio
import email
import mailbox
import hashlib
import logging
import hmac
import html
import json
import os
import re
import threading
import psycopg2
from email.policy import default
from email.utils import parseaddr
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from zoneinfo import ZoneInfo
from pathlib import Path
from dotenv import load_dotenv
from quart import Quart, abort, request, Response, jsonify, redirect, render_template, session, websocket
from sqlmodel import select, Session, create_engine
from sqlmodel.ext.asyncio.session import AsyncSession
from sqlalchemy import text as sa_text
from sqlalchemy.exc import ProgrammingError
from sqlalchemy.ext.asyncio import create_async_engine, async_sessionmaker
from twilio.twiml.messaging_response import MessagingResponse
from twilio.request_validator import RequestValidator

from werkzeug.utils import secure_filename
from urllib.parse import quote

from claim_info import claim_info
from config import DATABASE_URL, DATABASE_URL_ASYNC, PG_DSN
from db import (add_patients, upsert, update_lab_result, update_patient_note,
                patient_unreviewed_lab_summary,
                patient_unreviewed_lab_summary_prefill, new_appt)
from ecw_session import ESession
from lab_summary import build_lab_summary
from mail_images import (_decodable_image, _mail_part_response,
                         IMAGE_KIND_INLINE, _sniff_image_kind)
from mail_search import where_for
from mail_index import iter_attachment_parts, iter_cid_parts
from note import parse_note
from models import Message, Patient
from report import (render_reports, EDITABLE_COLUMNS, parse_due_date, format_date,
                    REPORT_COLUMNS, COLUMN_LABELS, NUMERIC_COLUMNS)
from ecw_client import Client

load_dotenv()

def _format_lab_type(val):
    """Render Lab.type (0 = lab, 1 = imaging) as "lab" or "im"; empty for None,
    other values pass through unchanged."""
    if val is None:
        return ""
    return {"0": "lab", "1": "im"}.get(str(val), str(val))


def _format_encounter_type(val) -> tuple[str, str | None]:
    """Render Lab.encounter_type (1 = current, 5 = virtual), and tooltip text.
    Other values pass through unchanged.
    The second element being the tooltip text."""
    if val is None:
        return "", None
    return {"1": ("C", "Current"), "5": ("V", "Virtual")}.get(str(val), (str(val), None))


def _format_from_lab(val):
    """Render Lab.from_lab_id as the lab source name; empty for None, other
    values pass through unchanged."""
    if val is None:
        return ""
    return {"1": "Quest", "2": "SimonMed", "3": "LabCorp"}.get(str(val), str(val))


def _format_priority(val):
    """Render Lab.priority as "!" for 1, blank for 0/None, other values pass
    through unchanged."""
    if val is None or str(val) == "0":
        return ""
    return "!" if str(val) == "1" else str(val)


def _fmt_float(v: float) -> str:
    """Display a stored float the way the old SQLite db did: values that are
    integral render without a trailing .0 (SQLite stored those as INTEGER)."""
    s = f"{v:.10f}".rstrip("0").rstrip(".")
    return s if s else "0"


# All columns of the Lab table, in display order. "collected" is the
# combined coll_date + coll_time. "patient" shows patientname, "O" is the
# encounter type (encounter_type), "!" is the priority flag, "lab" is the
# lab source (from_lab_id) and "status" is the interface_status.
LAB_COLUMNS = [
    "id", "itemid", "encounter_id", "patient", "name", "O", "!", "date", "collected",
    "result_date", "lab", "status", "result", "type",
]

app = Quart(__name__)
app.secret_key = os.environ["SECRET_KEY"]

# Phone browser: stream a headless Chrome on this server to /phone-browser.
from phone_browser import bp as phone_browser_bp  # noqa: E402

app.register_blueprint(phone_browser_bp)

# Uvicorn's access log always shows the proxy (127.0.0.1) because it logs the
# TCP peer. Log the real client instead: nginx must send X-Forwarded-For and
# uvicorn (proxy-headers on by default, trusting 127.0.0.1/::1) rewrites
# scope["client"] to the real client IP from that header.
_client_log = logging.getLogger("client.access")
if not _client_log.handlers:
    _handler = logging.StreamHandler()
    _handler.setFormatter(
        logging.Formatter('%(asctime)s %(levelname)s %(name)s: %(message)s')
    )
    _client_log.addHandler(_handler)
    _client_log.propagate = False


@app.after_request
async def log_client_ip(response):
    client = request.scope.get("client")
    ip = client[0] if client else "?"
    _client_log.info(
        '%s - "%s %s" %s', ip, request.method, request.path, response.status
    )
    return response


# Keep JSON object keys in insertion order (the /api/encounter rows list the
# table columns in display order).
app.json.sort_keys = False

engine = create_async_engine(DATABASE_URL_ASYNC, echo=True)
async_session = async_sessionmaker(
    engine, class_=AsyncSession, expire_on_commit=False
)

PBKDF2_ITERATIONS = 100_000
UPLOAD_DIR = Path("/srv/allen/uploads")

TWILIO_AUTH_TOKEN = os.getenv("TWILIO_AUTH_TOKEN")
validator = RequestValidator(TWILIO_AUTH_TOKEN) if TWILIO_AUTH_TOKEN else None

# --- Live "who's online" tracker for the /report page -----------------
# One entry per open tab, so a user with the page open in several tabs
# appears that many times ("Online: alice, alice, bob").
# State is in memory only, so the app must run with a single worker.
# Cell edit updates are broadcast on this same websocket as JSON.
REPORT_VIEWERS: list[str] = []  # username per open tab
REPORT_WEBSOCKETS: set = set()  # live websockets viewing /report


async def _broadcast_report(message: str):
    """Send a message to every connected /report viewer."""
    for ws in list(REPORT_WEBSOCKETS):
        try:
            await ws.send(message)
        except Exception:
            pass  # connection may have just dropped


async def _broadcast_report_online():
    """Send the current online list to every connected /report viewer."""
    await _broadcast_report(
        json.dumps({"type": "online", "viewers": list(REPORT_VIEWERS)})
    )


@app.websocket("/ws/report")
async def ws_report():
    """Track who has the /report page open; the client opens one connection per tab."""
    if not session.get("logged_in"):
        await websocket.close(code=1008, reason="unauthorized")
        return

    username = session.get("user", "unknown")
    current_ws = websocket._get_current_object()
    REPORT_WEBSOCKETS.add(current_ws)
    REPORT_VIEWERS.append(username)
    await _broadcast_report_online()

    try:
        # No data is expected from the client for now; later this loop
        # will also carry cell presence and edit update messages.
        while True:
            await websocket.receive()
    finally:
        # Client disconnected (tab closed, page left, or server shutting down)
        REPORT_WEBSOCKETS.discard(current_ws)
        if username in REPORT_VIEWERS:
            REPORT_VIEWERS.remove(username)
        await _broadcast_report_online()


def _login_redirect():
    """Redirect to /login, remembering the page the user was on (path plus
    query string) as /login?next=... so a successful login can send them
    back to it instead of the default /report."""
    next_url = request.path
    query = request.query_string
    if query:
        next_url += "?" + (query.decode() if isinstance(query, bytes) else query)
    return redirect("/login?next=" + quote(next_url, safe=""))


# --- Shared notepad (/doc) -----------------------------------------------
# One note, one row in the doc table. Edits are assumed infrequent and from
# one user at a time, so a save is a plain overwrite of the row.
DOC_WEBSOCKETS: set = set()  # live websockets viewing /doc


async def _broadcast_doc(message: str):
    """Send a message to every connected /doc viewer."""
    for ws in list(DOC_WEBSOCKETS):
        try:
            await ws.send(message)
        except Exception:
            pass  # connection may have just dropped


@app.websocket("/ws/doc")
async def ws_doc():
    """Push doc_update broadcasts to the viewers' tabs; the page opens one
    connection per tab."""
    if not session.get("logged_in"):
        await websocket.close(code=1008, reason="unauthorized")
        return

    current_ws = websocket._get_current_object()
    DOC_WEBSOCKETS.add(current_ws)

    try:
        # No data is expected from the client; the page saves edits via
        # /api/doc and the server broadcasts them back here.
        while True:
            await websocket.receive()
    finally:
        # Client disconnected (tab closed, page left, or server shutting down)
        DOC_WEBSOCKETS.discard(current_ws)


@app.route("/")
async def index():
    if not session.get("logged_in"):
        return _login_redirect()
    return ('<div style="padding-top: 20px; padding-left: 20px"><ul>'
            '<li><a href="/report">Report</a></li>'
            '<li><a href="/encounters">Encounter</a></li>'
            '<li><a href="/lab">Lab</a></li>'
            '<li><a href="/dbean">DBean</a></li>'
            '<li><a href="/unreviewed">Unreviewed</a></li>'
            '<li><a href="/upload">Upload</a></li>'
            '<li><a href="/payclaim">PayClaim</a></li>'
            '<li><a href="/payment">Payment</a></li>'
            '<li><a href="/messages">Messages</a></li>'
            '<li><a href="/schedule">Schedule</a></li>'
            '<li><a href="/doc">Doc</a></li>'
            '<li><a href="/mail">Mail</a></li>'
            '</ul></div>')


@app.route("/report")
async def report():
    if not session.get("logged_in"):
        return _login_redirect()

    cutoff = None
    try:
        months = int(request.args.get("months"))
    except (TypeError, ValueError):
        months = 3
    if months:
        cutoff = date.today() - timedelta(days=months * 30)
    header, body = await render_reports(months, cutoff)
    return await render_template("report.html", header=header, body=body)


@app.route("/lab")
async def lab():
    """The lab table. Rows are fetched by DataTables from /api/lab, which
    does the filtering, sorting and paging server-side."""
    if not session.get("logged_in"):
        return _login_redirect()

    header = "".join(f"<th>{html.escape(c)}</th>" for c in LAB_COLUMNS)
    return await render_template("lab.html", header=header, columns=LAB_COLUMNS)


@app.route("/dbean")
async def dbean_page():
    """The review documents table (the ECW Review Documents screen,
    jellybean D; the rows db.py download_review_docs() upserts into
    review_doc). Rows are fetched by DataTables from /api/dbean, which
    does the filtering, sorting and paging server-side."""
    if not session.get("logged_in"):
        return _login_redirect()

    header = "".join(
        f"<th>{html.escape(DBEAN_COLUMN_LABELS.get(c, c))}</th>"
        for c in DBEAN_COLUMNS
    )
    return await render_template(
        "dbean.html", header=header,
        columns=DBEAN_COLUMNS, numeric=DBEAN_NUMERIC_COLUMNS,
    )


@app.route("/dbean/file")
async def dbean_file():
    """The file behind one review_doc row (review_doc.path, saved by db.py
    download_review_docs()). Served inline — no Content-Disposition is set,
    so a PDF opens in the browser's built-in viewer instead of downloading.
    A TIFF whose PDF conversion exists (review_doc.pdf_path, from
    tiff_to_pdf.py) is served as that PDF: browsers can't display TIFF
    inline, but they can display the (multi-page) PDF."""
    if not session.get("logged_in"):
        return _login_redirect()

    doc_id = (request.args.get("id") or "").strip()
    if not doc_id:
        return "bad id", 400

    async with engine.connect() as conn:
        row = (await conn.execute(
            sa_text("SELECT path, file_name, pdf_path FROM review_doc "
                    "WHERE doc_id = :doc_id"),
            {"doc_id": doc_id},
        )).fetchone()
    if row is None:
        return "no such doc", 404
    path, file_name, pdf_path = row[0], row[1], row[2]

    # Serve the converted PDF (browser-viewable) when it exists; otherwise
    # the original file (a native PDF, or a TIFF not converted yet, which
    # browsers will just download).
    if pdf_path and os.path.isfile(pdf_path):
        path, content_type = pdf_path, "application/pdf"
    elif not path or not os.path.isfile(path):
        # The doc's file has not been downloaded yet.
        return "file not downloaded yet", 404
    else:
        # The content type from the file's extension (its file_name,
        # falling back to the stored path); PDF and TIFF are the observed
        # formats.
        name = file_name or path
        ext = name.rsplit(".", 1)[-1].lower() if "." in name else ""
        content_type = {
            "pdf": "application/pdf",
            "tif": "image/tiff",
            "tiff": "image/tiff",
        }.get(ext, "application/octet-stream")

    data = await asyncio.to_thread(Path(path).read_bytes)
    return Response(data, content_type=content_type)


@app.route("/doc")
async def doc_page():
    """The shared notepad. Any logged-in user can edit it; the page
    autosaves changes to the doc table and syncs them to the other open
    tabs over /ws/doc."""
    if not session.get("logged_in"):
        return _login_redirect()

    async with engine.connect() as conn:
        row = (await conn.execute(
            sa_text("SELECT body, updated, updated_by FROM doc WHERE id = 1")
        )).fetchone()
    body = (row[0] if row[0] is not None else "") if row else ""
    updated = row[1] if row else None
    updated_by = row[2] if row else None
    updated_age, updated_tip = _relative_age(updated)
    return await render_template("doc.html", body=body, updated=updated_age,
                                 updated_tip=updated_tip, updated_by=updated_by)


# Columns of the encounter table shown on /patient, in display order.
PATIENT_ENCOUNTER_COLUMNS = ["date", "type", "reason", "message", "refills"]


def _age_sex_suffix(dob, sex):
    """"43F"-style age/sex suffix for the patient heading: the current age
    from dob (birthday not yet reached this year doesn't count) followed by
    the sex initial (only f/m; other values are omitted). None when neither
    is known."""
    age = None
    if dob is not None:
        today = date.today()
        age = today.year - dob.year - ((today.month, today.day) < (dob.month, dob.day))
    sex_char = ""
    if sex and sex[0].lower() in ("f", "m"):
        sex_char = sex[0].upper()
    if age is None and not sex_char:
        return None
    return ("" if age is None else str(age)) + sex_char


def _fmt_dob(val):
    """date -> '12/26/82' (the /patient DOB line); None renders as None."""
    if val is None:
        return None
    return f"{val.month}/{val.day}/{val.year % 100:02d}"


def _patient_phones(pt):
    """The patient's phones for the contact line, home first, then the cell
    when it differs: up_phone is the stored home number; the cell comes from
    cell_phone, falling back to the (C) entry of gr_phone's combined string
    ('415-802-8663(C), 415-699-2623(H)'). [] when nothing is stored."""
    home = format_phone(pt.get("up_phone") or "")
    cell = format_phone(pt.get("cell_phone") or "")
    if not cell:
        for part in (pt.get("gr_phone") or "").split(","):
            part = part.strip()
            if part.upper().endswith("(C)"):
                cell = format_phone(part[:-3].strip())
                break
    phones = []
    for p in (home, cell):
        if p and p not in phones:  # dedupe: cell often equals home
            phones.append(p)
    return phones


def _patient_address(pt):
    """'969 Governors Bay Dr, Redwood City, CA 94065-2206': address and
    address2, then city, state, zipcode, joined with ', ' (empty parts are
    skipped). None when nothing is stored."""
    city_parts = [v for v in (pt.get("city"), pt.get("state"), pt.get("zipcode")) if v]
    parts = [pt.get("address"), pt.get("address2")]
    if city_parts:
        parts.append(", ".join(city_parts))
    parts = [p for p in parts if p]
    return ", ".join(parts) if parts else None


def _patient_info_lines(pt: dict, mrn: int) -> tuple[str | None, list[str]]:
    """The /patient heading's age/sex suffix and the info block lines: DOB,
    phones (home, then cell when it differs), email, address, insurance, and
    the MRN at the bottom. Stored '' (not NULL) counts as missing, same as
    None. Shared by the page and /api/patient_info's in-place refresh."""
    info = []
    if pt.get("dob") is not None:
        info.append(f"DOB: {_fmt_dob(pt['dob'])}")
    info += [p for p in (
        _patient_phones(pt) + [pt.get("email") or None,
                               _patient_address(pt),
                               pt.get("insurance") or None]
    ) if p]
    info.append(f"MRN: {mrn}")
    return _age_sex_suffix(pt.get("dob"), pt.get("sex")), info


def _relative_age(val):
    """Relative age of a timestamptz (e.g. the sticky's yellow_updated, the
    patient info's updated): (text, pt_tooltip). text is a readable 'how
    long ago' ('7 hours ago', '1 day ago'; under a minute or a future value
    reads 'just now'); pt_tooltip is the full PT timestamp for the hover
    tooltip. Both are None when val is NULL (the row predates the stamp)."""
    if val is None:
        return None, None
    pt = to_pacific(val)
    now_pt = to_pacific(datetime.now(timezone.utc))
    secs = (now_pt - pt).total_seconds()
    if secs < 60:
        text = "just now"
    else:
        minutes = int(secs // 60)
        hours, minutes = divmod(minutes, 60)
        days, hours = divmod(hours, 24)
        for n, unit in ((days, "day"), (hours, "hour"), (minutes, "minute")):
            if n >= 1:
                text = f"{n} {unit}{'s' if n != 1 else ''} ago"
                break
    hour = pt.hour % 12 or 12
    pt_tooltip = (f"{pt.year:04d}-{pt.month:02d}-{pt.day:02d} "
                  f"{hour}:{pt.minute:02d} {'am' if pt.hour < 12 else 'pm'} PT")
    return text, pt_tooltip


@app.route("/patient")
async def patient_page():
    """One patient (by MRN): name, the yellow sticky note, that patient's
    labs in the past 3 months, and their encounters (newest first)."""
    if not session.get("logged_in"):
        return _login_redirect()

    mrn = request.args.get("mrn", "").strip()
    if not mrn.isdigit():
        return "bad mrn", 400
    mrn = int(mrn)

    async with engine.connect() as conn:
        pt = (await conn.execute(
            sa_text("SELECT name, dob, sex, email, insurance, up_phone, "
                    "gr_phone, cell_phone, "
                    "address, address2, city, state, zipcode, updated, "
                    "yellow_note, yellow_updated FROM patient "
                    "WHERE mrn = :mrn"),
            {"mrn": mrn},
        )).fetchone()
        if pt is None:
            return "no such patient", 404
        pt = pt._mapping
        name = pt["name"]
        rows = (await conn.execute(
            sa_text("SELECT id, date, type, reason, message, refills FROM encounter "
                    "WHERE mrn = :mrn "
                    "ORDER BY date DESC NULLS LAST, id DESC"),
            {"mrn": mrn},
        )).fetchall()
        # The patient's labs in the past 3 months (order date; 30 days per
        # month, matching /report's months convention), newest result first
        # (matching /lab's default order).
        cutoff = date.today() - timedelta(days=3 * 30)
        lab_rows = (await conn.execute(
            sa_text("SELECT id, name, priority, date, coll_date, coll_time, result_date, "
                    "from_lab_id, status, result, type FROM lab "
                    "WHERE mrn = :mrn AND result_date >= :cutoff "
                    "ORDER BY result_date DESC NULLS LAST, id DESC"),
            {"mrn": mrn, "cutoff": cutoff},
        )).fetchall()
        # The patient's SutterLink/MHS report pages in the same window
        # (one row per page; a page can carry several test panels, each
        # expanded to a lab-shaped row for the one-line summary below).
        # Joined on patient_mrn: the portal's own sutter_mrn is a
        # different numbering system from our patient.mrn.
        sutter_rows = (await conn.execute(
            sa_text("SELECT encounter_date, result FROM sutter_lab "
                    "WHERE patient_mrn = :mrn AND encounter_date >= :cutoff "
                    "ORDER BY encounter_date DESC NULLS LAST, id DESC"),
            {"mrn": mrn, "cutoff": cutoff},
        )).fetchall()

    body_rows = []
    for row in rows:
        row = row._mapping
        text, tip = _format_encounter_type(row["type"])
        title = f' title="{html.escape(tip)}"' if tip else ""
        # The date links to the encounter's details page (empty dates
        # render as plain empty cells, like before).
        date_txt = format_date(row["date"])
        date_cell = (
            f'<a href="/encounter?id={row["id"]}">{html.escape(date_txt)}</a>'
            if date_txt else ""
        )
        tds = [
            f"<td>{date_cell}</td>",
            f"<td{title}>{html.escape(text)}</td>",
            f"<td>{html.escape(row['reason'] or '')}</td>",
            f"<td>{html.escape(row['message'] or '')}</td>",
            f"<td>{html.escape(row['refills'] or '')}</td>",
        ]
        body_rows.append("      <tr>" + "".join(tds) + "</tr>")

    lab_body_rows = []
    for row in lab_rows:
        row = row._mapping
        # collected = coll_date + coll_time, like /lab's "collected" column.
        collected = " ".join(
            fmt(v)
            for v, fmt in ((row["coll_date"], _fmt_lab_date),
                           (row["coll_time"], _fmt_lab_time))
            if v not in (None, "")
        )
        if row["result"] or row["result_date"]:
            result_cell = (
                f'<a class="result-link" data-lab="{row["id"]}" '
                f'data-name="{html.escape(row["name"] or str(row["id"]), quote=True)}">'
                f"view</a>"
            )
        else:
            result_cell = ""
        # Unreviewed labs render bold (keep in sync with
        # LAB_FILTERS["unreviewed"] in app.py): still outstanding
        # (status = 0) and from a lab source; a NULL from_lab_id counts as
        # unreviewed (COALESCE), matching the JS rule in lab.html.
        unreviewed = row["status"] == 0 and (
            row["from_lab_id"] is None or row["from_lab_id"] != 0)
        tr_tag = '<tr class="unreviewed">' if unreviewed else "<tr>"
        # Checkbox for the page's reviewed/unreviewed button (client-side
        # selection; data-unreviewed mirrors the bold-row rule above).
        check_cell = (
            f'<td class="check"><input type="checkbox" class="lab-check" '
            f'data-lab="{row["id"]}" data-unreviewed="{1 if unreviewed else 0}">'
            f"</td>"
        )
        tds = [
            check_cell,
            f"<td>{html.escape(row['name'] or '')}</td>",
            f"<td>{html.escape(_format_priority(row['priority']))}</td>",
            f"<td>{html.escape(_fmt_lab_date(row['date']) if row['date'] else '')}</td>",
            f"<td>{html.escape(collected)}</td>",
            f"<td>{html.escape(_fmt_lab_date(row['result_date']) if row['result_date'] else '')}</td>",
            f"<td>{html.escape(_format_from_lab(row['from_lab_id']))}</td>",
            f"<td>{result_cell}</td>",
            f"<td>{html.escape(_format_lab_type(row['type']))}</td>",
        ]
        lab_body_rows.append(f"      {tr_tag}" + "".join(tds) + "</tr>")

    # One-line summary of the recent labs, shown under the Labs heading
    # above the table. Each Sutter page's panels join as lab-shaped rows
    # (panel name, the panel's items as the result, the page's encounter
    # date as result date); the stable sort keeps same-date lab rows in
    # the query's id order. The table above renders lab rows only (a
    # Sutter page is not a lab-table row to review or mark done).
    summary_rows = [
        {"name": row._mapping["name"], "result": row._mapping["result"],
         "result_date": row._mapping["result_date"],
         "date": row._mapping["date"]}
        for row in lab_rows
    ]
    for row in sutter_rows:
        row = row._mapping
        result = row["result"]
        panels = json.loads(result) if isinstance(result, str) else result
        rd = row["encounter_date"].isoformat() if row["encounter_date"] else None
        for panel in panels or []:
            summary_rows.append({
                "name": panel.get("name"),
                "result": json.dumps(panel.get("items") or []),
                "result_date": rd,
                "date": None,
            })
    summary_rows.sort(key=lambda r: (r["result_date"] or ""), reverse=True)
    lab_summary = build_lab_summary(summary_rows)

    # When the yellow sticky was last updated: readable age above the sticky,
    # full PT timestamp in the hover tooltip.
    sticky_updated, sticky_updated_tip = _relative_age(pt.get("yellow_updated"))

    # When the patient info was last fetched: the "Info updated ..." line
    # under the MRN line (see _patient_info_lines), full PT timestamp in
    # the hover tooltip.
    info_updated, info_updated_tip = _relative_age(pt.get("updated"))

    # Info block under the heading: DOB, phones, email, address, insurance,
    # and the MRN at the bottom (see _patient_info_lines).
    name_suffix, info = _patient_info_lines(pt, mrn)

    return await render_template(
        "patient.html", mrn=mrn, name=name,
        name_suffix=name_suffix,
        info=info,
        sticky=pt.get("yellow_note"),
        sticky_updated=sticky_updated, sticky_updated_tip=sticky_updated_tip,
        info_updated=info_updated, info_updated_tip=info_updated_tip,
        body="\n".join(body_rows),
        labs_body="\n".join(lab_body_rows), lab_summary=lab_summary,
    )


# Fields of one lab result item (a lab.result JSON entry), in display order;
# the /patient result modal shows the same fields client-side.
RESULT_FIELDS = ("itemName", "value", "units", "range", "flag", "paramNotes")


def _render_lab_result(result):
    """The full result text of one lab row (the lab.result JSON) as an HTML
    fragment. Imaging results (a 'notes' entry) render the report text in a
    <pre>; lab results render the itemName/value/units/range/flag/paramNotes
    table the /patient result modal builds client-side, values with a
    nonempty flag (other than 'N') bold red. '' when no result is stored
    (None) or the JSON is unusable."""
    if result is None:
        return ""
    try:
        rows = json.loads(result)
    except (TypeError, json.JSONDecodeError):
        rows = []
    if not isinstance(rows, list):
        rows = [rows]
    rows = [r for r in rows if isinstance(r, dict)]
    notes = [r["notes"] for r in rows if r.get("notes")]
    if notes:
        # im (imaging) rows: the result is a single notes field holding the
        # full report text, like the /patient modal's notes branch.
        return (f'<pre class="result-notes">{html.escape("\n\n".join(notes))}</pre>')
    if not rows:
        return ""
    body = []
    for r in rows:
        tds = []
        for field in RESULT_FIELDS:
            val = r.get(field)
            text = "" if val is None else str(val)
            cls = ""
            if field == "value":
                flag = (r.get("flag") or "").strip()
                if flag and flag != "N":
                    cls = ' class="flagged"'
            elif field == "paramNotes" and text:
                # Multi-line preformatted text (e.g. the NIH LDL goals ASCII
                # table): keep the line breaks, monospace so it aligns.
                cls = ' class="notes"'
            tds.append(f"<td{cls}>{html.escape(text)}</td>")
        body.append("<tr>" + "".join(tds) + "</tr>")
    head = "".join(f"<th>{html.escape(f)}</th>" for f in RESULT_FIELDS)
    return (f'<table class="result-table"><thead><tr>{head}</tr></thead>'
            f'<tbody>{"".join(body)}</tbody></table>')


# The keywords table (models.Keywords, the ECW note-template feed) rarely
# changes (models.py populates it), so it is read once (the first
# /unreviewed request, via _keywords_load) and cached for the app's
# lifetime: the schedule panel's keyword chips -- the names of the rows
# with a nonempty note, sorted by name, minus KEYWORDS_CHIPS_EXCLUDE,
# rendered to HTML in KEYWORDS_CHIPS_HTML -- plus the rows' name -> notes
# mapping in KEYWORDS_NOTES (the schedule prefill's note lines, see
# keywords_notes). No re-query ever happens after that one load.
KEYWORDS_CHIPS_HTML = None
KEYWORDS_NOTES = None
_keywords_chips_lock = threading.Lock()

# Appt-keywords (keyword-chip names) excluded from the /unreviewed
# schedule panel's chip list, matched exactly against keywords.name.
KEYWORDS_CHIPS_EXCLUDE = frozenset({
    "B2- RTC for physical (no refill given)",
    "blood draw",
    "congestion",
    "cough",
    "D1- Get mammo result",
})


def _keywords_load() -> None:
    """Populate KEYWORDS_CHIPS_HTML and KEYWORDS_NOTES from the keywords
    table, once (see above). Run via asyncio.to_thread; the lock makes
    the one-shot idempotent."""
    global KEYWORDS_CHIPS_HTML
    global KEYWORDS_NOTES
    if KEYWORDS_CHIPS_HTML is None:
        with _keywords_chips_lock:
            if KEYWORDS_CHIPS_HTML is None:
                with Session(create_engine(DATABASE_URL)) as s:
                    rows = s.execute(sa_text(
                        "SELECT name, notes FROM keywords "
                        "WHERE notes IS NOT NULL AND notes <> '' "
                        "ORDER BY name"
                    )).fetchall()
                parts = []
                notes = {}
                for name, note in rows:
                    if name:
                        notes[name] = note
                    if name not in KEYWORDS_CHIPS_EXCLUDE:
                        parts.append(
                            f'<span class="kw" '
                            f'data-note="{html.escape(note, quote=True)}">'
                            f'{html.escape(name or "")}</span>'
                        )
                KEYWORDS_NOTES = notes
                KEYWORDS_CHIPS_HTML = "".join(parts)


def keywords_chips_html() -> str:
    """The chip list (see _keywords_load). Run via asyncio.to_thread."""
    _keywords_load()
    return KEYWORDS_CHIPS_HTML


# The /unreviewed schedule button reason prefill's note lines quote
# keywords table rows: lab_summary decides which row a finding quotes
# (lab_summary.LPA_KEYWORD_NAME on an abnormal LpA value,
# lab_summary.HSV_KEYWORD_NAME on HSV1+, lab_summary.TG_KEYWORD_NAME on
# a high TG value below 500); this only supplies the table's name ->
# note map.
def keywords_notes() -> dict:
    """The keywords table's name -> note map from the one-shot
    _keywords_load (keywords change rarely and are static over the app's
    lifetime, so there is no re-query). Run via asyncio.to_thread like
    keywords_chips_html."""
    _keywords_load()
    return KEYWORDS_NOTES


@app.route("/unreviewed")
async def unreviewed_page():
    """The unreviewed labs (the /lab page's LAB_FILTERS["unreviewed"] rows)
    grouped by patient: each patient's name + age/sex, the yellow sticky
    note, and below it two lab summary lines when nonempty: "To add: " +
    the db.patient_unreviewed_lab_summary token string (unreviewed, not
    done, past 3 months), then the same over the done labs as well; then
    the patient's unreviewed labs with the full result text. Read-only:
    reviewing happens on /patient and /lab."""
    if not session.get("logged_in"):
        return _login_redirect()

    # Same rows as /lab's "Unreviewed" toggle (LAB_FILTERS["unreviewed"]),
    # joined to the patient for the name, age/sex and sticky note. The
    # ordering is patients by the order db.py unreviewed_labs() last saw
    # them in ECW's "To be reviewed" tab (patient.unreviewed_order;
    # NULLS LAST for patients without a stored order, which fall back to
    # newest result date, name as a tiebreaker), then labs
    # newest-result-first within each patient (LAB_DEFAULT_ORDER), so the
    # rows below fall out in display order.
    async with engine.connect() as conn:
        rows = (await conn.execute(
            sa_text("SELECT l.id, l.name, l.priority, l.date, l.coll_date, l.coll_time, "
                    "l.result_date, l.from_lab_id, l.result, l.type, l.mrn, "
                    "p.name AS pt_name, p.dob, p.sex, p.yellow_note, p.yellow_updated "
                    "FROM lab l JOIN patient p ON p.mrn = l.mrn "
                    "WHERE l.status = 0 AND COALESCE(l.from_lab_id, 0) <> 0 "
                    "ORDER BY p.unreviewed_order ASC NULLS LAST, "
                    "MAX(l.result_date) OVER (PARTITION BY l.mrn) DESC NULLS LAST, "
                    "COALESCE(p.name, l.patientname), "
                    "l.result_date DESC NULLS LAST, l.id DESC")
        )).fetchall()

    patients = []
    by_mrn = {}
    lab_count = 0
    for row in rows:
        row = row._mapping
        pt = by_mrn.get(row["mrn"])
        if pt is None:
            sticky_updated, sticky_updated_tip = _relative_age(row["yellow_updated"])
            pt = {
                "mrn": row["mrn"],
                "name": row["pt_name"] or f"MRN {row['mrn']}",
                "suffix": _age_sex_suffix(row["dob"], row["sex"]),
                "sticky": row["yellow_note"] or "",
                "sticky_updated": sticky_updated,
                "sticky_updated_tip": sticky_updated_tip,
                "labs": [],
            }
            by_mrn[row["mrn"]] = pt
            patients.append(pt)
        # One line of lab info, like /patient's labs table cells: the name,
        # the priority flag, the dates (ordered, collected = coll_date +
        # coll_time, result), the lab source and the report type.
        collected = " ".join(
            fmt(v)
            for v, fmt in ((row["coll_date"], _fmt_lab_date),
                           (row["coll_time"], _fmt_lab_time))
            if v not in (None, "")
        )
        bits = []
        if row["name"]:
            bits.append(f'<span class="lab-name">{html.escape(row["name"])}</span>')
        if _format_priority(row["priority"]):
            bits.append('<span title="urgent">!</span>')
        if row["date"]:
            bits.append(f"ordered {html.escape(_fmt_lab_date(row['date']))}")
        if collected:
            bits.append(f"collected {html.escape(collected)}")
        if row["result_date"]:
            bits.append(f"result {html.escape(_fmt_lab_date(row['result_date']))}")
        src = _format_from_lab(row["from_lab_id"])
        if src:
            bits.append(html.escape(src))
        rtype = _format_lab_type(row["type"])
        if rtype:
            bits.append(html.escape(rtype))
        bits.append(f'<span class="lab-id" title="lab id">#{row["id"]}</span>')
        pt["labs"].append({"info": " ".join(bits),
                           "result": _render_lab_result(row["result"])})
        lab_count += 1

    # db.py's lab summary of each patient's open work (unreviewed, not
    # done, past 3 months) for the "To add:" line under the sticky, plus
    # the same over the done labs as well, in one pass with the done-labs
    # schedule prefill lines (db.patient_unreviewed_lab_summary_prefill:
    # the `RTC ... vacc` token and the keywords table notes the findings
    # quote, eg the Lp(a), HSV and high-TG rows); one sync session does
    # all the patients, exactly like /api/patient_note's thread.
    def _summaries(mrns):
        with Session(create_engine(DATABASE_URL)) as s:
            # The prefill's keywords map: the keywords table's name ->
            # note rows (keywords_notes; cached by _keywords_load, no
            # query once loaded).
            kw = keywords_notes()
            out = []
            for m in mrns:
                summary_done, prefill = (
                    patient_unreviewed_lab_summary_prefill(
                        s, m, include_done=True, keywords=kw))
                out.append((patient_unreviewed_lab_summary(s, m),
                            summary_done, prefill))
            return out

    for pt, (summary, summary_done, prefill) in zip(patients,
            await asyncio.to_thread(
                _summaries, [pt["mrn"] for pt in patients])):
        pt["lab_summary"] = summary
        pt["lab_summary_done"] = summary_done
        # The schedule button's reason prefill: the done-labs prefill
        # lines (see db.patient_unreviewed_lab_summary_prefill) joined
        # with newlines, '' when none.
        pt["appt_reason"] = "\n".join(prefill)

    return await render_template(
        "unreviewed.html", patients=patients, lab_count=lab_count,
        keywords_html=await asyncio.to_thread(keywords_chips_html),
    )


# Columns of the pay_claim table shown on /payclaim, in display order.
PAYCLAIM_COLUMNS = [
    "payment", "posted_date", "date", "claim", "encounter", "mrn",
    "payor_name", "payor_type", "paid", "allowed", "adjustment", "deduct",
    "payment_type", "payment_detail", "era_detail", "msg_code",
    "posted_by", "created", "name", "payor_id",
]

# The most recent payment rows the /payclaim page shows (server-side limit).
PAYCLAIM_LIMIT = 500


@app.route("/payclaim")
async def payclaim_page():
    """The most recent pay_claim rows, newest first, capped at PAYCLAIM_LIMIT.
    The limit is enforced in the SQL query so the page can never serve more."""
    if not session.get("logged_in"):
        return _login_redirect()

    async with engine.connect() as conn:
        rows = (await conn.execute(
            sa_text("SELECT * FROM pay_claim ORDER BY payment DESC NULLS LAST LIMIT :limit"),
            {"limit": PAYCLAIM_LIMIT},
        )).fetchall()

    body_rows = []
    for row in rows:
        row = row._mapping
        tds = []
        for col in PAYCLAIM_COLUMNS:
            val = row[col]
            # money columns are numeric: asyncpg returns Decimal
            if isinstance(val, Decimal):
                val = float(val)
            if col in ("paid", "allowed", "adjustment", "deduct") and isinstance(val, float):
                text_ = _fmt_float(val)
            elif col == "created":
                text_ = _fmt_datetime(val)
            else:
                text_ = "" if val is None else str(val)
            tds.append(f"<td>{html.escape(text_)}</td>")
        body_rows.append("      <tr>" + "".join(tds) + "</tr>")

    header = "".join(f"<th>{html.escape(c)}</th>" for c in PAYCLAIM_COLUMNS)
    return await render_template("payclaim.html", header=header, body="\n".join(body_rows))


# Columns of the pay table shown on /payment, in display order.
PAY_COLUMNS = [
    "payment", "posted_date", "paid", "payor_id", "payor_name", "payor_type",
    "posted_by", "era_detail", "payment_type", "deleted", "created",
]

# Columns rendered right-aligned as numbers (also sent to the client so its
# table can right-align the same columns).
PAY_NUMERIC_COLUMNS = ("paid",)

# ORDER BY expressions for server-side sorting on /api/payment. paid is
# stored as a float; every other column sorts as-is (date columns are native
# DATE, so they sort chronologically).
PAYMENT_ORDER_BY = {"paid": "paid"}

# Order used when the client sends no valid sort: newest first.
# NULLS LAST matches the old SQLite ordering (NULLs sort as smallest).
PAYMENT_DEFAULT_ORDER = "payment DESC NULLS LAST"

# The /payment client requests this many rows per page...
PAYMENT_PAGE_LENGTH = 100
# ...and the API never serves more than this per request (DataTables treats
# a negative length as "all rows", which must not stream the whole table).
PAYMENT_MAX_PAGE_LENGTH = 1000

# The most common paid amounts offered in the /payment filter dropdown.
PAYMENT_PAID_VALUES_LIMIT = 50


@app.route("/payment")
async def payment_page():
    """The pay table. Rows are fetched by DataTables from /api/payment,
    which does the sorting, paging and the paid-equals filter server-side."""
    if not session.get("logged_in"):
        return _login_redirect()

    # Most common paid amounts, for the filter's datalist.
    async with engine.connect() as conn:
        rows = (await conn.execute(
            sa_text("SELECT paid FROM pay WHERE paid IS NOT NULL GROUP BY paid "
                 "ORDER BY COUNT(*) DESC LIMIT :limit"),
            {"limit": PAYMENT_PAID_VALUES_LIMIT},
        )).fetchall()
        paid_values = [_fmt_float(v) for (v,) in rows]

    header = "".join(f"<th>{html.escape(c)}</th>" for c in PAY_COLUMNS)
    return await render_template(
        "payment.html", header=header,
        columns=PAY_COLUMNS, numeric=PAY_NUMERIC_COLUMNS,
        paid_values=paid_values,
    )


@app.route("/api/payment")
async def api_payment():
    """Server-side DataTables endpoint for /payment.

    Like /api/encounter, plus an optional paid= query param: when set, only
    rows whose paid amount numerically equals it are served and counted
    (paid is stored as a float, so 20 and 20.0 both match). Unparseable
    values are ignored and the table is served unfiltered.
    """
    if not session.get("logged_in"):
        return "unauthorized", 401

    where, where_args = None, {}
    paid = (request.args.get("paid") or "").strip()
    if paid:
        try:
            where = "paid = :paid"
            where_args = {"paid": float(paid)}
        except ValueError:
            # Unparseable: clear both, so a half-set where clause can never
            # reach the query with missing bindings.
            where, where_args = None, {}

    return jsonify(await _data_table_payload(
        "pay", PAY_COLUMNS,
        page_length=PAYMENT_PAGE_LENGTH,
        max_page_length=PAYMENT_MAX_PAGE_LENGTH,
        order_by=PAYMENT_ORDER_BY,
        default_order=PAYMENT_DEFAULT_ORDER,
        cell=_pay_cell,
        where=where,
        where_args=where_args,
    ))


# Columns of the encounter table shown on /encounters, in display order.
ENCOUNTER_COLUMNS = [
    "id", "claim", "date", "mrn", "type", "reason", "dr",
    "visittype", "billed", "paid", "balance", "due_date",
    "assignee", "task", "notes",
]

# UI labels for the columns (defaults to the column name).
ENCOUNTER_COLUMN_LABELS = {"id": "encounter", "due_date": "due"}

# Columns rendered right-aligned as numbers (also sent to the client so its
# table can right-align the same columns).
ENCOUNTER_NUMERIC_COLUMNS = ("billed", "paid", "balance")

# ORDER BY expressions for server-side sorting. The money columns are numeric
# and sort natively; every other column sorts as-is (date columns are native
# DATE, so they sort chronologically). No special mappings are needed.
ENCOUNTER_ORDER_BY = {}

# Order used when the client sends no valid sort: newest first.
ENCOUNTER_DEFAULT_ORDER = "date DESC, id DESC"

# The /encounters client requests this many rows per page...
ENCOUNTER_PAGE_LENGTH = 100
# ...and the API never serves more than this per request (DataTables treats
# a negative length as "all rows", which must not stream the whole table).
ENCOUNTER_MAX_PAGE_LENGTH = 1000


# --- Shared server-side DataTables plumbing ------------------------------
# /api/encounter, /api/payment, /api/lab and /api/mail speak the same
# protocol: the client sends draw, start, length, search[value] and
# order[i][column]/order[i][dir]; the response is {draw, recordsTotal,
# recordsFiltered, data}. Column indexes are resolved through a per-table
# column whitelist, so only whitelisted ORDER BY expressions ever reach the
# SQL; search[value] is only used when the caller opts in with a search
# expression.


def _data_table_order_sql(columns, order_by, default_order):
    """Resolve the client's order[i][column]/order[i][dir] params into a list
    of ORDER BY expressions; falls back to default_order when no valid sort
    is sent."""
    order_sql = []
    i = 0
    while True:
        col = request.args.get(f"order[{i}][column]")
        if col is None:
            break
        direction = (request.args.get(f"order[{i}][dir]") or "").lower()
        try:
            name = columns[int(col)]
        except (ValueError, IndexError):
            name = None
        if name is not None and direction in ("asc", "desc"):
            # SQLite sorts NULLs first in ASC and last in DESC; PostgreSQL
            # defaults to the opposite, so make it explicit.
            nulls = "NULLS FIRST" if direction == "asc" else "NULLS LAST"
            order_sql.append(f"{order_by.get(name, name)} {direction.upper()} {nulls}")
        i += 1
    return order_sql or [default_order]


def _plain_cell(row, col):
    """Display text for a plain cell: None renders as the empty string."""
    val = row[col]
    return "" if val is None else str(val)


def _fmt_datetime(val):
    """Display text for a created/updated timestamp column (timestamptz),
    matching the old stored text format. None renders as the empty string."""
    if val is None:
        return ""
    if isinstance(val, datetime):
        return val.strftime('%Y-%m-%d %H:%M:%S')
    return str(val)


def _pay_cell(row, col):
    """Display text for one pay cell: paid floats render without a trailing
    .0 (matching the old SQLite integer storage), deleted bools render as
    1/0 (matching the old SQLite integer booleans). Money columns are
    numeric, so asyncpg hands back Decimals; normalize to float first."""
    val = row[col]
    if isinstance(val, Decimal):
        val = float(val)
    if col == "paid" and isinstance(val, float):
        return _fmt_float(val)
    if col == "deleted":
        return "" if val is None else ("1" if val else "0")
    if col == "created":
        return _fmt_datetime(val)
    return _plain_cell(row, col)


async def _data_table_payload(
    table, columns, *, page_length, max_page_length, order_by=None,
    default_order, cell=None, where=None, where_args=None, row_extra=None,
    search=None,
):
    # where_args maps named placeholder (:name) keys to values.
    where_args = where_args or {}
    """Run the shared server-side DataTables query for one table and return
    the {draw, recordsTotal, recordsFiltered, data} response dict.

    table, the columns/order_by whitelists and where come from module-level
    constants built by the caller; client input only affects pagination,
    whitelisted sort order and the caller-validated where clause. With no
    where clause recordsFiltered equals recordsTotal.

    search, when given, is an SQL expression fed by the standard DataTables
    search box: the client's search[value] param (regex stays off, so the
    value is a plain string) is bound to its :search placeholder wrapped in
    %...% and ANDed into the where clause; recordsFiltered then counts the
    where+search matches.

    row_extra, when given, is called per row with the row mapping and its
    dict is merged into that row's data: caller-declared fields that are
    not display columns (e.g. raw values the client needs for links or
    styling). DataTables ignores keys without a column but exposes them to
    createdRow/render.
    """
    cell = cell or _plain_cell
    try:
        draw = int(request.args.get("draw", 0))
    except ValueError:
        draw = 0
    try:
        start = max(int(request.args.get("start", 0)), 0)
    except ValueError:
        start = 0
    try:
        length = int(request.args.get("length", page_length))
    except ValueError:
        length = page_length
    # A negative length means "all rows" to DataTables; cap it so one
    # request can never stream the whole table.
    if length < 0:
        length = max_page_length
    length = min(length, max_page_length)

    # The standard DataTables search box posts search[value] on every
    # keystroke; an empty value means the search was cleared.
    search_value = (request.args.get("search[value]") or "").strip()
    if search and search_value:
        # Parenthesized so the search's ORs can't escape a caller's where
        # clause (AND binds tighter than OR).
        where = f"{where} AND ({search})" if where else search
        where_args = {**where_args, "search": f"%{search_value}%"}

    order_sql = _data_table_order_sql(columns, order_by or {}, default_order)
    where_sql = f" WHERE {where}" if where else ""

    async with engine.connect() as conn:
        total = (await conn.execute(sa_text(f"SELECT COUNT(*) FROM {table}"))).scalar_one()
        filtered = total
        if where:
            filtered = (await conn.execute(
                sa_text(f"SELECT COUNT(*) FROM {table}{where_sql}"), where_args
            )).scalar_one()
        rows = (await conn.execute(
            sa_text(f"SELECT * FROM {table}{where_sql} "
                f"ORDER BY {', '.join(order_sql)} LIMIT :limit OFFSET :offset"),
            {**where_args, "limit": length, "offset": start},
        )).fetchall()

    # Cells travel as display text; the client shows them as-is (sorting is
    # done server-side, so no client-side render hooks are needed). Rows
    # also carry any caller-declared extra fields from row_extra.
    data = []
    for row in rows:
        item = row_extra(row._mapping) if row_extra else {}
        item.update({col: cell(row._mapping, col) for col in columns})
        data.append(item)
    return {
        "draw": draw,
        "recordsTotal": total,
        "recordsFiltered": filtered,
        "data": data,
    }


def _encounter_cell(row, col):
    """Display text for one encounter cell. date shows m/d; due_date shows
    mm/dd (matching /report); None renders as the empty string."""
    val = row[col]
    # money columns are numeric: val is a Decimal (or None), never text
    if col in ("billed", "paid", "balance") and val is not None:
        return f"{val:.2f}"
    if col in ("date", "due_date"):
        return format_date(val, padded=(col == "due_date"))
    return "" if val is None else str(val)


@app.route("/encounters")
async def encounter_page():
    """The encounter table. Rows are fetched by DataTables from /api/encounter,
    which does the sorting and paging server-side."""
    if not session.get("logged_in"):
        return _login_redirect()

    header = "".join(
        f"<th>{html.escape(ENCOUNTER_COLUMN_LABELS.get(c, c))}</th>"
        for c in ENCOUNTER_COLUMNS
    )
    return await render_template(
        "encounter.html", header=header,
        columns=ENCOUNTER_COLUMNS, numeric=ENCOUNTER_NUMERIC_COLUMNS,
    )


# The encounter table fields shown in the /encounter details table, in
# display order (the heading shows the date, name and age/sex; mrn the
# patient line). The fields after notes come from the telenc right panel
# and the ECW schedule feed, not the /encounters list.
ENCOUNTER_DETAIL_FIELDS = [
    "claim", "type", "reason", "dr", "visittype",
    "billed", "paid", "balance", "due_date", "assignee", "task", "notes",
    "message", "refills", "answered_by",
    "appt_start", "appt_end", "status", "new_pt", "general_notes",
]

# The report table columns shown on /encounter, in display order: report.py's
# display columns minus the encounter id (constant on the page). Reusing
# REPORT_COLUMNS/COLUMN_LABELS/NUMERIC_COLUMNS keeps /encounter in sync with
# /report.
ENCOUNTER_REPORT_COLUMNS = [c for c in REPORT_COLUMNS if c != "encounter"]

# The pay_claim table columns shown on /encounter, in display order: the
# /payclaim columns minus encounter and mrn (both constant on the page).
ENCOUNTER_PAYCLAIM_COLUMNS = [c for c in PAYCLAIM_COLUMNS if c not in ("encounter", "mrn")]


@app.route("/encounter")
async def encounter_detail():
    """One encounter (by id): its fields, that encounter's report rows (one
    per cpt) and labs, and its pay_claim rows, plus a link to the patient
    page. Headed by the date, patient name and age/sex ("11/13/26 Xu,
    Weilin (31M)"). A missing or non-numeric id is a 400; an unknown id a
    404."""
    if not session.get("logged_in"):
        return _login_redirect()

    enc = (request.args.get("id", "") or "").strip()
    if not enc.isdigit():
        return "bad id", 400
    enc = int(enc)

    async with engine.connect() as conn:
        row = (await conn.execute(
            sa_text("SELECT * FROM encounter WHERE id = :id"), {"id": enc},
        )).fetchone()
        if row is None:
            return "no such encounter", 404
        row = row._mapping
        pt = (await conn.execute(
            sa_text("SELECT name, dob, sex FROM patient WHERE mrn = :mrn"),
            {"mrn": row["mrn"]},
        )).fetchone()
        pt = pt._mapping if pt else {}
        # The encounter's report rows (one per cpt), like /report's.
        report_rows = (await conn.execute(
            sa_text("SELECT * FROM report WHERE encounter = :enc "
                    "ORDER BY claim NULLS LAST, cpt NULLS LAST"),
            {"enc": enc},
        )).fetchall()
        # The encounter's labs, newest result first (matching /patient's).
        lab_rows = (await conn.execute(
            sa_text("SELECT id, name, priority, date, coll_date, coll_time, result_date, "
                    "from_lab_id, status, result, type FROM lab "
                    "WHERE encounter_id = :enc "
                    "ORDER BY result_date DESC NULLS LAST, id DESC"),
            {"enc": enc},
        )).fetchall()
        # The encounter's payment detail rows, newest payment first
        # (matching /payclaim's).
        claim_rows = (await conn.execute(
            sa_text("SELECT * FROM pay_claim WHERE encounter = :enc "
                    "ORDER BY payment DESC NULLS LAST, id DESC"),
            {"enc": enc},
        )).fetchall()

    # Heading: the encounter date, the patient's name, and the "43F"-style
    # age/sex suffix ("11/13/26 Xu, Weilin (31M)"); the plain
    # "Encounter {id}" when the patient is unknown or has no stored name.
    heading = f"Encounter {enc}"
    if pt.get("name"):
        suffix = _age_sex_suffix(pt.get("dob"), pt.get("sex"))
        parts = [
            html.escape(format_date(row["date"])),
            html.escape(pt["name"]),
        ]
        if suffix:
            parts.append(f"({suffix})")
        heading = " ".join(p for p in parts if p)

    # Patient line under the heading: the MRN, linking to the patient page.
    patient_line = (
        f'MRN: <a href="/patient?mrn={row["mrn"]}">{row["mrn"]}</a>'
    )

    # Details table: one label/value row per field. Money columns render
    # with two decimals, the dates like the /encounters list (m/d, padded
    # mm/dd for due), type as C/V, booleans as 1/0. Free-text fields keep
    # their line breaks (the pre class).
    details_rows = []
    for field in ENCOUNTER_DETAIL_FIELDS:
        val = row[field]
        if field == "type":
            text, tip = _format_encounter_type(val)
        elif field in ("billed", "paid", "balance") and val is not None:
            text = f"{val:.2f}"
        elif field == "due_date":
            text = format_date(val, padded=True)
        elif field == "new_pt":
            text = "" if val is None else ("1" if val else "0")
        else:
            text = "" if val is None else str(val)
        title = f' title="{html.escape(tip)}"' if field == "type" and tip else ""
        cls = ' class="pre"' if field in ("notes", "message", "refills", "general_notes") else ""
        details_rows.append(
            f"      <tr><th{title}>{html.escape(ENCOUNTER_COLUMN_LABELS.get(field, field))}</th>"
            f"<td{cls}>{html.escape(text)}</td></tr>"
        )

    # Report rows: the same cell formatting /report.py applies on /report.
    report_header = "".join(
        f"<th>{html.escape(COLUMN_LABELS.get(c, c))}</th>" for c in ENCOUNTER_REPORT_COLUMNS
    )
    report_body_rows = []
    for rrow in report_rows:
        rrow = rrow._mapping
        tds = []
        for col in ENCOUNTER_REPORT_COLUMNS:
            val = rrow[col]
            if col in ("paid", "deduct", "claim_balance") and isinstance(val, (int, float, Decimal)):
                text_ = f"{val:.2f}"
            elif col == "billed" and isinstance(val, (int, float, Decimal)):
                text_ = f"{val:.0f}"
            elif col == "due_date":
                text_ = format_date(val, padded=True)
            elif col == "date":
                text_ = format_date(val)
            else:
                text_ = "" if val is None else str(val)
            cls = ' class="num"' if col in NUMERIC_COLUMNS else ""
            tds.append(f"<td{cls}>{html.escape(text_)}</td>")
        report_body_rows.append("      <tr>" + "".join(tds) + "</tr>")

    # Labs: the same cells as the /patient page's labs table (minus its
    # checkboxes), bold when unreviewed, a "view" link when a result is
    # stored or received at the interface.
    lab_summary = build_lab_summary([
        {"name": row._mapping["name"], "result": row._mapping["result"],
         "result_date": row._mapping["result_date"],
         "date": row._mapping["date"]}
        for row in lab_rows
    ])
    lab_body_rows = []
    for lrow in lab_rows:
        lrow = lrow._mapping
        # collected = coll_date + coll_time, like /lab's "collected" column.
        collected = " ".join(
            fmt(v)
            for v, fmt in ((lrow["coll_date"], _fmt_lab_date),
                           (lrow["coll_time"], _fmt_lab_time))
            if v not in (None, "")
        )
        if lrow["result"] or lrow["result_date"]:
            result_cell = (
                f'<a class="result-link" data-lab="{lrow["id"]}" '
                f'data-name="{html.escape(lrow["name"] or str(lrow["id"]), quote=True)}">'
                f"view</a>"
            )
        else:
            result_cell = ""
        # Unreviewed labs render bold (keep in sync with
        # LAB_FILTERS["unreviewed"] in app.py): still outstanding
        # (status = 0) and from a lab source; a NULL from_lab_id counts as
        # unreviewed (COALESCE).
        unreviewed = lrow["status"] == 0 and (
            lrow["from_lab_id"] is None or lrow["from_lab_id"] != 0)
        tr_tag = '<tr class="unreviewed">' if unreviewed else "<tr>"
        tds = [
            f"<td>{html.escape(lrow['name'] or '')}</td>",
            f"<td>{html.escape(_format_priority(lrow['priority']))}</td>",
            f"<td>{html.escape(_fmt_lab_date(lrow['date']) if lrow['date'] else '')}</td>",
            f"<td>{html.escape(collected)}</td>",
            f"<td>{html.escape(_fmt_lab_date(lrow['result_date']) if lrow['result_date'] else '')}</td>",
            f"<td>{html.escape(_format_from_lab(lrow['from_lab_id']))}</td>",
            f"<td>{result_cell}</td>",
            f"<td>{html.escape(_format_lab_type(lrow['type']))}</td>",
        ]
        lab_body_rows.append(f"      {tr_tag}" + "".join(tds) + "</tr>")

    # Pay claim rows: the same cell formatting /payclaim applies.
    claim_header = "".join(f"<th>{html.escape(c)}</th>" for c in ENCOUNTER_PAYCLAIM_COLUMNS)
    claim_body_rows = []
    for crow in claim_rows:
        crow = crow._mapping
        tds = []
        for col in ENCOUNTER_PAYCLAIM_COLUMNS:
            val = crow[col]
            # money columns are numeric: asyncpg returns Decimal
            if isinstance(val, Decimal):
                val = float(val)
            if col in ("paid", "allowed", "adjustment", "deduct") and isinstance(val, float):
                text_ = _fmt_float(val)
            elif col == "created":
                text_ = _fmt_datetime(val)
            else:
                text_ = "" if val is None else str(val)
            tds.append(f"<td>{html.escape(text_)}</td>")
        claim_body_rows.append("      <tr>" + "".join(tds) + "</tr>")

    # The encounter's progress note (Encounter.note): the parsed clinical
    # sections when the stored envelope has any, the raw XML when it can't
    # be parsed at all; hidden when it parses but holds no clinical
    # sections (old dashboard envelopes are demographics-only).
    note_html = None
    if row["note"]:
        sections = parse_note(row["note"])
        if sections:
            parts = []

            def emit(children, pad):
                """The ("t", text) lines and ("g", group) nested groups
                of one group's children: lines as p.pre, a nested group
                as a div.sub wrapping its h5 label and lines (the div
                carries the indent)."""
                for n in children:
                    if n[0] == "t":
                        parts.append(f'{pad}<p class="pre">{html.escape(n[1])}</p>')
                    else:
                        label, sub_children = n[1]
                        parts.append(f'{pad}<div class="sub">')
                        if label:
                            parts.append(f'{pad}  <h5>{html.escape(label)}</h5>')
                        emit(sub_children, pad + "  ")
                        parts.append(f'{pad}</div>')

            for title, groups in sections:
                if title:
                    parts.append(f"    <h3>{html.escape(title)}</h3>")
                for label, children in groups:
                    if label:
                        parts.append(f"    <h4>{html.escape(label)}</h4>")
                    emit(children, "    ")
            note_html = "\n".join(parts)
        elif sections is None:
            note_html = f'    <pre>{html.escape(row["note"])}</pre>'

    return await render_template(
        "encounter_detail.html",
        id=enc, heading=heading, patient_line=patient_line,
        details_body="\n".join(details_rows),
        note=note_html,
        report_header=report_header, report_body="\n".join(report_body_rows),
        labs_body="\n".join(lab_body_rows), lab_summary=lab_summary,
        claim_header=claim_header, claim_body="\n".join(claim_body_rows),
    )


@app.route("/api/encounter")
async def api_encounter():
    """Server-side DataTables endpoint for /encounters.

    The client sends draw, start, length and order[i][column]/order[i][dir];
    the response is {draw, recordsTotal, recordsFiltered, data}. There is no
    search, so recordsFiltered always equals recordsTotal.
    """
    if not session.get("logged_in"):
        return "unauthorized", 401

    return jsonify(await _data_table_payload(
        "encounter", ENCOUNTER_COLUMNS,
        page_length=ENCOUNTER_PAGE_LENGTH,
        max_page_length=ENCOUNTER_MAX_PAGE_LENGTH,
        order_by=ENCOUNTER_ORDER_BY,
        default_order=ENCOUNTER_DEFAULT_ORDER,
        cell=_encounter_cell,
    ))


# ORDER BY expressions for server-side sorting of /lab's display-alias
# columns: the client's column names are LAB_COLUMNS display names, some of
# which are not real columns, so map them to the column that sorts them.
# (Every other column sorts as-is; the date columns are native DATE, so they
# sort chronologically.)
LAB_ORDER_BY = {
    "patient": "patientname",
    "O": "encounter_type",
    "!": "priority",
    "collected": "coll_date",
}

# Order used when the client sends no valid sort: newest result first.
LAB_DEFAULT_ORDER = "result_date DESC NULLS LAST"

# The /lab client requests this many rows per page...
LAB_PAGE_LENGTH = 100
# ...and the API never serves more than this per request (DataTables treats
# a negative length as "all rows", which must not stream the whole table).
LAB_MAX_PAGE_LENGTH = 1000

# Named row filters for /api/lab, keyed by the query param the client sends.
# The client may only select a filter by name; the SQL (and its bindings)
# lives here. "unreviewed" is the bold-row rule: still outstanding
# (status = 0) and from a lab source. A NULL from_lab_id counts as
# unreviewed (COALESCE), matching the JS rule in lab.html; a NULL status is
# legacy and never matches status = 0.
LAB_FILTERS = {
    "unreviewed": ("status = 0 AND COALESCE(from_lab_id, 0) <> 0", {}),
}

# Columns of the review_doc table shown on /dbean, in display order. "id"
# is the document's custom_name (the ECW DocId, doc_id, when it has none),
# "patient" shows patient_name, "service" is the
# service_date, "scan" the scandate, "!" the priority flag, "type" the
# file format from file_name's extension (the raw doc_type code shows on
# hover; doc_type is an opaque ECW code that does not track the format)
# and "review" the review status (0 outstanding, 1 reviewed).
DBEAN_COLUMNS = [
    "id", "patient", "mrn", "service", "scan", "reviewer",
    "!", "type", "review", "description", "tags", "size", "downloaded",
]

# UI labels for the columns (defaults to the column name).
DBEAN_COLUMN_LABELS = {"id": "doc"}

# Columns rendered right-aligned as numbers (also sent to the client so its
# table can right-align the same columns).
DBEAN_NUMERIC_COLUMNS = ("size",)

# ORDER BY expressions for server-side sorting of /dbean's display-alias
# columns: the client's column names are DBEAN_COLUMNS display names, some
# of which are not real columns, so map them to the column that sorts them.
# (Every other column sorts as-is; the date columns are native DATE, so
# they sort chronologically.)
DBEAN_ORDER_BY = {
    "id": "COALESCE(custom_name, doc_id)",
    "patient": "patient_name",
    "service": "service_date",
    "scan": "scandate",
    "!": "priority",
    "type": "doc_type",
}

# Order used when the client sends no valid sort: newest scan first.
DBEAN_DEFAULT_ORDER = "scandate DESC NULLS LAST, doc_id DESC"

# The /dbean client requests this many rows per page...
DBEAN_PAGE_LENGTH = 100
# ...and the API never serves more than this per request (DataTables treats
# a negative length as "all rows", which must not stream the whole table).
DBEAN_MAX_PAGE_LENGTH = 1000

# Named row filters for /api/dbean, keyed by the query param the client
# sends. The client may only select a filter by name; the SQL (and its
# bindings) lives here. "outstanding" is the bold-row rule: the documents
# not reviewed yet (review = 0).
DBEAN_FILTERS = {
    "outstanding": ("review = 0", {}),
}


def _format_review(val):
    """Render ReviewDoc.review (0 = outstanding, 1 = reviewed); empty for
    None, other values pass through unchanged."""
    if val is None:
        return ""
    return {"0": "outstanding", "1": "reviewed"}.get(str(val), str(val))


def _dbean_cell(row, col):
    """Display text for one review_doc cell; None renders as the empty
    string. The date columns render m/d/yy (like _fmt_dob), downloaded
    renders in Pacific Time (like /messages) and type is the file format
    from file_name's extension (dbean.html shows the raw doc_type code on
    hover, from the row's extra fields)."""
    if col == "id":
        return row["custom_name"] or row["doc_id"]
    if col == "patient":
        return row["patient_name"] or ""
    if col in ("service", "scan"):
        val = row["service_date" if col == "service" else "scandate"]
        return "" if val is None else _fmt_dob(val)
    if col == "!":
        return _format_priority(row["priority"])
    if col == "type":
        # The file's format from its name's extension; doc_type does not
        # track it (types 3 and 5 are both scanned TIFFs, 1 and 104 both
        # PDFs). No extension (no file_name) renders empty.
        name = row["file_name"] or ""
        ext = name.rpartition(".")[2].lower() if "." in name else ""
        return "tiff" if ext == "tif" else ext
    if col == "review":
        return _format_review(row["review"])
    if col == "downloaded":
        val = to_pacific(row["downloaded"])
        if val is None:
            return ""
        hour = val.hour % 12 or 12
        return f"{val.month}/{val.day} {hour}:{val.minute:02d} {'am' if val.hour < 12 else 'pm'}"
    return _plain_cell(row, col)


def _dbean_row_extra(row):
    """Per-row fields that are not display columns, for dbean.html's
    render/createdRow hooks: the patient MRN (patient link), the raw
    review status (the display "review" column is its text rendering), the
    raw doc_type code (shown on hover over the type cell), the doc_id plus
    custom_name (the doc_id goes on hover over the doc cell when the custom
    name is shown), and file (1 when the doc's file can be viewed — the
    original, or its converted PDF — so the doc cell links to
    /dbean/file)."""
    return {
        "mrn": row["mrn"],
        "review_int": row["review"],
        "doc_type": row["doc_type"],
        "doc_id": row["doc_id"],
        "custom_name": row["custom_name"],
        "file": 1 if (row["path"] or row["pdf_path"]) else 0,
    }


def _fmt_lab_date(val):
    """ISO yyyy-mm-dd -> m/d/yy (the old client-side display); other values
    pass through unchanged."""
    m = re.fullmatch(r"(\d{4})-(\d{2})-(\d{2})", str(val))
    if not m:
        return str(val)
    return f"{int(m[2])}/{int(m[3])}/{m[1][2:]}"


def _fmt_lab_time(val):
    """'3:05 PM' -> '3:05 pm' (the old client-side display); other values
    pass through unchanged."""
    m = re.fullmatch(r"(\d{1,2}):(\d{2})\s+([AP])\s?M", str(val).strip(),
                     re.IGNORECASE)
    if not m:
        return str(val)
    return f"{int(m[1])}:{m[2]} {m[3].lower()}m"


def _lab_cell(row, col):
    """Display text for one lab cell, mirroring the old server-rendered /lab
    body: dates are formatted here (the client shows them as-is), while the
    patient/result links and the unreviewed bold rule are built client-side
    in lab.html from the row's extra fields (see _lab_row_extra). None
    renders as the empty string."""
    if col == "collected":
        parts = [
            fmt(v)
            for v, fmt in ((row["coll_date"], _fmt_lab_date),
                           (row["coll_time"], _fmt_lab_time))
            if v not in (None, "")
        ]
        return " ".join(parts)
    if col in ("date", "result_date"):
        val = row[col]
        return "" if val in (None, "") else _fmt_lab_date(val)
    if col == "type":
        return _format_lab_type(row[col])
    if col == "O":
        return _format_encounter_type(row["encounter_type"])[0]
    if col == "!":
        return _format_priority(row["priority"])
    if col == "patient":
        return row["patientname"] or ""
    if col == "lab":
        return _format_from_lab(row["from_lab_id"])
    if col == "status":
        return "" if row["interface_status"] is None else str(row["interface_status"])
    if col == "result":
        # "view" when the result is stored, or when it has been received at
        # the interface (result_date) and just needs pulling from the lab
        # interface; lab.html builds the link (with the data-fetched flag
        # from _lab_row_extra) from the non-empty text.
        if row[col] or row["result_date"]:
            return "view"
        return ""
    val = row[col]
    return "" if val is None else str(val)


def _lab_row_extra(row):
    """Per-row fields that are not display columns, for lab.html's
    render/createdRow hooks: the patient MRN (patient link), the raw
    unreviewed-rule inputs (the display "status" column is
    interface_status, not this int status), and whether the result is
    stored (result_fetched = 1) or only received at the interface (0,
    needs a fetch from the lab interface)."""
    return {
        "mrn": row["mrn"],
        "status_int": row["status"],
        "from_lab": row["from_lab_id"],
        "result_fetched": 1 if row["result"] else 0,
    }


@app.route("/api/lab")
async def api_lab():
    """Server-side DataTables endpoint for /lab.

    Like /api/encounter, plus an optional unreviewed= query param: any
    nonempty value serves and counts only the LAB_FILTERS["unreviewed"]
    rows. An empty or absent value serves the table unfiltered.
    """
    if not session.get("logged_in"):
        return "unauthorized", 401

    where, where_args = None, {}
    if (request.args.get("unreviewed") or "").strip():
        where, where_args = LAB_FILTERS["unreviewed"]

    return jsonify(await _data_table_payload(
        "lab", LAB_COLUMNS,
        page_length=LAB_PAGE_LENGTH,
        max_page_length=LAB_MAX_PAGE_LENGTH,
        order_by=LAB_ORDER_BY,
        default_order=LAB_DEFAULT_ORDER,
        cell=_lab_cell,
        row_extra=_lab_row_extra,
        where=where,
        where_args=where_args,
    ))


@app.route("/api/dbean")
async def api_dbean():
    """Server-side DataTables endpoint for /dbean.

    Like /api/lab, plus an optional outstanding= query param: any nonempty
    value serves and counts only the DBEAN_FILTERS["outstanding"] rows
    (review = 0, the documents not reviewed yet). An empty or absent value
    serves the table unfiltered.
    """
    if not session.get("logged_in"):
        return "unauthorized", 401

    where, where_args = None, {}
    if (request.args.get("outstanding") or "").strip():
        where, where_args = DBEAN_FILTERS["outstanding"]

    return jsonify(await _data_table_payload(
        "review_doc", DBEAN_COLUMNS,
        page_length=DBEAN_PAGE_LENGTH,
        max_page_length=DBEAN_MAX_PAGE_LENGTH,
        order_by=DBEAN_ORDER_BY,
        default_order=DBEAN_DEFAULT_ORDER,
        cell=_dbean_cell,
        row_extra=_dbean_row_extra,
        where=where,
        where_args=where_args,
    ))


# Columns of the Message table shown on /messages, in display order.
MESSAGE_COLUMNS = [
    "created_at", "from_number", "body",
]

# UI labels for the columns (defaults to the column name).
MESSAGE_COLUMN_LABELS = {"body": "message"}

PACIFIC = ZoneInfo("America/Los_Angeles")


def to_pacific(val):
    """Convert a UTC datetime (stored value) to Pacific Time; naive values are
    assumed to be UTC."""
    if val is None:
        return None
    if val.tzinfo is None:
        val = val.replace(tzinfo=timezone.utc)
    return val.astimezone(PACIFIC)


def format_phone(num):
    """Format a phone number for display: strip "+1" and dash the digits
    (e.g. "+16106182100" -> "610-618-2100")."""
    if not num:
        return ""
    digits = re.sub(r"\D", "", num)
    if len(digits) == 11 and digits.startswith("1"):
        digits = digits[1:]
    if len(digits) == 10:
        return f"{digits[:3]}-{digits[3:6]}-{digits[6:]}"
    return num


@app.route("/messages")
async def messages_page():
    """All Twilio webhook messages, newest first."""
    if not session.get("logged_in"):
        return _login_redirect()

    async with async_session() as db:
        rows = (await db.exec(select(Message).order_by(Message.created_at.desc()))).all()

    body_rows = []
    for m in rows:
        tds = []
        for col in MESSAGE_COLUMNS:
            if col == "created_at":
                val = to_pacific(getattr(m, col))
                if val is None:
                    text = ""
                else:
                    hour = val.hour % 12 or 12
                    text = f"{val.month}/{val.day} {hour}:{val.minute:02d} {'am' if val.hour < 12 else 'pm'}"
            else:
                val = getattr(m, col)
                if val is None:
                    text = ""
                elif col.endswith("_number"):
                    text = format_phone(val)
                else:
                    text = str(val)
            tds.append(f"<td>{html.escape(text)}</td>")
        body_rows.append("      <tr>" + "".join(tds) + "</tr>")

    header = "".join(f"<th>{html.escape(MESSAGE_COLUMN_LABELS.get(c, c))}</th>" for c in MESSAGE_COLUMNS)
    return await render_template("messages.html", header=header, body="\n".join(body_rows))


def _fmt_appt_time(val):
    """'14:05' (encounter.appt_start, facility-local) -> '2:05 pm';
    other values pass through unchanged."""
    m = re.fullmatch(r"(\d{1,2}):(\d{2})", str(val).strip())
    if not m:
        return str(val)
    hour = int(m[1])
    return f"{hour % 12 or 12}:{m[2]} {'am' if hour < 12 else 'pm'}"


def _fmt_block_time(val):
    """A block boundary (timestamptz, facility-local wall clock) ->
    '2:05 pm' in Pacific Time; None renders as the empty string."""
    if val is None:
        return ""
    pt = to_pacific(val)
    hour = pt.hour % 12 or 12
    return f"{hour}:{pt.minute:02d} {'am' if pt.hour < 12 else 'pm'}"


def _short_visit_type(val):
    """'Annual Visit (ANN VISIT)' -> 'ANN VISIT': when a visit type stores a
    long name with the short name in parens, show only the short name.
    None renders as the empty string; other values pass through unchanged."""
    if val is None:
        return ""
    m = re.fullmatch(r".*\(([^)]*)\)", str(val))
    return m[1] if m else str(val)


@app.route("/schedule")
async def schedule_page():
    """One day's schedule, read from the local tables (ingest_encounters()
    writes them from the ECW Resource Scheduling feed; no ECW fetch here):
    the day's encounters and calendar blocks, earliest start first, with
    patient names joined from the patient table (an encounter whose patient
    is not stored shows its MRN, still linking to the patient page).

    ?date=YYYY-MM-DD picks the day (today, Pacific time, when absent); the
    heading's prev/next links walk it."""
    if not session.get("logged_in"):
        return _login_redirect()

    raw = (request.args.get("date") or "").strip()
    if raw:
        try:
            d = datetime.strptime(raw, "%Y-%m-%d").date()
        except ValueError:
            return "bad date", 400
    else:
        d = datetime.now(PACIFIC).date()

    async with engine.connect() as conn:
        # The day's encounters, with the patient's name (LEFT JOIN: an
        # encounter whose patient is not stored shows its MRN only).
        enc_rows = (await conn.execute(
            sa_text("SELECT e.id, e.mrn, e.visittype, e.reason, e.appt_start, "
                    "e.status, e.new_pt, e.general_notes, p.name "
                    "FROM encounter e LEFT JOIN patient p ON p.mrn = e.mrn "
                    "WHERE e.date = :d"),
            {"d": d},
        )).fetchall()
        # The day's calendar blocks. Boundaries are stored facility-local
        # (America/Los_Angeles), so the day filter matches that wall clock.
        blk_rows = (await conn.execute(
            sa_text("SELECT start, \"end\", title, comments FROM block "
                    "WHERE (start AT TIME ZONE 'America/Los_Angeles')::date = :d"),
            {"d": d},
        )).fetchall()

    # Merge the two lists, earliest start first: an encounter's appt_start
    # is a zero-padded 'HH:MM' string, so it compares like a block's
    # Pacific 'HH:MM'; an encounter with no stored time sorts last.
    items = []
    for r in enc_rows:
        r = r._mapping
        items.append({"kind": "encounter", "row": r,
                      "sort": r["appt_start"] or "99:99"})
    for r in blk_rows:
        r = r._mapping
        pt = to_pacific(r["start"])
        items.append({"kind": "block", "row": r,
                      "sort": f"{pt.hour:02d}:{pt.minute:02d}"})
    items.sort(key=lambda i: i["sort"])

    body_rows = []
    for item in items:
        r = item["row"]
        if item["kind"] == "encounter":
            pt_cell = (
                f'<a href="/patient?mrn={r["mrn"]}">{html.escape(r["name"] or str(r["mrn"]))}</a>'
                if r["mrn"] is not None else html.escape(r["name"] or "")
            )
            tds = [
                f"<td>{html.escape(_fmt_appt_time(r['appt_start']) if r['appt_start'] else '')}</td>",
                f"<td>{pt_cell}</td>",
                f"<td>{html.escape(r['reason'] or '')}</td>",
                f"<td>{html.escape(_short_visit_type(r['visittype']))}</td>",
                f"<td>{html.escape(r['status'] or '')}</td>",
                f"<td>{'!' if r['new_pt'] else ''}</td>",
                f"<td>{html.escape(r['general_notes'] or '')}</td>",
                f'<td><a href="/encounter?id={r["id"]}">{r["id"]}</a></td>',
            ]
        else:
            # Calendar block: the time span and the title double as the
            # patient columns; the comments take the notes column.
            span = f"{_fmt_block_time(r['start'])} - {_fmt_block_time(r['end'])}"
            tds = [
                f"<td>{html.escape(span)}</td>",
                f"<td>{html.escape(r['title'] or '')}</td>",
                "".join("<td></td>" for _ in range(4)),
                f"<td>{html.escape(r['comments'] or '')}</td>",
                "<td></td>",
            ]
        body_rows.append("      <tr>" + "".join(tds) + "</tr>")

    header = "".join(
        f"<th>{html.escape(c)}</th>"
        for c in ("time", "patient", "reason", "visit", "status", "!", "notes", "encounter")
    )
    heading = d.strftime("%A, %B %d, %Y")
    return await render_template(
        "schedule.html", heading=heading, date=d.isoformat(),
        prev_date=(d - timedelta(days=1)).isoformat(),
        next_date=(d + timedelta(days=1)).isoformat(),
        today_date=datetime.now(PACIFIC).date().isoformat(),
        header=header, body="\n".join(body_rows),
    )


@app.route("/upload")
async def upload_page():
    if not session.get("logged_in"):
        return _login_redirect()
    UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
    return await render_template("upload.html")


@app.route("/upload", methods=["POST"])
async def upload_files():
    """Save the files from a multipart upload (form field "files") to UPLOAD_DIR."""
    if not session.get("logged_in"):
        return "unauthorized", 401
    files = (await request.files).getlist("files")
    if not files:
        return "no files", 400
    UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
    saved = []
    for f in files:
        name = secure_filename(f.filename)
        if not name:
            return "bad filename", 400
        # Never clobber an existing file: insert a counter before the suffix.
        if (UPLOAD_DIR / name).exists():
            stem, dot, suffix = name.rpartition(".")
            if not dot:
                stem, suffix = name, ""
            i = 1
            while (UPLOAD_DIR / f"{stem}-{i}.{suffix}" if suffix else UPLOAD_DIR / f"{stem}-{i}").exists():
                i += 1
            name = f"{stem}-{i}.{suffix}" if suffix else f"{stem}-{i}"
        await f.save(str(UPLOAD_DIR / name))
        saved.append(name)
    return jsonify({"ok": True, "files": saved})


@app.route("/api/uploads")
async def api_uploads():
    """List the files stored in UPLOAD_DIR, newest first."""
    if not session.get("logged_in"):
        return "unauthorized", 401
    UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
    files = []
    for p in UPLOAD_DIR.iterdir():
        if not p.is_file():
            continue
        st = p.stat()
        files.append({
            "name": p.name,
            "size": st.st_size,
            "mtime": datetime.fromtimestamp(st.st_mtime).isoformat(timespec="seconds"),
        })
    files.sort(key=lambda f: f["mtime"], reverse=True)
    return jsonify(files)


# --- Maildir viewer (/mail, /mail/threads/<id>) ---------------------------
# The /mail page is the thread view: served by DataTables from /api/mail,
# which pages, sorts and searches the mail_thread table (models.py
# MailThread) on server-side, one row per conversation; mail_index.py
# builds it offline from the maildir at MAILDIR_PATH (parsing all the
# message files per request was too slow) by grouping the messages'
# Message-ID/In-Reply-To/References headers into threads. Rerun
# mail_index.py to pick up new mail; that same run refreshes the mail
# table too, which the /mail/threads/<id> page reads its messages from -
# including each message's body (text, and HTML with its cid: images
# rewritten to the /mail/<key>/cid/<idx> route), To/Cc headers and
# attachment metadata (name, MIME type, size), so neither page parses a
# message file. Only the attachment, cid-part and HTML-body serving read
# the maildir itself (those payloads are not indexed); the HTML-body
# route parses a message to know its cid parts' types (a part the
# browser cannot display is decoded to a JPEG, cached on disk, or
# offered as a download); the mailbox module does plain blocking file
# reads, so that runs in a worker thread to keep the event loop free.
MAILDIR_PATH = "/srv/allen/large/mail"

MAILDIR_NOT_FOUND = ("<h1>Error</h1>"
                     "<p>Maildir not found: /srv/allen/large/mail</p>", 404)

# The /mail pages' DB lookups run in worker threads (the maildir reads are
# blocking), so they use a sync engine: the one place the app reads the
# mail tables outside the DataTables endpoints.
mail_sync_engine = create_engine(DATABASE_URL)


def _open_maildir() -> mailbox.Maildir:
    if not os.path.isdir(MAILDIR_PATH):
        raise FileNotFoundError(f"Maildir not found: {MAILDIR_PATH}")
    return mailbox.Maildir(MAILDIR_PATH, factory=None, create=False)


def _parse_message(raw_bytes: bytes):
    return email.message_from_bytes(raw_bytes, policy=default)


def _fmt_size(n: int) -> str:
    """A byte count as the /mail pages show it: a message's file size in
    the thread view's meta line, an attachment's size in its list entry."""
    return f"{n / 1024:.0f} KiB" if n >= 1024 else f"{n} B"


def _iter_attachment_parts(msg):
    """The message's attachment parts in the shared walk order of
    mail_index.iter_attachment_parts (the single source of truth, used
    by the mail.attach index and this route alike): the
    attachment-disposition parts plus the filename-carrying inline parts
    the body does not embed by Content-ID, skipping parts without a
    decodable payload."""
    yield from iter_attachment_parts(msg)


def _mail_attachment(msg, idx: int):
    """The idx-th attachment of a parsed message (same order as the
    mail.attach index mail_index.py stores): its raw bytes, display name
    and MIME type."""
    for i, part in enumerate(_iter_attachment_parts(msg)):
        if i == idx:
            return (part.get_payload(decode=True),
                    part.get_filename() or f"attachment-{i + 1}",
                    part.get_content_type())
    raise IndexError(idx)


# Columns of the mail_thread table shown on /mail, in display order.
# has_attach (right before the date) is thread-level - true when any
# message of the thread has attachments - and is display-only: the page
# shows a paperclip for it, and the /mail search does not filter on it.
# The other columns have the same names the mail table uses, so the
# search parsing (mail_search.py) and the cell rendering work on both.
# date is the thread's most recent message's date (its last activity),
# which the page orders newest-first. Labels are not a display column:
# mail.html merges them into the subject cell, next to the message count
# ("xN"), shown only when the thread has more than one message.
MAIL_COLUMNS = ["sender", "subject", "has_attach", "date"]

# Order used when the client sends no valid sort: most recently active
# thread first (id breaks date ties; thread ids are arbitrary message-ids,
# so that tie-break is display-only).
MAIL_DEFAULT_ORDER = "date DESC NULLS LAST, id DESC"

# The /mail client requests this many rows per page...
MAIL_PAGE_LENGTH = 100
# ...and the API never serves more than this per request (DataTables treats
# a negative length as "all rows", which must not stream the whole table).
MAIL_MAX_PAGE_LENGTH = 1000


def _display_sender(raw) -> str:
    """Display form of a From header: the display name, unquoted, when
    there is one ("Lilly USA, LLC" <lilly@hcp.lilly.com> shows as
    'Lilly USA, LLC'; senders wrap names in quotes, which parseaddr
    strips), otherwise the bare address (a name identical to the
    address, e.g. "arandcredit@..." <arandcredit@...>, is not a name)."""
    name, addr = parseaddr(str(raw))
    if name and name != addr:
        return name
    return addr or name or str(raw)


def _mail_cell(row, col):
    """Display text for one mail cell: date shows M/D/YY (e.g. 5/28/15);
    sender shows the display name or bare address (see _display_sender);
    None renders as the empty string (mail.html renders a blank subject as
    '(no subject)' and merges the labels into the subject cell)."""
    val = row[col]
    if val is None:
        return ""
    if col == "has_attach":
        # The /mail page's paperclip column (mail.html gives it a fixed
        # width): the emoji when any message of the thread has
        # attachments, the empty cell when none do.
        return "\U0001F4CE" if val else ""
    if col == "date":
        return f"{val.month}/{val.day}/{val.year % 100:02d}"
    if col == "sender":
        return _display_sender(val)
    return str(val)


def _mail_row_extra(row):
    """Per-row fields that are not display columns, for mail.html's render
    hook and row-click handler: the thread id the row navigates to, the
    message count (shown next to the subject when the thread has more than
    one message) and the labels, which mail.html shows in the subject
    cell."""
    return {"id": row["id"], "count": row["count"],
            "label": list(row["label"] or [])}


# Distinct label set of the thread table. Labels apply at the thread
# level and only change when an offline run (mail_index.py, with or
# without --labels) rewrites the tables, so the result is cached for
# the process lifetime.
_ALL_LABELS: list[tuple[str, int]] | None = None


def _all_labels() -> list[tuple[str, int]]:
    """The thread table's labels as (label, depth) pairs in label-tree
    display order: each label immediately followed by the labels nested
    under it (recursively, each level sorted) — labels apply at the
    thread level, so this is also the set the /mail page searches and
    filters by. /mail and its detail pages render it as the label tree in
    their left sidebar (a nested label indented one level per path
    segment, right under its parent: plain sorting would interleave it
    among the parent's siblings, e.g. 'landley/landley claim' after
    'landley pt', misreading it as one of their children). A nested label
    whose parent is not itself a label is not reached by the walk and is
    listed at the end, at its own depth. Cached in _ALL_LABELS."""
    global _ALL_LABELS
    if _ALL_LABELS is None:
        with Session(create_engine(DATABASE_URL)) as s:
            rows = s.execute(sa_text(
                "SELECT DISTINCT x FROM mail_thread, unnest(label) x ORDER BY x"
            )).all()
        labels = [r[0] for r in rows]
        ordered: list[tuple[str, int]] = []

        def place(prefix: str, depth: int) -> None:
            base = prefix + "/" if prefix else ""
            for lbl in sorted(l for l in labels
                              if l.startswith(base)
                              and "/" not in l[len(base):]):
                ordered.append((lbl, depth))
                place(lbl, depth + 1)

        place("", 0)
        placed = {l for l, _ in ordered}
        ordered += [(l, l.count("/")) for l in sorted(set(labels) - placed)]
        _ALL_LABELS = ordered
    return _ALL_LABELS


@app.route("/mail")
async def mail_page():
    """The thread table: one row per conversation of the maildir (the
    mail_thread table mail_index.py builds from the messages' Message-ID/
    In-Reply-To/References headers). Rows are fetched by DataTables from
    /api/mail, which does the paging, sorting and search server-side (100
    rows per page); clicking a row opens /mail/threads/&lt;id&gt; with the
    thread's messages, and rerunning mail_index.py picks up new mail."""
    if not session.get("logged_in"):
        return _login_redirect()
    try:
        async with engine.connect() as conn:
            row = (await conn.execute(sa_text(
                "SELECT COUNT(*), MAX(indexed) FROM mail_thread"
            ))).fetchone()
        # Both queries touch mail tables, so both live in the try:
        # a missing table is the same "not built yet" error either way.
        labels = await asyncio.to_thread(_all_labels)
    except ProgrammingError:
        # The mail tables have not been built yet.
        return ("<h1>Error</h1><p>mail table not built yet; "
                "run <code>python3 mail_index.py</code></p>"), 500

    return await render_template(
        "mail.html", path=MAILDIR_PATH,
        columns=MAIL_COLUMNS, total=row[0],
        indexed=_fmt_datetime(row[1]),
        labels=labels,
        # Pre-fills the search box: the label tree's links (and the
        # detail pages') land on /mail?search=label:....
        search=(request.args.get("search") or ""),
    )


@app.route("/api/mail")
async def api_mail():
    """Server-side DataTables endpoint for /mail, served from the
    mail_thread table (one row per conversation).

    The client sends draw, start, length, search[value] and
    order[i][column]/order[i][dir]; the response is
    {draw, recordsTotal, recordsFiltered, data}. search[value] is the
    page's own search box (the stock DataTables one is hidden); its
    contents are parsed in mail_search.py: label:NAME tokens are exact
    label filters (labels with spaces arrive double-quoted),
    before:/after: tokens bound the thread's date (its most recent
    message's date) to a day, and everything else is a literal substring,
    case-insensitive, against the thread's subject (its oldest
    message's, Re:/Fwd: prefixes stripped), sender, recipients (the
    To/Cc headers of its messages) and labels; the conditions AND
    together. With any of them recordsFiltered differs
    from recordsTotal, otherwise they are equal.
    """
    if not session.get("logged_in"):
        return "unauthorized", 401

    where, where_args = where_for(request.args.get("search[value]") or "")

    return jsonify(await _data_table_payload(
        "mail_thread", MAIL_COLUMNS,
        page_length=MAIL_PAGE_LENGTH,
        max_page_length=MAIL_MAX_PAGE_LENGTH,
        default_order=MAIL_DEFAULT_ORDER,
        cell=_mail_cell,
        row_extra=_mail_row_extra,
        where=where,
        where_args=where_args,
    ))


@app.route("/mail/threads/<path:tid>")
async def mail_thread_page(tid: str):
    """One conversation thread: its messages oldest first (messages without
    a Date header last), each showing its meta line (date/time, sender,
    size) and, expanded, its attachments and body - the message's HTML
    body, when it has one, in a sandboxed iframe (no scripts, no forms,
    no popups) that auto-sizes to its content and shows its embedded
    cid: images (served from the maildir at /mail/<key>/cid/<idx>), the
    plain text a click away under 'plain text'; the subject is not
    shown as its own line — the meta line's hover popup carries it
    (as plain text; the thread view is the only message view) alongside
    the recipient name(s)/address(es). Clicking the meta line collapses
    the message down to sender, date/time and one line of its body (the
    body with newlines replaced by spaces, overflowing with an
    ellipsis). The expanded meta line shows the sender in full (name and
    address, e.g. "Susanti Sutiono <ssmmgo@gmail.com>"). The thread's
    labels apply at the thread level: they are shown once, under the
    heading (not per message). The thread id is the URL-decoded <path:tid>
    (thread ids are message-ids, which contain <, >, +, = and @)."""
    if not session.get("logged_in"):
        return _login_redirect()

    def load() -> dict | None:
        with Session(mail_sync_engine) as s:
            trow = s.execute(sa_text(
                "SELECT id, subject, sender, count, date, label "
                "FROM mail_thread WHERE id = :id"
            ), {"id": tid}).first()
            if not trow:
                return None
            msgs = s.execute(sa_text(
                'SELECT key, sender, subject, date, size, "to", cc, body, '
                'body_html, attach '
                "FROM mail WHERE thread = :id "
                "ORDER BY date IS NOT NULL, date, key"
            ), {"id": tid}).all()
        # The bodies, attachment metadata and recipients come from the
        # mail table (mail_index.py indexes them from the message files),
        # so this page no longer opens the maildir at all - only the
        # attachment downloads do. The DB lookups run in this worker
        # thread (see mail_sync_engine).
        items = []
        for m in msgs:
            body = m.body or ""
            # One line of the body: every whitespace run replaced by a
            # single space. What the message collapses to (the page shows
            # it as one line, overflowing with an ellipsis).
            first = " ".join(body.split())
            items.append({
                "key": m.key,
                # Date plus time (M/D/YY H:MM) for the meta line.
                "date": (f"{m.date.month}/{m.date.day}/{m.date.year % 100:02d} "
                         f"{m.date:%H:%M}" if m.date else ""),
                "sender": (_display_sender(m.sender) if m.sender
                           else "(unknown sender)"),
                # The From header as delivered: full name and address
                # ("Susanti Sutiono <ssmmgo@gmail.com>"); shown while the
                # message is expanded, the bare display name when it is
                # collapsed.
                "sender_full": (m.sender or "").strip(),
                "subject": m.subject or "(no subject)",
                "size": _fmt_size(m.size or 0),
                # Recipient line(s) for the meta line's hover popup: the
                # To and Cc headers as delivered.
                "recipient": m.to or "",
                "cc": m.cc or "",
                # The message's attachments (name, MIME type, size); the
                # list's order is the /mail/<key>/attach/<idx> route's.
                "attachments": [{"name": a["name"], "type": a["type"],
                                  "size": _fmt_size(a["size"]),
                                  # A part the browser cannot display:
                                  # the main link serves it decoded to a
                                  # JPEG (with rawpy installed), the
                                  # 'original file' link its original
                                  # bytes.
                                  "raw_link": _decodable_image(a["type"])}
                                 for a in (m.attach or [])],
                "body": body,
                # The message's HTML body (mail.body_html): rendered in
                # the sandboxed iframe at /mail/<key>/html when present,
                # the plain text the fallback view.
                "body_html": m.body_html,
                "first": first or "(no body)",
            })
        return {
            "tid": trow.id,
            # The thread id is a message-id: full of characters a URL path
            # must percent-encode, so the links are pre-encoded here.
            "tid_href": "/mail/threads/" + quote(trow.id, safe=""),
            "subject": trow.subject or "(no subject)",
            "sender": _display_sender(trow.sender) if trow.sender else "",
            "count": trow.count,
            # The thread's label set (labels apply at the thread level):
            # shown under the heading, instead of per-message labels.
            "thread_label": list(trow.label or []),
            "messages": items,
            "labels": _all_labels(),
        }

    try:
        info = await asyncio.to_thread(load)
    except ProgrammingError:
        # The mail tables have not been built yet.
        return ("<h1>Error</h1><p>mail table not built yet; "
                "run <code>python3 mail_index.py</code></p>"), 500
    if info is None:
        abort(404)

    return await render_template("mail_thread.html", **info)


@app.route("/mail/<path:key>/attach/<int:idx>")
async def mail_attachment(key: str, idx: int):
    """Serve the idx-th attachment of one maildir message, where idx is the
    position in the thread view's attachment list (the /mail/threads/<id>
    page lists attachments in this same order). A part whose bytes a
    browser can show is served inline (Content-Disposition: inline), so
    the browser shows it - PDFs, images, etc. - instead of downloading
    it (the bytes' real format is sniffed, a part's declared type is
    not to be trusted); a camera raw or .tif scan the browser cannot
    show is decoded to a JPEG and shown the same way, the part's
    original bytes served with ?raw=1; anything else the browser cannot
    display is served as a download."""
    if not session.get("logged_in"):
        return _login_redirect()

    def load():
        mbox = _open_maildir()
        if key not in mbox:
            raise KeyError(key)
        msg = _parse_message(mbox.get_bytes(key))
        return _mail_attachment(msg, idx)

    try:
        data, filename, ctype = await asyncio.to_thread(load)
    except FileNotFoundError:
        return MAILDIR_NOT_FOUND
    except KeyError:
        abort(404)
    except IndexError:
        abort(404)

    return await _mail_part_response(
        data, filename, ctype, raw=request.args.get("raw") == "1")


# The thread view's HTML bodies' iframe is served the email's own HTML
# (mail.body_html, mail_index.py's rewrite already pointing its cid:
# images at /mail/<key>/cid/<idx>): the frame is sandboxed (no scripts,
# no forms, no popups, no navigation), and the CSP header on its own
# response is a second wall - the parent page's CSP can't govern it.
# The body's cid parts a browser cannot display are adjusted before
# serving (see mail_body_html).
MAIL_BODY_HTML_CSP = (
    "default-src 'none'; img-src * data:; media-src * data:; "
    "style-src 'unsafe-inline'; font-src * data:; frame-src 'none'; "
    "base-uri 'none'; form-action 'none'"
)


@app.route("/mail/<path:key>/html")
async def mail_body_html(key: str):
    """The message's HTML body as mail_index.py stored it in
    mail.body_html: decoded, its cid: references already rewritten to
    this app's /mail/<key>/cid/<idx> route, so the body's embedded
    images (a photo pasted into the compose box on Gmail) load from the
    maildir. A cid part the browser cannot show is adjusted for first:
    a camera raw or .tif scan it cannot display - whatever its declared
    type says (the parts' bytes are sniffed, see _sniff_image_kind) -
    is decoded to a JPEG the body's <img> shows (a link to the part's
    original bytes is added after the tag), a part the decoder cannot
    read replaces the <img> tag with a download link, since the route
    serves the part as a download then. Served to the thread view's
    sandboxed iframe."""
    if not session.get("logged_in"):
        return _login_redirect()

    def load():
        with Session(mail_sync_engine) as s:
            body = s.execute(sa_text(
                "SELECT body_html FROM mail WHERE key = :key"),
                {"key": key}).scalar_one_or_none()
        if body is None:
            return None, []
        # The message's cid parts and how the body's <img> tags that
        # reference them are adjusted: displayable types need none, an
        # image type a browser cannot display is decoded to a JPEG by
        # the /cid/ route (with rawpy installed), the rest are replaced
        # by download links below (the route serves their original
        # bytes as a download). Parsed from the maildir (the parts'
        # metadata is not indexed); when it is gone, the stored body is
        # served as-is (its /cid/ route 404s the images).
        try:
            mbox = _open_maildir()
            if key not in mbox:
                return body, []
            msg = _parse_message(mbox.get_bytes(key))
        except FileNotFoundError:
            return body, []
        parts = []
        for i, part in enumerate(iter_cid_parts(msg)):
            ctype = part.get_content_type()
            payload = part.get_payload(decode=True) or b""
            if ctype.startswith("image/"):
                # The part's declared type is not to be trusted (see
                # _sniff_image_kind): its bytes decide whether the body's
                # <img> tag can show it. A TIFF container (a .dng, a
                # .tif) the route decodes to a JPEG keeps the tag, a
                # link to the part's original bytes after it (with
                # rawpy installed; without it a .dng the tag breaks, the
                # link still downloads the part).
                kind = _sniff_image_kind(payload)
                if kind in IMAGE_KIND_INLINE:
                    continue
                if kind == "tiff":
                    parts.append((i, "raw"))
                    continue
            parts.append((i, "link",
                          part.get_filename() or f"cid-part-{i + 1}",
                          ctype, _fmt_size(len(payload))))
        return body, parts

    try:
        body, parts = await asyncio.to_thread(load)
    except ProgrammingError:
        return ("<h1>Error</h1><p>mail table not built yet; "
                "run <code>python3 mail_index.py</code></p>"), 500
    if body is None:
        abort(404)
    for part in parts:
        i, kind = part[0], part[1]
        # The <img> tag the body's rewrite pointed at this cid part's
        # route (its src is the only attribute that matters; the tag's
        # other attributes are dropped with the tag on replacement).
        tag = (r'(<img\b(?=[^>]*\bsrc\s*=\s*(["\'])?/mail/'
               + re.escape(key) + r'/cid/' + str(i) + r'\2)[^>]*>)')
        if kind == "raw":
            # Kept (the /cid/ route decodes the part to a JPEG the tag
            # shows), a link to the part's original bytes after it.
            body = re.sub(
                tag, lambda m, i=i: (m.group(1)
                                     + f'<a href="/mail/{key}/cid/{i}?raw=1">'
                                       'original file</a>'),
                body)
        else:
            # Replaced by a link to the part's original bytes, which
            # the /cid/ route serves as a download.
            _, _, name, ctype, size = part
            body = re.sub(
                tag,
                (f'<a href="/mail/{key}/cid/{i}">{html.escape(name)} '
                 f'({html.escape(ctype)}, {size}) &mdash; download</a>'),
                body)
    return Response(body, content_type="text/html; charset=utf-8",
                    headers={"Content-Security-Policy": MAIL_BODY_HTML_CSP})


@app.route("/mail/<path:key>/cid/<int:idx>")
async def mail_cid_part(key: str, idx: int):
    """Serve the idx-th content-id part of one maildir message (idx in
    the message's content-id parts' walk order, the shared walk of
    mail_index.py's body_html rewrite and this route). A part whose
    bytes a browser can show goes inline (its real format sniffed, the
    declared type not to be trusted), so the thread view's HTML body
    shows its embedded images; a camera raw or .tif scan the browser
    cannot show is decoded to a JPEG the body's <img> shows, the part's
    original bytes served with ?raw=1; anything else the browser cannot
    display is served as a download."""
    if not session.get("logged_in"):
        return _login_redirect()

    def load():
        mbox = _open_maildir()
        if key not in mbox:
            raise KeyError(key)
        msg = _parse_message(mbox.get_bytes(key))
        for i, part in enumerate(iter_cid_parts(msg)):
            if i == idx:
                return (part.get_payload(decode=True),
                        part.get_filename() or f"cid-part-{i + 1}",
                        part.get_content_type())
        raise IndexError(idx)

    try:
        data, filename, ctype = await asyncio.to_thread(load)
    except FileNotFoundError:
        return MAILDIR_NOT_FOUND
    except KeyError:
        abort(404)
    except IndexError:
        abort(404)

    return await _mail_part_response(
        data, filename, ctype, raw=request.args.get("raw") == "1")


@app.route("/login", methods=["GET", "POST"])
async def login():
    if request.method == "POST":
        form = await request.form
        name = form.get("name", "")
        password = form.get("pass", "")
        async with engine.connect() as conn:
            rows = (await conn.execute(
                sa_text("SELECT hash, salt FROM users WHERE name = :name"), {"name": name}
            )).fetchall()
        if rows:
            stored_hash, salt = rows[0]._mapping["hash"], rows[0]._mapping["salt"]
            in_hash = hashlib.pbkdf2_hmac("sha256", password.encode(), bytes.fromhex(salt), PBKDF2_ITERATIONS).hex()
            if hmac.compare_digest(in_hash, stored_hash):
                session["logged_in"] = True
                session["user"] = name
                # Back to the page the login was asked from (next, a local
                # path only, so a hand-crafted one can't redirect off-site);
                # /report when there is none (the direct-visit case).
                next_url = request.args.get("next", "")
                if next_url.startswith("/") and not next_url.startswith("//"):
                    return redirect(next_url)
                return redirect("/report")
        return await render_template("login.html", error="invalid username or password"), 401
    return await render_template("login.html")


@app.route("/logout")
async def logout():
    session.pop("logged_in", None)
    return "logged out"


@app.route("/api/update", methods=["POST"])
async def api_update():
    """Autosave one editable field back to the report and encounter tables."""
    if not session.get("logged_in"):
        return "unauthorized", 401
    data = await request.get_json(silent=True) or {}
    field = data.get("field")
    value = data.get("value")
    enc = data.get("encounter")
    if field not in EDITABLE_COLUMNS or not isinstance(value, str):
        return "bad request", 400
    try:
        enc = int(enc)
    except (TypeError, ValueError):
        return "bad request", 400

    save_value = value
    if field == "due_date":
        if value.strip():
            # Stored as yyyy-mm-dd; the client sends that raw ISO as the
            # value. Invalid dates are rejected and never saved.
            try:
                save_value = parse_due_date(value)
            except ValueError:
                return "invalid due_date", 400
        else:
            # Clearing the due date stores NULL (due_date is a DATE column).
            save_value = None

    async with engine.connect() as conn:
        # field comes from the EDITABLE_COLUMNS whitelist, safe to interpolate
        await conn.execute(sa_text(f"UPDATE report SET {field} = :value WHERE encounter = :encounter"), {"value": save_value, "encounter": enc})
        await conn.execute(sa_text(f"UPDATE encounter SET {field} = :value WHERE id = :encounter"), {"value": save_value, "encounter": enc})
        await conn.commit()

    # Push the new cell value to every connected /report tab so their
    # tables stay in sync without a page refresh. due_date values travel
    # as the raw ISO; clients convert to their mm/dd display themselves.
    payload = {"type": "cell_update", "encounter": enc, "field": field, "value": value}
    await _broadcast_report(json.dumps(payload))
    return {"ok": True}


@app.route("/api/doc", methods=["POST"])
async def api_doc():
    """Autosave the shared notepad's text (one row, id = 1)."""
    if not session.get("logged_in"):
        return "unauthorized", 401
    data = await request.get_json(silent=True) or {}
    body = data.get("body")
    if not isinstance(body, str):
        return "bad request", 400
    user = session.get("user", "unknown")

    async with engine.begin() as conn:
        # Upsert the single row, so a missing row (fresh database) is
        # created on first save.
        await conn.execute(sa_text(
            "INSERT INTO doc (id, body, updated, updated_by) "
            "VALUES (1, :body, now(), :user) "
            "ON CONFLICT (id) DO UPDATE "
            "SET body = :body, updated = now(), updated_by = :user"),
            {"body": body, "user": user})

    # Push the new text to every /doc tab (the editor's own tab already
    # holds it; its client skips the update).
    await _broadcast_doc(json.dumps(
        {"type": "doc_update", "body": body, "updated_by": user}))
    return {"ok": True}


@app.route("/api/claim_info")
async def api_claim_info():
    """Phone details for one claim number (claim_info.py), for the report page's bottom pane."""
    if not session.get("logged_in"):
        return "unauthorized", 401
    try:
        claim = int(request.args.get("claim", ""))
    except (TypeError, ValueError):
        return "bad request", 400

    def _fetch():
        con = psycopg2.connect(PG_DSN)
        try:
            return claim_info(con, str(claim))
        finally:
            con.close()

    info = await asyncio.to_thread(_fetch)
    if not info:
        return "no such claim", 404
    return jsonify(info)


@app.route("/api/lab_result")
async def api_lab_result():
    """Result details (lab.result JSON) for one lab report id, for the /lab table.

    If the result has not been stored yet (NULL) it is pulled lazily from
    the ECW lab interface via db.update_lab_result() (the row's type,
    0 = lab, 1 = imaging; 0 when NULL). The thread opens its own sync
    connection, exactly like db.py's __main__; update_lab_result commits
    itself. The first call of a process may re-login to ECW (JSCrypto
    handshake), which takes a few seconds."""
    if not session.get("logged_in"):
        return "unauthorized", 401
    lab_id = request.args.get("id", "")
    try:
        lab_id = int(lab_id)
    except (TypeError, ValueError):
        return "no such lab", 404
    async with engine.connect() as conn:
        row = (await conn.execute(
            sa_text("SELECT result, type FROM lab WHERE id = :lab_id"),
            {"lab_id": lab_id},
        )).fetchone()
    if row is None:
        return "no such lab", 404
    result, report_type = row[0], row[1]
    if result is None:
        # Result received at the interface but not stored yet: pull it from
        # the ECW lab interface.
        def _fetch():
            with ESession() as esession:
                client = Client(esession)
                with Session(create_engine(DATABASE_URL)) as s:
                    # fresh=True: bypass the cache read so a result that was
                    # unavailable at an earlier fetch is not pinned to "no
                    # result" by a stale cache entry (see update_lab_result).
                    update_lab_result(s, client, lab_id, int(report_type or 0), fresh=True)
        try:
            await asyncio.to_thread(_fetch)
        except Exception:
            # requests failure, imaging-branch asserts, login failure...
            logging.exception(
                "lab %d: failed to fetch result from lab interface", lab_id)
            return "failed to fetch from lab interface", 502
        # Re-read: the fetch stored the result (or the interface had none).
        async with engine.connect() as conn:
            row = (await conn.execute(
                sa_text("SELECT result FROM lab WHERE id = :lab_id"),
                {"lab_id": lab_id},
            )).fetchone()
        result = row[0] if row else None
    if result is None:
        # The interface returned no reports: an empty
        # LabDataDetailJSONArray is a no-op in update_lab_result.
        return "no result available yet", 409
    try:
        return jsonify(json.loads(result))
    except (TypeError, json.JSONDecodeError):
        return "bad result data", 400


@app.route("/api/patient_note", methods=["POST"])
async def api_patient_note():
    """Refresh one patient's yellow sticky note (POST, mrn in the JSON body)
    for the /patient page's refresh button: re-fetches it from the ECW
    interface via db.update_patient_note(), which stores Patient.yellow_note
    and stamps yellow_updated.

    The thread opens its own sync connection, exactly like /api/lab_result;
    update_patient_note commits itself. The first call of a process may
    re-login to ECW (JSCrypto handshake), which takes a few seconds.
    The response carries the new note (always a string; an empty sticky is
    '') plus the same "Sticky updated ..." age/tooltip the page renders on
    load, so the client can update in place."""
    if not session.get("logged_in"):
        return "unauthorized", 401
    data = await request.get_json(silent=True) or {}
    try:
        # Same validation as /patient (mrn.isdigit()): update_patient_note
        # would otherwise upsert a patient row for an arbitrary value.
        mrn = int(data.get("mrn"))
        if not str(mrn).isdigit():
            raise ValueError
    except (TypeError, ValueError):
        return "bad request", 400

    def _fetch():
        with ESession() as esession:
            client = Client(esession)
            with Session(create_engine(DATABASE_URL)) as s:
                return update_patient_note(s, client, mrn)

    try:
        note = await asyncio.to_thread(_fetch)
    except Exception:
        # requests failure, expired-session re-login...
        logging.exception("mrn %d: failed to refresh the sticky note from ECW", mrn)
        return "failed to fetch from ECW", 502
    # Re-read the fresh yellow_updated so the page's "Sticky updated ..."
    # line can be rebuilt exactly like on load.
    async with engine.connect() as conn:
        row = (await conn.execute(
            sa_text("SELECT yellow_updated FROM patient WHERE mrn = :mrn"),
            {"mrn": mrn},
        )).fetchone()
    sticky_updated, sticky_updated_tip = _relative_age(row[0] if row else None)
    return jsonify({
        "note": note,
        "sticky_updated": sticky_updated,
        "sticky_updated_tip": sticky_updated_tip,
    })


@app.route("/api/patient_info", methods=["POST"])
async def api_patient_info():
    """Refresh one patient's info (POST, mrn in the JSON body) for the
    /patient page's refresh button: db.add_patients(refresh=True) re-fetches
    the demographics and insurance from the ECW interface (refresh bypasses
    the response cache) and upserts the patient row.

    The thread opens its own sync connection, exactly like /api/patient_note;
    add_patients commits itself. The first call of a process may re-login to
    ECW (JSCrypto handshake), which takes a few seconds. The response carries
    the new heading and info lines, exactly like the page renders on load,
    so the client can update in place."""
    if not session.get("logged_in"):
        return "unauthorized", 401
    data = await request.get_json(silent=True) or {}
    try:
        # Same validation as /patient (mrn.isdigit()).
        mrn = int(data.get("mrn"))
        if not str(mrn).isdigit():
            raise ValueError
    except (TypeError, ValueError):
        return "bad request", 400

    def _fetch():
        with ESession() as esession:
            client = Client(esession)
            with Session(create_engine(DATABASE_URL)) as s:
                add_patients(s, client, [str(mrn)], refresh=True)

    try:
        await asyncio.to_thread(_fetch)
    except Exception:
        # requests failure, expired-session re-login...
        logging.exception("mrn %d: failed to refresh the patient info from ECW", mrn)
        return "failed to fetch from ECW", 502

    # Re-read the row: the refresh upserted the existing patient, or created
    # the row for one we did not have (search found no patient -> no row).
    async with engine.connect() as conn:
        row = (await conn.execute(
            sa_text("SELECT name, dob, sex, email, insurance, up_phone, "
                    "gr_phone, cell_phone, address, address2, city, state, "
                    "zipcode, updated FROM patient WHERE mrn = :mrn"),
            {"mrn": mrn},
        )).fetchone()
    if row is None:
        return "no such patient", 404
    pt = row._mapping
    name_suffix, info = _patient_info_lines(pt, mrn)
    info_updated, info_updated_tip = _relative_age(pt.get("updated"))
    return jsonify({
        "name": pt["name"],
        "name_suffix": name_suffix,
        "info": info,
        "info_updated": info_updated,
        "info_updated_tip": info_updated_tip,
    })


def _note_eq(a, b):
    """True when two sticky notes are the same (both always strings)."""
    return a == b


@app.route("/api/patient_note_edit", methods=["POST"])
async def api_patient_note_edit():
    """Save the /patient page's in-place sticky edit (POST, JSON body: mrn,
    original, new). Check the sticky against eCW before writing."""
    if not session.get("logged_in"):
        return "unauthorized", 401
    data = await request.get_json(silent=True) or {}
    try:
        # Same validation as /patient (mrn.isdigit()).
        mrn = int(data.get("mrn"))
        if not str(mrn).isdigit():
            raise ValueError
    except (TypeError, ValueError):
        return "bad request", 400
    original = data.get("original")
    new = data.get("new")
    if not isinstance(original, str):
        return "bad request", 400
    if not isinstance(new, str):
        return "bad request", 400
    if original == new:
        return "no change", 400

    def _save():
        with ESession() as esession:
            client = Client(esession)
            # Check the sticky against ECW before updating it: re-fetch the
            # source of truth and confirm it is still what the page loaded,
            # so the edit can't clobber a note that changed in ECW since the
            # page loaded. An empty sticky fetches ''.
            try:
                current = client.fetch_patient_note(mrn)
            except Exception:
                # A transient fetch failure. Treat the sticky as empty, so a
                # non-empty original conflicts and the save is refused.
                current = ''
            if not _note_eq(current, original):
                return "conflict", current
            client.save_patient_note(mrn, new)
            # Persist the note ECW now holds (a cleared note fetches as
            # '') and stamp it.
            try:
                note = client.fetch_patient_note(mrn)
            except IndexError:
                note = ''
            with Session(create_engine(DATABASE_URL)) as s:
                upsert(s, Patient, {
                    'mrn': mrn,
                    'yellow_note': note,
                    'yellow_updated': datetime.now(timezone.utc),
                }, key='mrn')
                s.commit()
        return "saved", note

    try:
        status, note = await asyncio.to_thread(_save)
    except Exception:
        # requests failure, expired-session re-login, ECW save failure...
        logging.exception("mrn %d: failed to save the sticky note to ECW", mrn)
        return "failed to save to ECW", 502
    if status == "conflict":
        # The sticky changed in ECW since this page loaded it.
        return ("sticky changed in ECW since this page loaded; reload and retry",
                409)
    # Re-read the fresh yellow_updated so the page's "Sticky updated ..."
    # line can be rebuilt exactly like on load.
    async with engine.connect() as conn:
        row = (await conn.execute(
            sa_text("SELECT yellow_updated FROM patient WHERE mrn = :mrn"),
            {"mrn": mrn},
        )).fetchone()
    sticky_updated, sticky_updated_tip = _relative_age(row[0] if row else None)
    return jsonify({
        "note": note,
        "sticky_updated": sticky_updated,
        "sticky_updated_tip": sticky_updated_tip,
    })


@app.route("/api/new_appt", methods=["POST"])
async def api_new_appt():
    """Book one appointment for the /unreviewed page's schedule button
    (POST, JSON body: mrn, date MM/DD/YYYY, time like '07:15 am',
    reason): runs db.new_appt(), which books a C reminder (non-billable)
    appointment in the ECW Patient Hub and records it in the encounter
    table, so the dashboard and billing report see it immediately.

    The thread opens its own sync connection, exactly like /api/patient_note;
    new_appt commits itself. The response carries the new encounter id."""
    if not session.get("logged_in"):
        return "unauthorized", 401
    data = await request.get_json(silent=True) or {}
    try:
        # Same validation as /patient (mrn.isdigit()): new_appt would
        # otherwise book an appointment for an arbitrary value.
        mrn = int(data.get("mrn"))
        if not str(mrn).isdigit():
            raise ValueError
    except (TypeError, ValueError):
        return "bad request", 400
    date = data.get("date")
    # MM/DD/YYYY, a real calendar date (db.new_appt strptimes it)
    if (not isinstance(date, str)
            or not re.fullmatch(r"\d{2}/\d{2}/\d{4}", date)):
        return "bad request", 400
    try:
        datetime.strptime(date, "%m/%d/%Y")
    except ValueError:
        return "bad request", 400
    # Same 12h shape db.new_appt/client.new_appt parse ('07:15 am',
    # 15 min long).
    time = data.get("time")
    if (not isinstance(time, str)
            or not re.match(r"^\d{1,2}:\d{2}(?::\d{2})?\s*(am|pm)?$",
                            time.strip().lower())):
        return "bad request", 400
    reason = data.get("reason")
    if not isinstance(reason, str) or not reason.strip():
        return "bad request", 400

    def _book():
        with ESession() as esession:
            client = Client(esession)
            with Session(create_engine(DATABASE_URL)) as s:
                return new_appt(s, client, mrn, date, time, reason.strip())

    try:
        enc = await asyncio.to_thread(_book)
    except Exception:
        # requests failure, expired-session re-login, ECW save failure...
        logging.exception("mrn %d: failed to book the appointment", mrn)
        return "failed to book the appointment", 502
    return jsonify({"encounter": enc})


@app.route("/api/lab_status", methods=["POST"])
async def api_lab_status():
    """Mark the /patient page's selected labs reviewed (status 1) or
    unreviewed (status 0) in ECW, then mirror the result in our lab table
    -- the same Lab.status db.py's unreviewed_labs() maintains (0 =
    outstanding, 1 = reviewed).

    reviewed: one client.review_labs() call for the whole selection
    (idempotent for already-reviewed labs). unreviewed: one
    client.unreview_lab() call per lab, which also needs the lab's
    encounter_id (400 when a selected lab has none).

    The labs must belong to the patient (mrn) in the body, so a stale page
    can't flip another patient's labs. The thread opens its own sync
    connection, exactly like /api/patient_note. The response carries each
    lab's fresh status and whether it is unreviewed under the page's
    bold-row rule (status = 0 and from a lab source), so the client
    re-styles the rows in place."""
    if not session.get("logged_in"):
        return "unauthorized", 401
    data = await request.get_json(silent=True) or {}
    try:
        # Same validation as /patient (mrn.isdigit()).
        mrn = int(data.get("mrn"))
        if not str(mrn).isdigit():
            raise ValueError
        lab_ids = [int(i) for i in data.get("lab_ids", [])]
        status = int(data.get("status"))
    except (TypeError, ValueError):
        return "bad request", 400
    if status not in (0, 1):
        return "bad request", 400
    if not lab_ids:
        return "no labs selected", 400

    unique_ids = list(dict.fromkeys(lab_ids))
    params = {"mrn": mrn, "status": status}
    for i, lab_id in enumerate(unique_ids):
        params[f"id{i}"] = lab_id
    placeholders = ", ".join(f":id{i}" for i in range(len(unique_ids)))

    def _set_status():
        with ESession() as esession:
            client = Client(esession)
            # Only this patient's labs: a stale page can't flip another
            # patient's labs.
            with Session(create_engine(DATABASE_URL)) as s:
                rows = s.execute(
                    sa_text("SELECT id, encounter_id FROM lab "
                            "WHERE mrn = :mrn AND id IN (" + placeholders + ")"),
                    params,
                ).fetchall()
            if not rows:
                return "ok", []
            if status == 1:
                client.review_labs([row.id for row in rows])
            else:
                # unreview_lab also unlocks the lab for editing and needs
                # its encounter_id; we can't unlock a lab we have no
                # encounter for.
                missing = [row.id for row in rows if row.encounter_id is None]
                if missing:
                    return "no encounter", missing
                for row in rows:
                    client.unreview_lab(row.id, row.encounter_id)
            # Mirror the ECW state locally so the page (and /lab) agree
            # without waiting for the next ECW sync.
            with Session(create_engine(DATABASE_URL)) as s:
                s.execute(
                    sa_text("UPDATE lab SET status = :status "
                            "WHERE mrn = :mrn AND id IN (" + placeholders + ")"),
                    params,
                )
                s.commit()
        return "ok", [row.id for row in rows]

    try:
        ecw_status, ids = await asyncio.to_thread(_set_status)
    except Exception:
        # requests failure, expired-session re-login, ECW status assert...
        logging.exception(
            "mrn %d: failed to %s lab(s) %s in ECW",
            mrn, "review" if status == 1 else "unreview",
            ",".join(map(str, unique_ids)),
        )
        return "failed to update labs in ECW", 502
    if ecw_status != "ok":
        return (f"lab(s) {','.join(map(str, ids))} have no encounter_id; "
                "can't unreview in ECW"), 400

    # Re-read the fresh status so the page's rows can be re-styled in place.
    async with engine.connect() as conn:
        rows = (await conn.execute(
            sa_text("SELECT id, status, from_lab_id FROM lab "
                    "WHERE mrn = :mrn AND id IN (" + placeholders + ")"),
            params,
        )).fetchall()

    labs = []
    for row in rows:
        row = row._mapping
        # Same rule as the page's bold rows (and /lab's): still outstanding
        # (status = 0) and from a lab source; a NULL from_lab_id counts as
        # unreviewed.
        labs.append({
            "id": row["id"],
            "status": row["status"],
            "unreviewed": row["status"] == 0 and (
                row["from_lab_id"] is None or row["from_lab_id"] != 0),
        })
    return jsonify({"labs": labs})


@app.route("/webhook", methods=["POST"])
async def twilio_webhook():
    if validator:
        twilio_signature = request.headers.get("X-Twilio-Signature", "")
        form_data = await request.form
        is_valid = validator.validate(
            request.url, 
            dict(form_data), 
            twilio_signature
        )
        if not is_valid:
            abort(403, description="Invalid Twilio signature.")

    form_data = await request.form
    data = dict(form_data)

    # Note: Inbound webhooks from Twilio sometimes omit DateCreated/DateUpdated 
    # depending on the webhook type. We can fallback to current UTC time if missing.
    now_str = datetime.now(timezone.utc).isoformat()
    if "DateCreated" not in data:
        data["DateCreated"] = now_str
    if "DateUpdated" not in data:
        data["DateUpdated"] = now_str

    try:
        message = Message.from_webhook(data)
    except Exception as e:
        print(e)
        abort(400, description=f"Invalid payload format: {e}")

    async with async_session() as session:
        session.add(message)
        await session.commit()

    response = MessagingResponse()
    # response.message("Thanks for your message! We'll be in touch.")
    return Response(str(response), mimetype="application/xml")


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=8000)
