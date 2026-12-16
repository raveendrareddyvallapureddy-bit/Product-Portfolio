"""Dates, references and paragraph labels as they appear in RBI instructions."""
from __future__ import annotations

import re
from datetime import date

MONTHS = {m: i + 1 for i, m in enumerate(["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"])}
_MON = r"(?:Jan(?:uary)?|Feb(?:ruary)?|Mar(?:ch)?|Apr(?:il)?|May|June?|July?|Aug(?:ust)?|Sep(?:t(?:ember)?)?|Oct(?:ober)?|Nov(?:ember)?|Dec(?:ember)?)"
DATE_RE = re.compile(
    rf"\b(?:(?P<d1>\d{{1,2}})(?:st|nd|rd|th)?\s+(?P<m1>{_MON})\.?,?\s+(?P<y1>(?:19|20)\d{{2}})"
    rf"|(?P<m2>{_MON})\.?\s+(?P<d2>\d{{1,2}})(?:st|nd|rd|th)?,?\s+(?P<y2>(?:19|20)\d{{2}}))\b",
    re.IGNORECASE,
)
RBI_REF_RE = re.compile(r"\bRBI/(?:[A-Z]{2,5}/)?\d{4}-\d{2}/\d{1,4}\b")
DEPT_REF_RE = re.compile(r"\b[A-Za-z]{2,6}(?:\.[A-Za-z&]{1,8}){1,4}\.\s?(?:No\.\s?)?\d{1,4}\s?/\s?[\d.\-]{4,20}\s?/\s?\d{4}-\d{2}\b")


def parse_date(text: str) -> date | None:
    m = DATE_RE.search(text)
    return _to_date(m) if m else None


def _to_date(m: re.Match) -> date | None:
    d = m.group("d1") or m.group("d2")
    mon = (m.group("m1") or m.group("m2"))[:3].lower()
    y = m.group("y1") or m.group("y2")
    try:
        return date(int(y), MONTHS[mon], int(d))
    except ValueError:
        return None


def all_dates(text: str) -> list[tuple[date, int, int]]:
    out = []
    for m in DATE_RE.finditer(text):
        d = _to_date(m)
        if d:
            out.append((d, m.start(), m.end()))
    return out


def norm_ref(ref: str) -> str:
    """References match regardless of spacing, case and a 'No.' in the middle."""
    r = re.sub(r"\s+", "", ref.upper())
    r = r.replace(".NO.", ".")
    return r


def refs_in(text: str) -> list[tuple[str, int, int]]:
    found = [(m.group(0), m.start(), m.end()) for m in RBI_REF_RE.finditer(text)]
    found += [(m.group(0), m.start(), m.end()) for m in DEPT_REF_RE.finditer(text)]
    return sorted(found, key=lambda x: x[1])


# Lines that start a new paragraph.
HEADING_RE = re.compile(r"^(?:Chapter|CHAPTER)\s+[IVXLC\d]+\b|^(?:Annex(?:ure)?|ANNEX(?:URE)?|Appendix|APPENDIX|Schedule|SCHEDULE)\b|^Part\s+[A-Z]\b")
NUM_RE = re.compile(rf"^(\d{{1,3}}(?:\.\d{{1,3}}){{0,3}})[.)]?\s+(?!{_MON}\b)(?=[A-Z(\"'‘“])", re.IGNORECASE)
SUB_PAREN_RE = re.compile(r"^\(([ivxlcdm]{1,6}|[a-z]|\d{1,2})\)\s+")
SUB_DOT_RE = re.compile(r"^([ivxlcdm]{1,6}|[a-z])\.\s+(?=[A-Z(\"'‘“])")


def label_of(line: str, current: str | None) -> tuple[str | None, bool]:
    """(label, is_heading) for the first line of a block. Sub-items hang off the current number."""
    s = line.strip()
    if HEADING_RE.match(s):
        return None, True
    m = NUM_RE.match(s)
    if m:
        return m.group(1), False
    m = SUB_PAREN_RE.match(s) or SUB_DOT_RE.match(s)
    if m:
        base = (current or "").split("(")[0]
        return (f"{base}({m.group(1)})" if base else f"({m.group(1)})"), False
    return None, False


def starts_block(line: str) -> bool:
    s = line.strip()
    return bool(HEADING_RE.match(s) or NUM_RE.match(s) or SUB_PAREN_RE.match(s) or SUB_DOT_RE.match(s))
