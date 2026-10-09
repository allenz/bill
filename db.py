"""Main SQL code for updating the billing database.

generate_report.py makes a billing report.

Note: psycopg2 cursor.execute() returns None
"""

from bs4 import BeautifulSoup
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from time import sleep
import json
import sys
from sqlmodel import Session, create_engine, SQLModel
import sqlalchemy as sa
import re
from urllib.parse import unquote_plus
from tqdm import tqdm
from typing import TypeVar

from ecw_session import ESession
from config import DATABASE_URL, DIR, parse_date, warn
from ecw_client import Client, get_claim, get_claim_data, to_int, to_float
from parse_claim import parse_claim
from save_block import save_blocks
from check_schedule import check_schedule
from models import ClaimCpt, Encounter, Lab, Patient, Pay, PayClaim, PayCpt, ReviewDoc
from lab_summary import (build_lab_summary, build_lab_summary_and_prefill)

T = TypeVar("T", bound=SQLModel)


def upsert(session: Session, model_class: type[T], data: dict, key: str | tuple[str, ...] = 'id') -> tuple[T, bool]:
  """Sparse upsert of one object by `key` (a primary key column or tuple of
  them for a composite PK), returning the row and whether it was newly
  created (False for a pre-existing row).

  Only writes the columns the data actually carries; existing rows keep any
  columns the data does not set. Used for partial sources.

  Values must match the model column types: SQLAlchemy 2.0's batched
  INSERT...RETURNING matches rows back to parameter sets by exact value, so a
  str sent to an INTEGER column comes back as an int and the lookup fails
  with InvalidRequestError ("Can't match sentinel values").
  """
  # Fetch existing or initialize a blank instance
  pk = data.get(key) if isinstance(key, str) else tuple(data[k] for k in key)
  obj = session.get(model_class, pk)
  created = obj is None
  if created:
    obj = model_class()
  for key, value in data.items():
    setattr(obj, key, value)
  session.add(obj)
  return obj, created


def _today_mmddyyyy() -> str:
  """date.today() for functions whose `date` parameter shadows the class."""
  return date.today().strftime('%m/%d/%Y')


def date_range(from_date: str, to_date: str) -> list[str]:
  # Inclusive of from_date, exclusive of to_date (like range()).
  date = datetime.strptime(from_date, '%Y-%m-%d')
  dates = []
  while date < datetime.strptime(to_date, '%Y-%m-%d'):
    dates.append(date)
    date += timedelta(days=1)
  return [d.strftime('%Y-%m-%d') for d in dates]


def add_claim(session: Session, client, date: str, refresh: bool = False, date_option: str = '1') -> list[tuple[int, int]]:
  # By default we use claim date = recently created claims.
  xml = client.getClaimsList(date, date_option, refresh=refresh)
  claims = xml.find_all('claim')
  for c in claims:
    assert not c.DueDate.text, f"due date {c}"
    assert not c.AssignedTo.text, f"assignee {c}"
  rows = [{'mrn': to_int(c.PatientAccNo.text), 'claim': to_int(c.ClaimId.text), 'billed': to_float(c.amount.text), 'paid': to_float(c.payment.text), 'balance': to_float(c.balance.text), 'id': to_int(c.EncounterId.text)} for c in claims]
  assert len(rows) < 100  # query MAXCOUNT
  for r in rows:
    upsert(session, Encounter, r)
  session.commit()
  if not rows:  # no claims this date; executing with [] raises InvalidRequestError
    return []
  mrn_claims = [(r['mrn'], r['claim']) for r in rows]
  assert all(c != 0 for m, c in mrn_claims)
  add_claim_cpt(session, client, mrn_claims)
  return mrn_claims
  # for c in tqdm(claims):
    # row = {
    #   'id': c.EncounterId.text,
    #   'claim': c.ClaimId.text,
    #   'date': c.ServiceDate.text,
    #   'mrn': c.PatientAccNo.text,
    #   'type': c.''.text,
    #   'reason': c.''.text,
    #   'dr': c.''.text,
    #   'visittype': c.visittype.text,
    #   'billed': c.amount.text,
    #   'paid': c.payment.text,
    #   'balance': c.balance.text,
    #   'due_date': c.DueDate.text,
    #   'assignee': c.AssignedTo.text,
    # }
    # CACHE.put('enc_claim', enc, str(claim))
    # rows.append(get_claim_data(claim))
  # return rows


# Right now we only update encounter/claim from the schedule list. Clearly we need another way...
# ecw_client.py download_claims_overview()
#   get_lookup_count(): POST getLookupCount.jsp
#     ecw_session.py make_claim_form()

def process_schedule(session, client, from_date: str, to_date: str) -> list[tuple[str, str]]:
  print('process_schedule()')
  # run _get_lookup_batch which writes enc_claim
  # download_claims_overview(client, from_date=from_date, to_date=to_date)

  mrn_claims = []
  rows = []
  dates = date_range(from_date, to_date)

  for date in tqdm(dates):
    schedule = client.get_doctors_schedule_list(date)
    for enc in schedule.find_all('encounter'):
      data = {
        'id': enc.encounterId.text,
        'date': parse_date(enc.encDate.text),
        'mrn': to_int(enc.patientId.text),
        'visittype': enc.visitType.text,
        'reason': enc.reason.text,
        # office-visits feed only: always type 1 (current); the feed carries
        # no encType (verified: telemedVisit is 0 on every row it returns)
        'type': 1,
        # 'dr': '' if enc.doctorName.text == "LING, JIE" else enc.doctorName.text,
        'updated': datetime.now(timezone.utc),
      }

      # looks up in enc_claim
      # missing 216151, 218690
      if claim := get_claim(enc.encounterId.text):
        # if not data['claim']:
        #   breakpoint()
        data.update(get_claim_data(claim))
        mrn_claims.append((data['mrn'], data['claim']))
      rows.append(data)
  for row in rows:
    # model fields are int; get_claim() etc add str
    row['id'] = int(row['id'])
    if 'claim' in row:
      row['claim'] = int(row['claim'])
    upsert(session, Encounter, row)
  session.commit()

  for date in dates:
    mrn_claims += add_claim(session, client, date)
  return mrn_claims


