import re

# The multi-page Studycast report's page furniture (rule 9g): the
# `NAME date Page N of M` footer, the `www.studycast.com` /
# `SimonMed Imaging` / `Transthoracic Echocardiogram Study Report`
# page-header block, the `____` rule lines, and the Studycast study
# URL lines. The furniture interleaves the `FINDINGS` / `CONCLUSIONS`
# sections (a section's head ends one page, its text opens the next),
# so the lines are dropped per line, not cut at.
_ECHO_PAGE_RE = re.compile(
    r"^\s*\S+.*\bpage\s+\d+\s+of\s+\d+\s*$"
    r"|^\s*www\.studycast\.com\s*$|^\s*simonmed\s+imaging\s*$"
    r"|transthoracic\s+echocardiogram\s+study\s+report"
    r"|^\s*_{5,}\s*$"
    r"|^\s*https?://\S*studycast\S*$", re.I)
# The section's real end (rule 9g): the study's sign-off lines.
_ECHO_END_RE = re.compile(
    r"^\s*(?:approved\s+by|electronically\s+signed)\b", re.M | re.I)
# Conclusion lines that are normal statements or boilerplate, not
# findings (rule 9g): the normal cavity / wall-thickness / wall-motion
# / diastolic-filling / RV statements, the `structurally normal` valve
# lines, the bare `Trileaflet aortic valve.` line, the `no ...`
# negative statements (a `Trace ...` line is a `no` statement for
# this purpose), the `TR Peak Gradient` / `RVSP` / valve-gradient
# measurement lines, the `Unable to assess ...` limitation lines, and
# the `Study Quality` / `Study degradation` lines.
_ECHO_NORMAL_RE = re.compile(
    r"normal\s+left\s+ventricular|left\s+ventricle\s+cavity\s+is\s+normal"
    r"|normal\s+left\s+ventricular\s+wall\s+thickness"
    r"|normal\s+lv\s+systolic\s+function"
    r"|left\s+atrial\s+cavity\s+is\s+normal"
    r"|normal\s+right\s+(?:atrial|ventricle)\s+cavity"
    r"|normal\s+global\s+wall\s+motion"
    r"|normal\s+right\s+ventricular\s+function"
    r"|normal\s+diastolic\s+filling"
    r"|normal\s+tapse"
    r"|normal\s+pulmonary\s+artery|ivc\s+is\s+normal"
    r"|structurally\s+normal"
    r"|^\s*trileaflet\s+aortic\s+valve\.\s*$"
    r"|no\s+(?:regurgitation|evidence|wall\s+thickening|stenosis|mass)"
    r"|aortic\s+root\s+is\s+normal\b"
    r"|unable\s+to\s+assess"
    r"|study\s+quality|study\s+degradation"
    r"|^\s*trace\b"
    r"|pk\s+grad|peak\s+gradient|rvsp\s+measures", re.I)
# A normal `EF` (a calculated EF at or above 50, a visual range whose
# lower limit is at or above 55) is not a finding (rule 9g).
_EF_CALC_RE = re.compile(r"calculated\s+ef\s+(\d+(?:\.\d+)?)\s*%", re.I)
_EF_VIS_RE = re.compile(r"visual\s+ef\s+is\s+(\d+)\s*-\s*(\d+)\s*%", re.I)


def _echo_conclusions(notes):
    """The report's `CONCLUSIONS` section text (the report's condensed
    findings list; the `FINDINGS` section when the report carries no
    `CONCLUSIONS`) -- the section runs to the sign-off lines, the
    page furniture dropped (rule 9g). None for a report with neither
    section (a pending study's measurement pages only)."""
    for head in (r"^\s*conclusions?\s*:\s*", r"^\s*findings\s*:\s*"):
        m = re.search(head, notes, re.M | re.I)
        if m is None:
            continue
        rest = notes[m.end():]
        if m := _ECHO_END_RE.search(rest):
            rest = rest[:m.start()]
        lines = [line for line in rest.splitlines()
                 if not _ECHO_PAGE_RE.search(line)]
        text = "\n".join(lines)
        if text.strip():
            return text
    return None


# A bare measurement fragment left dangling by the report's line
# wrap (`3.8 cm` after `The aortic root is mildly dilated.`) is not
# a finding (rule 9g).
_ECHO_NUMBER_LINE_RE = re.compile(
    r"^\d[\d.,]*\s*(?:%|mm|cm|ml|m/s|mmhg)?[.\s]*$")


def _echo_scan(text):
    """The echo report's EF and finding lines (rule 9g): the EF is an
    `EF {val}` string when abnormal (a calculated EF below 50, a
    visual range below 55 -- the range as given, `EF 50-55`; the
    calculated EF wins over the visual one), else None; findings is
    the abnormal conclusion lines (the normal / `trace` /
    measurement / limitation ones dropped)."""
    ef_calc = None
    ef_vis = None
    findings = []
    for raw in text.splitlines():
        line = re.sub(r"^\s*\d+\.\s*", "", raw.strip())
        line = re.sub(r"\s+", " ", line)
        if not line:
            continue
        if m := _EF_CALC_RE.search(line):
            ef_calc = float(m.group(1))
            line = _EF_CALC_RE.sub("", line).strip(" .,")
        if m := _EF_VIS_RE.search(line):
            ef_vis = (float(m.group(1)), float(m.group(2)))
            line = _EF_VIS_RE.sub("", line).strip(" .,")
        if (not line or _ECHO_NORMAL_RE.search(line)
                or _ECHO_NUMBER_LINE_RE.search(line)):
            continue
        findings.append(line.rstrip("."))
    ef = None
    if ef_calc is not None and ef_calc < 50:
        ef = f"EF {ef_calc:g}"
    elif ef_vis is not None and ef_vis[0] < 55:
        ef = f"EF {ef_vis[0]:g}" + (f"-{ef_vis[1]:g}"
                                    if ef_vis[1] != ef_vis[0] else "")
    return ef, findings


def echo_token(notes):
    """The echo report's one-line token (rule 9g): `Echo nl` when the
    report's conclusions name no abnormality (a normal EF -- calculated
    at or above 50, visual at or above 55 -- is not reported, like a
    normal wall motion), else `Echo: ` + the abnormal statements, an
    abnormal `EF {val}` first -- eg `Echo: EF 42. Global hypokinesis`;
    None for a report with no `CONCLUSIONS` / `FINDINGS` section
    (a pending study's measurement pages only)."""
    text = _echo_conclusions(notes)
    if text is None:
        return None
    ef, findings = _echo_scan(text)
    if ef:
        findings.insert(0, ef)
    if not findings:
        return "Echo nl"
    return "Echo: " + ". ".join(findings)
