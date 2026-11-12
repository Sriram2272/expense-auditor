# Model selection and fallback

The router (`app/router.py`) returns, for each call, every usable model in the order
it should be tried, with a written reason that is stored on the `llm_calls` row.

| Task | Rule | Typical result with all three keys |
|---|---|---|
| extract | cheapest model of quality >= 2 whose safe context fits the input | Claude Haiku 5.5 ($0.10 / $0.50 per 1M) |
| verify | highest quality, a **different provider** from the extractor | Gemini 2.5 Flash |
| arbiter | highest quality, different from both earlier providers | Llama 3.3 70B on Groq (open-weight) |
| qa | cheapest that fits | Claude Haiku 5.5 |
| repair | the model that produced the bad answer first, then the rest | same as the failing stage |

Filters applied before ordering:
- **Availability** — no key, no model; an open circuit breaker (3 consecutive failures,
  or one invalid-key error) removes a model for 60 s.
- **Context** — input tokens + the task's output budget must fit in 80 % of the window.
- **Cost** — the gateway skips any model whose worst-case cost (estimated input + full
  output budget) exceeds the user's or the project's remaining monthly budget, which
  routes a nearly-spent user to a cheaper model automatically.

Fallback: the gateway walks the ordered list. Timeouts, rate limits (honouring
`Retry-After`) and 5xx are retried twice with exponential backoff; invalid keys,
refusals and bad requests move to the next model at once. If every model fails, the
claim ends `ai_unavailable` — never approved, never "success".

Independence: if the verifier had to fall back to the extractor's own provider, rule
R11 fails and a human reviews the claim.

## Model comparison (fill from your live run: UI → AI usage)

| Model | Role | Calls | Avg latency | Avg tokens in/out | Cost per claim | Schema-valid first time | Notes |
|---|---|---|---|---|---|---|---|
| Claude Haiku 5.5 | extract | | | | | | |
| Gemini 2.5 Flash | verify | | | | | | |
| Llama 3.3 70B (Groq) | arbiter | | | | | | |
