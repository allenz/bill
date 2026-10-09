"""SQLModel tables for the billing database (see config.py)."""
import uuid
# Without alias, Encounter date: date field type would resolve to the field and
# not datetime.date.
from datetime import date as Date, datetime

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB
from sqlmodel import Field, Session, SQLModel


class Patient(SQLModel, table=True):
    """One patient, from the  plus insurance info.

    Mostly added by db.py add_patients() which calls search_patient (ECW
    patient search).
    """
    mrn: int = Field(primary_key=True)  # ControlNo, falls back to pt.id
    name: str | None = None
    previous_name: str | None = None  # <PreviousName>
    dob: Date | None = None
    sex: str | None = None
    is_self_pay: bool | None = None
    active: bool | None = None  # search_patient <Status>: 0 = active, 1 = inactive
    deceased: bool | None = None  # search_patient <Deceased>
    is_test: bool | None = None  # test/template patient, hand-maintained (the API has no reliable flag)
    insurance: str | None = None
    member_id: str | None = None
    group_id: str | None = None
    coinsurance: str | None = None
    comember_id: str | None = None
    cogroup_id: str | None = None
    insurance_id: int | None = None
    coinsurance_id: int | None = None
    ssn: str | None = None
    up_phone: str | None = None  # home phone, ECW <upPhone>
    gr_phone: str | None = None  # ECW <GrPhone>
    email: str | None = None
    address: str | None = None
    address2: str | None = None  # <address2>, unit/apartment
    city: str | None = None
    state: str | None = None
    zipcode: str | None = None
    cell_phone: str | None = None  # <mobileno>, when it differs from up_phone
    preferred_name: str | None = None  # <formatedPrefName>, falls back to <preferredName>
    external_mrn: str | None = None  # search_patient <MedicalRecNo>, "External MRN: "
    updated: datetime | None = Field(default=None, sa_type=sa.DateTime(timezone=True))
    # when this patient's encounters were last fetched via db.py patient_encounters()
    encounter_updated: datetime | None = Field(default=None, sa_type=sa.DateTime(timezone=True))

    # from fetch_patient_note (yellow sticky), not search_patient.
    # Never NULL: an empty sticky is ''.
    yellow_note: str = ''
    yellow_updated: datetime | None = Field(default=None, sa_type=sa.DateTime(timezone=True))

    # The patient's position (1-based) in the ECW labs "To be reviewed"
    # tab's patient order, recorded by db.py unreviewed_labs() on each
    # run (the first-appearance order of the tab's rows); NULL when the
    # patient is not in the tab. /unreviewed sorts patients by it.
    unreviewed_order: int | None = None
    unreviewed_order_updated: datetime | None = Field(default=None, sa_type=sa.DateTime(timezone=True))


class Encounter(SQLModel, table=True):
    """One patient visit, from the ECW schedule feed.

    To lookup by claim, go to Claims and enter claim number. This calls
    getClaimsList() and get_billing_claim_json(). The latter calls
    billingClaim.jsp and getBillingClaimDetails.jsp. The UI also calls
    getInsuranceData.jsp (not implemented in client) and claimFollowData().

    encounter has at most one claim.
    claim has multiple payment_details, and a payment_detail has multiple pay_cpt.
    Also a claim has multiple cpts, and a cpt has multiple pay_cpt.

    Rows are written by db.py process_schedule() and add_claim()
    """
    id: int = Field(primary_key=True)
    claim: int | None = None
    date: Date | None = None
    mrn: int
    # 1 office visit (including future appointments), 2 telemed, 5 virtual/lab, 6 web, 7 ePrescription
    type: int | None = Field(default=None, sa_type=sa.SmallInteger)
    reason: str | None = None
    # telenc "Message" field from the right panel (printChartOptions.jsp),
    # set by db.py teleweb_details()
    message: str | None = None
    # telenc "Refills" field, shown in the right panel instead of Message
    # when the call resulted in prescription refills
    refills: str | None = None
    # telenc "Answered By" field from the right panel: the staff member
    # who took the call
    answered_by: str | None = None
    dr: str | None = None
    visittype: str | None = None

    # set by db.py add_claim()
    billed: float | None = Field(default=None, sa_type=sa.Numeric(12, 2))
    paid: float | None = Field(default=None, sa_type=sa.Numeric(12, 2))
    balance: float | None = Field(default=None, sa_type=sa.Numeric(12, 2))

    # editable fields in billing report, owned by app.py
    due_date: Date | None = None
    assignee: str | None = None
    task: str | None = None
    notes: str | None = None

    # New columns from the ECW doctor schedule API
    appt_start: str | None = None  # e.g. 06:00
    appt_end: str | None = None
    # place of service code from the schedule JSON, e.g. '11' office
    pos: str | None = None
    # appointment status (pStatus) FIN/CHK/CANC/Switch/N-S/R-S/N-A
    status: str | None = None
    is_billable: int | None = None  # billableVisitStatus
    claim_required: int | None = None
    # 1 eligible, 3 ineligible, 5 not verified, 7 self pay
    eligibility_status: int | None = None
    general_notes: str | None = None  # apptCard.generalNotes, staff per-appointment notes
    note: str | None = None  # dashboard progress note SOAP envelope XML, db.py progress_notes()
    # when the dashboard progress note was last saved to note by db.py progress_notes()
    note_updated: datetime | None = Field(default=None, sa_type=sa.DateTime(timezone=True))
    new_pt: bool | None = None  # newPt, new patient flag
    updated: datetime | None = Field(default=None, sa_type=sa.DateTime(timezone=True))


