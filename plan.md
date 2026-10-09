# Plan: track the remaining imaging modalities in the lab summary

**Status (2026-12-03): complete.** All three modalities are implemented,
tested (`lab_summary_test.py`, 126 tests green) and verified against the
DB (x-ray: 101/111 patients tokenized, 0 leaks; echo: 25/25; MRI:
12/12). `summary_xray.py` (rule 9f) committed first; `summary_echo.py`
(rule 9g) and `summary_mri.py` (rule 9h) with it. The edge cases
decided: `cardiovascular report` and `breast us core needle biopsy`
stay untracked (documented at the x-ray dispatch in `lab_summary.py`);
`scoliosis` stays an untracked one-off (it matches no x-ray/`cr -`
prefix). No reference-patient golden strings changed (no reference
patient had an x-ray/echo/MRI row).

Handoff for the next agent. All investigation is done; this plan states the
findings, the design, and the acceptance criteria. Do **not** re-audit the
database for *what* is missing — the inventory below is complete as of
2026-11-28. You may still need to sample 2–3 real report notes per modality
to write the parsers (commands provided in step 1).

## 1. Context — what the one-line summary is

`lab_summary.py::build_lab_summary()` renders the compact token line shown on
the app's `/patient` page and written into the patient's yellow sticky note
(same shorthand, e.g. `11/2026- UA nl, TSH 2.5, ...`). It is a pure function
of the patient's lab rows (newest first); `lab_summary_test.py` is the test
suite (120 tests, all passing). Rules 1–55 in the module docstring cover the
lab orders; rules 9a–9e cover imaging.

Recent completed work (already merged into the working tree — do not redo):
- G-C fix: newer `Chlamydia / GC urine` item names (`... RNA, TMA, UROGENITAL`)
  added to `_CHLAMYDIA_ITEMS` / `_GONORRHEA_ITEMS`.
- Item-name fixes: `aPTT` (ptt), `TESTOSTERONE, TOTAL, MALES (ADULT), IA`
  (testo), `HEPATITIS D ANTIBODY, TOTAL` (hdv), `D003-D. microceras (mite)`
  (`_allergy_group` code-prefix pattern).
- Row-name additions for tracked tests: `PT and PTT`, `testosterone, serum`,
  `testosterone total for female, lc/ms`, `psa (free and total)`,
  `lipid panel w/ chol/hdl ratio`, `comp. metabolic panel (12)`,
  `hepatic function panel (6)`, `renal panel (10)` (phos), two newer HBV DNA
  order names, three newer HCV order names, the two quantitative HBsAb order
  names (+ item names), `hbsag quantitative, monitor`, the two IgM core-Ab
  order names (+ item names).
- New lab rules 46–55: calprotectin, insulin, CysC/eGFR, HFE, MMA/Hcy, GADA,
  Sjogren, transferrin, lithium, DHEA (helpers `_flag_member`,
  `_calprotectin_token`, `_cysc_egfr_tokens`, `_hfe_state`, `_hcy_tokens`,
  `_gada_token`, `_sjogren_token`).

## 2. Current state of imaging handling

In `_lab_tokens()` (lab_summary.py, the per-row loop before item parsing)
rows are intercepted in this order; each keeps **only the newest row per
label that has parseable report notes** (`_imaging_notes(result)` — the array
of item dicts whose `notes` field holds the report):

| Rule | Match | State | Token function |
|---|---|---|---|
| 9a CAC | `name in ct_cac_names` (3 names: `ct cardiac scoring`, `ct cardiac calcium score plus`, `cardiac calcium score plus`) | `ct_notes` (single) | `_ct_cac_token`, `_ct_cac_aorta_token`, `_ct_cac_vessel_tokens`, `_ct_cac_nodule_tokens` |
| 9b Mammo | `re.search(r"mammo\|mamo", name)` | `mammo_notes` (single) | `_mammo_token` |
| 9c US | `re.match(r"^us\b", name)` | `us_notes` dict keyed by `us_label(name)` (summary_us.py) | `us_token(notes, label)` |
| 9d BMD | `re.search("bone density", name)` (and the report must name a T-score site via `_bmd_sites`) | `bmd_notes` (single) | `_bmd_token` |
| 9e CT region | `re.match(r"^ct[\s\-]*(?:chest\|head\|abdomen)\b", name)` | `ct_scan_notes` dict keyed by `ct_label(name)` (summary_ct.py) | `ct_token(notes, label)` |

