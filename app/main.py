"""HTTP API and static frontend. Every route that touches data is authenticated,
and every claim read is authorised against its owner, manager or role."""
from __future__ import annotations

import json
import os
from datetime import date
from typing import Optional

from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from . import auth, prompts, router
from .config import load_settings
from .db import Database, audit, now_iso, verify_audit_chain
from .gateway import ALL_FAULTS, AllProvidersFailed, BudgetExceeded, FaultPlan, Gateway
from .pipeline import Pipeline
from .validation import validate

settings = load_settings()
db = Database(settings.database_path)
db.init(settings.demo_password)
gateway = Gateway(settings, db)
pipeline = Pipeline(settings, db, gateway)

app = FastAPI(title="Expense Reimbursement Auditor", version="1.0.0")
STATIC = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "static")
app.mount("/static", StaticFiles(directory=STATIC), name="static")

JSON_FIELDS = ("clarifications", "extraction", "verification", "comparison", "rule_results", "questions", "workflow")


@app.exception_handler(Exception)
async def unhandled(request: Request, exc: Exception):  # never leak a stack trace or report success
    return JSONResponse(status_code=500, content={"ok": False, "error": "internal error; nothing was approved"})


# ------------------------------------------------------------------ auth

def current_user(authorization: str = Header(default="")) -> dict:
    if not authorization.startswith("Bearer "):
        raise HTTPException(401, "sign in first")
    user = auth.user_for_token(db, authorization[7:])
    if user is None:
        raise HTTPException(401, "session expired; sign in again")
    return user


class LoginIn(BaseModel):
    username: str = Field(max_length=40)
    password: str = Field(max_length=200)


@app.post("/api/login")
def login(body: LoginIn):
    row = db.one("SELECT * FROM users WHERE username = ?", (body.username.strip().lower(),))
    if row is None or not auth.check_password(body.password, row["password_hash"]):
        raise HTTPException(401, "wrong username or password")
    return {"token": auth.new_session(db, row["id"], settings.session_hours),
            "user": {k: row[k] for k in ("id", "username", "full_name", "role")}}


@app.get("/api/me")
def me(user: dict = Depends(current_user)):
    used, project = gateway.spent(user["id"])
    return {**user, "ai_spent_usd": round(used, 6), "ai_remaining_usd": round(gateway.remaining(user), 6),
            "project_spent_usd": round(project, 6), "project_budget_usd": settings.project_budget_usd}


# ------------------------------------------------------------------ claims

def claim_view(row: dict) -> dict:
    out = dict(row)
    for f in JSON_FIELDS:
        if out.get(f):
            out[f] = json.loads(out[f])
    out["items"] = db.query("SELECT description, amount, currency, expense_date AS date, category, vendor,"
                            " receipt_id, active FROM claim_items WHERE claim_id = ?", (row["id"],))
    out["approvals"] = db.query("SELECT a.approver_role, a.decision, a.comment, a.created_at, u.full_name AS approver"
                                " FROM approvals a JOIN users u ON u.id = a.approver_id WHERE claim_id = ?",
                                (row["id"],))
    out["llm_calls"] = db.query("SELECT task, provider, model, prompt_version, status, input_tokens, output_tokens,"
                                " cost_usd, latency_ms, attempt, selection_reason, error, created_at"
                                " FROM llm_calls WHERE claim_id = ? ORDER BY id", (row["id"],))
    out["employee"] = db.one("SELECT full_name, username FROM users WHERE id = ?", (row["employee_id"],))
    return out


def may_read(claim: dict, user: dict) -> bool:
    if user["role"] in ("admin", "finance") or claim["employee_id"] == user["id"]:
        return True
    emp = db.one("SELECT manager_id FROM users WHERE id = ?", (claim["employee_id"],))
    return user["role"] == "manager" and emp and emp["manager_id"] == user["id"]


def load_claim(claim_id: int, user: dict) -> dict:
    row = db.one("SELECT * FROM claims WHERE id = ?", (claim_id,))
    if row is None or not may_read(row, user):
        raise HTTPException(404, "no such claim")
    return row


