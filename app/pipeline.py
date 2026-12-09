"""The claim workflow, end to end:

  input -> preprocess (normalise, injection scan, token estimate, chunk plan)
        -> budget pre-check
        -> extraction model  ┐ in parallel for a normal claim;
        -> verifier model    ┘ verifier runs after extraction for a long one
        -> schema validation with bounded repair retries
        -> grounding (every fact must be in the employee's words)
        -> completeness and contradiction checks -> ask the employee, or go on
        -> compare the two models; on disagreement, a third model votes
        -> deterministic business rules
        -> database write (duplicate-proof) and audit log
        -> response the UI renders as a timeline

Every step appends to the claim's workflow list, so the UI shows exactly
where a claim stopped and why.
"""
from __future__ import annotations

import asyncio
import json
import sqlite3
from datetime import date
from typing import Any

from . import prompts, router, textproc, verification
from .config import Settings
from .db import Database, audit, now_iso
from .gateway import AllProvidersFailed, BudgetExceeded, FaultPlan, Gateway
from .rules import authorise_decision, evaluate, fingerprint, receipt_key
from .schemas import REQUIRED_ITEM_FIELDS
from .validation import ground, validate

WEEKDAY = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]
PROMPT_OVERHEAD = {
    "extract": textproc.estimate_tokens(prompts.EXTRACT_SYSTEM + prompts.EXTRACT_FEW_SHOT_USER
                                        + prompts.EXTRACT_FEW_SHOT_ASSISTANT) + 60,
    "verify": textproc.estimate_tokens(prompts.VERIFY_SYSTEM) + 60,
}


class StructuredFailure(Exception):
    def __init__(self, task: str, errors: list[str]):
        super().__init__(f"{task}: the model's answer failed validation after every repair attempt")
        self.task = task
        self.errors = errors


class Workflow:
    def __init__(self) -> None:
        self.steps: list[dict] = []

    def add(self, stage: str, status: str, detail: str, **extra) -> None:
        self.steps.append({"stage": stage, "status": status, "detail": detail, "at": now_iso(), **extra})


