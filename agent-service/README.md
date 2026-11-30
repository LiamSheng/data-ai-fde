# agent-service

The Transit chat assistant backend. Since 2026-11-03 it is rebuilt with a
provider SDK and plain Python (no agent framework), so each layer stays visible.

Status [2026-11-29]: settings, the scope router (failing closed), the LLM client
with tier fallback and the `/api/chat` SSE endpoint are in place (no tools yet); the chat
panel in `web/` calls it through the `astro dev` proxy (`web/README.md`).

```sh
cd agent-service && uv sync && uv run pytest -q

# Run locally. .env (git-ignored) holds 1Password secret references, never key values:
#   GEMINI_API_KEY=op://<vault>/<item>/<field>        scope router (required)
#   SILICONFLOW_API_KEY=op://<vault>/<item>/<field>   LLM (required)
#   optional: SCOPE_THRESHOLD, ROUTER_TIMEOUT_S, ROUTER_MODEL;
#   LLM_FREE_MODEL with EXPLABS_API_KEY for an Experiential tier ahead of SiliconFlow
# `op run` resolves them for this process only (Touch ID); --app-dir src is needed because
# macOS hides the editable-install .pth under ~/Documents and Python 3.12.2+ skips it.
op run --env-file .env -- uv run uvicorn --app-dir src agent_service.app:create_app --factory --port 8000
curl -N localhost:8000/api/chat -H 'content-type: application/json' \
  -d '{"message": "99 路工作日下午一般晚多少？"}'
```

`POST /api/chat` streams typed server-sent events: `meta`, `router`, `provider`,
`delta`..., `usage`, then `error` on failure, and always `done` last
(`src/agent_service/app.py`).

## Scope router

Each message is first classified by a decision model: Gemini Decision 1 through
Google's Decisions API (`POST /v1beta/decisions`, `x-goog-api-key`), with one
`choice` question (`src/agent_service/scope_question.json`). The question file
and the request body (`router.request_body`) are shared with the evaluation, so
what is measured is what runs. `p_in_scope` (the `_in_scope` options) at or
above 0.5 goes to the agent; below it gets a fixed reply. A message the model's
safety filter blocks (400, code `safety`) gets the same fixed reply.

History [2026-11-29]: the router used Clef (`clef:free`) through Experiential
Labs. In two days that alias was withdrawn from the key without notice (403
`model_not_granted`) and the remaining `clef-flash` needed paid credits (429
`insufficient_quota`). Decision models share the question format, so the move
changed the endpoint, the key and the input field, not the question.

The router fails closed: without a decision the LLM is never called. On an
error, a timeout, a 429 or an answer outside the contract, the `router` event
has `source: "unavailable"` and the request ends with error code
`router_unavailable`; the reason carries the API's error code (for example
`HTTP 429 RESOURCE_EXHAUSTED`) but never the response body. One retry, only for
a 5xx or a failed connection. Accepted cost, intentionally not protected: the
assistant is down whenever the Decisions API is, and a router timeout
(`ROUTER_TIMEOUT_S`, 5 s) is a user-visible error. Set the timeout from the
`router.ms` values in the request log lines, not by guess. If availability
matters more later, add a second classifier rather than letting unclassified
messages through. A message written to look in scope still passes; that is for
the prompt, the read-only tools and an answer check to handle.

Evaluate it:

```sh
cd agent-service && op run --env-file .env -- uv run python evals/run_scope_eval.py [--limit N]
```

`evals/scope_cases.yaml` holds 62 labelled cases; answers go to `evals/results/`
(git-ignored) so thresholds can be re-scored offline. The eval uses the service's
model setting (`DEFAULT_ROUTER_MODEL` in `config.py`, or `ROUTER_MODEL`); changing
the model or the question means re-running it. On the free tier (200 requests a
minute, 10,000 a day) Google uses the inputs to improve its products; rate
limiting in front of the service is still needed before it is public.
