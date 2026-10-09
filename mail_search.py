"""Search syntax for the /mail page's search box (templates/mail.html).

The box's contents are posted to /api/mail as search[value] and parsed
here: label:NAME tokens are exact label filters (labels with spaces are
double-quoted, label:"new pt form"); before:YYYY/M/D and
after:YYYY/M/D tokens (month/day optional) compare the message Date
against the start of that day in the practice's time zone (before: is
strict, after: is inclusive); everything else is a literal substring,
case-insensitive, against the subject, sender, recipients (the To/Cc
headers) and labels. The conditions AND together.

templates/mail.html carries a JavaScript mirror of tokenize() (it builds
the same tokens for the label tree's clicks and tracks the active
labels); keep the two in sync.
"""
from datetime import datetime
from zoneinfo import ZoneInfo

# The practice's time zone (the same one the schedule page buckets days
# in): the day a before:/after: value names starts here.
PACIFIC = ZoneInfo("America/Los_Angeles")

# Matches the subject, the sender, the recipients (the To and Cc
# headers; "to" is a reserved Postgres word, so it is quoted) or any
# label (the label array cast to text is the brace-wrapped, comma-
# joined list); bound to :search.
TEXT_SEARCH = ("subject ILIKE :search OR sender ILIKE :search "
               "OR \"to\" ILIKE :search OR cc ILIKE :search "
               "OR label::text ILIKE :search")


def tokenize(value: str) -> list[str]:
    """Split a search box value into tokens: whitespace separates them,
    except inside a label: token's double quotes (label:"new pt form").
    Returned label: tokens carry the unwrapped label after the prefix."""
    tokens: list[str] = []
    i, n = 0, len(value)
    while i < n:
        c = value[i]
        if c.isspace():
            i += 1
            continue
        j = i
        while j < n and not value[j].isspace():
            j += 1
        raw = value[i:j]
        rest = raw[6:]
        if raw.startswith("label:") and rest.startswith('"'):
            # label:"..." — the label may span whitespace, so the closing
            # quote comes after the raw (whitespace-delimited) span.
            close = value.find('"', j)
            if close == -1:
                # Unterminated quote: the rest of the input is the label.
                tokens.append("label:" + rest[1:])
                break
            tokens.append(f"label:{value[i + 7:close]}")
            i = close + 1
        else:
            tokens.append(raw)
            i = j
    return tokens


def _parse_day(value: str) -> datetime | None:
    """The start of the day a before:/after: value names — year,
    year/month, or year/month/day — in the practice's time zone; None
    when the value is not a day or the date is invalid."""
    parts = value.split("/")
    if len(parts) > 3 or not all(p.isdigit() for p in parts):
        return None
    year = int(parts[0])
    month = int(parts[1]) if len(parts) > 1 else 1
    day = int(parts[2]) if len(parts) > 2 else 1
    try:
        return datetime(year, month, day, tzinfo=PACIFIC)
    except ValueError:
        return None


def where_for(value: str) -> tuple[str | None, dict]:
    """(WHERE-clause fragment, its named args) for a search box value.

    label:NAME tokens become exact label filters — label @> ARRAY[...],
    which (unlike = ANY) the planner serves from the ix_mail_label GIN
    index; before:/after: compare the message Date against the start of
    the named day (before: strict, after: inclusive, unparseable values
    ignored); the remaining text is a literal substring (TEXT_SEARCH,
    bound to :search, parenthesized so its ORs can't escape the AND).
    (None, {}) when the value has none of those."""
    tokens = tokenize(value)

    where, where_args = None, {}
    for i, tok in enumerate(t for t in tokens
                            if t.startswith(("before:", "after:"))):
        day = _parse_day(tok.split(":", 1)[1])
        if day is None:
            continue
        op = "<" if tok.startswith("before:") else ">="
        where_args[f"date{i}"] = day
        cond = f"date {op} :date{i}"
        where = f"{where} AND {cond}" if where else cond

    labels = [t[6:].lower() for t in tokens
              if t.startswith("label:") and t[6:]]
    for i, lbl in enumerate(labels):
        cond = f"label @> ARRAY[:label{i}]::text[]"
        where = f"{where} AND {cond}" if where else cond
        where_args[f"label{i}"] = lbl

    text = " ".join(t for t in tokens
                    if not t.startswith(("label:", "before:", "after:")))
    if text:
        where = f"{where} AND ({TEXT_SEARCH})" if where else f"({TEXT_SEARCH})"
        where_args["search"] = f"%{text}%"
    return where, where_args
