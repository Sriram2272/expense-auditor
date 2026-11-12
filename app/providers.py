"""Provider adapters. Each turns a list of chat messages into text plus token
usage, and turns every provider failure into one ProviderError with a kind the
gateway can act on (retry, fall back, or stop)."""
from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass
from datetime import date

import anthropic
import httpx

from . import dates, textproc
from .config import ProviderSpec


class ProviderError(Exception):
    """kind: timeout | rate_limit | auth | outage | network | bad_request | refusal"""

    RETRYABLE = {"timeout", "rate_limit", "outage", "network"}

    def __init__(self, kind: str, message: str, retry_after: float | None = None):
        super().__init__(f"{kind}: {message}")
        self.kind = kind
        self.retry_after = retry_after

    @property
    def retryable(self) -> bool:
        return self.kind in self.RETRYABLE


@dataclass
class ProviderResponse:
    text: str
    input_tokens: int
    output_tokens: int
    latency_ms: int


def _status_kind(status: int) -> str:
    if status in (401, 403):
        return "auth"
    if status == 429:
        return "rate_limit"
    if status in (408, 504):
        return "timeout"
    if status >= 500:
        return "outage"
    return "bad_request"


class OpenAICompatible:
    """Groq, Gemini (OpenAI-compatible endpoint) and Ollama all speak this API."""

    def __init__(self, spec: ProviderSpec, timeout: float):
        self.spec = spec
        self.timeout = timeout

    async def complete(self, messages: list[dict], *, max_tokens: int, temperature: float,
                       top_p: float, json_mode: bool) -> ProviderResponse:
        body = {"model": self.spec.model, "messages": messages, "max_tokens": max_tokens,
                "temperature": temperature, "top_p": top_p}
        if json_mode:
            body["response_format"] = {"type": "json_object"}
        headers = {"Content-Type": "application/json"}
        if self.spec.api_key:
            headers["Authorization"] = f"Bearer {self.spec.api_key}"
        started = time.monotonic()
        try:
            async with httpx.AsyncClient(timeout=self.timeout) as client:
                r = await client.post(f"{self.spec.base_url.rstrip('/')}/chat/completions",
                                      json=body, headers=headers)
        except httpx.TimeoutException as exc:
            raise ProviderError("timeout", f"{self.spec.name} did not answer in {self.timeout:g}s") from exc
        except httpx.HTTPError as exc:
            raise ProviderError("network", f"{self.spec.name}: {type(exc).__name__}") from exc
        if r.status_code != 200:
            retry_after = None
            if r.headers.get("retry-after", "").replace(".", "", 1).isdigit():
                retry_after = float(r.headers["retry-after"])
            raise ProviderError(_status_kind(r.status_code), f"{self.spec.name} HTTP {r.status_code}",
                                retry_after)
        try:
            data = r.json()
            text = data["choices"][0]["message"]["content"] or ""
            usage = data.get("usage") or {}
        except (ValueError, KeyError, IndexError, TypeError) as exc:
            raise ProviderError("outage", f"{self.spec.name}: unexpected response shape") from exc
        return ProviderResponse(text, int(usage.get("prompt_tokens") or 0),
                                int(usage.get("completion_tokens") or 0),
                                int((time.monotonic() - started) * 1000))


class AnthropicProvider:
    """Claude through the official Anthropic SDK. Retries are the gateway's job,
    so the SDK's own retries are off and every error class maps to a kind."""

    def __init__(self, spec: ProviderSpec, timeout: float):
        self.spec = spec
        self.client = anthropic.AsyncAnthropic(api_key=spec.api_key or None, timeout=timeout, max_retries=0)

    async def complete(self, messages: list[dict], *, max_tokens: int, temperature: float,
                       top_p: float, json_mode: bool) -> ProviderResponse:
        system = "\n\n".join(m["content"] for m in messages if m["role"] == "system")
        convo = [{"role": m["role"], "content": m["content"]} for m in messages if m["role"] != "system"]
        started = time.monotonic()
        try:
            # Claude Haiku 5.5 rejects non-default sampling parameters, so
            # temperature/top_p are not sent; effort "low" keeps extraction cheap.
            resp = await self.client.messages.create(
                model=self.spec.model,
                max_tokens=max(max_tokens, 4096),  # thinking tokens count towards the cap
                system=system,
                messages=convo,
                output_config={"effort": "low"},
            )
        except anthropic.AuthenticationError as exc:
            raise ProviderError("auth", "claude: invalid API key") from exc
        except anthropic.PermissionDeniedError as exc:
            raise ProviderError("auth", "claude: permission denied") from exc
        except anthropic.RateLimitError as exc:
            raise ProviderError("rate_limit", "claude: rate limited") from exc
        except anthropic.APITimeoutError as exc:
            raise ProviderError("timeout", "claude: timed out") from exc
        except anthropic.APIConnectionError as exc:
            raise ProviderError("network", "claude: connection failed") from exc
        except anthropic.APIStatusError as exc:
            raise ProviderError(_status_kind(exc.status_code), f"claude HTTP {exc.status_code}") from exc
        if resp.stop_reason == "refusal":
            raise ProviderError("refusal", "claude declined the request")
        text = "".join(b.text for b in resp.content if b.type == "text")
        return ProviderResponse(text, resp.usage.input_tokens, resp.usage.output_tokens,
                                int((time.monotonic() - started) * 1000))


