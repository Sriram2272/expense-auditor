# Expense Reimbursement Auditor

A full-stack Generative AI application for CSB312: an employee writes an expense
claim in plain words ("Spent 4,200 on client dinner last Friday, plus cab 650"),
one model extracts it into validated JSON, a second model independently re-reads
it against the company policy, a third model settles any disagreement, and a
deterministic rules engine — not the AI — decides whether it is approved,
rejected or sent to a manager. Every step is persisted and audited.

```
User note ─► preprocess (normalise · injection scan · token estimate · chunk plan)
          ─► budget pre-check ─► model router (cost · quality · latency · context)
          ─► LLM gateway (retries · fallback · circuit breaker · cache · cost log)
          ─► extraction model ║ verifier model (parallel; independent providers)
          ─► JSON schema validation + bounded repair retries
          ─► grounding check (every amount/date/vendor must be in the user's words)
          ─► missing or conflicting facts? ─► ask the employee (stop)
          ─► compare models ─► disagree? ─► arbiter model votes ─► still split? ─► human
          ─► deterministic business rules (limits · duplicates · monthly cap · authority)
          ─► SQLite transaction (UNIQUE indexes stop duplicates) ─► hash-chained audit log
          ─► UI timeline: every stage, model, reason, token and rupee/dollar
```

## Models

| Provider | Model | Why | Role it usually gets |
|---|---|---|---|
| Groq | Llama 3.3 70B (open-weight) | open-weight, fast | arbiter, and fallback for the others |
| Google | Gemini 2.5 Flash | strong, large context | verifier / arbiter |
| Anthropic | Claude Haiku 5.5 (official SDK) | cheapest strong model | primary extractor |
| Ollama (optional) | Qwen 2.5 7B, self-hosted | no data leaves the server | last-resort fallback |

Selection rules are in `app/router.py` and `docs/MODEL_SELECTION.md`. Every call
records which model was chosen and why.

## Run locally

```bash
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env      # add at least two provider keys, or set MOCK_LLM=1
uvicorn app.main:app --reload
```

Open http://localhost:8000 and sign in as `asha` / `demo123`.
The "Try an evaluation scenario" menu loads each of the 10 evaluation tasks.

## Tests

```bash
pytest -q        # 21 tests: all 10 evaluation tasks, offline, with deterministic stand-in models
```

## Deploy (ByteXL Nimbus or any container host)

1. Push this repository and import it into Nimbus.
2. Set the environment variables from `.env.example` in the platform's secrets
   (never in code). Set `DEMO_PASSWORD` to something new.
3. Start command: `uvicorn app.main:app --host 0.0.0.0 --port $PORT`
   (a `Dockerfile` and `Procfile` are included if Nimbus builds containers).
4. Make sure `DATABASE_PATH` is on persistent storage, or claims vanish on restart.
5. Check `GET /api/health` lists your providers, then run every scenario on the
   deployed URL (not localhost) and capture evidence for the report.

## Layout

```
app/config.py       settings and provider catalogue (keys from env only)
app/providers.py    adapters: OpenAI-compatible HTTP, Anthropic SDK, offline stand-in
app/router.py       model selection rules
app/gateway.py      retries, fallback, circuit breaker, budget, cache, fault injection
app/prompts.py      versioned system/user prompts, few-shot example
app/schemas.py      Pydantic schemas for every AI output
app/validation.py   JSON parsing, schema validation, grounding
app/textproc.py     normalising, token estimate, chunking, injection scan, contradictions
app/dates.py        deterministic date resolution ("last Friday")
app/verification.py field-by-field model comparison and 2-of-3 vote
app/rules.py        business rules and approval authority
app/pipeline.py     the orchestration
app/db.py           schema, seed data, hash-chained append-only audit log
app/main.py         REST API
static/             the frontend (no framework, no innerHTML)
tests/              the 10 evaluation tasks as automated tests
docs/               proposal, report draft, evaluation sheet, viva prep
```