class Lab(SQLModel, table=True):
    """One lab or imaging report, from the ECW labs list view.

    client.labs(date) POSTs labs/requestHandler.jsp  (JellyBean list view).
    More detail per report: client.lab_report(lab_id, enc_id, mrn), client.lab_results_json(lab_id), client.lab_request_json(lab_id).

    Rows are upserted by add_labs()/update_lab_result() in db.py.
    """
    id: int = Field(primary_key=True)  # ReportId

    # (itemName, value, units, range, flag, paramNotes) plus loinc when
    # written by update_patient_labs() (the patient_labs source carries a
    # LOINC code per item; lab_results_json does not).
    # Writer: db.py update_lab_result(lab_id), from client.lab_results_json(lab_id).
    # LabDataDetailJSONArray has one entry per report, including prior results for the same item on earlier encounters.
    result: str | None = None  # JSON string

    itemid: int | None = None  # lab type eg CMP
    encounter_id: int | None = None
    patientname: str | None = None
    mrn: int | None = None  # patient MRN
    name: str | None = None  # lab item name (e.g. "CMP"), not the patient name
    date: Date | None = None  # order date
    coll_date: Date | None = None
    coll_time: str | None = None
    result_date: Date | None = None
    from_lab_id: int | None = None
    interface_status: str | None = None  # e.g. "Received-LabCorp OG", "Manually Reconciled - SimonMed Rad Bi"
    fasting: int | None = None  # 0 no / 1 yes; the report's `FASTING: YES/NO` note (writer: update_patient_labs / backfill_lab_meta)
    performing_lab: str | None = None  # e.g. "UL, Quest Diagnostics-Sacramento - Northgate" (writer: update_patient_labs / backfill_lab_meta)
    status: int | None = None  # 0 outstanding, 1 reviewed
    done: bool | None = None
    type: int | None = None  # 0 for labs, 1 for imaging
    encounter_type: int | None = Field(default=None, sa_type=sa.SmallInteger)  # 1 for current, 5 for virtual
    priority: int | None = Field(default=None, sa_type=sa.SmallInteger)  # 1 for urgent


class Pay(SQLModel, table=True):
    """One payment row from Billing > Payments (getPayment.jsp).

    pay can have any number of pay_claim rows, possibly for different patients.
    Can have 0 pay_claim rows, e.g. pay 19922, an insurance Non PayClaim Data.
    Multiple pay_claim rows, e.g. patient payment 16622.
    Writer: db.py add_payments()
    """
    __tablename__ = "pay"
    payment: int = Field(primary_key=True)
    # date we record the payment, different from checkDate
    posted_date: Date | None = None
    paid: float | None = Field(default=None, sa_type=sa.Numeric(12, 2))
    payor_id: int | None = Field(default=None, sa_type=sa.Integer)
    payor_name: str | None = None
    payor_type: int | None = Field(default=None, sa_type=sa.SmallInteger)  # 1 for insurance payments, 2 for patient
    posted_by: str | None = None
    era_detail: str | None = None
    payment_type: str | None = None
    deleted: bool | None = None
    created: datetime | None = Field(
        default=None,
        sa_type=sa.DateTime(timezone=True),
        sa_column_kwargs={"server_default": sa.text("CURRENT_TIMESTAMP")},
    )


