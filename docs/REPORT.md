# Expense Reimbursement Auditor — Technical Report (draft)

> Sections marked **[FILL]** need your own evidence from the deployed app:
> screenshots, live numbers, the approval email, the URL. Do not fill them from the
> offline tests — evaluators check the deployed version.

## 1. Approved title and approval evidence
Title: see `docs/PROPOSAL.md`. **[FILL]** approval date and screenshot/email.

## 2. Problem, objective, users, scope
See `docs/PROPOSAL.md` §Problem–§Users. Scope: text input only (no OCR of receipt
images), INR policy, one company policy at a time, three roles above employee.

## 3. Architecture
```
Browser (static/index.html, app.js) ── HTTPS, bearer token ──► FastAPI (app/main.py)
   │                                                          │
   │                         ┌────────────────────────────────┤
   │                         ▼                                ▼
   │                 Pipeline (pipeline.py)            Auth, claims, approvals,
   │     preprocess ► budget ► route ► gateway ►        usage, audit routes
   │     validate ► ground ► compare ► rules ► persist
   │                         │
   │                  LLM Gateway (gateway.py) ── keys from env only
   │        ┌──────────────┬──────────────┬──────────────┐
   │        ▼              ▼              ▼              ▼
   │   Claude Haiku 5.5  Gemini 2.5    Llama 3.3 70B   Qwen 2.5 7B
   │   (Anthropic SDK)   Flash         (Groq)          (Ollama, optional)
   │
   └─ SQLite: users · sessions · policies · claims · claim_items · approvals ·
      llm_calls · llm_cache · audit_log (append-only, hash-chained)
```
**[FILL]** a drawn version of this diagram.

## 4. Workflow
The required chain maps to code as follows:

| Required stage | Where |
|---|---|
| User input | `POST /api/claims`, `POST /api/claims/{id}/clarify` |
| Preprocessing | `textproc.normalise`, `scan_injection`, `estimate_tokens`, chunk plan in `pipeline.run` |
| Model selection | `router.plan` |
| Prompt engineering | `prompts.py` |
| LLM processing | `gateway.call` → `providers.py` |
| Structured output | `schemas.py` |
| Schema validation | `validation.validate` + repair loop in `pipeline.structured` |
| Multi-model verification | `verify()` in parallel; `verification.compare`; arbiter + `majority` |
| Business rules | `rules.evaluate` |
| Authorization | `rules.authorise_decision`, `main.may_read`, role checks |
| Database / action | transaction in `pipeline.run` step 8; `pipeline.decide` |
| Audit log | `db.audit` (hash chain), `llm_calls` |
| Frontend confirmation | `static/app.js` `renderClaim` timeline |

Orchestration patterns used: **sequential** (validate → ground → rules),
**parallel** (extractor ∥ verifier), **conditional** (clarify, arbiter, human review,
long-input path), **decomposition** (map over chunks, deterministic reduce).

## 5. Technology stack
Python 3.12, FastAPI 0.162, Pydantic 2.14, SQLite (WAL), httpx, Anthropic Python SDK
2.8, vanilla JavaScript, pytest, Docker. Deployed on ByteXL Nimbus.

## 6. Models, selection and comparison
See `docs/MODEL_SELECTION.md`. **[FILL]** the comparison table from the AI usage page.

## 7. Prompts
See `docs/PROMPTS.md`; full text in `app/prompts.py`. Include in the report the
extraction system prompt and one real request/response pair from your logs.

## 8. Schemas
`app/schemas.py` defines `Extraction`, `ExpenseItem`, `Conflict`, `Verification`,
`PolicyCheck`, `GroundedAnswer`. Key constraints: `extra="forbid"` everywhere;
`amount` > 0 and ≤ 1 crore or null; `date` `YYYY-MM-DD` or null; `category` one of
seven values or null; `currency` ISO-4217 or null; `evidence` required, ≤ 600 chars;
`recommendation` ∈ {approve, reject, needs_review}. Sample output: **[FILL]** from a
live claim (UI → workflow → details).

## 9. Validation and retry strategy
1. Parse: strip fences, take the outermost `{…}`; anything else is an error.
2. Validate with Pydantic; errors become a list like `items.0.amount: Input should be a valid number`.
3. Ground: evidence must occur in the text; amounts, dates, vendors and receipt ids
   that the text does not contain are set to null and recorded as notes.
