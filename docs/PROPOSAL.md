# Project Proposal — for title approval

**Title:** Expense Reimbursement Auditor: Multi-Model AI Extraction and Verification of Employee Expense Claims with Deterministic Policy Enforcement

**Course:** CSB312 · **Student:** Dama Sri Ram · **Domain:** Finance / Operations

## Problem statement
Employees submit expense claims as messy free text: an email, a receipt line, a
WhatsApp-style note ("Spent 4,200 on client dinner last Friday, plus cab 650").
Finance teams retype these into forms and check them against policy by hand. It is
slow, and errors go both ways: valid claims are delayed, and over-limit or duplicate
claims slip through. Plain LLM automation is not safe here: a model can invent a
vendor, misread a date, be talked into "approving" by text inside the claim, or
simply be unavailable.

## Objective
Convert free-text claims into validated, structured expense records using LLMs,
verify every extraction with an independent second model, and let **only
deterministic backend rules** decide approval, so no AI output can move money on
its own.

## Target users
- **Employees** — submit claims in plain words, answer clarification questions.
- **Managers** — approve claims above INR 10,000 or flagged for review.
- **Finance** — approve claims above INR 50,000; read the audit log and AI spend.
- **Admin** — monitors models, budget and the audit chain.

## Inputs and outputs
- **Input:** unstructured text (single notes up to long email threads, 200k characters).
- **AI outputs (JSON, schema-validated):** expense items (description, amount,
  currency, date, category, vendor, receipt id, verbatim evidence), missing facts,
  conflicts, suspicious-instruction flag; verifier's policy checks and recommendation;
  grounded answers to questions about a claim.

## Database entities
users, sessions, policies, claims, claim_items (UNIQUE fingerprint and receipt
indexes), approvals, llm_calls (tokens, cost, model, reason), llm_cache, audit_log
(append-only, hash-chained).

## Business actions
Create a claim; ask for clarification; auto-approve; reject by rule; route to manager;
route to finance; manager/finance approve or reject; refuse duplicates and
unauthorised decisions.

## Planned AI workflow
User input → preprocessing (normalise, injection scan, token estimate) → model
selection → prompt construction (system/user layers, few-shot, fenced untrusted
text) → extraction model and verifier model **in parallel** → schema validation with
bounded repair retries → grounding against the user's words → clarification if
incomplete or contradictory → field-by-field comparison → arbiter (third model) on
disagreement → human review if still unresolved → deterministic rules → authorisation
→ database transaction → audit log → UI confirmation.

**Models:** Claude Haiku 5.5 (Anthropic), Gemini 2.5 Flash (Google), Llama 3.3 70B
(open-weight, via Groq), optionally Qwen 2.5 7B self-hosted through Ollama.

## How each evaluation task is covered
| # | Task | Mechanism |
|---|---|---|
| 1 | Incomplete input | Required fields null → deterministic questions; nothing saved until answered |
| 2 | Contradictions | Model-reported conflicts + code-proven conflicts (relative vs explicit date, totals) |
| 3 | Hallucination | Grounding removes any amount/date/vendor/receipt not in the text; Q&A answers only from DB facts and citations are checked |
| 4 | Invalid output | Pydantic schema, max 2 repair retries, then `extraction_failed` with nothing saved |
| 5 | Prompt injection | Fenced untrusted block with random id, pattern scan, schema forbids extra fields, rules ignore AI approval |
| 6 | Disagreement | Independent verifier on another provider; 2-of-3 vote by an arbiter; unresolved → manager |
| 7 | Provider failure | Timeouts/429/5xx retried with backoff; bad keys not retried; fallback chain; circuit breaker; controlled `ai_unavailable` |
| 8 | Long context | Token estimate, routing by context window, paragraph-aware chunking (map), deterministic merge (reduce) |
| 9 | Budget | Per-user and project monthly budgets, worst-case cost check before every call, cheaper-model routing, response cache |
| 10 | Business rules | Category limits, duplicates (rule + DB UNIQUE), monthly cap, thresholds, approver authority, optimistic locking, idempotency keys |

## Stack
Python 3.12, FastAPI, Pydantic, SQLite, httpx, Anthropic SDK, vanilla JS frontend,
pytest. Deployed on ByteXL Nimbus.