class PayClaim(SQLModel, table=True):
    """One payment detail row, "Claims Paid" for a pay entry.

    A single claim payment can have multiple payment_detail.
    Patient payments do not have any payment detail.
    Rows are upserted by add_payments() in db.py from client.get_claims()
    (getPaymentDetails.jsp for insurance payments, receivePayments.jsp for
    patient payments).

    Columns are nullable.
    """
    __tablename__ = "pay_claim"
    __table_args__ = (
        sa.UniqueConstraint("payment", "claim", "payment_detail"),
        sa.Index("ix_pay", "payment"),
        sa.Index("idx_payclaim_paymentdetail", "payment_detail"),
    )

    # Surrogate key: patient payments have claim and payment_detail NULL, and
    # PostgreSQL (unlike SQLite) does not allow NULLs in a primary key. Rows
    # are deleted and re-inserted per payment by db.py _set_pay(); the
    # (payment, claim, payment_detail) tuple stays unique via the constraint
    # below (as in SQLite, NULLs are distinct, so a payment can have several
    # claim-less details).
    id: int = Field(default=None, sa_column=sa.Column("id", sa.Integer, sa.Identity(always=True), primary_key=True))
    payment: int | None = None
    claim: int | None = None
    payment_detail: int | None = Field(default=None, sa_type=sa.Integer)
    posted_date: Date | None = None
    paid: float | None = Field(default=None, sa_type=sa.Numeric(12, 2))  # amount for this payment_detail, not the total payment
    payor_id: int | None = Field(default=None, sa_type=sa.Integer)
    payor_name: str | None = None
    payor_type: int | None = Field(default=None, sa_type=sa.SmallInteger)
    posted_by: str | None = None
    era_detail: str | None = None
    date: Date | None = None
    encounter: int | None = None
    mrn: int | None = None
    allowed: float | None = Field(default=None, sa_type=sa.Numeric(12, 2))
    adjustment: float | None = Field(default=None, sa_type=sa.Numeric(12, 2))
    deduct: float | None = Field(default=None, sa_type=sa.Numeric(12, 2))  # per-claim deductible, repeated per payment_detail
    msg_code: str | None = None
    payment_type: str | None = None
    name: str | None = None
    created: datetime | None = Field(
        default=None,
        sa_type=sa.DateTime(timezone=True),
        sa_column_kwargs={"server_default": sa.text("CURRENT_TIMESTAMP")},
    )


class PayCpt(SQLModel, table=True):
    """One CPT row within a payment detail, "Post CPT" for a pay_claim entry.

    Rows are replaced by add_payments() -> _set_pay() in db.py from
    paymentPostingMedicare.jsp. A payment_detail can bill the same cpt on
    multiple lines (e.g. 90471 IMMUNIZATION ADMIN once per vaccine), so
    (payment_detail, cpt) is not a key: rows carry a surrogate id and are
    deleted and re-inserted per payment_detail. created falls back to the
    DB default when the row omits it.
    """
    __tablename__ = "pay_cpt"
    __table_args__ = (
        sa.Index("ix_pay_cpt_payment", "payment", "cpt"),
        sa.Index("ix_pay_cpt_paymentdetail", "payment_detail"),
    )

    # Surrogate key: a payment_detail can bill the same cpt on multiple
    # lines. Rows are deleted and re-inserted per payment by db.py _set_pay()
    # (matched on payment and payment_detail).
    id: int = Field(default=None, sa_column=sa.Column("id", sa.Integer, sa.Identity(always=True), primary_key=True))
    payment_detail: int = Field(sa_type=sa.Integer)
    cpt: str
    mrn: int | None = None
    name: str
    billed: float | None = Field(default=None, sa_type=sa.Numeric(12, 2))
    paid: float | None = Field(default=None, sa_type=sa.Numeric(12, 2))
    adjustment: float | None = Field(default=None, sa_type=sa.Numeric(12, 2))
    date: Date | None = None
    created: datetime | None = Field(
        default=None,
        sa_type=sa.DateTime(timezone=True),
        sa_column_kwargs={"server_default": sa.text("CURRENT_TIMESTAMP")},
    )
    claim: int | None = None
    payment: int | None = None


