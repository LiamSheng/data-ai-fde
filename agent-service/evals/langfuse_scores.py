"""The answer eval's check results, written to Langfuse as scores [2026-12-07].

Why: the checks used to live only in results/*.jsonl, apart from the traces. As
scores on each eval trace, Langfuse can filter the runs that failed a check and
open the trace beside it: what the model was sent, what it wrote, which step went
wrong. This is the first step of "experience accumulation": find failures in the
traces, then turn them into eval cases (not prompt rules).

One BOOLEAN score per check, named eval.<check> (1 = pass, 0 = fail, the problems
in the comment), plus eval.passed for the whole run. Metadata carries the case,
the run number, the commit and the prompt hash, so a score can be read without
the jsonl file.

Scores go to Langfuse's REST API, not OTLP: OpenTelemetry has no notion of a
score. This is the only Langfuse-specific call outside telemetry.py, and it is in
the eval, not the service. A failed post is reported and skipped; it never stops
or changes the eval's own result (the jsonl file and the printed counts).
"""

import asyncio
import uuid

import httpx

PREFIX = "eval."
ENVIRONMENT = "eval"
MAX_COMMENT_CHARS = 1000
CONCURRENCY = 8


def bodies(
    trace_id: str,
    graded: dict[str, list[str]],
    *,
    case_id: str,
    run: int,
    version: dict,
    prompt_sha256: str | None,
) -> list[dict]:
    """The score bodies for one graded run."""
    metadata = {
        "case": case_id,
        "run": run,
        "commit": version.get("commit"),
        "dirty": version.get("dirty"),
        "system_prompt_sha256": prompt_sha256,
    }
    failed = sorted(check for check, problems in graded.items() if problems)
    results = {check: problems for check, problems in graded.items()}
    results["passed"] = [f"failed: {', '.join(failed)}"] if failed else []
    out = []
    for check, problems in results.items():
        name = PREFIX + check
        comment = "; ".join(problems)
        if len(comment) > MAX_COMMENT_CHARS:
            comment = comment[:MAX_COMMENT_CHARS] + "... [cut]"
        out.append(
            {
                # Same trace and name -> same id: posting again updates, not duplicates.
                "id": str(uuid.uuid5(uuid.NAMESPACE_URL, f"langfuse-trace/{trace_id}/{name}")),
                "traceId": trace_id,
                "name": name,
                "value": 0.0 if problems else 1.0,
                "dataType": "BOOLEAN",
                "comment": comment or None,
                "environment": ENVIRONMENT,
                "metadata": metadata,
            }
        )
    return out


async def post(
    client: httpx.AsyncClient,
    base_url: str,
    public_key: str,
    secret_key: str,
    scores: list[dict],
) -> list[str]:
    """Posts each score; returns one line per score that did not go through."""
    url = f"{base_url.rstrip('/')}/api/public/scores"
    auth = httpx.BasicAuth(public_key, secret_key)
    gate = asyncio.Semaphore(CONCURRENCY)

    async def one(score: dict) -> str | None:
        async with gate:
            try:
                response = await client.post(url, json=score, auth=auth, timeout=30)
            except httpx.HTTPError as error:
                return f"{score['name']} on {score['traceId']}: {type(error).__name__}"
        if response.status_code >= 400:
            return f"{score['name']} on {score['traceId']}: HTTP {response.status_code}"
        return None

    outcomes = await asyncio.gather(*(one(score) for score in scores))
    return [line for line in outcomes if line]
