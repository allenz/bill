import re

_BIRADS_RE = re.compile(r"BI-?RADS\s*(\d)", re.I)


def mri_label(name):
    """The yellow notes' region label for an `MRI ...` / `MR - ...`
    order name (rule 9h), in the established imaging-label
    vocabulary: `brain` -> `head` and `abdomen` -> `abd` (like the CT
    labels), `lumbar spine` -> `lumbar` (the yellow notes' `MRI
    lumbar-` shorthand), else the first region word -- eg `mri brain
    w & w/o contrast` -> `head`, `mri 3t abdomen w/o & w/contrast`
    -> `abd` (a `pelvis` name `abd/pelvic`, like CT), `mri breast;
    bil w 3d recon` -> `breast`, `mr - shoulder without contrast
    (left)` -> `shoulder`."""
    rest = re.sub(r"^(?:mri|mr)[\s\-;]+", "", name)
    if "brain" in rest or "head" in rest:
        return "head"
    if "lumbar" in rest:
        return "lumbar"
    if "cervical" in rest:
        return "cervical"
    if "thoracic" in rest and "spine" in rest:
        return "thoracic"
    if "abdomen" in rest or "abdominal" in rest:
        return "abd/pelvic" if ("pelvis" in rest or "pelvic" in rest) else "abd"
    for keyword in ("breast", "shoulder", "knee", "wrist", "hip", "femur",
                    "foot", "hand", "ankle", "spine", "liver", "prostate",
                    "pelvis", "neck"):
        if keyword in rest:
            return keyword
    for word in re.split(r"\W+", rest):
        if word not in ("", "t", "w", "wo", "with", "without", "contrast",
                        "and", "or", "bil", "bilateral", "recon", "3d",
                        "left", "right", "study", "exam", "examination"):
            return word
    return "mri"


# The report tails that end the `IMPRESSION` section (rule 9h): the
# signed-by / radiologist-hotline / referral-letter lines, the
# report's `ADDENDUM` / `DISCLAIMER` section heads, the `CONTRAST:`
# line of a report whose `IMPRESSION` trails the contrast line, the
# `FLEISCHNER SOCIETY` head / `COMPUTED TOMOGRAPHY OF` / `HISTORY:` /
# `FINDINGS:` heads of a second report appended to the same notes
# field, and the breast report's MQSA letter line.
_MRI_TAIL_RE = re.compile(
    r"electronically\s+signed\s+by"
    r"|thank\s+you\s+for"
    r"|radiologist\s+hotline"
    r"|in\s+compliance\s+with\s+mqsa"
    r"|^\s*(?:addendum|disclaimer|contrast)\s*:"
    r"|^\s*recommended\s+follow[- ]?up\s*:?\s*$"
    r"|^\s*fleischner\s+society\b"
    r"|^\s*computed tomography\s+of\b|^\s*history\s*:"
    r"|^\s*findings\s*:", re.M | re.I)
# Impression sentences that are boilerplate or advice, not findings
# (rule 9h): the radiologist-signature lines (an `M.D.` / `Diplomate`
# / `CAQ` / `Fellowship trained` line), the `Given the positive
# findings` transmission line, the `chronic and ancillary` / `Please
# see above` filler lines, the journal-citation lines, the
# `Technically limited` / `Study degradation` limitation lines, the
# breast report's `BI-RADS` assessment line and the ACS
# lifetime-risk screening guideline block, and the `recommend ...
# ACR recommendations` citation lines.
_MRI_SKIP_RE = re.compile(
    r"^\s*exam\s*#|^\s*exam\s+performed\s+at\b"
    r"|^\s*indication\b|^\s*technique\b|^\s*comparison\b"
    r"|^\s*contrast\s*:|radiation\s+dose"
    r"|\bM\.D\.?\b|\bDiplomate\b|American Board of Radiology"
    r"|\bCAQ\b|\bDABR\b|fellowship\s+trained"
    r"|\bdisclaimer\b"
    r"|\bgiven\s+the\s+positive\s+findings\b"
    r"|to be communicated to the ordering"
    r"|chronic\s+and\s+ancillary|please\s+see\s+above"
    r"|\bet\s+al\b|\bJ\s+Am\s+Coll\s+Radiol\b|\bRadiology\s+\d{4}\b"
    r"|^\s*bi-?rads\b"
    r"|lifetime\s+risk|american\s+cancer\s+society"
    r"|\bacs\s+guidelines\b|^\s*yearly\s+mammogram\b"
    r"|\bper\s+acr\b|acr\s+recommendations"
    r"|technically\s+limited|study\s+degradation|limits?\s+evaluation"
    r"|verbally\s+given|time\s+of\s+dictation"
    r"|\bclinical\s+correlation\b"
    r"|^\s*recommend(?:ed)?\b"
    r"|^\s*additionally, patient is undergoing"
    r"|^\s*this\s+is\s+probably\b|this\s+may\s+be\s+followed", re.I)