# ====================================================================== mock

_FENCE = re.compile(r"<<<UNTRUSTED_EXPENSE_TEXT id=\w+>>>\n(.*)\n<<<END_UNTRUSTED_EXPENSE_TEXT id=\w+>>>", re.S)
_REF = re.compile(r"REFERENCE DATE: (\d{4}-\d{2}-\d{2})")
_CLAUSE_SPLIT = re.compile(r"\n+|;|(?<=[a-z0-9)])\.\s+|,\s*(?:plus|and|also)\s+|\s+plus\s+|\s+also\s+", re.I)
_RECEIPT = re.compile(r"\b(?:receipt|invoice|bill|ref)\s*(?:no\.?|number|#|id)?\s*[:#]?\s*([A-Z0-9][A-Z0-9-]*\d[A-Z0-9-]*)", re.I)
_VENDOR = re.compile(r"\b(?:at|from|via|by)\s+([A-Z][\w&'.-]*(?:\s+[A-Z][\w&'.-]*){0,3})")
_UNIT_AFTER = re.compile(r"^\s*(?:nights?|days?|km|kms|people|pax|hours?|hrs?|persons?|%|am|pm)\b", re.I)
_CATEGORIES = [
    ("client_entertainment", r"\bclient|customer|entertain"),
    ("lodging", r"\bhotel|lodg|stay|airbnb|room\b|night"),
    ("travel", r"\bcab|taxi|uber|ola\b|auto\b|metro|flight|train|bus\b|fuel|petrol|parking|toll|rapido"),
    ("meals", r"\bdinner|lunch|breakfast|meal|food|snack|coffee|tea\b|swiggy|zomato"),
    ("office_supplies", r"\bstationery|printer|paper|pen\b|notebook|mouse|keyboard|cable|supplies"),
    ("training", r"\bcourse|training|certif|workshop|conference|udemy|coursera"),
]
_EXPENSE_WORDS = re.compile(r"\b(spent|paid|bought|expense|cab|dinner|lunch|hotel|flight|taxi|bill)\b", re.I)


def _amount_spans(clause: str) -> list[tuple[float, str]]:
    blocked: list[tuple[int, int]] = [m.span() for m in _RECEIPT.finditer(clause)]
    blocked += dates.date_spans(clause)
    out = []
    for m in textproc._AMOUNT.finditer(clause):
        s, e = m.span(1)
        if any(bs <= s < be for bs, be in blocked):
            continue
        if _UNIT_AFTER.match(clause[m.end():]):
            continue
        whole, frac, k = m.group(1), m.group(2), m.group(3)
        value = float(whole.replace(",", "") + (f".{frac}" if frac else "")) * (1000 if k else 1)
        has_symbol = m.group(0)[: m.start(1) - m.start()].strip() != ""
        if value < 10 and not has_symbol:
            continue
        cur = "USD" if re.search(r"\$|usd", m.group(0), re.I) else "INR"
        out.append((value, cur))
    return out