def ingest_encounters(session, client, date: str) -> None:
  """Process 1-week Resource Scheduling into the encounter and block tables."""
  entries = json.loads(client.get_encounters_json(date))['encounters']
  encs, blocks = [], []
  for entry in entries:
      check_schedule(entry, date)
      (encs if 'encounterId' in entry else blocks).append(entry)
  now = datetime.now(timezone.utc)
  for e in encs:
      appt = e['apptCard']
      upsert(session, Encounter, {
          'id': to_int(e['encounterId']),
          'date': parse_date(e['start'][:10]),
          'mrn': to_int(e['patId']),
          'visittype': appt['visitType'],
          'reason': e['reason'],
          'pos': e.get('POS'),
          'dr': e['doctorName'],
          # 1 current, 2 other, 5 virtual, 7 ePrescription (same codes as lab.encounter_type)
          'type': to_int(e.get('encType')),
          'appt_start': e['start'][11:16],
          'appt_end': e['end'][11:16],
          'status': e['pStatus'],
          'is_billable': to_int(e['billableVisitStatus']),
          'claim_required': to_int(e['claimRequired']),
          'eligibility_status': to_int(e['eligibilityStatus']),
          'general_notes': e['generalNotes'] or None,
          'new_pt': e['newPt'] == '1',
          'updated': now,
      })
  session.commit()
  if blocks:
      save_blocks(blocks, session)


def new_appt(session: Session, client, mrn: str | int, date: str, time: str, reason: str) -> int:
  """Book an appointment via client.new_appt() and record it in the
  encounter table, so the dashboard and billing report see it without
  waiting for the next process_schedule() pass (which also upserts it,
  so a missed write here self-heals on the next feed run).

  date is MM/DD/YYYY, time like '07:15 am' (15 min long), as in
  client.new_appt. The stored fields mirror that call's fixed panel
  values: visitType 'C reminder' (encType 1), status PEN, POS 11.
  Returns the new encounter id.
  """
  enc = client.new_appt(mrn, date, time, reason)
  d = datetime.strptime(date, '%m/%d/%Y')
  # same parse as client.new_appt: 12h time with am/pm, 15 min long
  m = re.match(r'^(\d{1,2}):(\d{2})(?::\d{2})?\s*(am|pm)?$', time.strip().lower())
  assert m, time
  h, mi = int(m.group(1)) % 12, int(m.group(2))
  if m.group(3) == 'pm':
    h += 12
  start = h * 60 + mi
  def hhmm(total: int) -> str:
    hh, mm = divmod(total, 60)
    return f'{hh:02d}:{mm:02d}'
  upsert(session, Encounter, {
    'id': enc,
    'date': d.date(),
    'mrn': to_int(mrn),
    'type': 1,
    'visittype': 'C reminder',
    'reason': reason,
    'status': 'PEN',
    'pos': '11',
    'appt_start': hhmm(start),
    'appt_end': hhmm(start + 15),
    'updated': datetime.now(timezone.utc),
  })
  session.commit()
  return enc


def add_patients(session, client, mrns: list[str] | None = None, refresh: bool = False):
  if not mrns:
    result = session.execute(sa.text('SELECT mrn FROM encounter WHERE mrn NOT IN (SELECT mrn FROM patient)'))
    mrns = [p for (p,) in result]
  pts = []
  for mrn in tqdm(set(mrns)):
    pt = client.search_patient(mrn, refresh=refresh)
    if not (pt.ControlNo or pt.id):
      print("missing pt", mrn) # like 90508
      continue
    name = pt.namewithsuffix.text if pt.namewithsuffix else pt.find('name').text
    # skipping fields
    # GivenToColl, AlertStatus, isPartiallyMerged, RegistryEnabled, VoiceEnabled: all 0
    # pcpName, UserType, LastApptDate, empPhone, suffix, merge flags
    # WebEnabled
    data = {
      'updated': datetime.now(timezone.utc),
      'mrn': to_int(pt.ControlNo.text if pt.ControlNo else pt.id.text),
      'sex': pt.Sex.text if pt.Sex else pt.sex.text,
      'name': name,
      'previous_name': pt.PreviousName.text if pt.PreviousName and pt.PreviousName.text else None,
      'active': pt.Status.text == '0' if pt.Status and pt.Status.text else None,
      'deceased': pt.Deceased.text == '1' if pt.Deceased and pt.Deceased.text else None,
      'dob': parse_date(pt.dob.text),
      'ssn': pt.SSN.text if pt.SSN else '',
      'up_phone': pt.upPhone.text if pt.upPhone else '',
      'gr_phone': pt.GrPhone.text if pt.GrPhone else '',
      'email': pt.Email.text,
      'address': pt.address.text,
      'address2': pt.address2.text if pt.address2 and pt.address2.text else None,
      'city': pt.city.text,
      'state': pt.state.text,
      'zipcode': pt.zipcode.text,
      'is_self_pay': pt.isSelfPayPatient.text == 'true',
      'cell_phone': pt.mobileno.text if pt.mobileno and pt.mobileno.text
                    and pt.mobileno.text != (pt.upPhone.text if pt.upPhone else '') else None,
      'preferred_name': pt.formatedPrefName.text if pt.formatedPrefName and pt.formatedPrefName.text
                        else pt.preferredName.text if pt.preferredName and pt.preferredName.text else None,
      'external_mrn': pt.MedicalRecNo.text if pt.MedicalRecNo and pt.MedicalRecNo.text else None,
    }
    # get_billing_claim_json(claim)
    # has plan names, subscriber relationship, COB, etc
    xml = client.get_insurance_info(mrn, refresh=refresh)
    inses = list(xml.find_all('insurance'))
    if inses:
      ins = inses[0]
      data['insurance'] = ins.find('name').text
      data['member_id'] = ins.find('sbNo').text
      data['group_id'] = ins.find('gpNo').text
      data['insurance_id'] = to_int(ins.find('id').text)
      if len(inses) > 1:
        ins = inses[1]
        data['coinsurance'] = ins.find("name").text
        data['comember_id'] = ins.find('sbNo').text
        data['cogroup_id'] = ins.find('gpNo').text
        data['coinsurance_id'] = to_int(ins.find('id').text)
    pts.append(data)
  new = []
  for pt in pts:
    _, created = upsert(session, Patient, pt, key='mrn')
    if created:
      new.append(pt['mrn'])
  session.commit()
  # Fetch new patients' yellow stickies right away, so their /patient page
  # shows the sticky without waiting for a manual refresh or the backfill.
  for mrn in new:
    try:
      update_patient_note(session, client, mrn)
    except Exception as e:
      session.rollback()
      print(f'add_patients: sticky fetch failed mrn={mrn}: {e!r}')
    sleep(1)


