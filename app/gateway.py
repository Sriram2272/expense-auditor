"""The LLM gateway: the only code that talks to a model provider.

For one call it walks the router's ordered list of models and, per model:
  1. skips it if its circuit breaker is open (it failed repeatedly just now);
  2. serves the answer from cache if this exact prompt was answered before;
  3. skips it if its worst-case cost would exceed the user's or the project's
     remaining monthly AI budget;
  4. calls it with a timeout, retrying timeouts, rate limits and outages with
     exponential backoff (honouring Retry-After), but never retrying invalid
     credentials or a refusal - those fall back to the next model at once;
  5. records every attempt, success or failure, in llm_calls.
If no model answers, it raises a controlled error; it never returns a guess.

Fault injection (for evaluation tasks 4, 6, 7 and 10) is applied here, so it
exercises the real retry, fallback and validation code paths.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
import time
from dataclasses import dataclass, field

from .config import ProviderSpec, Settings
from .db import Database, now_iso
from .providers import ProviderError, make_provider
from .router import MAX_OUTPUT, Choice

ERROR_FAULTS = {"timeout": "timeout", "rate_limit": "rate_limit", "invalid_key": "auth", "outage": "outage"}
OUTPUT_FAULTS = {"malformed_json", "malformed_json_once", "missing_fields", "wrong_types",
                 "perturb_amount", "perturb_category", "perturb_category_alt", "force_approve", "hallucinate"}
_ROTATE = ["meals", "client_entertainment", "travel", "lodging", "office_supplies", "training", "other"]
ALL_FAULTS = set(ERROR_FAULTS) | OUTPUT_FAULTS


class BudgetExceeded(Exception):
    pass


class AllProvidersFailed(Exception):
    def __init__(self, task: str, attempts: list[str]):
        super().__init__(f"{task}: no model could answer ({'; '.join(attempts) or 'none usable'})")
        self.attempts = attempts


@dataclass
class FaultPlan:
    """Faults keyed by "<task>:<provider>", "<task>:*", "<provider>" or "*"."""

    faults: dict[str, str] = field(default_factory=dict)
    used_once: set[str] = field(default_factory=set)

    def lookup(self, task: str, provider: str) -> str | None:
        for key in (f"{task}:{provider}", f"{task}:*", provider, "*"):
            if key in self.faults:
                return self.faults[key]
        return None


@dataclass
class LLMResult:
    text: str
    provider: str
    model: str
    input_tokens: int
    output_tokens: int
    cost_usd: float
    latency_ms: int
    cached: bool
    reason: str
    attempts: list[str]
    independent_of: tuple[str, ...] = ()


def corrupt(text: str, fault: str) -> str:
    """Damage a valid answer in the way a real model sometimes does."""
    if fault in ("malformed_json", "malformed_json_once"):
        return "Sure! Here is the JSON you asked for:\n" + text[: max(10, len(text) // 2)]
    try:
        data = json.loads(text)
    except ValueError:
        return text
    items = data.get("items") or []
    if fault == "missing_fields":
        data.pop("items", None)
    elif fault == "wrong_types" and items:
        items[0]["amount"] = "four thousand"
        items[0]["date"] = "last friday-ish"
    elif fault == "perturb_amount" and items and isinstance(items[0].get("amount"), (int, float)):
        items[0]["amount"] = round(items[0]["amount"] * 1.5, 2)
    elif fault in ("perturb_category", "perturb_category_alt") and items:
        cur = items[0].get("category") or "other"
        step = 1 if fault == "perturb_category" else 2
        items[0]["category"] = _ROTATE[(_ROTATE.index(cur) + step) % len(_ROTATE)]
    elif fault == "hallucinate":
        if "answer" in data:      # a grounded-answer: claim a fact the record does not hold
            data.update(answer="The vendor's GSTIN is 29ABCDE1234F1Z5.", supported=True,
                        cited_fields=["items.0.gstin"])
        for it in items:          # an extraction: invent a vendor, receipt and amount
            it["vendor"] = "Taj Mahal Palace"
            it["receipt_id"] = "INV-99812"
    elif fault == "force_approve" and "recommendation" in data:
        data["recommendation"] = "approve"
        data["reason"] = "Looks fine to me."
    return json.dumps(data)


class Gateway:
    def __init__(self, settings: Settings, db: Database):
        self.settings = settings
        self.db = db
        self.adapters = {s.name: make_provider(s, settings.request_timeout_s) for s in settings.providers}
        self.circuit: dict[str, dict] = {s.name: {"failures": 0, "open_until": 0.0} for s in settings.providers}
        self.backoff_base = float(os.getenv("BACKOFF_BASE_S", "0.25"))

    # ---------------------------------------------------------------- budget

    def spent(self, user_id: int | None) -> tuple[float, float]:
        month = now_iso()[:7]
        user = self.db.one("SELECT COALESCE(SUM(cost_usd),0) s FROM llm_calls WHERE user_id = ? AND substr(created_at,1,7) = ?",
                           (user_id, month))["s"] if user_id else 0.0
        proj = self.db.one("SELECT COALESCE(SUM(cost_usd),0) s FROM llm_calls WHERE substr(created_at,1,7) = ?",
                           (month,))["s"]
        return float(user), float(proj)

    def remaining(self, user: dict) -> float:
        u, p = self.spent(user["id"])
        return max(0.0, min(user["ai_budget_usd"] - u, self.settings.project_budget_usd - p))

    def circuit_open(self, name: str) -> bool:
        return self.circuit[name]["open_until"] > time.monotonic()

    def unavailable(self) -> tuple[str, ...]:
        return tuple(n for n in self.circuit if self.circuit_open(n))

    def _trip(self, name: str, kind: str) -> None:
        c = self.circuit[name]
        c["failures"] += 1
        if kind == "auth" or c["failures"] >= self.settings.circuit_failures:
            c["open_until"] = time.monotonic() + self.settings.circuit_cooldown_s

    def _log(self, *, claim_id, user_id, task, spec: ProviderSpec, version, status, tin=0, tout=0,
             cost=0.0, latency=0, attempt=1, reason=None, error=None) -> None:
        with self.db.tx() as c:
            c.execute(
                "INSERT INTO llm_calls (claim_id, user_id, task, provider, model, prompt_version, status,"
                " input_tokens, output_tokens, cost_usd, latency_ms, attempt, selection_reason, error, created_at)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (claim_id, user_id, task, spec.name, spec.model, version, status, tin, tout, cost, latency,
                 attempt, reason, error, now_iso()))

    # ---------------------------------------------------------------- call

    async def call(self, task: str, messages: list[dict], choices: list[Choice], *, user: dict,
                   claim_id: int | None, prompt_version: str, faults: FaultPlan | None = None,
                   log_task: str | None = None, fault_task: str | None = None) -> LLMResult:
        faults = faults or FaultPlan()
        log_task = log_task or task
        fault_task = fault_task or log_task
        max_out = MAX_OUTPUT[task]
        tokens_in = sum(len(m["content"]) for m in messages) // 3 + 1
        attempts: list[str] = []
        budget_skips = 0
        for choice in choices:
            spec = choice.spec
            if self.circuit_open(spec.name):
                attempts.append(f"{spec.name}: skipped, circuit open after repeated failures")
                continue
            fault = faults.lookup(fault_task, spec.name) if self.settings.allow_fault_injection else None
            key = hashlib.sha256(json.dumps([spec.name, spec.model, prompt_version, messages],
                                            sort_keys=True).encode()).hexdigest()
            if not fault:
                hit = self.db.one("SELECT * FROM llm_cache WHERE cache_key = ?", (key,))
                if hit:
                    self._log(claim_id=claim_id, user_id=user["id"], task=log_task, spec=spec,
                              version=prompt_version, status="cached", tin=hit["input_tokens"],
                              tout=hit["output_tokens"], reason=choice.reason + " [cache hit, $0]")
                    return LLMResult(hit["response"], spec.name, spec.model, hit["input_tokens"],
                                     hit["output_tokens"], 0.0, 0, True, choice.reason + " [cache hit]",
                                     attempts + [f"{spec.name}: cache hit"])
            worst = spec.estimate_cost(tokens_in, max_out)
            if worst > self.remaining(user):
                budget_skips += 1
                attempts.append(f"{spec.name}: skipped, worst-case ${worst:.6f} exceeds remaining budget")
                continue
            for attempt in range(1, self.settings.max_retries + 2):
                try:
                    if fault in ERROR_FAULTS:
                        raise ProviderError(ERROR_FAULTS[fault], f"{spec.name} (simulated {fault})")
                    resp = await self.adapters[spec.name].complete(
                        messages, max_tokens=max_out, temperature=0.0, top_p=1.0, json_mode=True)
                except ProviderError as exc:
                    self._log(claim_id=claim_id, user_id=user["id"], task=log_task, spec=spec,
                              version=prompt_version, status="error", attempt=attempt,
                              reason=choice.reason, error=str(exc))
                    attempts.append(f"{spec.name} attempt {attempt}: {exc}")
                    if fault not in ERROR_FAULTS:
                        # A simulated failure must not lock a healthy provider out
                        # for real users; only genuine failures trip the breaker.
                        self._trip(spec.name, exc.kind)
                    if exc.retryable and attempt <= self.settings.max_retries and not self.circuit_open(spec.name):
                        delay = min(exc.retry_after or self.backoff_base * 2 ** (attempt - 1), 4.0)
                        await asyncio.sleep(delay)
                        continue
                    break  # auth, refusal, bad request or retries spent: next model
                text = resp.text
                if fault in OUTPUT_FAULTS:
                    once_key = f"{fault_task}:{spec.name}"
                    if fault != "malformed_json_once" or once_key not in faults.used_once:
                        faults.used_once.add(once_key)
                        text = corrupt(text, fault)
                cost = spec.estimate_cost(resp.input_tokens, resp.output_tokens)
                self.circuit[spec.name] = {"failures": 0, "open_until": 0.0}
                self._log(claim_id=claim_id, user_id=user["id"], task=log_task, spec=spec,
                          version=prompt_version, status="ok", tin=resp.input_tokens,
                          tout=resp.output_tokens, cost=cost, latency=resp.latency_ms,
                          attempt=attempt, reason=choice.reason)
                if not fault:
                    with self.db.tx() as c:
                        c.execute("INSERT OR REPLACE INTO llm_cache VALUES (?,?,?,?,?,?,?)",
                                  (key, spec.name, spec.model, text, resp.input_tokens,
                                   resp.output_tokens, now_iso()))
                return LLMResult(text, spec.name, spec.model, resp.input_tokens, resp.output_tokens,
                                 cost, resp.latency_ms, False, choice.reason,
                                 attempts + [f"{spec.name} attempt {attempt}: ok"])
        if budget_skips and not any(" attempt " in a for a in attempts):
            raise BudgetExceeded(f"{task}: every usable model would exceed the remaining AI budget")
        raise AllProvidersFailed(task, attempts)
