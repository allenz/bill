import re

def xray_label(name):
    """The yellow notes' region label for an `X-Ray ...` / `CR - ...`
    order name (rule 9f; the `CR -` prefix is computed radiography,
    the same modality): a chest exam is `CXR`, else the first name
    word that is not a view-count / side / position tag (a
    `lumbosacral` region reports as `lumbar`, the way the yellow
    notes write it) -- eg `x-ray lumbosacral spine 2-3 views` ->
    `lumbar`, `cr - ankle min 3 views (left)` -> `ankle`, `cr -
    chest-3views,fr/lat, w/ap lord` -> `CXR`."""
    rest = re.sub(r"^(?:x-?ray|cr)[\s\-]+", "", name)
    for word in re.split(r"\W+", rest):
        if word in ("", "view", "views", "or", "min", "plus", "s", "fr",
                    "lat", "w", "ap", "lord", "uni", "bilateral", "left",
                    "right", "study") or "view" in word or word.isdigit():
            continue
        if word in ("chest", "thorax"):
            return "CXR"
        if word == "lumbosacral":
            return "lumbar"
        return word
    return "CXR" if "chest" in name else "xray"


# The report tails that end the `IMPRESSION` section (rule 9f): the
# signed-by / radiologist-hotline / referral-letter lines, the
# report's `RECOMMENDATION` / `DIAGNOSES` / `ADDENDUM` / `DISCLAIMER`
# section heads, the `FLEISCHNER SOCIETY` head / `COMPUTED
# TOMOGRAPHY OF` / `HISTORY:` / `FINDINGS:` heads of a second report
# (a CT of the same exam) appended to the same notes field, and the
# report's `Recommended follow-up` line.
_XRAY_TAIL_RE = re.compile(
    r"electronically\s+signed\b"
    r"|thank\s+you\s+for"
    r"|radiologist\s+hotline"
    r"|^\s*(?:recommendations?|diagnoses|addendum|disclaimer)\s*:"
    r"|^\s*recommended\s+follow[- ]?up\s*:?\s*$"
    r"|^\s*fleischner\s+society\b"
    r"|^\s*computed tomography\s+of\b|^\s*history\s*:"
    r"|^\s*findings\s*:", re.M | re.I)
# Impression sentences that are boilerplate or advice, not findings
# (rule 9f): the report's `Exam #` / `Exam Performed at` head lines,
# the `INDICATION` / `TECHNIQUE` / `COMPARISON` / `CONTRAST` lines,
# the dose lines, the radiologist-signature lines (an `M.D.` /
# `Diplomate` / `CAQ` line, the `Authored By` line), the `Given the
# positive findings` transmission line, the `chronic and ancillary` /
# `Please see above` filler lines, the journal-citation lines, and --
# x-ray specific -- the `Recommend ...` follow-up lines (a `Recommend
# follow-up x-ray in 2 weeks` / `Recommend CT chest for further
# evaluation` line) and the `suggest correlation with an MRI` /
# `clinical correlation` advice lines (`If radicular symptoms are
# present, suggest correlation with an MRI examination.`).
_XRAY_SKIP_RE = re.compile(
    r"\bauthored\s+by\b"
    r"|^\s*exam\s*#|^\s*exam\s+performed\s+at\b"
    r"|^\s*indication\b|^\s*technique\b|^\s*comparison\b"
    r"|^\s*contrast\s*:|radiation\s+dose|ctdi\s+volume|\balara\b"
    r"|\bdlp\b"
    r"|\bM\.D\.?\b|\bDiplomate\b|American Board of Radiology"
    r"|\bCAQ\b|\bDABR\b"
    r"|\bdisclaimer\b"
    r"|\bgiven\s+the\s+positive\s+findings\b"
    r"|to be communicated to the ordering"
    r"|chronic\s+and\s+ancillary|please\s+see\s+above"
    r"|\bet\s+al\b|\bJ\s+Am\s+Coll\s+Radiol\b|\bRadiology\s+\d{4}\b"
    r"|^\s*recommend(?:ed)?\b"
    r"|\bsuggest\s+(?:correlation|an?\s+MRI)\b"
    r"|\bcorrelate\s+with\s+an?\s*MRI\b"
    r"|\bcorrelation\s+is\s+advised\b"
    r"|\bclinical\s+correlation\b"
    r"|\bcorrelate\b.*\blaboratory\b", re.I)
# Negative-statement phrases that make an impression sentence an `nl`
# statement, not a finding (rule 9f).
_XRAY_NEG_PHRASE_RE = re.compile(
    r"unremarkable|\bwithin normal limits\b|\bno evidence\b"
    r"|\bno acute\b|\bno abnormal\b|\bno suspicious\b|\bno focal\b"
    r"|\bno definite\b"
    r"|\bno\s+(?:other\s+|additional\s+)?significant\b"
    r"|\bno significant interval change\b"
    r"|\bno need for (?:further\s+)?follow-?up\b"
    r"|\bno further (?:follow-?up|evaluation)\b"
    r"|\bno hemorrhage\b"
    r"|\bnot (?:seen|dilated|enlarged)\b|\bis not seen\b"
    r"|\bappears? (?:to be )?normal\b|\bis normal\b|\bgrossly normal\b"
    r"|\bno (?:free fluid|free air)\b", re.I)