def _get_cpts(client, pay_id, claim):
  out = []
  data = client.payment_posting_medicare(pay_id, claim['payment_detail'])
  i = 0
  for s in re.findall(r"'[^']+FeeSchAllowedFee[^']+'", data):
    s = s.lstrip('<?xml+version="1.0"+encoding="ISO-8859-1"?>')
    xml = unquote_plus(s).strip("'")
    # with open(f'tmp_{i}.xml', 'w') as f:
    #   f.write(xml)
    i += 1
    xml = BeautifulSoup(xml, 'xml')
    for cpt in xml.find_all('cpt'):
      out.append({
        'payment_detail': claim['payment_detail'],
        'payment': int(pay_id),
        'claim': to_int(claim['claim']),
        'mrn': to_int(claim['mrn']),
        'cpt': cpt.code.text,  # ItemId is an id for the cpt code
        'name': cpt.find('name').text,
        'billed': to_float(cpt.BilledFee.text),
        'paid': to_float(cpt.paid.text),
        'adjustment': to_float(cpt.adjustment.text),
        'date': parse_date(cpt.SDOS.text),
        # 'payer': pay['PayorName'],
        # 'allowed': cpt.allowed.text,
        # 'deduct': cpt.deduct.text,
        # 'enc': claim.encounterId.text,
      })
  return out


def _set_pay(session: Session, data: list[dict[str, str]], model_class: type[SQLModel]):
  """Delete existing rows for payment, then insert `data` as new rows.

  Used for pay_claim and pay_cpt that are fully refetched per payment.
  Also deletes by payment_detail: a detail can be attached to a different
  payment on refetch, and pay_cpt has no key covering payment, so the
  detail's rows are replaced in full.
  Does not commit.
  """
  # rows must match the model column types (int/float/str); see upsert()
  vals = {row['payment'] for row in data if row['payment'] is not None}
  details = {row['payment_detail'] for row in data if row['payment_detail'] is not None}
  conds = []
  if vals:
    conds.append(getattr(model_class, 'payment').in_(vals))
  if details:
    conds.append(getattr(model_class, 'payment_detail').in_(details))
  if conds:
    session.execute(sa.delete(model_class).where(sa.or_(*conds)))
  for row in data:
    session.add(model_class(**row))


def add_payments(session, client, pay_ids) -> list[tuple[str, str]]:
  print('add_payments()')
  pays = []
  payments = []
  cpts = []
  mrn_claims = []
  for pay_id in tqdm(pay_ids):
    pay_id = str(pay_id)
    pay = client.get_pay(pay_id)
    pays.append(pay)

    claims = client.get_claims(pay)
    if not claims:
      pays.append(pay)
    for claim in claims:
      payments.append(claim)
      # if not claim['claim']:
      #   breakpoint()
      mrn_claims.append((claim['mrn'], claim['claim']))
      cpts += _get_cpts(client, pay_id, claim)

  # unneeded: update NULL encounter.claim
  # for e, c in zip(payments.encounter, payments.claim):
  #   res = con.execute('SELECT claim FROM encounter WHERE id={e} AND claim IS NOT NULL AND claim != {c}')
  #   assert not res, f"Conflict in enc {e}: old {res}, new {c}"
  #   con.execute(f'UPDATE encounter SET claim={c} WHERE id={c}')
  # con.commit()
  for p in pays:
    # model fields are int/float/bool; the scraped values are str
    p['payment'] = int(p['payment'])
    p['paid'] = float(p['paid']) if p['paid'] else None
    p['deleted'] = bool(int(p['deleted'])) if p['deleted'] not in (None, '') else None
    upsert(session, Pay, p, key='payment')
  session.commit()
  _set_pay(session, payments, PayClaim)
  _set_pay(session, cpts, PayCpt)
  session.commit()
  return mrn_claims


def resolve_payment_claim(session: Session, row: dict[str, str | None]) -> bool:
  """Match one fetched pay_claim line (a dict from parse_claim) against the
  payment's unresolved pay_claim rows and update them. Returns True if a
  row was updated, False if nothing matched or the match was ambiguous.

  Unresolved means claim IS NULL, or claim = 0 (ECW's invoiceid=0 when the
  detail was posted before its claim attached; before the claim=0 clause
  rows resolved to 0 stayed stuck). A payment can have several claims, so
  we only updates rows we can match by payment_detail.
  """
  payment = to_int(row['payment'])
  detail = to_int(row['payment_detail'])
  unresolved = session.execute(
    sa.text("""SELECT id, payment_detail
              FROM pay_claim
              WHERE payment = :payment AND (claim IS NULL OR claim = 0)"""),
    {'payment': payment},
  ).fetchall()

  targets = []
  if detail is not None:
    # both sides agree on payment_detail
    targets = [r.id for r in unresolved if r.payment_detail == detail]
    if not targets:
      # the row is the payment's only unresolved row and no sibling row has the detail
      detail_less = [r for r in unresolved if r.payment_detail is None]
      if len(detail_less) == 1 and not any(
        r.payment_detail == detail for r in unresolved
      ):
        targets = [detail_less[0].id]
  elif len(unresolved) == 1:
    # the fetched line has no detail (e.g. patient payment)
    targets = [unresolved[0].id]

  if not targets:
    return False
  session.execute(
    sa.text("""UPDATE pay_claim
              SET claim = :claim,
                  payment_detail = COALESCE(payment_detail, :payment_detail),
                  adjustment = :adjustment,
                  deduct = :deduct
              WHERE id = :row_id"""),
    [{'claim': to_int(row['claim']), 'payment_detail': detail,
      'adjustment': row['adjustment'], 'deduct': row['deduct'],
      'row_id': row_id} for row_id in targets],
  )
  return True


def add_claim_cpt(session: Session, client, mrn_claims: list[tuple[str, str]], refresh=False):
  # a claim can arrive from both the schedule feed and a payment
  mrn_claims = list(dict.fromkeys(mrn_claims))
  claim_cpts = []
  payments = []
  for mrn, claim in tqdm(mrn_claims):
    # if not claim:
    #   breakpoint()
    data = client.get_billing_claim_json(claim, refresh=refresh)
    c, p = parse_claim(int(claim), data)
    claim_cpts += c
    payments += p
  # Replace the (claim, cpt) lines in this payment only, since payments
  # might no cover all cpt lines.
  pairs = {(row['claim'], row['cpt']) for row in claim_cpts}
  if pairs:
    session.execute(sa.delete(ClaimCpt).where(
      sa.tuple_(ClaimCpt.claim, ClaimCpt.cpt).in_(pairs)))
  session.add_all(ClaimCpt(**row) for row in claim_cpts)
  # update payment rows whose claim is still unresolved (matching rules in
  # resolve_payment_claim's docstring); one commit after all lines so each
  # line's SELECT sees the previous lines' updates within the transaction
  for r in payments:
    resolve_payment_claim(session, r)
  session.commit()
  # TODO we should rerun this automatically from the report.
  print(f'add_claim_cpt: updated {len(claim_cpts)}')