class ClaimIn(BaseModel):
    text: str = Field(min_length=1)
    idempotency_key: Optional[str] = Field(default=None, max_length=80)
    reference_date: Optional[str] = Field(default=None, pattern=r"^\d{4}-\d{2}-\d{2}$")
    simulate: dict[str, str] = Field(default_factory=dict)
    mode: str = Field(default="multi", pattern=r"^(multi|single)$")
    model: Optional[str] = None


def ai_mode(body: ClaimIn) -> str:
    """'multi', or 'single:<provider>' for a claim read by one chosen model only."""
    if body.mode == "multi":
        return "multi"
    usable = [s.name for s in settings.providers if s.available()]
    if body.model not in usable:
        raise HTTPException(422, f"single-model mode needs one of the available models: {usable}")
    return f"single:{body.model}"


def fault_plan(sim: dict[str, str]) -> FaultPlan:
    if sim and not settings.allow_fault_injection:
        raise HTTPException(403, "fault simulation is disabled on this deployment")
    bad = {v for v in sim.values() if v not in ALL_FAULTS}
    if bad:
        raise HTTPException(422, f"unknown fault(s) {sorted(bad)}; allowed: {sorted(ALL_FAULTS)}")
    return FaultPlan(dict(sim))


@app.post("/api/claims")
async def submit_claim(body: ClaimIn, user: dict = Depends(current_user),
                       idempotency_key: Optional[str] = Header(default=None)):
    if user["role"] != "employee" and user["role"] != "admin":
        raise HTTPException(403, "only employees submit claims")
    if len(body.text) > settings.max_input_chars:
        raise HTTPException(413, f"the note is longer than {settings.max_input_chars} characters; split it")
    faults = fault_plan(body.simulate)
    mode = ai_mode(body)
    key = body.idempotency_key or idempotency_key
    if key:
        prior = db.one("SELECT * FROM claims WHERE employee_id = ? AND idempotency_key = ?", (user["id"], key))
        if prior:
            return {"replayed": True, "claim": claim_view(prior)}
    ref = body.reference_date if (body.reference_date and settings.allow_fault_injection) else date.today().isoformat()
    with db.tx() as c:
        cur = c.execute("INSERT INTO claims (employee_id, status, raw_text, reference_date, idempotency_key,"
                        " ai_mode, created_at, updated_at) VALUES (?, 'processing', ?, ?, ?, ?, ?, ?)",
                        (user["id"], body.text, ref, key, mode, now_iso(), now_iso()))
        claim_id = cur.lastrowid
        audit(c, claim_id=claim_id, actor_id=user["id"], stage="input", event="claim.submitted",
              detail={"chars": len(body.text), "simulate": body.simulate, "reference_date": ref,
                      "ai_mode": mode})
    await pipeline.run(claim_id, user, faults)
    return {"replayed": False, "claim": claim_view(db.one("SELECT * FROM claims WHERE id = ?", (claim_id,)))}


class ClarifyIn(BaseModel):
    text: str = Field(min_length=1, max_length=4000)
    simulate: dict[str, str] = Field(default_factory=dict)


@app.post("/api/claims/{claim_id}/clarify")
async def clarify(claim_id: int, body: ClarifyIn, user: dict = Depends(current_user)):
    claim = load_claim(claim_id, user)
    if claim["employee_id"] != user["id"]:
        raise HTTPException(403, "only the claimant can answer the questions")
    if claim["status"] != "needs_clarification":
        raise HTTPException(409, f"claim is '{claim['status']}', not waiting for clarification")
    if claim["rounds"] >= settings.max_clarification_rounds:
        raise HTTPException(409, "too many clarification rounds; submit a new claim")
    faults = fault_plan(body.simulate)
    clar = json.loads(claim["clarifications"]) + [body.text]
    with db.tx() as c:
        cur = c.execute("UPDATE claims SET clarifications = ?, rounds = rounds + 1, status = 'processing',"
                        " version = version + 1 WHERE id = ? AND status = 'needs_clarification' AND version = ?",
                        (json.dumps(clar), claim_id, claim["version"]))
        if cur.rowcount != 1:
            raise HTTPException(409, "the claim changed; reload it")
        audit(c, claim_id=claim_id, actor_id=user["id"], stage="input", event="claim.clarified",
              detail={"round": claim["rounds"] + 1, "chars": len(body.text)})
    await pipeline.run(claim_id, user, faults)
    return {"claim": claim_view(db.one("SELECT * FROM claims WHERE id = ?", (claim_id,)))}