Notes:
- US rows whose notes are a `refer to ... report` deferral are skipped
  (`us_findings(notes)[1]`); CT rows without an `IMPRESSION` section are
  skipped (`ct_findings(notes)[1]`).
- `summary_us.py` / `summary_ct.py` are the parsers+renderers; the main file
  only dispatches and appends tokens in a **fixed order** (CAC block, then
  mammo, then US labels in a fixed order, then BMD, then CT labels in a
  fixed order, then the lab tokens). New imaging families must slot into this
  order deliberately (suggest: after the CT-region block, before the CBC
  block — see step 3).
- The newest contributing row (`first`) drives the leading `mm/yyyy`; imaging
  rows count as contributing.

## 3. What is untracked (complete inventory, 2026-11-28)

Every imaging row **not** covered by the five families above. All x-ray/echo/
MRI rows are `type = 1` and carry the report text in the `notes` field of a
single item dict (same shape as US/CT). Volume over all non-test patients:

### Plain films — 127 rows, 44 distinct row names
Prefix `x-ray ` **or** `cr - ` (CR = computed radiography, same modality, e.g.
`cr - chest-3views,fr/lat, w/ap lord`, `cr - ankle min 3 views (left)`).
Top names: `x-ray chest 2 views` (41), `x-ray lumbosacral spine 2-3 views`
(13), `x-ray shoulder min 2 views` (7), `x-ray lumbar spine 1 view` (5),
`x-ray cervical spine 2-3 views` (5), `x-ray knee 3-4 views` (4),
`x-ray chest- 3 views` (4), `x-ray ankle 2 views` (3), then 37 more
(one-offs/twos: foot, hand, hip uni/bil w/ pelvis, wrist, toe, orbits,
tibia/fibula, femur, elbow, finger(s), ribs ± chest, sacrum coccyx,
lumbosacral 1-view variants).
Sample notes header: `Exam # 44S287262 - November 17 2026 - CHEST 2 VIEWS -
Exam P...` (the FINDINGS/IMPRESSION section headers may differ from the US/CT
ones — verify in step 1).

### Echocardiogram — 25 rows, 2 names
`echo echocardiogram` (17), `echo echocardiogram w & w/o doppler tte` (8).
Sample notes header: `Exam # 44S281342 - November 12 2026 - ECHOCARDIOGRAM
WITH AN...`.

### MRI — 11 rows, 8 names
`mri 3t abdomen w/o & w/contrast` (2), `mri abdomen  w/contrast` (2 — note
the double space), `mri 3t abdomen w/ & w/o contrast` (2),
`mri 3t abdomen w & w/o contrast` (1), `mri lumbar spine w/contrast` (1),
`mri brain w & w/o contrast` (1), `mri breast; bil w 3d recon` (1),
`mr - shoulder without contrast (left)` (1).
Sample: `Exam # 51904360 - September 30 2026 - BRAIN WITH AND WITHOUT...`.

### Edge cases (decide explicitly, document the decision)
- `cardiovascular report` (3 rows, type 0): items are `Interpretation`
  (value `Note`) + `PDF Image` — **no report notes at all**. Keep untracked;
  add it to a skip list or a comment so a future audit doesn't flag it.
- `breast us core needle biopsy` (1 row): a US *procedure*; its name does not
  start with `us`, so it escapes the `^us\b` regex. It is not a diagnostic
  US region — keep untracked (comment it).
