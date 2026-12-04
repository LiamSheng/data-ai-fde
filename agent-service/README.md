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
#   GOOGLE_MAPS_API_KEY=op://<vault>/<item>/<field>   plan_trip's Routes API (required)
#   DELAY_SNAPSHOT_PATH=gs://transit-agent-snapshot-26/volume/delay_snapshot.json
#   (downloaded at startup with Application Default Credentials: run
#   `gcloud auth application-default login` once; a local path also works, the
#   default is data/delay_snapshot.json)
#   optional: SCOPE_THRESHOLD, ROUTER_TIMEOUT_S, ROUTER_MODEL;
#   LLM_FREE_MODEL with EXPLABS_API_KEY for an Experiential tier ahead of SiliconFlow
#   tracing (optional, both or neither): LANGFUSE_PUBLIC_KEY, LANGFUSE_SECRET_KEY;
#   LANGFUSE_BASE_URL (default the US region), TRACE_ENVIRONMENT (default local)
# `op run` resolves them for this process only (Touch ID); --app-dir src is needed because
# macOS hides the editable-install .pth under ~/Documents and Python 3.12.2+ skips it.
op run --env-file .env -- uv run uvicorn --app-dir src agent_service.app:create_app --factory --port 8000
curl -N localhost:8000/api/chat -H 'content-type: application/json' \
  -d '{"message": "99 路工作日下午一般晚多少？"}'
```

`POST /api/chat` streams typed server-sent events: `meta`, `router`, `provider`,
`delta`..., `usage`, then `error` on failure, and always `done` last
(`src/agent_service/app.py`).

## Tracing

With the two Langfuse keys set, every request leaves one trace, exported with
OpenTelemetry over OTLP (`src/agent_service/telemetry.py`; the code uses the
OTel API only, Langfuse is the exporter's endpoint). A trace is a tree:

```
chat (agent)                 user message, final answer, end reason, request id
├─ router (generation)       Gemini Decisions request and answer, input tokens
├─ llm turn 1 (generation)   full messages sent, tools offered, output, tokens, model
├─ tool plan_trip (tool)     arguments, status, the model's view, the cards
│  ├─ google routes          status, route count, place resolution, retries
│  └─ snapshot lookup        each leg's match against the snapshot, data date
└─ llm turn 2 (generation)
```

Never in a span: the Routes response body, route geometry or any header (Google's
terms limit storing its content; the keys travel in headers), tested in
`tests/test_telemetry.py`. Traces are business data held by a third party; the
Langfuse project keeps them 30 days. Find a request by `transit.request_id`, the
id in the log line and the debug drawer. Eval runs are traced as environment
`eval`, and each result row has its request id.

To query traces from a script, use `GET /api/public/v2/observations` with
`fields=core,basic,usage,io,metadata,model` (input, output, tokens and the
`transit.*` attributes come only with those fields); the v1 `traces` and
`observations` endpoints answer 410 since Langfuse Cloud retired them on
2026-11-16. Costs need the model's prices in the Langfuse project settings:
Gemini's are built in, the SiliconFlow model's are not.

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

## Trip planning and the agent loop

`plan_trip` answers "how do I get from A to B" with Google's transit routes and
Gold's delay history (design: `docs/agent/plan-trip-contract.md`, outside Git).

- `agent_loop.py`: the model chooses whether and how to call tools; code decides
  when it stops. A turn without tool calls ends the answer; after 4 turns with
  tools, a last turn runs without them, so the loop always ends.
- `tools.py`: arguments are validated before anything runs; bad ones go back to
  the model as `invalid_arguments` (with the current local time when the time is
  wrong) and do not spend the budget. `plan_trip` may reach Google 3 times per
  message. Every outcome, failures included, returns to the model as JSON that
  says what happened; no exception escapes into the loop.
- `routes_client.py`: one retry, only on 5xx or a failed connection; the reason
  keeps Google's short status code, never the body.
- The stream gains `tool` events (`start`, then `end` with status and time); the
  chat panel shows "Finding routes…" while one runs.
- After a `plan_trip` with routes, a `map` event carries each route's number and
  step polylines to the page, which draws them on the map panel. The geometry is
  excluded from the model's copy of the result (it costs tokens and adds nothing
  the model can use); the number is assigned in code, so the answer and the map
  agree.
- Every number comes from `route_delay_summary` itself, exported per route, day
  type and hour (`delay_snapshot.py`); the service re-implements no measurement
  rule, route matching or calendar. Each leg's delay has a status (`ok`,
  `insufficient`, `unmatched`, `error`); numbers only with `ok`, never 0 in place
  of "no data".
- A missing or malformed snapshot, or a missing Maps key, stops startup. The
  snapshot is read once at startup, from GCS where the slice job writes it; a
  newer one reaches the service on its next start. `/healthz` reports its
  `data_as_of` and generation time.

Intentionally not protected: delays are measured at a vehicle's next stop, not at
the transfer stop; the connecting vehicle's own lateness is ignored, so transfer
risk errs on the cautious side; the local date stands in for the service date
after midnight; a leg is judged by the one-hour window it falls in.

### Time zone

Local hours are computed with the `tzdata` package pinned in `pyproject.toml`,
not the operating system's zone files, which an image may carry out of date. Gold's
`observation_hour` comes from Databricks' own rules (`convert_timezone`), so after
any change to Vancouver's rules check that both sides agree, for example that
`convert_timezone('UTC', 'America/Vancouver', timestamp'2026-12-01 16:00:00')` is
09:00 in Databricks as it is here.
