# Viva preparation

The viva is 10 marks and checks that you own this code. Before it, do this:
read every file in `app/` top to bottom, change something in each, and break each
of the 10 tasks on purpose to see the test go red. Below are the questions an
examiner is likely to ask, with the answer and the file to open.

**Why three models instead of one?** One extracts, one verifies on a different
provider (independent errors), one settles disagreements. A single model's mistake
is invisible; two independent models disagreeing is a signal. (`pipeline.py` step 6,
`router.py`)

**Why does the AI not decide approval?** Because a model can be wrong, persuaded, or
down. Money moves only through `rules.evaluate`, which is plain Python the examiner can
read. The AI can only send a claim *to* a human, never past one. (`rules.py`)

**Show me where a bad JSON answer is handled.** `validation.validate` → errors →
`pipeline.structured` repair loop, max 2 repairs → `StructuredFailure` →
`extraction_failed`. Demo: preset 4b.

**How do you stop hallucination?** Two layers: the prompt says null for unknowns;
and `validation.ground` deletes any amount, date, vendor or receipt id the text does
not contain. For questions, the model sees only DB facts and must cite keys; the
backend checks the cited keys exist and are non-empty. (`main.ask`)

**How do you stop prompt injection?** The text is fenced with a random id and
described as data; fences inside the text are neutralised; patterns are flagged and
audited; the schema forbids extra fields like `status`; and even a fully hijacked
model can only output data that the rules then judge. (`textproc.fence`, `scan_injection`)

**What happens when Gemini is down?** Retry twice with backoff (honouring Retry-After),
then the next model in the router's list; after 3 failures the circuit opens for 60 s
so we stop wasting time on it. Invalid key: no retry. All down: `ai_unavailable`.
(`gateway.call`)

**How is cost controlled?** Logged per call; budget per user and per project per month;
estimated before the claim and before each call; expensive models skipped when the
budget is tight; cache for repeated prompts. (`gateway.remaining`, pipeline step 3)

**How do you count tokens?** Estimate at 3.5 chars/token, rounded up, so we over-count
rather than under-count. Actual usage comes from the provider's response.

**Long input?** Fit check against the largest model's safe window; otherwise chunk on
paragraph boundaries, extract each chunk, merge and de-duplicate deterministically;
the verifier then reads only the evidence snippets. (`textproc.chunk`, pipeline step 2)

**How do you prevent a duplicate claim?** Rule R6 before writing, and UNIQUE partial
indexes on the item fingerprint and receipt number in the database, which catch a race
the rule cannot. Plus idempotency keys on submission.

**How do you prevent double approval?** `UPDATE … WHERE status = ? AND version = ?`;
the second request updates zero rows and gets 409. (`pipeline.decide`)

**Why temperature 0?** Extraction should be repeatable; it also makes the cache useful.
Claude Haiku 5.5 does not accept sampling parameters, so we omit them for it.

**Why SQLite?** One-file deployment on Nimbus; transactions and partial unique indexes
are enough. Scaling to several instances would need PostgreSQL.

**What is the "mock" model?** A deterministic rule-based extractor used only for tests
and offline demos (`MOCK_LLM=1`). It is not one of the graded providers; the live demo
uses the real three.

**What would you improve?** OCR/vision for receipt photos; PostgreSQL; an LLM-based
injection classifier as an extra signal; per-department policies.

**Be ready to live-code:** add a new category limit (`db.DEFAULT_LIMITS` and the
`Category` enum), add a rule in `rules.evaluate`, change the repair limit via env.