@app.get("/api/claims")
def list_claims(user: dict = Depends(current_user), scope: str = "mine"):
    if scope == "queue":
        if user["role"] == "manager":
            rows = db.query("SELECT c.* FROM claims c JOIN users u ON u.id = c.employee_id"
                            " WHERE u.manager_id = ? AND c.status = 'pending_approval' ORDER BY c.id DESC", (user["id"],))
        elif user["role"] in ("finance", "admin"):
            rows = db.query("SELECT * FROM claims WHERE status IN ('pending_finance','pending_approval')"
                            " ORDER BY id DESC")
        else:
            rows = []
    elif scope == "all" and user["role"] in ("admin", "finance"):
        rows = db.query("SELECT * FROM claims ORDER BY id DESC LIMIT 200")
    else:
        rows = db.query("SELECT * FROM claims WHERE employee_id = ? ORDER BY id DESC LIMIT 200", (user["id"],))
    return [{k: r[k] for k in ("id", "status", "total_amount", "created_at", "decision_reason", "ai_overridden",
                               "injection_flag")} | {"employee": db.one("SELECT full_name FROM users WHERE id=?",
                                                                        (r["employee_id"],))["full_name"],
                                                     "preview": r["raw_text"][:90]} for r in rows]


@app.get("/api/claims/{claim_id}")
def get_claim(claim_id: int, user: dict = Depends(current_user)):
    return claim_view(load_claim(claim_id, user))


class DecisionIn(BaseModel):
    decision: str = Field(pattern=r"^(approve|reject)$")
    comment: str = Field(default="", max_length=500)
    version: Optional[int] = None


@app.post("/api/claims/{claim_id}/decision")
def decide(claim_id: int, body: DecisionIn, user: dict = Depends(current_user)):
    result = pipeline.decide(claim_id, user, body.decision, body.comment, body.version)
    if not result["ok"]:
        raise HTTPException(result["code"], result["error"])
    return result


class AskIn(BaseModel):
    question: str = Field(min_length=1, max_length=500)
    simulate: dict[str, str] = Field(default_factory=dict)


@app.post("/api/claims/{claim_id}/ask")
async def ask(claim_id: int, body: AskIn, user: dict = Depends(current_user)):
    """Questions about a claim are answered only from its database record."""
    view = claim_view(load_claim(claim_id, user))
    facts = {"claim_id": view["id"], "status": view["status"], "total_amount": view["total_amount"],
             "submitted_at": view["created_at"], "decision_reason": view["decision_reason"],
             "items": [{k: v for k, v in i.items() if k != "active"} for i in view["items"]],
             "approvals": [{k: a[k] for k in ("approver", "approver_role", "decision", "created_at")}
                           for a in view["approvals"]]}
    msgs = prompts.qa_messages(facts, body.question)
    choices = router.plan("qa", settings.providers, sum(len(m["content"]) for m in msgs) // 3,
                          unavailable=gateway.unavailable())
    try:
        res = await gateway.call("qa", msgs, choices, user=user, claim_id=claim_id,
                                 prompt_version=prompts.PROMPTS["qa"]["version"], faults=fault_plan(body.simulate))
    except (AllProvidersFailed, BudgetExceeded) as exc:
        raise HTTPException(503, f"could not answer: {exc}")
    obj, errors = validate("grounded_answer", res.text)
    if obj is None:
        return {"answer": "The AI's answer was invalid, so it was discarded.", "supported": False,
                "errors": errors, "provider": res.provider}
    # The backend checks the citations itself: an answer that cites a fact the
    # record does not hold, or holds as empty, is replaced, not shown.
    flat = {}

    def walk(prefix, v):
        if isinstance(v, dict):
            for k, x in v.items():
                walk(f"{prefix}.{k}" if prefix else k, x)
        elif isinstance(v, list):
            for i, x in enumerate(v):
                walk(f"{prefix}.{i}", x)
        else:
            flat[prefix] = v
    walk("", facts)
    bad = [c for c in obj.cited_fields if flat.get(c) in (None, "")]
    if obj.supported and (bad or not obj.cited_fields):
        with db.tx() as c:
            audit(c, claim_id=claim_id, actor_id=user["id"], stage="grounding", event="answer.unsupported_overridden",
                  detail={"question": body.question, "model_answer": obj.answer, "bad_citations": bad})
        return {"answer": "That information is not available in the claim records.", "supported": False,
                "overridden": True, "model_answer": obj.answer, "provider": res.provider}
    return {"answer": obj.answer, "supported": obj.supported, "cited_fields": obj.cited_fields,
            "provider": res.provider}