class Pipeline:
    def __init__(self, settings: Settings, db: Database, gateway: Gateway):
        self.s = settings
        self.db = db
        self.gw = gateway

    # ------------------------------------------------------------ one model call, validated

    async def structured(self, *, task: str, schema: str, messages: list[dict], choices, user, claim_id,
                         faults: FaultPlan, source: str, ref: date, wf: Workflow, label: str):
        """Call a model, validate, ground; on failure ask it to repair, at most
        max_repair_attempts times. Returns (object as dict, LLMResult, notes)."""
        version = prompts.PROMPTS[{"extract": "extract", "verify": "verify", "arbiter": "arbiter"}[task]]["version"]
        res = await self.gw.call(task, messages, choices, user=user, claim_id=claim_id,
                                 prompt_version=version, faults=faults, log_task=label, fault_task=label)
        wf.add(f"{label}.model", "ok", f"{res.provider}/{res.model}: {res.input_tokens} in, "
               f"{res.output_tokens} out, ${res.cost_usd:.6f}" + (" (cache)" if res.cached else ""),
               reason=res.reason, attempts=res.attempts)
        for attempt in range(self.s.max_repair_attempts + 1):
            obj, errors = validate(schema, res.text)
            notes: list[str] = []
            if obj is not None:
                data = obj.model_dump(mode="json")
                items, g_errors, notes = ground(data["items"], source, ref)
                data["items"] = items
                errors = g_errors
                if not errors:
                    wf.add(f"{label}.validate", "ok", "valid JSON, schema satisfied, every fact grounded"
                           + (f"; {len(notes)} unsupported value(s) removed" if notes else ""), notes=notes)
                    return data, res, notes
            wf.add(f"{label}.validate", "warn" if attempt < self.s.max_repair_attempts else "fail",
                   f"attempt {attempt + 1}: {len(errors)} problem(s)", errors=errors)
            if attempt == self.s.max_repair_attempts:
                break
            # Repair: same model first (it has the context), then the rest.
            ordered = sorted(choices, key=lambda c: c.spec.name != res.provider)
            res = await self.gw.call(task, prompts.repair_messages(messages, res.text, errors), ordered,
                                     user=user, claim_id=claim_id,
                                     prompt_version=prompts.PROMPTS["repair"]["version"], faults=faults,
                                     log_task=f"{label}.repair", fault_task=label)
            wf.add(f"{label}.repair", "ok", f"repair attempt {attempt + 1} via {res.provider}",
                   attempts=res.attempts)
        raise StructuredFailure(label, errors)

    # ------------------------------------------------------------ helpers

    def _save(self, claim_id: int, actor_id: int, wf: Workflow, **fields) -> None:
        fields["workflow"] = json.dumps(wf.steps)
        fields["updated_at"] = now_iso()
        cols = ", ".join(f"{k} = ?" for k in fields)
        with self.db.tx() as c:
            c.execute(f"UPDATE claims SET {cols}, version = version + 1 WHERE id = ?", (*fields.values(), claim_id))
            audit(c, claim_id=claim_id, actor_id=actor_id, stage="decision", event=f"status.{fields.get('status')}",
                  detail={k: v for k, v in fields.items() if k not in ("workflow", "raw_text")})

    def _audit(self, claim_id, actor_id, stage, event, detail) -> None:
        with self.db.tx() as c:
            audit(c, claim_id=claim_id, actor_id=actor_id, stage=stage, event=event, detail=detail)

    def _choices(self, task: str, tokens: int, avoid=()) -> list:
        return router.plan(task, self.s.providers, tokens, avoid=tuple(avoid), unavailable=self.gw.unavailable())

    # ------------------------------------------------------------ the workflow

    async def run(self, claim_id: int, employee: dict, faults: FaultPlan) -> None:
        claim = self.db.one("SELECT * FROM claims WHERE id = ?", (claim_id,))
        clar = json.loads(claim["clarifications"])
        text = textproc.normalise(claim["raw_text"] + "".join(
            f"\n\nClarification {i + 1} from the employee: {c}" for i, c in enumerate(clar)))
        ref = date.fromisoformat(claim["reference_date"])
        weekday = WEEKDAY[ref.weekday()]
        policy = self.db.active_policy()
        wf = Workflow()
        uid = employee["id"]
        mode = claim.get("ai_mode") or "multi"
        single = mode.split(":", 1)[1] if mode.startswith("single:") else None
        wf.add("mode", "ok" if not single else "warn",
               "multi-model: one model extracts, a different model verifies, a third settles disagreements"
               if not single else f"single-model: only {single} reads this claim; nothing cross-checks it, "
               "so it cannot be auto-approved")

        # 1. Pre-processing.
        hits = textproc.scan_injection(text)
        tokens = textproc.estimate_tokens(text)
        wf.add("preprocess", "warn" if hits else "ok",
               f"{len(text)} characters, ~{tokens} tokens; "
               + (f"possible prompt injection: {hits}" if hits else "no injection patterns"))
        if hits:
            self._audit(claim_id, uid, "security", "prompt_injection_detected", {"phrases": hits})

        # 2. Context plan: fit the text into the largest usable model, else chunk.
        live = [s for s in self.s.providers if s.available() and s.name not in self.gw.unavailable()
                and (single is None or s.name == single)]
        if not live:
            wf.add("route", "fail", "no model provider is configured or reachable")
            self._save(claim_id, uid, wf, status="ai_unavailable",
                       decision_reason="No AI provider is available. Nothing was approved or saved as approved.")
            return
        safe_in = router.largest_safe_input(live, "extract") - PROMPT_OVERHEAD["extract"]
        if tokens <= safe_in:
            chunks = [text]
        else:
            size = min(self.s.chunk_tokens, safe_in)
            if size < 100:
                wf.add("context", "fail", "no model has room for this input")
                self._save(claim_id, uid, wf, status="input_too_long", decision_reason="Input too long for any model.")
                return
            chunks = textproc.chunk(text, size)
        if len(chunks) > self.s.max_chunks:
            wf.add("context", "fail", f"{len(chunks)} chunks exceed the limit of {self.s.max_chunks}")
            self._save(claim_id, uid, wf, status="input_too_long",
                       decision_reason=f"Input needs {len(chunks)} chunks; the limit is {self.s.max_chunks}. "
                                       "Split it into separate claims.")
            return
        wf.add("context", "ok" if len(chunks) == 1 else "warn",
               f"fits one model call (safe input {safe_in} tokens)" if len(chunks) == 1 else
               f"~{tokens} tokens exceed the largest safe input ({safe_in}); split into {len(chunks)} "
               f"chunks of <= {min(self.s.chunk_tokens, safe_in)} tokens (map), merged deterministically (reduce)",
               chunks=len(chunks))

        # 3. Budget pre-check: refuse before spending anything we cannot afford.
        cheapest = lambda task, n: min((s.estimate_cost(n + PROMPT_OVERHEAD[task], router.MAX_OUTPUT[task])  # noqa: E731
                                        for s in live if router.fits(s, n + PROMPT_OVERHEAD[task], task)),
                                       default=float("inf"))
        estimate = sum(cheapest("extract", textproc.estimate_tokens(c)) for c in chunks) \
            + (0.0 if single else cheapest("verify", min(tokens, safe_in)))
        remaining = self.gw.remaining(employee)
        if estimate > remaining:
            wf.add("budget", "fail", f"estimated ${estimate:.6f} for this claim; ${remaining:.6f} AI budget left")
            self._save(claim_id, uid, wf, status="budget_exceeded",
                       decision_reason=f"AI budget exhausted: this claim needs about ${estimate:.6f} and "
                                       f"${remaining:.6f} remains this month. No model was called.")
            return
        wf.add("budget", "ok", f"estimated ${estimate:.6f}; ${remaining:.6f} remaining this month")

        # 4. Extraction and verification.
        ex_choices = [[ch for ch in self._choices("extract", textproc.estimate_tokens(c) + PROMPT_OVERHEAD["extract"])
                       if single is None or ch.spec.name == single] for c in chunks]
        expected_extractor = ex_choices[0][0].spec.name if ex_choices[0] else ""

        async def extract_all():
            merged = {"items": [], "missing_info": [], "conflicts": [], "suspicious_instructions": False,
                      "unsupported_requests": []}
            results, notes = [], []
            for n, (piece, choices) in enumerate(zip(chunks, ex_choices)):
                fenced, _ = textproc.fence(piece)
                data, res, nts = await self.structured(
                    task="extract", schema="extraction", messages=prompts.extraction_messages(fenced, ref.isoformat(), weekday),
                    choices=choices, user=employee, claim_id=claim_id, faults=faults, source=piece, ref=ref, wf=wf,
                    label="extract" if len(chunks) == 1 else f"extract[{n + 1}/{len(chunks)}]")
                results.append(res)
                notes += nts
                seen = {(i.get("amount"), i.get("date"), i.get("category"), i["evidence"]) for i in merged["items"]}
                merged["items"] += [i for i in data["items"]
                                    if (i.get("amount"), i.get("date"), i.get("category"), i["evidence"]) not in seen]
                for k in ("missing_info", "conflicts", "unsupported_requests"):
                    merged[k] += data[k]
                merged["suspicious_instructions"] |= data["suspicious_instructions"]
            return merged, results, notes

        async def verify(context: str):
            fenced, _ = textproc.fence(context)
            msgs = prompts.verification_messages(fenced, ref.isoformat(), weekday, policy["policy_text"])
            choices = self._choices("verify", textproc.estimate_tokens(context) + PROMPT_OVERHEAD["verify"],
                                    avoid=[expected_extractor])
            return await self.structured(task="verify", schema="verification", messages=msgs, choices=choices,
                                         user=employee, claim_id=claim_id, faults=faults, source=context, ref=ref,
                                         wf=wf, label="verify")

        try:
            if single:
                ex_out, ver_out = await extract_all(), None
            elif len(chunks) == 1:
                ex_out, ver_out = await asyncio.gather(extract_all(), verify(text), return_exceptions=True)
                if isinstance(ex_out, BaseException):
                    raise ex_out
            else:
                ex_out = await extract_all()
                # Long input: the verifier reads only the evidence windows, which
                # keeps it inside its context while still re-reading the source.
                windows = "\n\n".join(dict.fromkeys(i["evidence"] for i in ex_out[0]["items"])) or text[:2000]
                try:
                    ver_out = await verify(windows)
                except Exception as exc:  # noqa: BLE001 - a failed verifier sends the claim to a human
                    ver_out = exc
        except BudgetExceeded as exc:
            wf.add("extract", "fail", str(exc))
            self._save(claim_id, uid, wf, status="budget_exceeded",
                       decision_reason="AI budget exhausted mid-claim. Nothing was approved.")
            return
        except AllProvidersFailed as exc:
            wf.add("extract", "fail", str(exc), attempts=exc.attempts)
            self._save(claim_id, uid, wf, status="ai_unavailable",
                       decision_reason="Every AI provider failed (see the attempts). The claim was not processed "
                                       "and nothing was approved. Try again later.")
            return
        except StructuredFailure as exc:
            wf.add("extract", "fail", str(exc), errors=exc.errors)
            self._save(claim_id, uid, wf, status="extraction_failed",
                       decision_reason=f"The AI's output stayed invalid after {self.s.max_repair_attempts} repair "
                                       "attempts, so it was discarded. Nothing was saved as an expense.")
            return

        extraction, ex_results, ex_notes = ex_out
        extractor = ex_results[0].provider
        ver_data = None
        if ver_out is None:
            wf.add("verify", "warn", f"skipped: single-model mode, {extractor} was the only model")
        elif isinstance(ver_out, BaseException):
            wf.add("verify", "fail", f"verifier unavailable: {ver_out}; the claim will need a human")
        else:
            ver_data, ver_res, _ = ver_out

        # 5. Completeness and contradictions: ask, never assume.
        items = extraction["items"]
        det = textproc.deterministic_conflicts(text, ref, items)
        # A "total" line the model listed as an item is dropped once it is checked.
        items = [i for i in items if not textproc.TOTAL_LINE.search(i.get("evidence") or "")]
        conflicts = extraction["conflicts"] + [c.__dict__ for c in det
                                               if c.field not in {x["field"] for x in extraction["conflicts"]}]
        questions: list[str] = []
        if not items:
            questions.append("No expense was found. What did you spend, how much (INR), and on which date?")
        for n, it in enumerate(items):
            gaps = [f for f in REQUIRED_ITEM_FIELDS if it.get(f) in (None, "")]
            if gaps:
                questions.append(f"Item {n + 1} ('{it['description']}'): please state the {', '.join(gaps)}.")
        for c in conflicts:
            questions.append(f"The note gives conflicting {c['field']} values {c['values']} "
                             f"(\"{c['evidence'][:120]}\"). Which is correct?")
        if extraction["unsupported_requests"]:
            wf.add("grounding", "warn", "requests the text gives no basis for were not answered: "
                   + "; ".join(extraction["unsupported_requests"]))
        if questions:
            wf.add("completeness", "warn", f"{len(questions)} question(s) for the employee; no rules were applied",
                   questions=questions)
            self._save(claim_id, uid, wf, status="needs_clarification", extraction=json.dumps(extraction),
                       questions=json.dumps(questions), injection_flag=int(bool(hits)),
                       decision_reason="Missing or conflicting information. Answer the questions to continue.")
            return
        wf.add("completeness", "ok", "every item has an amount, a date and a category; no conflicts")

        # 6. Multi-model verification.
        consensus, consensus_detail, comparison = False, "", None
        if ver_data is not None:
            comparison = verification.compare(items, ver_data["items"])
            if comparison["agree"]:
                consensus, consensus_detail = True, f"{extractor} and {ver_res.provider} agree on every field"
                wf.add("compare", "ok", consensus_detail, agreement=comparison["agreement"])
            else:
                wf.add("compare", "warn", f"models disagree (agreement {comparison['agreement']:.0%}); "
                       "asking a third model", rows=[r for r in comparison["rows"] if not r["match"]])
                try:
                    fenced, _ = textproc.fence(text if len(chunks) == 1 else
                                               "\n\n".join(i["evidence"] for i in items))
                    arb_choices = self._choices("arbiter", tokens + PROMPT_OVERHEAD["extract"],
                                                avoid=[extractor, ver_res.provider])
                    arb, arb_res, _ = await self.structured(
                        task="arbiter", schema="extraction",
                        messages=prompts.extraction_messages(fenced, ref.isoformat(), weekday, arbiter=True),
                        choices=arb_choices, user=employee, claim_id=claim_id, faults=faults, source=text,
                        ref=ref, wf=wf, label="arbiter")
                    independent_arbiter = arb_res.provider not in (extractor, ver_res.provider)
                    voted, unresolved = verification.majority(items, ver_data["items"], arb["items"])
                    comparison["arbiter"] = {"provider": arb_res.provider, "independent": independent_arbiter,
                                             "unresolved": unresolved}
                    if voted is not None and not unresolved and independent_arbiter:
                        items = voted
                        consensus, consensus_detail = True, f"2 of 3 models agree after {arb_res.provider} voted"
                        wf.add("arbiter", "ok", consensus_detail)
                    else:
                        consensus_detail = ("unresolved after the third model: " + "; ".join(unresolved)
                                            if unresolved or voted is None else "arbiter was not independent")
                        wf.add("arbiter", "warn", consensus_detail + " -> human review")
                except Exception as exc:  # noqa: BLE001 - no arbiter means a human decides
                    consensus_detail = f"third model unavailable ({exc}) -> human review"
                    wf.add("arbiter", "warn", consensus_detail)
        elif single:
            consensus_detail = f"single-model mode: only {extractor} read this claim, nothing cross-checked it -> human review"
        else:
            consensus_detail = "no verification result -> human review"

        independent = ver_data is not None and ver_res.provider != extractor
        ai = {
            "injection": bool(hits) or extraction["suspicious_instructions"],
            "injection_hits": hits or ["flagged by the extraction model"],
            "consensus": consensus, "consensus_detail": consensus_detail, "independent": independent,
            "independent_detail": "single-model mode: no second model" if single else None,
            "recommendation": ver_data["recommendation"] if ver_data else "unavailable",
            "recommendation_reason": ver_data["reason"] if ver_data else
                ("single-model mode: no verifier" if single else "verifier failed"),
        }

        # 7. Business rules: the backend decides.
        outcome = evaluate(items, employee=employee, policy=policy, db=self.db, today=ref, claim_id=claim_id, ai=ai)
        blocked, reviews = outcome.blocked, outcome.reviews
        if blocked:
            status = "rejected"
            reason = "Rejected by policy: " + "; ".join(f"{r.rule} - {r.detail}" for r in blocked)
        elif reviews:
            status = "pending_approval"
            reason = "Sent to the manager: " + "; ".join(f"{r.rule} - {r.detail}" for r in reviews)
        else:
            status = "approved"
            reason = "Auto-approved: every rule passed, the models agreed, and the total is within the auto-approval limit."
        overridden = int(ai["recommendation"] == "approve" and status != "approved")
        wf.add("rules", "fail" if blocked else "warn" if reviews else "ok",
               f"{len(outcome.results)} rules: {len(blocked)} blocking, {len(reviews)} need review"
               + ("; the AI recommended approval and was OVERRULED" if overridden and blocked else ""))

        # 8. Persist. The unique indexes are the last line against a duplicate
        #    sneaking in between the rule check and this write.
        try:
            with self.db.tx() as c:
                live_items = status != "rejected"
                for it in items:
                    c.execute(
                        "INSERT INTO claim_items (claim_id, description, amount, currency, expense_date, category,"
                        " vendor, receipt_id, fingerprint, receipt_key, active) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                        (claim_id, it["description"], float(it["amount"]), it.get("currency") or "INR", it["date"],
                         it["category"], it.get("vendor"), it.get("receipt_id"), fingerprint(uid, it),
                         receipt_key(it), int(live_items)))
        except sqlite3.IntegrityError:
            status, reason = "rejected", "Rejected: this expense was already claimed (database uniqueness check)."
            wf.add("persist", "fail", reason)
        else:
            wf.add("persist", "ok", f"{len(items)} item(s) saved, status '{status}'")
        self._save(claim_id, uid, wf, status=status, extraction=json.dumps(extraction),
                   verification=json.dumps(ver_data) if ver_data else None,
                   comparison=json.dumps(comparison) if comparison else None,
                   rule_results=json.dumps([r.as_dict() for r in outcome.results]),
                   questions=json.dumps([]), total_amount=outcome.total,
                   ai_recommendation=ai["recommendation"], ai_overridden=overridden,
                   injection_flag=int(ai["injection"]), decision_reason=reason,
                   policy_version=policy["version"])

    # ------------------------------------------------------------ human decision

    def decide(self, claim_id: int, actor: dict, decision: str, comment: str, expected_version: int | None) -> dict:
        claim = self.db.one("SELECT * FROM claims WHERE id = ?", (claim_id,))
        if claim is None:
            return {"ok": False, "code": 404, "error": "no such claim"}
        employee = self.db.one("SELECT * FROM users WHERE id = ?", (claim["employee_id"],))
        allowed, why, _ = authorise_decision(claim, actor, employee)
        if not allowed:
            self._audit(claim_id, actor["id"], "authorization", "decision.refused", {"reason": why})
            return {"ok": False, "code": 403, "error": why}
        policy = self.db.active_policy()
        if decision == "approve":
            # Re-check the monthly cap at decision time: other claims may have
            # been approved since this one was evaluated.
            used = self.db.one(
                "SELECT COALESCE(SUM(total_amount),0) s FROM claims WHERE employee_id = ? AND id != ?"
                " AND status = 'approved' AND substr(created_at,1,7) = ?",
                (claim["employee_id"], claim_id, claim["created_at"][:7]))["s"]
            if used + (claim["total_amount"] or 0) > policy["monthly_cap"]:
                return {"ok": False, "code": 422,
                        "error": f"approving would exceed the monthly cap of INR {policy['monthly_cap']:,.0f}"}
            if claim["status"] == "pending_approval" and (claim["total_amount"] or 0) > policy["finance_threshold"]:
                new_status = "pending_finance"
            else:
                new_status = "approved"
        else:
            new_status = "rejected_by_approver"
        role = "finance" if claim["status"] == "pending_finance" else "manager"
        version = expected_version if expected_version is not None else claim["version"]
        with self.db.tx() as c:
            cur = c.execute("UPDATE claims SET status = ?, version = version + 1, updated_at = ?,"
                            " decision_reason = ? WHERE id = ? AND status = ? AND version = ?",
                            (new_status, now_iso(), f"{decision} by {actor['full_name']}: {comment or '-'}",
                             claim_id, claim["status"], version))
            if cur.rowcount != 1:
                return {"ok": False, "code": 409, "error": "the claim changed or was already decided; reload it"}
            c.execute("INSERT INTO approvals (claim_id, approver_id, approver_role, decision, comment, created_at)"
                      " VALUES (?,?,?,?,?,?)", (claim_id, actor["id"], role, decision, comment, now_iso()))
            if new_status == "rejected_by_approver":
                c.execute("UPDATE claim_items SET active = 0 WHERE claim_id = ?", (claim_id,))
            audit(c, claim_id=claim_id, actor_id=actor["id"], stage="approval", event=f"{role}.{decision}",
                  detail={"from": claim["status"], "to": new_status, "comment": comment, "authorised_as": why})
        return {"ok": True, "status": new_status}