4. On errors, send a repair turn with the exact error list, at most
   `MAX_REPAIR_ATTEMPTS` (2) times, same model first.
5. Still invalid → `extraction_failed`; the output is discarded; nothing is saved as an expense.

## 10. Business rules and authorisation
| Rule | Severity |
|---|---|
| R1 amount, date, category on every item | block |
| R2 currency INR | block |
| R3 date ≤ 90 days old, not in the future | block |
| R4 per-category item limits (meals 2,000; client entertainment 5,000; travel 5,000; lodging 6,000; office 3,000; training 15,000; other 1,000) | block |
| R5 receipt number above INR 2,000 | review |
| R6 no duplicate (same amount+date+category, or same receipt) — also a DB UNIQUE index | block |
| R7 monthly cap INR 25,000 (re-checked at approval time) | block |
| R8 total > 10,000 → manager; > 50,000 → also finance | review |
| R9 injection flagged | review |
| R10 models agreed (or 2-of-3) | review |
| R11 verifier on a different provider | review |
| R12 AI recommendation is not "approve" | review |

Any block → `rejected`. Any review → `pending_approval`. All pass → auto-approved.
The AI's "approve" can never pass a block; `ai_overridden` records when it was overruled.
Authorisation: nobody decides their own claim; only the employee's own manager (or
admin) decides `pending_approval`; only finance/admin decide `pending_finance`; a
decision is an `UPDATE … WHERE status = ? AND version = ?`, so a double click or two
managers racing produce one decision and one 409. Submissions carry an idempotency key.

## 11. Database
Schema in `app/db.py`. Create/update operations: claim insert, clarification update,
status updates, item inserts, approval inserts, call log, cache, audit. Audit rows are
hash-chained and protected by triggers that refuse UPDATE and DELETE;
`GET /api/audit` re-verifies the chain.

## 12. Cost, tokens and budget
- Every call logs input/output tokens and cost (provider price × tokens).
- Before a claim: the cheapest possible cost of extraction + verification is estimated;
  if it exceeds the user's remaining budget, no model is called (`budget_exceeded`).
- Before every call: the worst-case cost is checked against the user and project
  budgets; too-expensive models are skipped, so routing shifts to cheaper ones.
- Identical prompts are served from `llm_cache` at $0.
- Token estimate: 3.5 characters per token (deliberately over-counts).

## 13. Security
Keys only in environment variables, never sent to the browser. Untrusted text fenced
with a random id; look-alike fences neutralised; 16 injection patterns flagged and
audited; extra fields refused by the schema; rules ignore AI approval. Passwords
PBKDF2-SHA256 (200k rounds); session tokens stored as SHA-256; every claim read is
authorised; the frontend inserts all data as text (no `innerHTML`). Unhandled errors
return a generic 500 that says nothing was approved.

## 14. Long-context handling
Token estimate → if it fits the largest available model's safe input (80 % of the
window minus prompt and output budget), one call; otherwise paragraph/line/sentence-
aware chunks of ≤ 1,500 tokens are extracted one by one and merged with
de-duplication. The verifier then reads only the evidence windows, not the whole text.
Hard limits: 40 chunks and 200,000 characters (HTTP 413).

## 15. Evaluation results
Use `docs/EVALUATION.md`. For each task: exact input, expected behaviour, actual
output, screenshot, backend evidence (llm_calls / audit rows), PASS/FAIL, one-line
explanation. **[FILL]** from the deployed app. Automated results: 21/21 passing
(`pytest -q`, attach the output).

## 16. Deployment
**[FILL]** Nimbus URL, environment variables set (names only, never values),
screenshot of `/api/health`, and one live claim end-to-end.

## 17. Limitations and future work
- Text only: receipt images need OCR or a vision model.
- SQLite suits one instance; multiple instances need PostgreSQL.
- Token counts before a call are estimates; provider-reported usage is used for cost.
- Injection detection by patterns misses paraphrases; the real protection is that the
  AI cannot approve anything.
- Model prices and names are configuration and must be kept current.
- Policy is one active version; per-department policies would need a policy table per group.

## 18. Conclusion
**[FILL]** in your own words.