def patient_encounters(session: Session, client, mrn: int, refresh: bool = False) -> None:
  """Insert encounters for `mrn` that are missing from the encounter table.

  Source is get_pt_encounters() (getPtEncounters.jsp), which unlike the
  schedule feeds also includes virtual (type 5) and other non-office
  encounters and ePrescription transactions (type 7). Only rows missing
  from the table are inserted; existing rows are left untouched, so fields
  written by the schedule feeds (dr, appt times, pStatus) are preserved.
  """
  xml = client.get_pt_encounters(mrn, refresh=refresh)
  have = {row[0] for row in session.execute(
    sa.text('SELECT id FROM encounter WHERE mrn = :mrn'), {'mrn': mrn})}
  now = datetime.now(timezone.utc)
  num_new = 0
  for row in xml.find_all('row'):
    enc_el = row.find('encounterID')
    if not enc_el:
      continue
    enc = to_int(enc_el.text)
    if enc is None or enc in have:
      continue
    def field(tag: str):
      el = row.find(tag)
      return el.text if el and el.text else None
    _, is_new = upsert(session, Encounter, {
      'id': enc,
      'mrn': mrn,
      'type': to_int(field('encType')),
      'visittype': field('visitType'),
      'reason': field('reason'),
      # same code space as schedule-feed pStatus, plus PEN
      'status': field('status'),
      'date': field('date'),
      'updated': now,
    })
    num_new += int(is_new)
    have.add(enc)
  print(f'patient_encounters: mrn {mrn}, added {num_new} encounter(s)')
  # stamp when this patient's encounters were last fetched via get_pt_encounters
  upsert(session, Patient, {'mrn': mrn, 'encounter_updated': now}, key='mrn')
  session.commit()


def update_patient_note(session: Session, client, mrn: int) -> str:
  """Set Patient.yellow_note from fetch_patient_note() (the yellow sticky),
  stamping yellow_updated (and the row's updated). An empty sticky stores
  '' (yellow_note is never NULL)."""
  note = client.fetch_patient_note(mrn)
  upsert(session, Patient, {
    'mrn': mrn,
    'yellow_note': note,
    'yellow_updated': datetime.now(timezone.utc),
  }, key='mrn')
  session.commit()
  return note


def _rcp_fields(html: str) -> dict[str, str]:
  """Extract labeled fields from printChartOptions RCP HTML.

  The fields are label/value rows in the encounter table
  (td.rightPaneHeading), present for both telephone encounters
  (Message/Refills, Answered By, Date/Time) and office visits
  (Provider, Answered By, Date, Time, Assigned To, Reason, Message/Refills).
  The tel table shows 'Message' for a normal call and 'Refills' (the
  refilled medications) instead when the call resulted in refills.
  Returns {label: value} for rows with non-empty values.
  """
  soup = BeautifulSoup(html, 'html.parser')
  fields = {}
  for label in soup.find_all('td', class_='rightPaneHeading'):
    name = label.get_text(strip=True)
    value = label.find_next_sibling('td')
    text = ' '.join(value.get_text().split()) if value else ''
    if text:
      fields[name] = text
  return fields


def teleweb_details(session: Session, client, encounter: int, enc_type: int = 2):
  """Set Encounter.message, Encounter.answered_by, and Encounter.refills
  from the 'Message', 'Answered By', and 'Refills' fields of the
  encounter's right chart panel
  (client.print_chart_options_html, Enc tab of the patient modal).

  enc_type is the ECW code for printChartOptions: 1 office visit, 2 tel,
  7 ePrescription. The encounter row must already exist.
  """
  enc = session.get(Encounter, encounter)
  assert enc, f"encounter {encounter} not in encounter table"
  html = client.print_chart_options_html(encounter, enc_type=enc_type)
  fields = _rcp_fields(html)
  enc.message = fields.get('Message')
  enc.answered_by = fields.get('Answered By')
  enc.refills = fields.get('Refills') or fields.get('Refill')
  session.commit()


def progress_notes(session: Session, client, encounter: int, refresh: bool = False) -> str:
  """Set Encounter.note to the dashboard progress note, the SOAP envelope XML
  of client.progress_notes_raw(mrn, encounter) (demographics + Subjective /
  Objective / Assessment / Plan / Billing sections; see the client
  docstring), and stamp note_updated.

  The _raw suffix makes @cache return the unparsed string, so the note is
  stored exactly as fetched. A refresh re-fetches and re-caches first. The
  encounter row must already exist: the MRN comes from it.
  """
  enc = session.get(Encounter, encounter)
  assert enc, f"encounter {encounter} not in encounter table"
  enc.note = client.progress_notes_raw(enc.mrn, encounter, refresh=refresh)
  enc.note_updated = datetime.now(timezone.utc)
  session.commit()
  return enc.note


