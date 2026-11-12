"""Turning a model's text into a trusted object, or refusing to.

Three layers, all deterministic:
  1. parse   - find one JSON object in the text (models sometimes add prose or
               code fences); anything else is an error.
  2. schema  - the Pydantic model checks fields, types, formats, ranges and
               allowed values, and refuses unknown fields.
  3. ground  - every fact must be traceable to the employee's own words. An
               amount, date, vendor or receipt number that the text does not
               contain is removed (and so becomes "missing"), never kept.
"""
from __future__ import annotations

import json
import re
from datetime import date
from typing import Any

from pydantic import ValidationError

from . import dates, textproc
from .schemas import SCHEMAS


def parse_json(text: str) -> tuple[dict | None, str | None]:
    t = text.strip()
    t = re.sub(r"^```(?:json)?\s*|\s*```$", "", t)
    try:
        obj = json.loads(t)
    except ValueError:
        start, end = t.find("{"), t.rfind("}")
        if start < 0 or end <= start:
            return None, "the answer contains no JSON object"
        try:
            obj = json.loads(t[start:end + 1])
        except ValueError as exc:
            return None, f"malformed JSON: {exc.msg} at character {exc.pos}"
    if not isinstance(obj, dict):
        return None, "the answer is JSON but not an object"
    return obj, None


def validate(schema: str, text: str):
    """Return (model_instance, errors). Exactly one of them is empty."""
    obj, err = parse_json(text)
    if err:
        return None, [err]
    try:
        return SCHEMAS[schema].model_validate(obj), []
    except ValidationError as exc:
        errs = []
        for e in exc.errors()[:15]:
            loc = ".".join(str(p) for p in e["loc"]) or "(root)"
            errs.append(f"{loc}: {e['msg']}")
        return None, errs


def ground(items: list[dict[str, Any]], source: str, ref: date) -> tuple[list[dict], list[str], list[str]]:
    """Check every item against the source text.

    Returns (items, errors, notes): errors are reasons to ask the model again
    (it quoted text that does not exist); notes record facts the backend
    removed because the text does not support them."""
    errors, notes = [], []
    source_amounts = textproc.amounts_in(source)
    source_dates = dates.candidate_dates(source, ref)
    out = []
    for idx, raw in enumerate(items):
        it = dict(raw)
        label = f"item {idx + 1} ({it.get('description', '')[:40]})"
        evidence = it.get("evidence") or ""
        if not textproc.contains_phrase(source, evidence):
            errors.append(f"items.{idx}.evidence: this text does not appear in the employee note; "
                          "copy the evidence verbatim")
            evidence = ""
        if it.get("amount") is not None:
            ev_amounts = textproc.amounts_in(evidence) if evidence else set()
            if not any(abs(a - it["amount"]) < 0.01 for a in (ev_amounts or source_amounts)):
                notes.append(f"{label}: amount {it['amount']:g} is not written in the text; removed")
                it["amount"] = None
        if it.get("date") is not None:
            try:
                claimed = date.fromisoformat(it["date"])
            except ValueError:
                claimed = None
            ev_dates = dates.candidate_dates(evidence, ref) if evidence else set()
            allowed = ev_dates or (source_dates if len(source_dates) == 1 else set())
            if claimed not in allowed:
                notes.append(f"{label}: date {it['date']} cannot be derived from the text; removed")
                it["date"] = None
        for key in ("vendor", "receipt_id"):
            if it.get(key) and not textproc.contains_phrase(source, it[key]):
                notes.append(f"{label}: {key} '{it[key]}' does not appear in the text; removed")
                it[key] = None
        if it.get("amount") is not None and not it.get("currency"):
            if not re.search(r"\$|usd|eur|€|£|gbp", evidence or source, re.I):
                it["currency"] = "INR"
                notes.append(f"{label}: no currency written; INR assumed per policy rule 8")
        out.append(it)
    return out, errors, notes