def mock_extract(text: str, ref: date) -> dict:
    """A small deterministic extractor: good enough to drive the pipeline in
    tests and offline demos, honest about what it does not know."""
    all_dates = dates.candidate_dates(text, ref)
    items, missing, conflicts = [], [], []
    for clause in [c for c in _CLAUSE_SPLIT.split(text) if c and c.strip()]:
        clause = clause.strip()
        if textproc.TOTAL_LINE.search(clause):
            continue
        amounts = _amount_spans(clause)
        if not amounts and not _EXPENSE_WORDS.search(clause):
            continue
        low = clause.lower()
        category = next((c for c, rx in _CATEGORIES if re.search(rx, low)), None)
        clause_dates = dates.candidate_dates(clause, ref)
        if len(clause_dates) > 1:
            conflicts.append({"field": "date", "values": sorted(d.isoformat() for d in clause_dates),
                              "evidence": clause})
            day = None
        elif clause_dates:
            day = next(iter(clause_dates)).isoformat()
        elif len(all_dates) == 1:
            day = next(iter(all_dates)).isoformat()
        else:
            day = None
        if len({a for a, _ in amounts}) > 1 and re.search(r"\bor\b|actually|maybe|not sure", low):
            conflicts.append({"field": "amount", "values": [f"{a:g}" for a, _ in amounts], "evidence": clause})
            amounts = [(None, amounts[0][1])]
        vendor_m = _VENDOR.search(clause)
        receipt_m = _RECEIPT.search(clause)
        desc = re.sub(r"(?:₹|rs\.?|inr)\s*[\d,]+(?:\.\d+)?|\b\d[\d,]*\b", "", clause, flags=re.I)
        desc = re.sub(r"\s+", " ", desc).strip(" ,.-:") or "Expense"
        for value, cur in (amounts or [(None, None)]):
            item = {"description": desc[:120], "amount": value, "currency": cur if value else None,
                    "date": day, "category": category,
                    "vendor": vendor_m.group(1).strip() if vendor_m else None,
                    "receipt_id": receipt_m.group(1) if receipt_m else None,
                    "evidence": clause[:600]}
            items.append(item)
            for f in ("amount", "date", "category"):
                if item[f] is None and not any(c["evidence"] == clause for c in conflicts):
                    missing.append(f"{desc[:40]}: the {f} is not stated")
    return {"items": items[:25], "missing_info": missing[:20], "conflicts": conflicts[:10],
            "suspicious_instructions": bool(textproc.scan_injection(text)),
            "unsupported_requests": []}


def _mock_qa(user_msg: str) -> dict:
    facts_txt = user_msg.split("FACTS (trusted, from the database):\n", 1)[1].split("\n\nQUESTION", 1)[0]
    question = user_msg.split("QUESTION (untrusted):\n", 1)[1].lower()
    facts = json.loads(facts_txt)
    keymap = [
        (r"status|approved\?|state", ["status"]),
        (r"total|how much|amount", ["total_amount"]),
        (r"vendor|merchant|restaurant|where", ["items.*.vendor"]),
        (r"date|when", ["items.*.date"]),
        (r"receipt|invoice", ["items.*.receipt_id"]),
        (r"category", ["items.*.category"]),
        (r"approv(ed|er) by|who approved", ["approvals.*.approver"]),
    ]
    for rx, keys in keymap:
        if re.search(rx, question):
            values, cited = [], []
            for key in keys:
                if ".*." in key:
                    head, tail = key.split(".*.")
                    for i, row in enumerate(facts.get(head) or []):
                        if row.get(tail) not in (None, ""):
                            values.append(str(row[tail]))
                            cited.append(f"{head}.{i}.{tail}")
                elif facts.get(key) not in (None, ""):
                    values.append(str(facts[key]))
                    cited.append(key)
            if values:
                return {"answer": ", ".join(values), "supported": True, "cited_fields": cited}
    return {"answer": "That information is not available in the claim records.",
            "supported": False, "cited_fields": []}


class MockProvider:
    def __init__(self, spec: ProviderSpec, timeout: float):
        self.spec = spec

    async def complete(self, messages: list[dict], *, max_tokens: int, temperature: float,
                       top_p: float, json_mode: bool) -> ProviderResponse:
        system = messages[0]["content"]
        last = messages[-1]["content"]
        prompt_tokens = sum(textproc.estimate_tokens(m["content"]) for m in messages)
        if system.startswith("You answer questions about ONE expense claim"):
            payload = _mock_qa(last)
        else:
            # A repair turn carries the problem list last; the claim is earlier.
            source = next(m["content"] for m in reversed(messages) if _FENCE.search(m["content"] or ""))
            text = _FENCE.search(source).group(1)
            ref = date.fromisoformat(_REF.search(source).group(1))
            payload = mock_extract(text, ref)
            if system.startswith("You are an independent second-opinion auditor"):
                complete = payload["items"] and all(
                    i["amount"] and i["date"] and i["category"] for i in payload["items"])
                payload = {
                    "items": payload["items"],
                    "policy_checks": [{"rule": "Required facts present",
                                       "status": "compliant" if complete else "unclear",
                                       "detail": "Every item has an amount, a date and a category."
                                       if complete else "Some items lack a required fact."}],
                    # The stand-in model does not read the limits, so it tends to
                    # approve: exactly the over-approving AI the rules must stop.
                    "recommendation": "approve" if complete and not payload["conflicts"] else "needs_review",
                    "reason": "All items complete." if complete else "Incomplete or conflicting items.",
                }
        text_out = json.dumps(payload)
        return ProviderResponse(text_out, prompt_tokens, textproc.estimate_tokens(text_out), 5)


def make_provider(spec: ProviderSpec, timeout: float):
    return {"openai": OpenAICompatible, "anthropic": AnthropicProvider, "mock": MockProvider}[spec.kind](
        spec, timeout)