def unreviewed_labs(session: Session, client, date: str = ""):
  """Labs list view (To be reviewed tab).

  Update unreviewed labs in the year up to date, including results.
  Marks everything else in that range as reviewed (status 1).
  Also refreshes the yellow sticky (update_patient_note) for the tab's
  patients whose note was last fetched over a day ago (or never), so
  /patient and /unreviewed show a current note for every unreviewed lab.
  """
  date = date or _today_mmddyyyy()
  year_time = datetime.strptime(date, '%m/%d/%Y') - timedelta(days=365)
  year_ago = year_time.strftime('%m/%d/%Y')
  rows = client.labs(year_ago, date, tab="To be reviewed")
  for row in rows:
    upsert(session, Lab, row)
  session.commit()

  # Fetch labs where we don't have the result, by patient
  mrns = {int(row['mrn']) for row in rows if row['id'] and row.get('mrn')}
  if mrns:
    need = {r[0] for r in session.execute(
      sa.text('SELECT DISTINCT mrn FROM lab WHERE result IS NULL AND mrn = ANY(:m)'),
      {'m': sorted(mrns)})}
  else:
    need = set()
  for mrn in need:
    try:
      update_patient_labs(session, client, mrn, unreviewed_only=True)
    except Exception as e:
      session.rollback()
      warn(f'unreviewed_labs: patient {mrn} failed: {e!r}')

  # Refresh the yellow sticky of tab patients whose stored copy is over a
  # day old (or was never fetched), so /patient and /unreviewed show the
  # current note next to the open labs. update_patient_note commits
  # itself; a failed patient is rolled back and warned, the rest continue.
  if mrns:
    cutoff = datetime.now(timezone.utc) - timedelta(days=1)
    stale = {r[0] for r in session.execute(
      sa.text('SELECT mrn FROM patient '
              'WHERE mrn = ANY(:m) AND (yellow_updated IS NULL OR yellow_updated < :cutoff)'),
      {'m': sorted(mrns), 'cutoff': cutoff})}
    for mrn in stale:
      try:
        update_patient_note(session, client, mrn)
      except Exception as e:
        session.rollback()
        warn(f'unreviewed_labs: sticky refresh failed for patient {mrn}: {e!r}')

  for row in rows:
    if not row.get('mrn'):
      warn(f"lab {row['id']} (type {row['type']}) has no mrn")

  # labs with a result date that are not in the tab no longer need review.
  # result_date IS NOT NULL keeps out labs whose result has not been
  # received yet: they are not in the tab either, but they still need review.
  stmt = sa.update(Lab).values(status=1).where(Lab.status == 0, Lab.result_date.isnot(None))
  ids = [row['id'] for row in rows if row['id']]
  if ids:
    stmt = stmt.where(Lab.id.not_in(ids))
  res = session.execute(stmt)

  # Record the tab's patient order -- the first-appearance order of each
  # MRN in rows, ECW's display order -- on the patient rows; /unreviewed
  # sorts patients by unreviewed_order. A patient no longer in the tab
  # (or an empty tab) drops its order.
  order = {}
  for row in rows:
    mrn = row.get('mrn')
    if mrn and int(mrn) not in order:
      order[int(mrn)] = len(order) + 1
  now = datetime.now(timezone.utc)
  for mrn, pos in order.items():
    session.execute(sa.update(Patient)
                    .where(Patient.mrn == mrn)
                    .values(unreviewed_order=pos, unreviewed_order_updated=now))
  if order:
    session.execute(sa.update(Patient)
                    .where(Patient.unreviewed_order.isnot(None),
                           Patient.mrn.not_in(sorted(order)))
                    .values(unreviewed_order=None, unreviewed_order_updated=now))
  else:
    session.execute(sa.update(Patient)
                    .where(Patient.unreviewed_order.isnot(None))
                    .values(unreviewed_order=None, unreviewed_order_updated=now))
  print(f'unreviewed_labs: {len(rows)} labs on {date}, {res.rowcount} marked reviewed, {len(order)} patient order(s) saved')
  session.commit()


def download_review_docs(session: Session, client, tab: int = 3, from_date: str = '', to_date: str = '') -> list[str]:
  """Review Documents screen (jellybean D): record the tab's documents in
  the review_doc table and download the files not downloaded yet, saving
  them under DIR/review_docs/ as <scandate>_<doc_id><extension>.

  tab 3 is All Outstanding (the screen's default tab, #ReviewDocsWebLink4ngR0);
  its files are the documents not reviewed yet, which are not date filtered.
  tab 2 (All) spans from_date/to_date (365 days back by default).
  Returns the paths of the files downloaded this run.
  """
  docs = client.review_docs(tab=tab, from_date=from_date or None, to_date=to_date or None)
  paths = []
  for row in docs:
    upsert(session, ReviewDoc, row, key='doc_id')
    doc = session.get(ReviewDoc, row['doc_id'])
    if doc.downloaded:
      continue
    data = client.download_review_doc(row['file_name'], row['dir_path'])
    stamp = row['scandate'].strftime('%Y%m%d') if row['scandate'] else 'noscan'
    path = DIR / 'review_docs' / f"{stamp}_{row['doc_id']}{Path(row['file_name']).suffix or '.bin'}"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    doc.path = str(path)
    doc.size = len(data)
    doc.downloaded = datetime.now(timezone.utc)
    paths.append(str(path))
  session.commit()
  print(f'download_review_docs: tab {tab} ({len(docs)} docs), {len(paths)} downloaded')
  return paths


def add_labs(session: Session, client, date: str, backfill: bool = True):
  """Labs list view (Reviewed tab). One row per lab report. id is the ReportId.

  type is 0 for labs and 1 for imaging.

  Run labs that lack a result text then get it via update_patient_labs(),
  one 'By Patient (All)' fetch per patient instead of one request per lab.
  """
  from_date = (datetime.strptime(date, '%m/%d/%Y') - timedelta(days=365)).strftime('%m/%d/%Y')
  rows = client.labs(date, date, tab="Reviewed")# + client.labs(from_date, date, tab="Reviewed")
  # rows = client.labs(date)
  num_new = 0
  for row in rows:
    _, is_new = upsert(session, Lab, row)
    num_new += int(is_new)
  session.commit()
  print(f'add_labs: {len(rows)} labs on {date}, {num_new} new')

  # Pull result text for this run's labs that don't have it yet. One
  # 'By Patient (All)' fetch per patient (update_patient_labs) instead of a
  # per-lab request. That screen filters on collection date, so the window
  # starts at the earliest coll (fallback: order) date among the patient's
  # missing labs and ends at the run date, which bounds every collection
  # date of the run. Labs still awaiting a result (result_date NULL) have
  # no text to fetch; a later run re-lists them once the list view carries
  # a result_date.
  ids = [row['id'] for row in rows if row['id']]
  if ids:
    windows = {mrn: fr for mrn, fr in session.execute(
      sa.text('SELECT mrn, MIN(COALESCE(coll_date, date)) FROM lab '
              'WHERE id = ANY(:i) AND result IS NULL AND result_date IS NOT NULL '
              'AND COALESCE(coll_date, date) IS NOT NULL GROUP BY mrn'),
      {'i': ids})}
    for mrn, fr in sorted(windows.items()):
      try:
        update_patient_labs(session, client, mrn, fr.strftime('%m/%d/%Y'), date)
      except Exception as e:
        session.rollback()
        warn(f'add_labs: update_patient_labs {mrn} failed: {e!r}')

  if backfill:
    have = set()
    encs = {row['encounter_id'] for row in rows if row['encounter_id']}
    if encs:
      have = {r[0] for r in session.execute(
        sa.text('SELECT id FROM encounter WHERE id = ANY(:ids)'),
        {'ids': list(encs)})}
    missing = [row for row in rows if row['encounter_id'] and row['encounter_id'] not in have]
    for mrn in {row['mrn'] for row in missing if row['mrn']}:
      patient_encounters(session, client, int(mrn), refresh=True)
      sleep(0.5)


def add_patient_labs(session: Session, client, mrn: int | str):
  """Upserts the past year of labs (one year up to today) for the patient."""
  today = date.today()
  year_ago = today - timedelta(days=365)
  rows = client.labs(year_ago.strftime('%m/%d/%Y'), today.strftime('%m/%d/%Y'), tab = "By patient", patient=str(mrn))
  print(f'add_patient_labs {mrn}: {len(rows)} labs')
  for row in rows:
    upsert(session, Lab, row)
  session.commit()


