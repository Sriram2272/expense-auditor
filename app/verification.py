"""Comparing two (or three) models' structured answers field by field."""
from __future__ import annotations

from collections import Counter
from typing import Any

FIELDS = ("amount", "date", "category")


def _norm(field: str, v: Any) -> Any:
    if v is None:
        return None
    if field == "amount":
        return round(float(v), 2)
    return str(v).strip().lower()


def align(a: list[dict], b: list[dict]) -> list[tuple[int, int | None]]:
    """Pair each item of a with an item of b: same amount first, then the most
    overlapping evidence, then position."""
    used: set[int] = set()
    pairs: list[tuple[int, int | None]] = []
    for i, x in enumerate(a):
        best, best_score = None, -1.0
        for j, y in enumerate(b):
            if j in used:
                continue
            score = 0.0
            if _norm("amount", x.get("amount")) is not None and _norm("amount", x.get("amount")) == _norm("amount", y.get("amount")):
                score += 2
            wx = set((x.get("evidence") or "").lower().split())
            wy = set((y.get("evidence") or "").lower().split())
            if wx and wy:
                score += len(wx & wy) / len(wx | wy)
            if j == i:
                score += 0.1
            if score > best_score:
                best, best_score = j, score
        if best is not None:
            used.add(best)
        pairs.append((i, best))
    return pairs


def compare(primary: list[dict], other: list[dict]) -> dict:
    rows, agree = [], len(primary) == len(other)
    if not agree:
        rows.append({"item": None, "field": "item_count", "primary": len(primary), "verifier": len(other),
                     "match": False})
    for i, j in align(primary, other):
        for f in FIELDS:
            a = _norm(f, primary[i].get(f))
            b = _norm(f, other[j].get(f)) if j is not None else "(no matching item)"
            match = a == b
            agree &= match
            rows.append({"item": i, "field": f, "primary": a, "verifier": b, "match": match})
    total = sum(1 for r in rows if r["field"] != "item_count")
    matched = sum(1 for r in rows if r["match"] and r["field"] != "item_count")
    return {"agree": agree, "rows": rows, "agreement": round(matched / total, 3) if total else 0.0}


def majority(primary: list[dict], verifier: list[dict], arbiter: list[dict]) -> tuple[list[dict] | None, list[str]]:
    """Field-by-field 2-of-3 vote. Returns (items, unresolved fields)."""
    counts = Counter([len(primary), len(verifier), len(arbiter)])
    n, votes = counts.most_common(1)[0]
    if votes < 2:
        return None, ["the three models found different numbers of items"]
    base = next(x for x in (primary, verifier, arbiter) if len(x) == n)
    others = [x for x in (primary, verifier, arbiter) if x is not base]
    maps = [dict(align(base, o)) for o in others]
    unresolved, result = [], []
    for i, item in enumerate(base):
        merged = dict(item)
        for f in FIELDS:
            vals = [_norm(f, item.get(f))]
            for o, m in zip(others, maps):
                j = m.get(i)
                vals.append(_norm(f, o[j].get(f)) if j is not None else None)
            value, c = Counter(vals).most_common(1)[0]
            if c >= 2 and value is not None:
                merged[f] = value if f != "category" else value
            else:
                merged[f] = None
                unresolved.append(f"item {i + 1} {f}: {vals}")
        result.append(merged)
    return result, unresolved
