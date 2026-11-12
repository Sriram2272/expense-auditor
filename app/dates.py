"""Deterministic date reading, used to check that a model did not invent a date.

A model's date is accepted only if the text it quotes as evidence contains a
date expression that resolves to that day (explicit, or relative to the
claim's reference date). Everything here is plain Python, no model involved.
"""
from __future__ import annotations

import re
from datetime import date, timedelta

MONTHS = {m: i for i, m in enumerate(
    ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"], start=1)}
WEEKDAYS = {d: i for i, d in enumerate(
    ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"])}

_ISO = re.compile(r"\b(\d{4})-(\d{1,2})-(\d{1,2})\b")
_DMY = re.compile(r"\b(\d{1,2})[/.\-](\d{1,2})[/.\-](\d{2,4})\b")
_D_MON = re.compile(r"\b(\d{1,2})(?:st|nd|rd|th)?\s+(?:of\s+)?([A-Za-z]{3,9})\.?,?(?:\s+(\d{4}))?\b")
_MON_D = re.compile(r"\b([A-Za-z]{3,9})\.?\s+(\d{1,2})(?:st|nd|rd|th)?(?:,?\s+(\d{4}))?\b")
_REL_DAYS = re.compile(r"\b(\d{1,2})\s+days?\s+ago\b", re.I)
_LAST_WD = re.compile(r"\b(last|this|on)\s+(monday|tuesday|wednesday|thursday|friday|saturday|sunday)\b", re.I)
_BARE_WD = re.compile(r"\b(monday|tuesday|wednesday|thursday|friday|saturday|sunday)\b", re.I)


def _safe(y: int, m: int, d: int) -> date | None:
    try:
        return date(y, m, d)
    except ValueError:
        return None


_MONTH_NAMES = ["january", "february", "march", "april", "may", "june", "july",
                "august", "september", "october", "november", "december"]


def _month(word: str) -> int | None:
    """Only a real month name or its standard abbreviation counts ("Market" is not March)."""
    w = word.lower().rstrip(".")
    if w == "sept":
        return 9
    if w in MONTHS:
        return MONTHS[w]
    if w in _MONTH_NAMES:
        return _MONTH_NAMES.index(w) + 1
    return None


def _year_for(month: int, day: int, ref: date) -> int:
    """A date written without a year means the most recent such day not after ref."""
    candidate = _safe(ref.year, month, day)
    if candidate and candidate > ref:
        return ref.year - 1
    return ref.year


def explicit_dates(text: str, ref: date) -> set[date]:
    found: set[date] = set()
    for y, m, d in _ISO.findall(text):
        if (v := _safe(int(y), int(m), int(d))):
            found.add(v)
    for d, m, y in _DMY.findall(text):
        yy = int(y) + 2000 if len(y) == 2 else int(y)
        if (v := _safe(yy, int(m), int(d))):   # Indian convention: day first
            found.add(v)
    for d, mon, y in _D_MON.findall(text):
        if (m := _month(mon)):
            yy = int(y) if y else _year_for(m, int(d), ref)
            if (v := _safe(yy, m, int(d))):
                found.add(v)
    for mon, d, y in _MON_D.findall(text):
        if (m := _month(mon)):
            yy = int(y) if y else _year_for(m, int(d), ref)
            if (v := _safe(yy, m, int(d))):
                found.add(v)
    return found


def relative_dates(text: str, ref: date) -> set[date]:
    low = text.lower()
    found: set[date] = set()
    if re.search(r"\btoday\b|\bthis morning\b|\btonight\b", low):
        found.add(ref)
    if re.search(r"\byesterday\b|\blast night\b", low):
        found.add(ref - timedelta(days=1))
    if "day before yesterday" in low:
        found.add(ref - timedelta(days=2))
    for n in _REL_DAYS.findall(low):
        found.add(ref - timedelta(days=int(n)))
    weekday_hits = {wd.lower() for _, wd in _LAST_WD.findall(low)}
    weekday_hits |= {wd.lower() for wd in _BARE_WD.findall(low)}
    for wd in weekday_hits:
        # "last Friday" / "on Friday" = the most recent Friday strictly before ref.
        delta = (ref.weekday() - WEEKDAYS[wd]) % 7
        if delta == 0:
            found.add(ref)          # "Friday" said on a Friday may mean today
            delta = 7
        found.add(ref - timedelta(days=delta))
    return found


def candidate_dates(text: str, ref: date) -> set[date]:
    return explicit_dates(text, ref) | relative_dates(text, ref)


def has_relative(text: str) -> bool:
    return bool(relative_dates(text, date(2000, 1, 3)))


def date_spans(text: str) -> list[tuple[int, int]]:
    """Character spans of real date expressions, so their digits are not read as amounts."""
    spans = [m.span() for rx in (_ISO, _DMY, _REL_DAYS) for m in rx.finditer(text)]
    spans += [m.span() for m in _D_MON.finditer(text) if _month(m.group(2))]
    spans += [m.span() for m in _MON_D.finditer(text) if _month(m.group(1))]
    return spans