def _unreviewed_lab_rows(session: Session, mrn: int | str, include_done: bool = False):
  """The patient's open labs: unreviewed (status = 0, the /patient
  bold-row rule: a NULL from_lab_id counts as unreviewed) and not done
  (unless include_done), result date within the past 3 months, in the
  newest-result-first order build_lab_summary() requires."""
  cutoff = date.today() - timedelta(days=3 * 30)
  done = "" if include_done else "AND done IS NOT TRUE "
  return session.execute(
    sa.text(f"""SELECT id, name, result, result_date, date FROM lab
              WHERE mrn = :mrn AND status = 0
                AND (from_lab_id IS NULL OR from_lab_id <> 0)
                {done}
                AND result_date >= :cutoff
              ORDER BY result_date DESC NULLS LAST, id DESC"""),
    {'mrn': int(mrn), 'cutoff': cutoff},
  ).fetchall()


def patient_unreviewed_lab_summary(session: Session, mrn: int | str,
                                   include_done: bool = False) -> str:
  """One-line lab summary of the patient's open work.

  Builds build_lab_summary()'s token string over _unreviewed_lab_rows():
  a lab with no result yet has nothing to summarize and contributes no
  token. Returns '' when nothing qualifies. include_done also summarizes
  open labs already marked done (summarized onto the sticky)."""
  return build_lab_summary([
    {'name': r.name, 'result': r.result,
     'result_date': r.result_date, 'date': r.date}
    for r in _unreviewed_lab_rows(session, mrn, include_done)
  ])


def patient_unreviewed_lab_summary_prefill(session: Session, mrn: int | str,
                                           include_done: bool = False,
                                           keywords=None):
  """The pair (patient_unreviewed_lab_summary, the /unreviewed schedule
  button's reason prefill lines) in one pass over _unreviewed_lab_rows()
  (lab_summary.build_lab_summary_and_prefill, so the rows are parsed
  once): the summary string and the prefill lines (the `RTC ... vacc`
  token and the keywords table notes the findings quote, eg the Lp(a),
  HSV and high-TG rows). keywords: the caller's keywords table name ->
  note map (the app's models.Keywords rows)."""
  return build_lab_summary_and_prefill([
    {'name': r.name, 'result': r.result,
     'result_date': r.result_date, 'date': r.date}
    for r in _unreviewed_lab_rows(session, mrn, include_done)
  ], keywords)


def lab_to_sticky(session: Session, client, mrn: int | str) -> str:
  """Append the patient's unreviewed lab summary to the yellow sticky.

  Fetches the sticky from ECW (the source of truth, like
  api_patient_note_edit's check), appends the summary of the patient's
  open labs with a space in front when the sticky is nonempty and does
  not already end in whitespace, saves it back with save_patient_note()
  and persists the note ECW now holds (stamping yellow_updated). When
  the summary is already on the sticky (an earlier run or by hand)
  nothing is appended; the local copy is just synced. The open labs the
  summary covered are then marked done. A summary with nothing to say
  is a no-op: the sticky is left alone, no lab is marked done, and ''
  is returned.
  """
  mrn = int(mrn)
  rows = _unreviewed_lab_rows(session, mrn)
  summary = build_lab_summary([
    {'name': r.name, 'result': r.result,
     'result_date': r.result_date, 'date': r.date}
    for r in rows
  ])
  if not summary:
    print(f'lab_to_sticky {mrn}: nothing to summarize')
    return ''
  current = client.fetch_patient_note(mrn)
  if summary in current:
    # Already done, just save the fetched note
    note, what = current, 'summary already on sticky'
  else:
    new = current + ('' if (not current or current[-1].isspace()) else ' ') + summary
    client.save_patient_note(mrn, new)
    note = new
    what = f'sticky +{summary!r}'
  upsert(session, Patient, {
    'mrn': mrn,
    'yellow_note': note,
    'yellow_updated': datetime.now(timezone.utc),
  }, key='mrn')
  session.execute(sa.update(Lab).values(done=True)
                  .where(Lab.id.in_([r.id for r in rows])))
  session.commit()
  print(f'lab_to_sticky {mrn}: {what}, {len(rows)} lab(s) marked done')
  return summary


def labs_done(session: Session, mrn: int | str) -> None:
  """Mark the patient's unreviewed labs from the last 3 months as done."""
  rows = _unreviewed_lab_rows(session, mrn)
  if not rows:
    print(f'labs_done {mrn}: no unreviewed labs in the last 3 months')
    return
  session.execute(sa.update(Lab).values(done=True)
                  .where(Lab.id.in_([r.id for r in rows])))
  session.commit()
  print(f'labs_done {mrn}: {len(rows)} lab(s) marked done')


def do_sticky(session: Session, client):
  cutoff = date.today() - timedelta(days=3 * 30)
  q = sa.text("""SELECT DISTINCT mrn FROM lab
              WHERE mrn IS NOT NULL AND status = 0
                AND (from_lab_id IS NULL OR from_lab_id <> 0)
                AND done IS NOT TRUE
                AND result_date >= :cutoff
              ORDER BY mrn""")
  rows = session.execute(q, {'cutoff': cutoff}).fetchall()
  for row in rows:
    lab_to_sticky(session, client, row.mrn)


def add_telweb_encounters(session: Session, client, date: str, date_filter_days: int = 1):
  """Telephone/Web encounters for `date` (All tab) from the JellyBean T list.

  These (type 2) are separate from the normal schedule list.
  Use date_filter_days=7 to get one week up to and including `date`.
  """
  rows = client.telweb_encounters(date, date_filter_days=date_filter_days)
  print(f'add_telweb_encounters: {len(rows)} encounters on {date}')
  now = datetime.now(timezone.utc)
  for e in rows:
    _, created = upsert(session, Encounter, {
      'id': e['encounter'],
      'date': parse_date(e['datetime'][:10]),
      'mrn': e['mrn'],
      'type': e['type'],
      'reason': e['reason'],
      'dr': e['dr'],
      # 24h, like the schedule feeds
      'appt_start': datetime.strptime(e['datetime'][11:], '%I:%M %p').strftime('%H:%M'),
      'updated': now,
    })
    if created:  # only new encounters need their message fetched
      teleweb_details(session, client, e['encounter'], enc_type=e['type'])
  session.commit()