# Negative-statement / limitation phrases that make an impression
# sentence an `nl` statement, not a finding (rule 9h).
_MRI_NEG_PHRASE_RE = re.compile(
    r"unremarkable|\bwithin normal limits\b|\bno evidence\b"
    r"|\bno acute\b|\bno abnormal\b|\bno suspicious\b|\bno focal\b"
    r"|\bno definite\b"
    r"|\bno\s+(?:other\s+|additional\s+)?significant\b"
    r"|\bno significant interval change\b"
    r"|without significant interval change\b"
    r"|\bno need for (?:further\s+)?follow-?up\b"
    r"|\bno further (?:follow-?up|evaluation)\b"
    r"|\bno (?:frank\s+)?(?:disc\s+)?(?:extrusion|hemorrhage)\b"
    r"|\bno spinal canal stenosis\b"
    r"|\bnot (?:seen|dilated|enlarged)\b|\bis not seen\b"
    r"|\bappears? (?:to be )?normal\b|\bis normal\b|\bgrossly normal\b"
    r"|\bno (?:free fluid|free air)\b"
    r"|\bno (?:mass|adenopathy|effusion)\b"
    r"|\brequires? no follow[- ]?up\b|require no follow-up\b"
    r"|\bbenign\s+(?:hepatic\s+|renal\s+)?cysts?\b", re.I)
# A `No A, B or C ...` list of absent findings is a negative
# statement, not a finding (rule 9h).
_MRI_NEG_LIST_RE = re.compile(r"^\s*no\s+.+\bor\b", re.I)
# The finding words that keep a `No ...` / `Normal ...` sentence a
# finding (a followed-up mass, a nodule `measuring` a size, a fatty
# liver, a stenosis / tear / herniation) (rule 9h).
_MRI_FINDING_RE = re.compile(
    r"\bmasses?\b|\bcysts?\b|\bstones?\b|\bcalcul\w*"
    r"|\bnodules?[^.]*\bmeasuring\b|\bfatty\b|\bsteatos\b"
    r"|\bstenosis\b|\btears?\b|\bhemorrhage\b|\bherniat\w*"
    r"|\bfracture\b", re.I)
# A bare two-word all-caps-initial line with no punctuation (the
# radiologist's signature on a report with no `M.D.` / `DABR` / `CAQ`
# tag, a `Lance A.` / `ZINN WILLIAM` line) is not a finding (a
# sentence-case line like `Joint effusion.` is)
# (rule 9h).
_MRI_NAME_LINE_RE = re.compile(r"^\s*[A-Z]\w*\s+[A-Z][\w.]*,?\s*$")
# A bare all-caps section header with nothing after its colon is not
# a finding (rule 9h).
_MRI_HEADER_RE = re.compile(r"^\s*[A-Z][A-Z0-9 /&\-]*:\s*$")
# Remove just the trailing cross-reference in a finding sentence
# (`... and additional findings as above`, the abdominal-MRI template
# line `Atherosclerosis and additional findings as above`)
_CROSSREF_TAIL_RE = re.compile(
    r"\s*[,;]?\s*(?:and\s+)?"
    r"(?:other\s+|additional\s+)?"
    r"(?:chronic\s+and\s+ancillary\s+)?"
    r"findings?(?:\s+and\s+details)?\s+as\s+(?:above|described)\s*\.?$")


def _mri_impression(notes):
    m = re.search(r"^\s*(?:IMPRESSION|CONCLUSION|ASSESSMENT)\s*:?\s*",
                  notes, re.M | re.I)
    if m is None:
        return None
    rest = notes[m.end():]
    cuts = [mm.start() for mm in _MRI_TAIL_RE.finditer(rest)]
    if cuts:
        rest = rest[:min(cuts)]
    return rest


def mri_findings(notes):
    """The report's `IMPRESSION` (or `CONCLUSION` / `ASSESSMENT`)
    finding sentences (rule 9h): `([], False)` when the report has no
    such section or no usable sentence in it, else the finding
    sentences (the negative / advice / boilerplate ones dropped) and
    `True`."""
    impression = _mri_impression(notes)
    if impression is None:
        return [], False
    segs = []
    for raw in impression.splitlines():
        line = re.sub(r"^\s*\d+\.\s*", "", raw.strip())
        if not line:
            continue
        if _MRI_NAME_LINE_RE.match(line):
            continue
        if _MRI_HEADER_RE.match(line):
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
            if not sent or _MRI_NAME_LINE_RE.match(sent) \
                    or _MRI_SKIP_RE.search(sent):
                continue
            # the cross-reference tail pointing back at the findings
            # section is cut, the finding kept; a sentence of only
            # tail is dropped and does not count as usable
            sent = _CROSSREF_TAIL_RE.sub("", sent).strip()
            if not sent.rstrip("."):
                continue
            any_sent = True
            if _MRI_NEG_PHRASE_RE.search(sent):
                continue
            if (re.match(r"^(?:no|non)[\s\-]", sent, re.I)
                    or re.match(r"^(?:otherwise\s+)?normal\b", sent, re.I)):
                if _MRI_NEG_LIST_RE.search(sent) \
                        or not _MRI_FINDING_RE.search(sent):
                    continue
            findings.append(sent.rstrip("."))
    return findings, any_sent


def mri_token(notes, label):
    """The MRI report's one-line token (rule 9h): a breast report's
    `BI-RADS 1-2` is `MRI breast nl`, like a mammo; `MRI {label} nl`
    when the impression has no findings, else the finding sentences --
    eg `MRI lumbar: Foraminal stenosis at L3-S1`; None for a report
    without a usable `IMPRESSION` section."""
    matches = list(_BIRADS_RE.finditer(notes))
    if matches and int(matches[-1].group(1)) in (1, 2):
        return f"MRI {label} nl"
    findings, any_sent = mri_findings(notes)
    if not any_sent or (matches and not findings):
        return None
    if not findings:
        return f"MRI {label} nl"
    return f"MRI {label}: " + ". ".join(findings)