# A `No A, B or C ...` list of absent findings (`No fracture or
# dislocation`) is a negative statement, not a finding (rule 9f).
_XRAY_NEG_LIST_RE = re.compile(r"^\s*no\s+.+\bor\b", re.I)
# The finding words that keep a `No ...` / `Normal ...` sentence a
# finding (rule 9f).
_XRAY_FINDING_RE = re.compile(
    r"\bmasses?\b|\bcysts?\b|\bstones?\b|\bcalcul\w*"
    r"|\bnodules?[^.]*\bmeasuring\b|\bfatty\b|\bsteatos\b", re.I)
# A bare two-word line / sentence with no punctuation (the
# radiologist's signature name, the report's `Or her` dictation typo)
# is not a finding (rule 9f).
_XRAY_NAME_LINE_RE = re.compile(r"^\s*[A-Z]\w*\s+\w+\s*$")
# A bare all-caps section header with nothing after its colon (an
# empty `MIPS:` attestation line) is not a finding (rule 9f).
_XRAY_HEADER_RE = re.compile(r"^\s*[A-Z][A-Z0-9 /&\-]*:\s*$")
# Remove just the trailing cross-reference in a finding sentence
# (`..., and additional findings as above`)
_CROSSREF_TAIL_RE = re.compile(
    r"\s*[,;]?\s*(?:and\s+)?"
    r"(?:other\s+|additional\s+)?"
    r"(?:chronic\s+and\s+ancillary\s+)?"
    r"findings?(?:\s+and\s+details)?\s+as\s+(?:above|described)\s*\.?$")


def _xray_impression(notes):
    m = re.search(r"^\s*(?:IMPRESSION|CONCLUSION|ASSESSMENT)\s*:?\s*",
                  notes, re.M | re.I)
    if m is None:
        return None
    rest = notes[m.end():]
    cuts = [mm.start() for mm in _XRAY_TAIL_RE.finditer(rest)]
    if cuts:
        rest = rest[:min(cuts)]
    return rest


def xray_findings(notes):
    """The report's `IMPRESSION` (or `CONCLUSION` / `ASSESSMENT`)
    finding sentences (rule 9f): `([], False)` when the report has no
    such section or no usable sentence in it, else the finding
    sentences (the negative / advice ones dropped) and `True`."""
    impression = _xray_impression(notes)
    if impression is None:
        return [], False
    segs = []
    for raw in impression.splitlines():
        line = re.sub(r"^\s*\d+\.\s*", "", raw.strip())
        if not line:
            continue
        if _XRAY_NAME_LINE_RE.match(line):
            continue
        if _XRAY_HEADER_RE.match(line):
            continue
        if segs and (line[0].islower() or line[0] in "(-"):
            segs[-1] += " " + line
        else:
            segs.append(line)
    findings = []
    any_sent = False
    for seg in segs:
        seg = re.sub(r"\s+", " ", seg).strip()
        for sent in re.split(r"(?<=[.!?;])\s+(?=[A-Z\"(])", seg):
            sent = sent.strip()
            if not sent or _XRAY_NAME_LINE_RE.match(sent) \
                    or _XRAY_SKIP_RE.search(sent):
                continue
            # the cross-reference tail pointing back at the findings
            # section is cut, the finding kept; a sentence of only
            # tail is dropped and does not count as usable
            sent = _CROSSREF_TAIL_RE.sub("", sent).strip()
            if not sent.rstrip("."):
                continue
            any_sent = True
            if _XRAY_NEG_PHRASE_RE.search(sent):
                continue
            if (re.match(r"^(?:no|non)[\s\-]", sent, re.I)
                    or re.match(r"^(?:otherwise\s+)?normal\b", sent, re.I)):
                if _XRAY_NEG_LIST_RE.search(sent) \
                        or not _XRAY_FINDING_RE.search(sent):
                    continue
            findings.append(sent.rstrip("."))
    return findings, any_sent


def xray_token(notes, label):
    """The x-ray report's one-line token (rule 9f): `CXR nl` /
    `Xray {label} nl` when the impression has no findings (a
    `Recommend ...` / `suggest correlation with an MRI` advice line
    is not a finding), else the finding sentences -- eg 18105's
    report renders `Xray lumbar: Lumbar spondylosis with mildly
    decreased disc height at L5-S1 level`; None for a report without
    a usable `IMPRESSION` section."""
    findings, any_sent = xray_findings(notes)
    if not any_sent:
        return None
    prefix = label if label == "CXR" else f"Xray {label}"
    if not findings:
        return f"{prefix} nl"
    return f"{prefix}: " + ". ".join(findings)