def update_lab_result(session: Session, client, lab_id: int, report_type: int = 0, fresh: bool = False):
  """Set Lab.result from lab_results_json() for each report in the response.

  LabDataDetailJSONArray has one entry per report, including prior results for
  the same lab item on earlier encounters.
  fresh bypasses the cache read (refresh=True): the app's lazy per-view fetch
  must always see the interface's current state, since a result fetched
  earlier while unavailable would otherwise be cached as "no result" forever.
  """
  if report_type == 0:  # Lab
    detail = json.loads(client.lab_results_json(lab_id, report_type, refresh=fresh))
    if detail.get('status') == 'failed' or 'LabDataDetailJSONArray' not in detail:
      warn(f'update_lab_result: {lab_id} failed: {detail.get("reason") or detail}')
      return
    for lab in detail['LabDataDetailJSONArray']:
      # property is a single dict, not a list, when the lab has one result
      props = (lab.get('properties') or {}).get('property') or []
      if isinstance(props, dict):
        props = [props]
      results = [
        {k: res.get(k) for k in ('itemName', 'value', 'units', 'range', 'flag', 'paramNotes')}
        for res in props
        # value may be '' for notes-only results (e.g. O&P), so keep those too
        if isinstance(res, dict) and (res.get('value') or res.get('paramNotes'))
      ]
      # None (not '[]') when the report has no items yet: NULL means
      # "result not fetched", which the re-fetch gates select on.
      upsert(session, Lab, {
        'id': int(lab['id']),
        'result': json.dumps(results) if results else None,
        'name': detail['LabDataJSON']['name'],
        'itemid': to_int(detail['LabDataJSON']['itemId']),
        'patientname': detail['PatientDataJSON']['PatientName'].strip(),
        'mrn': to_int(detail['PatientDataJSON']['Id']),  # patient MRN
        'date': parse_date(lab['date']),
        'coll_date': parse_date(lab['collDate']),
        'coll_time': lab['collTime'],
        'encounter_id': to_int(lab['encounterId']),
        'from_lab_id': to_int(lab['fromLabId']),
        'type': to_int(lab['type']),
        'status': to_int(lab['Status']),  # 0 = unreviewed, 1 = reviewed
      })
    # print(f'update_lab_result: {len(detail["LabDataDetailJSONArray"])} report(s) for {lab_id}')
  else:  # Imaging
    assert report_type == 1
    data = json.loads(client.lab_request_json(lab_id, refresh=fresh))
    results = data["labResults"]
    assert len(results) == 1
    assert results[0]["ReportId"] == int(lab_id), f"{results[0]['ReportId']} {lab_id}"
    res = results[0]["resultInfo"]["resultParams"]["resultParam"]
    assert len(res) == 1
    notes = res[0]["paramNote"]
    results = [{"notes": "\n".join(n["notes"] for n in notes)}]
    lab = session.get(Lab, lab_id)
    lab.result = json.dumps(results) if results else None
  session.commit()


def _unparenthesize(units):
  """patient_labs sends '(mg/dL)' / '((calc))'; lab_results_json (the source
  of the existing rows) sends 'mg/dL' / '(calc)'. Strip one outer pair of
  parentheses, keeping inner ones like 'mg/dL (calc)'."""
  if isinstance(units, str) and len(units) > 2 \
      and units.startswith('(') and units.endswith(')'):
    return units[1:-1]
  return units


def _patient_lab_result(report: dict) -> str | None:
  """Lab.result JSON for one patient_labs() report entry, in the same format
  update_lab_result() writes: labs are a list of (itemName, value, units,
  range, flag, paramNotes) item dicts; imaging is [{'notes': report text}].

  patient_labs spells the keys name/paramNote: paramNote is a list of
  {notes: line} dicts (like the imaging report text), joined to the same
  string lab_results_json returns as paramNotes, dropping the interface's
  '@#$%$#@' separator lines. flag is absent on normal items; lab_summary
  treats None/''/'N' alike, so it is passed through as is. Returns None when
  the report has no result data yet."""
  params = (report.get('resultInfo') or {}).get('resultParams', {}).get('resultParam') or []
  if isinstance(params, dict):
    params = [params]
  if not params:
    return None
  if to_int(report.get('type')) == 1:  # Imaging: report text in the first param
    notes = params[0].get('paramNote') or []
    return json.dumps([{'notes': '\n'.join(
      n.get('notes', '') for n in notes if isinstance(n, dict))}])
  items = []
  for p in params:
    if not isinstance(p, dict) or not (p.get('value') or p.get('paramNote')):
      continue
    note = p.get('paramNote')
    if isinstance(note, list):
      note = '\n'.join(
        n['notes'] for n in note
        if isinstance(n, dict) and n.get('notes', '') not in ('', '@#$%$#@'))
    items.append({
      'itemName': p.get('name'),
      'value': p.get('value'),
      'units': _unparenthesize(p.get('units')),
      'range': p.get('range'),
      'flag': p.get('flag'),
      'paramNotes': note if isinstance(note, str) else '',
      'loinc': p.get('loinc'),
    })
  # None (not '[]') when the report has no items yet, like
  # update_lab_result(): NULL keeps the row fetchable.
  return json.dumps(items) if items else None


def _patient_lab_report_meta(report: dict) -> tuple[int | None, str | None]:
  """(fasting, performing_lab) from the report's resultNote lines: the
  `FASTING: YES/NO` line (0/1, None when the report notes carry no fasting
  state) and the `PERFORMING LAB: <site>, <lab>` line's site, eg
  'UL, Quest Diagnostics-Sacramento - Northgate'."""
  fasting, site = None, None
  rn = ((report.get('resultInfo') or {}).get('resultParams') or {}).get('resultNote') or []
  if isinstance(rn, dict):
    rn = [rn]
  for n in rn:
    t = (n.get('notes') or '').strip() if isinstance(n, dict) else ''
    if not t or t == '@#$%$#@':
      continue
    if t.startswith('FASTING:'):
      fasting = 1 if t.split(':', 1)[1].strip().upper().startswith('Y') else 0
    elif t.startswith('PERFORMING LAB:') and site is None:
      site = t.split(':', 1)[1].strip().split('\n')[0].strip()
  return fasting, site