class ClaimCpt(SQLModel, table=True):
    """One CPT line billed on a claim, from the billing claim JSON.

    Rows are replaced by add_claim_cpt() in db.py (parse_claim of
    client.get_billing_claim_json()). A claim can bill the same cpt on
    multiple lines (e.g. 90471 once per vaccine), so (claim, cpt) is not a
    key: rows carry a surrogate id. Payments can be for partial claims, so
    add_claim_cpt() replaces only the fetched (claim, cpt) lines and leaves
    the rest as stored. deleted marks lines to keep out of the report.
    """
    __tablename__ = "claim_cpt"
    __table_args__ = (
        sa.Index("ix_claim_cpt_claim", "claim"),
    )

    # Surrogate key: (claim, cpt) is not unique (same cpt on multiple lines)
    id: int = Field(default=None, sa_column=sa.Column("id", sa.Integer, sa.Identity(always=True), primary_key=True))
    claim: int
    cpt: str
    name: str
    billed: float = Field(sa_type=sa.Numeric(12, 2))
    mod1: str | None = None  # modifier eg GY, WT
    mod2: str | None = None
    mod3: str | None = None
    mod4: str | None = None
    icd1: str | None = None
    icd2: str | None = None
    icd3: str | None = None
    icd4: str | None = None
    desc1: str | None = None
    desc2: str | None = None
    desc3: str | None = None
    desc4: str | None = None
    units: int | None = None
    # cpt lines removed from the claim. we exclude these from the report.
    deleted: bool = False


class Message(SQLModel, table=True):
    """Incoming text message."""
    id: uuid.UUID = Field(default_factory=uuid.uuid4, primary_key=True)
    message_sid: str = Field(max_length=64, unique=True, index=True)  # alphanumeric
    account_sid: str = Field(max_length=64)  # alphanumeric
    is_outbound: bool | None = None
    from_number: str = Field(max_length=30, index=True)  # has leading plus
    to_number: str = Field(max_length=30)
    body: str | None = None
    media_urls: list[str] | None = Field(default=None, sa_type=sa.JSON)
    status: str = Field(max_length=30)
    # Stored in PostgreSQL as TIMESTAMPTZ (values are UTC).
    created_at: datetime = Field(sa_type=sa.DateTime(timezone=True))
    updated_at: datetime = Field(sa_type=sa.DateTime(timezone=True))

    @classmethod
    def from_webhook(cls, data: dict[str, str]) -> "Message":
        """Build a Message from the form fields Twilio POSTs to the webhook."""
        n_media = int(data.get("NumMedia", 0))
        # MediaUrl0..N for MMS attachments
        media_urls = [data[f"MediaUrl{i}"] for i in range(n_media)] if n_media else None
        return cls(
            message_sid=data["MessageSid"],
            account_sid=data["AccountSid"],
            is_outbound=False,
            from_number=data["From"],
            to_number=data["To"],
            body=data.get("Body"),
            media_urls=media_urls,
            status=data.get("Status", "received"),
            created_at=datetime.fromisoformat(data["DateCreated"].replace("Z", "+00:00")),
            updated_at=datetime.fromisoformat(data["DateUpdated"].replace("Z", "+00:00")),
        )


class Block(SQLModel, table=True):
    """Block on calendar to prevent appointments.

    id is the ECW block id, parsed from the schedule JSON's "blk:<id>:<provider>".
    """
    id: int = Field(primary_key=True)
    start: datetime = Field(nullable=False)
    end: datetime = Field(nullable=False)
    title: str = Field(nullable=False)
    comments: str = Field(nullable=False)
    encounter_count: int = Field(nullable=False)

    # set by save_block.py
    updated: datetime | None = Field(default=None, sa_type=sa.DateTime(timezone=True))


class Insurance(SQLModel, table=True):
    """One insurance company, hand-maintained. Joined from the report and
    claim_info queries on the (trimmed) patient.insurance name."""
    insurance: str = Field(primary_key=True)
    phone: str | None = None
    party: str | None = None  # 1P or 3P
    ppo: int | None = None  # 1 for PPO plans, 0 otherwise
    comment: str | None = None


