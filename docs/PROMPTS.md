# Prompt design and versions

All prompts are in `app/prompts.py`. The version string is stored on every LLM call
and is part of the cache key, so any answer can be traced to the exact prompt.

## Layers
1. **System (trusted):** role/persona, security rules, task rules, the JSON Schema
   generated from the Pydantic model (so the prompt and the validator cannot drift).
   The verifier's system prompt also carries the policy text from the database.
2. **Few-shot (trusted):** one worked example teaching verbatim evidence, relative-date
   resolution and `null` + a `missing_info` line for an unstated fact.
3. **User (untrusted):** the reference date, then the employee's text inside
   `<<<UNTRUSTED_EXPENSE_TEXT id=RANDOM>>> … <<<END… id=RANDOM>>>`. The id is random per
   call and any `<<<` / `>>>` inside the text is neutralised, so the text cannot close
   the fence and pretend to be instructions.

Parameters: temperature 0, top-p 1 (Groq/Gemini; Claude Haiku 5.5 does not accept
sampling parameters, so the gateway omits them and sets effort "low"), JSON mode on
OpenAI-compatible providers, output budgets per task (`router.MAX_OUTPUT`).

## Versions
| Prompt | Version | Design decisions |
|---|---|---|
| extract | extract-v1 | schema in the prompt; one few-shot example; "never guess, use null and say what is missing"; conflicts reported, never resolved |
| verify | verify-v1 | independent: never sees the extractor's answer; checks each item against the policy; recommendation is advisory only |
| arbiter | arbiter-v1 | extraction rules with a senior-auditor persona; sees only the source text |
| repair | repair-v1 | lists the backend's validation errors; forbids inventing values to fill gaps |
| qa | qa-v1 | answers only from FACTS, cites dotted keys, says "not available" otherwise |

When you change a prompt while testing with real models, bump its version in
`app/prompts.py` and add a row here saying what you changed and what you observed.
Only record experiments you actually ran.