def update_patient_labs(session: Session, client, mrn: int | str,
                        from_date: str | None = None, to_date: str | None = None,
                        unreviewed_only: bool = False) -> None:
  """Upsert the patient's lab reports from the Labs 'By Patient (All)' screen
  (client.patient_labs(); 'By Patient (Unreviewed)' with unreviewed_only,
  which ignores the date range), one row per report like update_lab_result(),
  with Lab.result in the same JSON format so lab_summary.py is unaffected.

  Dates are MM/DD/YYYY."""
  mrn = int(mrn)
  today = date.today()
  to = to_date or today.strftime('%m/%d/%Y')
  fr = from_date or (today - timedelta(days=365)).strftime('%m/%d/%Y')
  reports = client.patient_labs(mrn, fr, to, unreviewed_only)
  num_new = 0
  for r in reports:
    row = {
      'id': int(r['ReportId']),
      'itemid': to_int(r.get('itemid')),
      'mrn': mrn,
      'patientname': (r.get('ptName') or '').strip() or None,
      'name': r.get('labName'),
      'encounter_id': to_int(r.get('encounterId')),
      'date': parse_date(r.get('orderDate')),
      # imaging reports carry labDate instead of collDate
      'coll_date': parse_date(r.get('collDate') or r.get('labDate')),
      'result_date': parse_date(r.get('resultDate') or r.get('repDate')),
      'status': to_int(r.get('LabStatus')),
      'type': to_int(r.get('type')),
      'priority': to_int(r.get('LabPriority')),
    }
    fasting, site = _patient_lab_report_meta(r)
    if fasting is not None:
      row['fasting'] = fasting
    if site:
      row['performing_lab'] = site
    if t := r.get('colltime'):  # '06:12:00' -> '06:12 AM', as the list view stores it
      try:
        h, m = int(t[:2]), int(t[3:5])
        row['coll_time'] = f'{h % 12 or 12:02d}:{m:02d} {"AM" if h < 12 else "PM"}'
      except ValueError:
        row['coll_time'] = t
    if result := _patient_lab_result(r):
      row['result'] = result
    _, created = upsert(session, Lab, {k: v for k, v in row.items() if v is not None})
    num_new += int(created)
  session.commit()
  span = 'unreviewed' if unreviewed_only else f'in {fr}..{to}'
  print(f'update_patient_labs {mrn}: {len(reports)} reports {span}, {num_new} new')


def update_all(session, client: Client):
  # run start: encounter rows upserted below are stamped updated=now, so
  # 'updated >= run_start' selects the rows this run touched
  run_start = datetime.now(timezone.utc)
  # Get data from yesterday, since today might not have full data.
  today = date.today()
  yesterday = today - timedelta(days=1)
  from_date = (session.execute(sa.text('SELECT MAX(date) FROM encounter')).scalar()
               or yesterday).isoformat()
  # use the payments page to update CPTs
  mrn_claims = process_schedule(session, client, from_date, today.strftime('%Y-%m-%d'))

  # update db: if yesterday has no payments yet, try the day before, then two days before
  pay_ids = set()
  for offset in range(1, 4):
    d = (today - timedelta(days=offset)).strftime('%Y-%m-%d')
    payments = BeautifulSoup(client.get_ins_payments(from_date=d, to_date=d), 'xml')
    pay_ids = set(int(pay.paymentId.text) for pay in payments.find_all('payment'))
    if pay_ids:
      break
  if not pay_ids:
    print('no payments in last 3 days')
  else:
    pay_ids = [str(p) for p in range(1, max(pay_ids)+1)]

    q = f'''WITH X(payment) AS (VALUES ({"),(".join(pay_ids)}))
SELECT payment FROM X
WHERE payment NOT IN (SELECT payment FROM pay_claim)
'''
    pay_ids = [row[0] for row in session.execute(sa.text(q))]
    mrn_claims += add_payments(session, client, pay_ids)

  # telephone/web encounters for yesterday; the schedule feeds omit them.
  # Before add_patients() so any new MRNs get patient rows.
  add_telweb_encounters(session, client, yesterday.strftime('%m/%d/%Y'))

  # Resource Scheduling to get tomorrow's appointments
  ingest_encounters(session, client, today.strftime('%Y-%m-%d'))

  add_patients(session, client)
  add_claim_cpt(session, client, mrn_claims)

  # Fetch the dashboard progress note for office visit encounters this run
  # touched that never had one. The selection is the backfill's (type 1,
  # note_updated IS NULL) restricted to rows this run stamped, and the
  # response cache makes already-fetched notes free, so a truly new encounter
  # costs one API request. A failure is left note_updated NULL, so the next
  # run retries (and backfill_progress_notes.py picks the rest up).
  for (enc, mrn) in session.execute(sa.text(
      'SELECT id, mrn FROM encounter '
      'WHERE type = 1 AND note_updated IS NULL AND updated >= :run_start '
      'ORDER BY date DESC, id DESC'), {'run_start': run_start}):
    try:
      progress_notes(session, client, enc)
    except Exception as e:
      session.rollback()
      warn(f'update_all: progress_notes for enc={enc} (mrn={mrn}) failed: {e!r}')

  add_labs(session, client, yesterday.strftime('%m/%d/%Y'))
  # unreviewed labs from the To be reviewed tab
  unreviewed_labs(session, client)
  do_sticky(session, client)

  # download the Review Documents screen's outstanding documents (files go
  # to DIR/review_docs, tracking in the review_doc table)
  try:
    download_review_docs(session, client)
  except Exception as e:
    session.rollback()
    warn(f'update_all: download_review_docs failed: {e!r}')


if __name__ == "__main__":
  if len(sys.argv) <= 1:
    print("Usage: python db.py add_labs [DATE] | unreviewed_labs [DATE] | lab_to_sticky MRN | add_patient_labs MRN | update_patient_labs MRN | done MRN | unreviewed_mrns | new_appt MRN DATE TIME [REASON] | download_review_docs [TAB]")
    sys.exit(0)
  cmd = sys.argv[1]
  arg = sys.argv[2] if len(sys.argv) > 2 else ''

  engine = create_engine(DATABASE_URL)
  session = Session(engine)

  with ESession() as esession:
    client = Client(esession)
    if cmd == 'lab_to_sticky':
      lab_to_sticky(session, client, int(arg))
    elif cmd == 'add_patient_labs':
      add_patient_labs(session, client, int(arg))
    elif cmd == 'update_patient_labs':
      update_patient_labs(session, client, int(arg))
    elif cmd == 'done':
      labs_done(session, int(arg))
    elif cmd == 'unreviewed_labs':
      unreviewed_labs(session, client, arg)
    elif cmd == "add_labs":
      add_labs(session, client, arg or date.today().strftime('%m/%d/%Y'))
    elif cmd == 'new_appt':
      new_appt(session, client, sys.argv[2], sys.argv[3], sys.argv[4], ' '.join(sys.argv[5:]) or 'lab')
    elif cmd == 'download_review_docs':
      download_review_docs(session, client, int(sys.argv[2]) if len(sys.argv) > 2 else 3)
    else:
      raise ValueError(f"Unknown: {cmd}")