class Doc(SQLModel, table=True):
    """The shared notepad on the /doc page: one row (id = 1) that all logged-in
    users can edit. Owned by app.py, which autosaves changes from the page and
    stamps updated/updated_by on each save."""
    id: int = Field(primary_key=True, default=1)
    body: str = ''
    updated: datetime | None = Field(default=None, sa_type=sa.DateTime(timezone=True))
    updated_by: str | None = None


class ReviewDoc(SQLModel, table=True):
    """One scanned document on the ECW Review Documents screen (jellybean D),
    from client.review_docs() (getReviewDocs.jsp).

    Rows are upserted by db.py download_review_docs() from the tab's list
    (tab 3, All Outstanding -- the documents not reviewed yet) and carry
    the document's metadata. The columns below `path` are set when the
    file has been downloaded (saved under DIR/review_docs/); doc_id is
    the ECW DocId. pdf_path is set by tiff_to_pdf.py once a TIFF has been
    converted to a browser-viewable PDF (browsers can't display TIFF
    inline; the original file stays).
    """
    __tablename__ = "review_doc"
    doc_id: str = Field(primary_key=True)
    scandate: Date | None = None
    service_date: Date | None = None
    custom_name: str | None = None
    mrn: int | None = None
    patient_name: str | None = None
    patient_dob: Date | None = None
    reviewer: str | None = None  # ReviewerName, who the document is assigned to
    review: int | None = Field(default=None, sa_type=sa.SmallInteger)  # 0 outstanding, 1 reviewed
    description: str | None = None
    dir_path: str | None = None  # DirPath, the file's folder (e.g. mobiledoc/2026/11282026)
    doc_type: int | None = Field(default=None, sa_type=sa.SmallInteger)  # 1 pdf, 3 tiff observed
    encounter: int | None = None
    file_name: str | None = None
    tags: str | None = None
    priority: int | None = Field(default=None, sa_type=sa.SmallInteger)  # 1 high priority
    # set by db.py download_review_docs() once the file is downloaded
    path: str | None = None
    size: int | None = None  # downloaded file size in bytes
    downloaded: datetime | None = Field(default=None, sa_type=sa.DateTime(timezone=True))
    # set by tiff_to_pdf.py once the (multi-page) TIFF is converted to a
    # browser-viewable PDF, saved next to the original with a .pdf suffix
    pdf_path: str | None = None


class SutterLab(SQLModel, table=True):
    __tablename__ = "sutter_lab"
    """One SutterLink/MHS external lab report page, ingested by
    ingest_sutter.py: the source HTML is stored under DIR/sutter/ (path) and
    the page's test panels are parsed to structured data.

    id is the portal's report token (RedirectMessagePane's first argument,
    eg '3001187380m1sS100177582'): the report id plus the staff session
    that printed the page, unique per saved page.

    One page can hold several test panels (eg HCG QUANT and CBC WITHOUT
    DIFFERENTIAL); result and history are both lists, one dict per panel in
    page order, shaped by ingest_sutter.py.
    """
    id: str = Field(primary_key=True)  # portal report token
    name: str | None = None  # patient name, eg 'Liu, Pan'
    # the SutterLink portal's own patient number (a different numbering
    # system, not our patient.mrn)
    sutter_mrn: int | None = None
    # our patient.mrn, resolved from the page's name + date of birth
    # (its sex bubble narrows the match) at ingest; NULL when that had
    # no unique match (a duplicate registration)
    patient_mrn: int | None = None
    encounter_date: Date | None = None  # the header's 'Encounter Date:'
    path: str | None = None  # source HTML under DIR/sutter/
    size: int | None = None  # source HTML size in bytes
    # JSONB: list of test panels. a test panel is a dict with
    # {name, order, status, dx, comment, items}. items are
    # {itemName, value, units, range, flag, paramNotes} dicts, same shape as
    # Lab.result. We only keep the latest (first) item per result.
    result: list | None = Field(default=None, sa_type=JSONB(none_as_null=True))
    # JSONB: the same panels with every result column: each item's
    # results is a list of {date, collected, resulted, value, flag,
    # range, notes} dicts in column order (range is the column's actual
    # reference range, when it differs from the item's displayed one);
    # the panel also carries labs (per-column resulting agency) and the
    # section footer's collected/resulted/fasting lines.
    history: list | None = Field(default=None, sa_type=JSONB(none_as_null=True))
    ingested: datetime | None = Field(default=None, sa_type=sa.DateTime(timezone=True))