- `scoliosis` (1 row): an x-ray order name that carries normal report notes.
  If the x-ray label derivation handles it (`scoliosis` → spine), it comes
  along for free; if not, accept it as untracked one-off.
- X-ray/CR name variants are messy (trailing spaces, `min 2 views`,
  `(left)`/`(right)` side tags, `w/ap lord`, `fr/lat`). The **label** should
  be the body region (`chest`, `lumbosacral spine`, `lumbar spine`,
  `cervical spine`, `thoracic spine`, `shoulder`, `hip`, `knee`, `ankle`,
  `foot`, `hand`, `wrist`, `toe`, `orbits`, `ribs`, `femur`, `tibia/fibula`,
  `elbow`, `finger(s)`, `sacrum coccyx`); do not branch on view counts or
  side tags. `cr -` rows must label identically to their `x-ray` equivalents
  (strip the prefix, normalize).

## 4. Design (follow the existing families exactly)

1. **Parsers in new modules**, mirroring `summary_us.py` / `summary_ct.py`:
   - `summary_xray.py`: `xray_label(name)` (region from the row name,
     handling both `x-ray ` and `cr -` prefixes and the messy variants above),
     `xray_findings(notes)` → (findings_text, impression_or_None),
     `xray_token(notes, label)` → compact one-liner.
   - `summary_echo.py`: echo is single-label (`echo`); the token should
     capture what the note shorthand cares about (per the yellow notes: EF
     and major structural findings — study 2–3 real echo reports to fix the
     exact rendering, e.g. `echo: LVEF 55%, mild LVH. ...`).
   - `summary_mri.py`: `mri_label(name)` (region from the name: `abdomen`,
     `lumbar spine`, `brain`, `breast`, `shoulder`),
     `mri_findings(notes)` (skip reports without an `IMPRESSION` section,
     like the CT rule), `mri_token(notes, label)`.
   - Keep the module pattern: pure functions, no DB access, docstrings that
     quote real report excerpts.
2. **Dispatch in `_lab_tokens()`**, added after the CT-region block (before
   `items = _parse_items(...)`): same shape as the US/CT blocks — a
   `dict[label] = notes` for x-ray and MRI (newest row per label wins,
   skip empty-notes rows, skip MRIs without an impression), a single
   `echo_notes` like mammo. Add the token appends after the `ct_scan_notes`
   loop, in fixed label orders (define explicit label-order tuples like the
   US/CT ones, with a fallback loop for unknown labels).
3. **Docstring**: add rules 9f (x-ray), 9g (echo), 9h (MRI) after rule 9e,
   in the same style as the existing imaging rules; mention the `cr -`
   prefix and the skip decisions (cardiovascular report, breast US biopsy).
4. **Tests** in `lab_summary_test.py`: new sections
   `# X-RAY (plain films)`, `# ECHO (echocardiogram)`, `# MRI` modeled on
   the existing `# US (ultrasound...)` / `# CT chest / head / abdomen`
   sections (lines ~2440 / ~2956): fixtures built from *real* report notes
   (sampled in step 1, trimmed), asserting the exact token text, plus
   name-variant cases (`cr -` prefix, `min 2 views`, side tags, the
   double-space `mri abdomen  w/contrast`), the skip cases (empty notes,
   MRI without impression), and — if any reference patient in
   `test_reference_patients` has an x-ray/echo/MRI row — update that
   golden string.
5. **No app.py changes needed**: `/patient` already passes every lab row to
   `build_lab_summary` (app.py ~line 503 / ~1272) and already renders the
   lab `type` icon.

## 5. Step-by-step

1. **Sample real reports** (only permitted "investigation"): run
   ```
   python sql_query.py "SELECT name, result FROM lab WHERE lower(name) IN
     ('x-ray chest 2 views','echo echocardiogram','mri brain w & w/o
     contrast') AND result IS NOT NULL ORDER BY result_date DESC NULLS LAST
     LIMIT 6"
   ```
   (or the `psycopg2` one-liner pattern used in this repo, `config.PG_DSN`),
   and read the full `notes` text for 2–3 rows per modality. Confirm the
   section headers (FINDINGS / IMPRESSION / IMPRESSION ONLY variants) and
   how echo reports phrase EF. Fix the parser regexes on that evidence.