# ------------------------------------------------------------------ observability

@app.get("/api/claims/{claim_id}/audit")
def claim_audit(claim_id: int, user: dict = Depends(current_user)):
    load_claim(claim_id, user)
    rows = db.query("SELECT id, stage, event, detail, created_at, hash FROM audit_log WHERE claim_id = ? ORDER BY id",
                    (claim_id,))
    for r in rows:
        r["detail"] = json.loads(r["detail"])
    return rows


@app.get("/api/audit")
def all_audit(user: dict = Depends(current_user), limit: int = 200):
    if user["role"] not in ("admin", "finance"):
        raise HTTPException(403, "admin or finance only")
    rows = db.query("SELECT id, claim_id, actor_id, stage, event, detail, created_at, hash FROM audit_log"
                    " ORDER BY id DESC LIMIT ?", (min(limit, 1000),))
    for r in rows:
        r["detail"] = json.loads(r["detail"])
    return {"chain": verify_audit_chain(db), "rows": rows}


@app.get("/api/usage")
def usage(user: dict = Depends(current_user)):
    scope = "" if user["role"] in ("admin", "finance") else "WHERE user_id = ?"
    params = () if not scope else (user["id"],)
    by_model = db.query(f"SELECT provider, model, task, status, COUNT(*) calls, SUM(input_tokens) input_tokens,"
                        f" SUM(output_tokens) output_tokens, ROUND(SUM(cost_usd), 6) cost_usd,"
                        f" ROUND(AVG(latency_ms)) avg_latency_ms FROM llm_calls {scope}"
                        f" GROUP BY provider, model, task, status ORDER BY provider, task", params)
    return {"by_model": by_model, "me": me(user)}


@app.get("/api/providers")
def providers(user: dict = Depends(current_user)):
    return [{"name": s.name, "model": s.model, "kind": s.kind, "available": s.available(),
             "circuit_open": gateway.circuit_open(s.name), "context_window": s.context_window,
             "price_in_per_1m": s.price_in, "price_out_per_1m": s.price_out, "quality": s.quality,
             "latency": s.latency, "open_weight": s.open_weight} for s in settings.providers]


@app.get("/api/policy")
def policy(user: dict = Depends(current_user)):
    return db.active_policy()


@app.get("/api/meta")
def meta():
    return {"mock_llm": settings.mock_llm, "fault_injection": settings.allow_fault_injection,
            "faults": sorted(ALL_FAULTS), "providers": [s.name for s in settings.providers],
            "models": [{"name": s.name, "model": s.model} for s in settings.providers if s.available()],
            "primary": {t: (c[0].spec.name if (c := router.plan(t, settings.providers, 2000)) else None)
                        for t in ("extract", "verify")},
            "prompt_versions": {k: v["version"] for k, v in prompts.PROMPTS.items()}}


@app.get("/api/health")
def health():
    return {"ok": True, "database": bool(db.one("SELECT 1 AS x")),
            "providers_available": [s.name for s in settings.providers if s.available()]}


@app.get("/")
def index():
    # Never cache the page, so a new deploy's CSS and JS (versioned links) load at once.
    return FileResponse(os.path.join(STATIC, "index.html"), headers={"Cache-Control": "no-cache"})