class Users(SQLModel, table=True):
    """Login for the web app (app.py /login, PBKDF2-SHA256)."""
    name: str = Field(primary_key=True)
    hash: str
    salt: str


class Keywords(SQLModel, table=True):
    """One <item> from the keywords.txt SOAP feed (ECW note templates).

    keywords.txt is a collection of SOAP envelopes, each <return> holding
    several <item> entries; the same item (same <id>) can appear in more
    than one envelope. One row per item, keyed by the ECW <id>.
    Table is created and populated by running `python3 models.py`.
    """
    id: int = Field(primary_key=True)  # ECW item <id>
    itemid: int | None = None  # ECW <itemid>
    name: str | None = None
    notes: str | None = None  # <Notes> text, '' when empty
    displayindex: int | None = None
    favouriteid: str | None = None  # 'N'/'Y'


class Mail(SQLModel, table=True):
    """One message from the maildir at /srv/allen/large/mail, indexed so
    the app.py /mail pages can serve it from this table instead of
    parsing all the message files on each load.

    Table is created and populated by running `python3 mail_index.py`
    (offline full rebuild, idempotent), which also indexes each message's
    body, To/Cc headers and attachment metadata (name, MIME type, size) -
    the /mail/threads/<id> thread view reads everything it shows from
    this table. Only the attachment downloads still read the message
    files themselves: the attachment payloads are not indexed (they are
    the bulk of the maildir).
    """
    # GIN index on label so the /mail page can filter with array operators
    # (label @> ARRAY['urgent'], label && ARRAY[...]). Already exists in the
    # production cluster (added via raw SQL); create_all creates it on a
    # fresh database. Btree on msgid: the IMAP label refresh (mail_index.py
    # --labels) joins the IMAP label cache on it. Btree on thread: the
    # /mail/threads/<id> page lists
    # a thread's messages by it.
    __table_args__ = (
        sa.Index("ix_mail_label", "label", postgresql_using="gin"),
        sa.Index("ix_mail_msgid", "msgid"),
        sa.Index("ix_mail_thread", "thread"),
    )
    key: str = Field(primary_key=True)  # maildir message filename
    folder: str = Field(default="unknown")  # new, cur, or tmp
    subject: str | None = None
    sender: str | None = None
    # Message Date header, parsed to an aware datetime; NULL when the
    # header is missing or unparseable.
    date: datetime | None = Field(default=None, sa_type=sa.DateTime(timezone=True))
    size: int | None = None  # message file size, from the index run
    mtime: float | None = None  # message file mtime, epoch seconds
    # When mail_index.py last saw this message.
    indexed: datetime | None = Field(default=None, sa_type=sa.DateTime(timezone=True))
    # Gmail message id: the X-GMAIL-MSGID header getmail stamps on delivery
    # (= the X-GM-MSGID Gmail reports over IMAP). NULL for files without it.
    msgid: str | None = None
    # Hand-assigned labels, e.g. ['urgent', 'billing']. Postgres TEXT[],
    # so queries can use array operators (label @> ARRAY['urgent']).
    # mail_index.py unions in labels from the file's getmail headers;
    # mail_index.py --labels refreshes the Gmail labels from the live
    # account.
    label: list[str] | None = Field(default=None, sa_type=sa.ARRAY(sa.Text))
    # To and Cc headers as delivered (raw header strings; the thread
    # view's hover popup shows them under the subject). NULL when the
    # header is missing.
    to: str | None = None  # reserved Postgres word: quote in raw SQL
    cc: str | None = None
    # The message's body, extracted at index time by mail_index.py: the
    # first text/plain part (attachments skipped), falling back to the
    # first text/html part, decoded to text - the same extraction the
    # thread page used to run per request from the message file, now
    # stored so the page reads it from here. NULL for files a parse
    # could not yield a body from.
    body: str | None = None
    # The message's HTML body, extracted at index time by mail_index.py:
    # the first text/html part (attachments skipped), decoded to text,
    # its cid: references rewritten to the /mail/<key>/cid/<idx> route
    # (the idx of the referenced part in the message's content-id
    # parts' walk order, the same walk the route uses), so the thread
    # view's sandboxed iframe shows the body's embedded images (a photo
    # pasted into the compose box on Gmail, etc.) the way Gmail does;
    # the parts' payloads, like the attachments', are served from the
    # message file, not indexed. NULL when the message has no readable
    # text/html part.
    body_html: str | None = None
    # The message's attachments in walk order: the same order (and the
    # same shared filter, mail_index.iter_attachment_parts - attachment
    # parts plus filename-carrying inline parts the body does not embed
    # by Content-ID, each with a decodable payload) the
    # /mail/<key>/attach/<idx> download route walks, so the page's
    # attachment list index is the route's idx. One dict per
    # attachment: name, type (MIME) and size (decoded byte count, stored
    # at index time so the page need not re-decode the payload to
    # display it). NULL when the message has none (none_as_null so a
    # Python None binds as SQL NULL, not a JSON null literal).
    attach: list | None = Field(default=None, sa_type=JSONB(none_as_null=True))
    # Id of the message's conversation thread (MailThread.id): computed
    # offline by mail_index.py from the Message-ID/In-Reply-To/References
    # headers (union-find over the message-id graph). NULL only if the
    # index run could not parse the file. Every message is in a thread
    # (a message no one replied to is a thread of one).
    thread: str | None = None