2. Write `summary_xray.py`, `summary_echo.py`, `summary_mri.py` (+ import
   them at the top of `lab_summary.py` like the other two).
3. Wire the dispatch + token appends into `_lab_tokens()` (section 4.2).
4. Docstring rules 9f–9h + the edge-case comments (section 4.3).
5. Tests (section 4.4). Run `python -m pytest lab_summary_test.py -q` —
   must be all green (120 pre-existing tests must keep passing; new ones
   added).
6. **End-to-end check** against the DB for one patient per modality, e.g.:
   ```
   python -c "
   import psycopg2; from config import PG_DSN
   from lab_summary import build_lab_summary
   conn = psycopg2.connect(PG_DSN)
   for mrn in (...pick patients with x-ray / echo / mri rows...):
       cur = conn.cursor()
       cur.execute('SELECT name, result, result_date, date FROM lab WHERE
                    mrn=%s AND result IS NOT NULL ORDER BY result_date DESC
                    NULLS LAST, id DESC', (mrn,))
       labs = [{'name': n, 'result': r, 'result_date': rd, 'date': d}
               for n, r, rd, d in cur]
       print(mrn, build_lab_summary(labs))"
   ```
   The rendered line must read like the yellow-note shorthand a doctor would
   write for that report (spot-check the patient's `patient.yellow_note`).
7. `git add lab_summary.py lab_summary_test.py summary_xray.py
   summary_echo.py summary_mri.py && git commit` (commit message:
   `lab_summary: track x-ray / echo / MRI reports (rules 9f-9h)`).

## 6. Acceptance criteria

- `python -m pytest lab_summary_test.py -q` fully green.
- A patient whose newest x-ray / echo / MRI result is in the DB gets a token
  in `build_lab_summary` for each modality (newest report per region label),
  and the token text is the report's findings/impression compressed the way
  the doctor writes it in the sticky note (verify against
  `patient.yellow_note` for at least one real patient per modality).
- Newest-first: an older x-ray is ignored when a newer one for the same
  label exists; empty/notes-less rows are skipped; MRI rows without an
  IMPRESSION section are skipped; `cardiovascular report` and `breast us
  core needle biopsy` produce nothing (documented).
- No behavior change for any currently-tracked family (US/CT/CAC/mammo/BMD
  golden strings untouched except where a reference patient's new token
  order legitimately shifts the line).

## 7. Non-goals

- No more lab-order work: the lab rules 1–55 are settled; the remaining
  untracked lab names (protein electrophoresis, vitamin A, toxoplasma,
  aldosterone/renin, ANA profile 12, troponin, HCV fibro-sure, NMR lipids,
  ...) have **zero** yellow-note mentions and stay out of the summary.
- No parsing of `cardiovascular report` (PDF blob, no notes field).
- No app.py / DB schema / interface changes.
- Do not touch the reference-patient golden strings in
  `test_reference_patients` except where a newly tracked imaging row changes
  that patient's line — update them deliberately, with a comment.

## 8. Pointers

- `lab_summary.py` — module docstring (rules), `_lab_tokens` (dispatch +
  fixed token order), `_imaging_notes`, `ct_cac_names`, `_bmd_sites`.
- `summary_us.py` / `summary_ct.py` — the pattern to copy.
- `lab_summary_test.py` — `# US (ultrasound)` / `# CT chest / head /
  abdomen` sections are the test templates; `test_reference_patients`
  holds the golden lines.
- `config.py` (`PG_DSN`) + `sql_query.py` for ad-hoc SQL; DB: `lab`
  (mrn, name, result, result_date, type) joined to `patient`
  (`is_test`, `yellow_note`).
