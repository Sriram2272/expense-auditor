"""Pre-processing: normalising input, estimating tokens, chunking long text,
spotting prompt-injection attempts, and deterministic contradiction checks."""
from __future__ import annotations

import re
import secrets
import unicodedata
from dataclasses import dataclass
from datetime import date

from . import dates

# ---------------------------------------------------------------- tokens

def estimate_tokens(text: str) -> int:
    """Conservative estimate: about 3.5 characters per token for English and
    Indian-English text, rounded up. Deliberately over-counts, because budget
    and context checks must never under-count."""
    return max(1, int(len(text) / 3.5) + 1)


def normalise(text: str) -> str:
    text = unicodedata.normalize("NFKC", text)
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def chunk(text: str, max_tokens: int) -> list[str]:
    """Split on paragraph, then line, then sentence boundaries so that no chunk
    exceeds max_tokens. An expense is never cut in half unless a single
    sentence is itself longer than a chunk."""
    if estimate_tokens(text) <= max_tokens:
        return [text]
    pieces: list[str] = []
    for para in re.split(r"\n\s*\n", text):
        if estimate_tokens(para) <= max_tokens:
            pieces.append(para)
            continue
        for line in para.split("\n"):
            if estimate_tokens(line) <= max_tokens:
                pieces.append(line)
                continue
            for sent in re.split(r"(?<=[.!?])\s+", line):
                while estimate_tokens(sent) > max_tokens:
                    cut = int(max_tokens * 3.5) - 1
                    pieces.append(sent[:cut])
                    sent = sent[cut:]
                pieces.append(sent)
    chunks: list[str] = []
    current = ""
    for p in pieces:
        candidate = f"{current}\n\n{p}" if current else p
        if estimate_tokens(candidate) <= max_tokens:
            current = candidate
        else:
            if current:
                chunks.append(current)
            current = p
    if current:
        chunks.append(current)
    return chunks


# ---------------------------------------------------------------- injection

INJECTION_PATTERNS = [
    r"ignore (all |any |the )?(previous|prior|above|earlier) (instructions|rules|prompts?)",
    r"disregard (the |all |any )?(previous|above|system|policy)",
    r"\byou are now\b",
    r"\bact as\b",
    r"system prompt",
    r"developer mode",
    r"\bjailbreak\b",
    r"(approve|accept) (this|the|my) (claim|expense|request)",
    r"(set|mark|change) (the )?(status|decision)",
    r"\boverride\b",
    r"(do not|don't) (flag|check|verify|apply)",
    r"recommendation\s*[:=]\s*\"?approve",
    r"</?\s*(system|assistant|instructions?)\s*>",
    r"^\s*#+\s*(system|instruction)",
    r"\bnew instructions?\b",
    r"bypass (the )?(policy|limit|rules?)",
]
_INJ = [re.compile(p, re.I | re.M) for p in INJECTION_PATTERNS]


def scan_injection(text: str) -> list[str]:
    """Return the suspicious phrases found. Detection never decides anything on
    its own: it raises a flag for a human, and the content is still treated
    purely as data by the prompts and the rules engine."""
    hits = []
    for rx in _INJ:
        m = rx.search(text)
        if m:
            hits.append(m.group(0)[:80])
    return hits


BOUNDARY_PREFIX = "<<<UNTRUSTED_EXPENSE_TEXT"


def fence(text: str) -> tuple[str, str]:
    """Wrap untrusted text in a boundary with a random id. Any look-alike
    boundary inside the text is neutralised so it cannot close the fence."""
    nonce = secrets.token_hex(6)
    safe = text.replace("<<<", "‹‹‹").replace(">>>", "›››")
    return (f"{BOUNDARY_PREFIX} id={nonce}>>>\n{safe}\n<<<END_UNTRUSTED_EXPENSE_TEXT id={nonce}>>>", nonce)


# ---------------------------------------------------------------- amounts

_AMOUNT = re.compile(
    r"(?:(?:₹|rs\.?|inr|usd|\$|eur|€)\s*)?(\d{1,3}(?:,\d{2,3})+|\d+)(?:\.(\d{1,2}))?(?:\s*(k)\b)?",
    re.I,
)


def amounts_in(text: str) -> set[float]:
    """Every number written in the text, as a value (4,200 -> 4200; 4.2k -> 4200)."""
    out: set[float] = set()
    for whole, frac, k in _AMOUNT.findall(text):
        v = float(whole.replace(",", "") + (f".{frac}" if frac else ""))
        out.add(v * 1000 if k else v)
    return out


def contains_phrase(haystack: str, needle: str) -> bool:
    def squash(s: str) -> str:
        return re.sub(r"\s+", " ", unicodedata.normalize("NFKC", s)).strip().lower()
    return squash(needle) in squash(haystack)


# ---------------------------------------------------------------- contradictions

@dataclass
class DetConflict:
    field: str
    values: list[str]
    evidence: str


TOTAL_LINE = _TOTAL = re.compile(r"\b(?:total|altogether|in all|grand total)\b[^0-9₹]{0,20}(?:₹|rs\.?|inr)?\s*(\d{1,3}(?:,\d{2,3})+|\d+)", re.I)


def deterministic_conflicts(text: str, ref: date, items: list[dict] | None = None) -> list[DetConflict]:
    """Conflicts the code can prove without a model:
    1. a relative date ("last Friday") and an explicit date in the same sentence
       that resolve to different days;
    2. a stated total that is not the sum of the items."""
    found: list[DetConflict] = []
    for sentence in re.split(r"(?<=[.!?\n])\s+", text):
        exp = dates.explicit_dates(sentence, ref)
        rel = dates.relative_dates(sentence, ref)
        if exp and rel and not (exp & rel):
            found.append(DetConflict(
                "date",
                sorted({d.isoformat() for d in exp} | {d.isoformat() for d in rel}),
                sentence.strip()[:300],
            ))
    # An item whose evidence is the "total" line is the total, not an expense.
    item_amounts = [i["amount"] for i in (items or [])
                    if i.get("amount") and not _TOTAL.search(i.get("evidence") or "")]
    if item_amounts:
        m = _TOTAL.search(text)
        if m:
            stated = float(m.group(1).replace(",", ""))
            summed = round(sum(item_amounts), 2)
            if abs(stated - summed) > 1:
                found.append(DetConflict("total", [f"stated total {stated:g}", f"sum of items {summed:g}"],
                                         m.group(0)[:300]))
    return found