class MailThread(SQLModel, table=True):
    __tablename__ = "mail_thread"
    """One conversation thread of the mail table: the messages whose
    Message-ID, In-Reply-To and References headers link them. mail_index.py
    computes them offline (union-find over the message-id graph, so a
    conversation whose messages are split across files, or whose replies
    reference messages not in the maildir at all, still comes out as one
    thread) and stores one row per thread here.

    id is the thread's oldest member's Message-ID header (normalized to
    lower case), or '!key:<maildir key>' when that message has no
    Message-ID header — so it is the maildir filename of the thread's
    first message, which is what the /mail/threads/<id> page's rows link
    back to. A thread whose oldest message leaves the maildir gets a new
    id on the next index run (the rows the old id pointed to are stale
    and removed).

    The /mail page lists threads from this table (one row per
    conversation; /mail/threads/<id> lists a thread's messages — the
    thread view is the only message view); the column names mirror the
    mail table's (subject, sender, to, cc, date, label) so the page's
    search parsing and cell rendering work for both: date is the
    thread's most
    recent message's date (its last activity, which the page orders
    newest-first), subject and sender are the thread's oldest message's
    (leading Re:/Fwd: prefixes stripped from the subject).

    Labels apply at the thread level: label is the thread's label set —
    the union of the thread's messages' labels plus any hand-assigned
    thread labels. The /mail page shows, searches and filters threads by
    this set, and its sidebar label tree is its distinct set. mail_index.py
    unions the messages' labels in additively (hand-assigned values are
    kept); mail_index.py --labels refreshes the set from the live
    account like the message labels (the account's current Gmail labels
    replaced, the rest kept).
    """
    # GIN index on label so /mail can filter threads with array operators
    # (label @> ARRAY['urgent']), as it does on the mail table.
    __table_args__ = (
        sa.Index("ix_mail_thread_label", "label", postgresql_using="gin"),
    )
    id: str = Field(primary_key=True)  # thread id (see class docstring)
    count: int = 0  # messages in the thread
    subject: str | None = None
    sender: str | None = None
    # The thread's recipients, searched by the /mail page's box: the To
    # and Cc headers of the thread's messages (each as delivered; the
    # members' headers joined with "; ", exact duplicates dropped), so
    # an address that appears in no other thread column (subject,
    # sender, labels) still matches a thread any of its messages was
    # addressed to. The /mail/threads/<id> page shows each message's
    # own recipients from the mail table; these columns feed the search
    # only. NULL when none of the thread's messages has that header.
    to: str | None = None
    cc: str | None = None
    # Most recent message's date, like mail.date; NULL when none of the
    # thread's messages has a Date header.
    date: datetime | None = Field(default=None, sa_type=sa.DateTime(timezone=True))
    # The thread's label set (see class docstring): the union of its
    # messages' labels plus hand-assigned thread labels. Postgres TEXT[],
    # so queries can use array operators (label @> ARRAY['urgent']).
    label: list[str] | None = Field(default=None, sa_type=sa.ARRAY(sa.Text))
    # When mail_index.py last saw this thread.
    indexed: datetime | None = Field(default=None, sa_type=sa.DateTime(timezone=True))
    # True when any message of the thread has attachments: the /mail page
    # shows a paperclip in that column. mail_index.py computes it from the
    # thread's messages' attach columns; display-only (the /mail search
    # does not filter on it).
    has_attach: bool = Field(default=False)


