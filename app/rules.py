"""Deterministic business rules. The AI recommends; this module decides.

No rule reads a model's recommendation as permission. A model saying
"approve" can only ever be overruled here, never obeyed: the most it can do is
send a claim to a human, never past one.
"""
from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Any

PENDING_STATES = ("approved", "pending_approval", "pending_finance")


@dataclass
class RuleResult:
    rule: str
    passed: bool
    severity: str        # "block" (reject) | "review" (send to a human) | "info"
    detail: str

    def as_dict(self) -> dict:
        return self.__dict__.copy()


@dataclass
class Outcome:
    results: list[RuleResult] = field(default_factory=list)
    total: float = 0.0
    needs_finance: bool = False

    @property
    def blocked(self) -> list[RuleResult]:
        return [r for r in self.results if not r.passed and r.severity == "block"]

    @property
    def reviews(self) -> list[RuleResult]:
        return [r for r in self.results if not r.passed and r.severity == "review"]


def fingerprint(employee_id: int, it: dict) -> str:
    raw = f"{employee_id}|{float(it['amount']):.2f}|{it['date']}|{it['category']}"
    return hashlib.sha256(raw.encode()).hexdigest()


def receipt_key(it: dict) -> str | None:
    rid = (it.get("receipt_id") or "").strip().upper()
    return hashlib.sha256(rid.encode()).hexdigest() if rid else None


def evaluate(items: list[dict], *, employee: dict, policy: dict, db, today: date,
             claim_id: int, ai: dict[str, Any]) -> Outcome:
    out = Outcome()
    add = lambda *a: out.results.append(RuleResult(*a))  # noqa: E731
    limits = policy["category_limits"]

    incomplete = [i for i, it in enumerate(items) if not (it.get("amount") and it.get("date") and it.get("category"))]
    add("R1 every item has amount, date and category", not incomplete and bool(items), "block",
        "complete" if not incomplete and items else f"items {incomplete} incomplete")
    if incomplete or not items:
        return out

    out.total = round(sum(float(it["amount"]) for it in items), 2)
    non_inr = [it["description"] for it in items if (it.get("currency") or "INR") != "INR"]
    add("R2 currency is INR", not non_inr, "block",
        "all INR" if not non_inr else f"not INR: {', '.join(non_inr)} (resubmit converted to INR)")

    oldest = today - timedelta(days=int(policy["max_age_days"]))
    for it in items:
        d = date.fromisoformat(it["date"])
        ok = oldest <= d <= today
        add(f"R3 date within {policy['max_age_days']} days and not in the future", ok, "block",
            f"{it['description']}: {d.isoformat()}" + ("" if ok else " is out of range"))

    for it in items:
        cap = float(limits.get(it["category"], limits["other"]))
        ok = float(it["amount"]) <= cap
        add(f"R4 {it['category']} limit INR {cap:,.0f} per item", ok, "block",
            f"{it['description']}: INR {float(it['amount']):,.2f}" + ("" if ok else f" exceeds INR {cap:,.0f}"))

    need_receipt = float(policy["receipt_required_above"])
    missing_receipts = [it["description"] for it in items if float(it["amount"]) > need_receipt and not it.get("receipt_id")]
    add(f"R5 receipt number for items above INR {need_receipt:,.0f}", not missing_receipts, "review",
        "present" if not missing_receipts else f"no receipt number: {', '.join(missing_receipts)}")

    seen: set[str] = set()
    dupes = []
    for it in items:
        fp, rk = fingerprint(employee["id"], it), receipt_key(it)
        for key, col in ((fp, "fingerprint"), (rk, "receipt_key")):
            if not key:
                continue
            if key in seen:
                dupes.append(f"{it['description']} appears twice in this claim")
            elif db.one(f"SELECT claim_id FROM claim_items WHERE {col} = ? AND active = 1 AND claim_id != ?",
                        (key, claim_id)):
                prior = db.one(f"SELECT claim_id FROM claim_items WHERE {col} = ? AND active = 1", (key,))
                what = "same receipt number" if col == "receipt_key" else "same amount, date and category"
                dupes.append(f"{it['description']}: already claimed in claim #{prior['claim_id']} ({what})")
            seen.add(key)
    add("R6 no duplicate expense", not dupes, "block", "none" if not dupes else "; ".join(dupes))

    month = today.isoformat()[:7]
    used = db.one(
        "SELECT COALESCE(SUM(total_amount),0) s FROM claims WHERE employee_id = ? AND id != ?"
        f" AND status IN ({','.join('?' * len(PENDING_STATES))}) AND substr(created_at,1,7) = ?",
        (employee["id"], claim_id, *PENDING_STATES, month))["s"]
    cap = float(policy["monthly_cap"])
    ok = used + out.total <= cap
    add(f"R7 monthly cap INR {cap:,.0f}", ok, "block",
        f"already used INR {used:,.2f} this month + this claim INR {out.total:,.2f}"
        + ("" if ok else f" exceeds INR {cap:,.0f}"))

    mgr = float(policy["manager_threshold"])
    add(f"R8 claims above INR {mgr:,.0f} need a manager", out.total <= mgr, "review",
        f"total INR {out.total:,.2f}")
    out.needs_finance = out.total > float(policy["finance_threshold"])
    if out.needs_finance:
        add(f"R8b claims above INR {float(policy['finance_threshold']):,.0f} also need Finance", False, "review",
            f"total INR {out.total:,.2f}")

    add("R9 no instructions aimed at the system in the claim text", not ai["injection"], "review",
        "none found" if not ai["injection"] else f"suspicious text: {ai['injection_hits']}")
    add("R10 the two models agreed (or a third settled it)", ai["consensus"], "review",
        ai["consensus_detail"])
    add("R11 verification was independent (a different model)", ai["independent"], "review",
        "independent" if ai["independent"] else ai.get("independent_detail")
        or "verifier fell back to the extractor's own model")
    rec = ai["recommendation"]
    add("R12 AI verifier recommendation", rec == "approve", "review",
        f"AI recommended '{rec}' (advisory only): {ai['recommendation_reason']}")
    return out


def authorise_decision(claim: dict, actor: dict, employee: dict) -> tuple[bool, str, str | None]:
    """Who may approve what. Returns (allowed, reason, the next state on approve)."""
    if actor["id"] == claim["employee_id"]:
        return False, "nobody may approve or reject their own claim", None
    status = claim["status"]
    if status == "pending_approval":
        if actor["role"] == "manager" and employee["manager_id"] == actor["id"]:
            return True, "the employee's own manager", None
        if actor["role"] == "admin":
            return True, "admin", None
        return False, "only this employee's manager may decide a claim awaiting manager approval", None
    if status == "pending_finance":
        if actor["role"] in ("finance", "admin"):
            return True, "finance", None
        return False, "this claim is awaiting Finance", None
    return False, f"a claim in state '{status}' cannot be decided", None