class MailIdRef(SQLModel, table=True):
    __tablename__ = "mail_id_ref"
    """One row per message-id graph node, mapped to the node's thread:
    a message's own Message-ID header (normalized, as in mail_index
    ._norm_msgid) or the message's '!key:<maildir key>' stand-in when it
    has no Message-ID header, its In-Reply-To target and its References
    entries - ids naming messages not in the maildir (sent from another
    account) included, as in the thread union-find.

    mail_index.py's full run rebuilds it as ground truth (TRUNCATE, then
    one row per node of the graph it just computed); --incremental reads
    it to resolve the existing threads a new message joins with SQL
    alone (no file re-reading) and appends the new messages' nodes. A
    node is in exactly one thread (the union-find's components), so the
    mapping is a function of the node.
    """
    id: str = Field(primary_key=True)  # normalized message id, or '!key'
    thread: str = Field(index=True)  # the node's thread (MailThread.id)


class MailImapState(SQLModel, table=True):
    __tablename__ = "mail_imap_state"
    """Per-mailbox IMAP sync state for the IMAP label refresh (mail_index.py
    --labels): what to ask the
    server for next time. One row per tracked mailbox (currently
    [Gmail]/All Mail, which contains every message).

    uidvalidity: UIDs were renumbered when this changed -> full rescan.
    highestmodseq: with CONDSTORE enabled, `UID SEARCH MODSEQ <n>` returns
    exactly the messages changed since the last check; the select response
    reports the current per-mailbox high-water mark.
    max_uid: UIDs are assigned monotonically, so everything above this is
    new mail since the last check.
    """
    mailbox: str = Field(primary_key=True)
    uidvalidity: int = 0
    highestmodseq: int = 0
    max_uid: int = 0
    checked: datetime | None = Field(default=None, sa_type=sa.DateTime(timezone=True))


class MailImapMsg(SQLModel, table=True):
    __tablename__ = "mail_imap_msg"
    """Cached Gmail label set per message, keyed by X-GM-MSGID (= the local
    X-GMAIL-MSGID header). mail_index.py --labels refreshes only the messages
    that changed since the last run and reads the rest from here, so a
    routine refresh sends just a couple of small IMAP queries."""
    msgid: str = Field(primary_key=True)
    labels: list[str] | None = Field(default=None, sa_type=sa.ARRAY(sa.Text))
    updated: datetime | None = Field(default=None, sa_type=sa.DateTime(timezone=True))


if __name__ == '__main__':
    """Create the keywords table and insert all items from keywords.txt.

    Idempotent: existing rows are updated, missing ones inserted.
    """
    import pathlib
    import xml.etree.ElementTree as ET

    from config import DATABASE_URL
    from sqlmodel import Session, create_engine

    def to_int(s: str | None) -> int | None:
        return int(s) if s else None

    text = (pathlib.Path(__file__).parent / 'keywords.txt').read_text(encoding='ISO-8859-1')
    items: dict[int, dict] = {}
    for part in text.split('<?xml')[1:]:
        root = ET.fromstring('<?xml' + part)
        for item in root.iter('item'):
            items[int(item.findtext('id'))] = dict(
                itemid=to_int(item.findtext('itemid')),
                name=item.findtext('name'),
                notes=item.findtext('Notes') or '',
                displayindex=to_int(item.findtext('displayindex')),
                favouriteid=item.findtext('favouriteid'),
            )

    engine = create_engine(DATABASE_URL)
    # checkfirst=True: only creates the missing table (keywords); the other
    # model tables already exist in the web schema.
    SQLModel.metadata.create_all(engine)
    with Session(engine) as s:
        for kid, data in items.items():
            row = s.get(Keywords, kid)
            if row is None:
                row = Keywords(id=kid)
                s.add(row)
            for k, v in data.items():
                setattr(row, k, v)
        s.commit()
    print(f'inserted {len(items)} items')

