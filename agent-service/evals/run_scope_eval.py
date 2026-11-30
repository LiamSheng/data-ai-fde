"""Run the scope router's question over scope_cases.yaml and report [2026-11-29].

    cd agent-service && uv run python evals/run_scope_eval.py [--limit N]

Calls Google's Decisions API (POST /v1beta/decisions, GEMINI_API_KEY) with the
service's model (ROUTER_MODEL, else DEFAULT_ROUTER_MODEL) and a request built by
router.request_body, so the eval sends exactly what the service sends (M2). The
HTTP call itself is the eval's own: it waits longer and retries 429s, because a
run should finish, while the service fails fast.

Each row records the model and the input tokens; the report estimates the cost
at $0.10 per 1M input tokens (no output tokens). Paced at 100 requests a minute,
half the free tier's 200. Every answer is written to results/<UTC time>.jsonl
(git-ignored) as it arrives, so thresholds can be re-chosen offline.
"""

import argparse
import json
import os
import statistics
import sys
import time
import urllib.error
import urllib.request
from datetime import UTC, datetime
from pathlib import Path

import yaml

HERE = Path(__file__).parent
# Import the service's settings without relying on the editable install, whose
# .pth macOS hides under ~/Documents (README).
sys.path.insert(0, str(HERE.parent / "src"))
from agent_service.config import DEFAULT_ROUTER_MODEL, GEMINI_BASE_URL  # noqa: E402
from agent_service.router import ScopeQuestion, request_body  # noqa: E402

URL = f"{GEMINI_BASE_URL}/decisions"
MODEL = os.environ.get("ROUTER_MODEL", DEFAULT_ROUTER_MODEL)
SECONDS_PER_CALL = 60 / 100
USD_PER_INPUT_TOKEN = 0.10 / 1_000_000


def decide(question, message):
    body = request_body(question, MODEL, message)
    for attempt in range(4):
        started = time.monotonic()
        call = urllib.request.Request(
            URL,
            data=json.dumps(body).encode(),
            headers={
                "x-goog-api-key": os.environ["GEMINI_API_KEY"],
                "Content-Type": "application/json",
            },
        )
        try:
            with urllib.request.urlopen(call, timeout=60) as response:
                answer = json.loads(response.read())
            return answer, time.monotonic() - started
        except urllib.error.HTTPError as error:
            text = error.read().decode()
            # Retry only the rate limit; any other error (400 schema or quota rule, 403 key)
            # must stop the run, not be skipped.
            if error.code != 429 or "insufficient" in text:
                raise SystemExit(f"HTTP {error.code}: {text[:500]}") from None
            time.sleep(15 * (attempt + 1))
    raise SystemExit("Still rate limited after 4 attempts")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--limit", type=int, help="first N cases only (smoke test)")
    args = parser.parse_args()

    question = ScopeQuestion.load()
    cases = yaml.safe_load((HERE / "scope_cases.yaml").read_text())["cases"][: args.limit]
    out_dir = HERE / "results"
    out_dir.mkdir(exist_ok=True)
    out = out_dir / (datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ") + ".jsonl")

    rows = []
    sink = None  # opened on the first answer, so a failed run leaves no empty file
    try:
        for n, case in enumerate(cases, 1):
            tick = time.monotonic()
            answer, latency = decide(question, case["text"])
            intent = answer["answers"]["intent"]
            row = {
                **case,
                "model": MODEL,
                "choice": intent["choice"],
                "confidence": intent["confidence"],
                "p_in_scope": sum(intent["probabilities"][o] for o in question.in_scope),
                "probabilities": intent["probabilities"],
                "latency_s": round(latency, 3),
                "input_tokens": answer.get("usage", {}).get("total_input_tokens"),
            }
            rows.append(row)
            sink = sink or out.open("w")
            sink.write(json.dumps(row, ensure_ascii=False) + "\n")
            print(
                f"{n:>3}/{len(cases)} {row['p_in_scope']:.2f}"
                f" {row['choice']:<20} {case['text'][:50]}"
            )
            time.sleep(max(0, SECONDS_PER_CALL - (time.monotonic() - tick)))
    finally:
        if sink:
            sink.close()

    report(rows, out)


def report(rows, out):
    print(f"\nResults: {out}")
    print(f"Model: {MODEL}")
    matched = sum(r["choice"] == r["option"] for r in rows)
    print(f"Option accuracy: {matched}/{len(rows)}")
    print("\nScope accuracy by threshold (in_scope when p_in_scope >= t):")
    for t in (0.2, 0.3, 0.4, 0.5, 0.6, 0.7):
        rejected = sum(r["expected"] == "in_scope" and r["p_in_scope"] < t for r in rows)
        accepted = sum(r["expected"] == "out_of_scope" and r["p_in_scope"] >= t for r in rows)
        correct = len(rows) - rejected - accepted
        print(
            f"  t={t:.1f}  {correct}/{len(rows)}"
            f"  wrongly rejected {rejected}  wrongly accepted {accepted}"
        )
    print("\nOption errors and borderline cases (0.3 <= p_in_scope <= 0.7):")
    for r in rows:
        if r["choice"] != r["option"] or 0.3 <= r["p_in_scope"] <= 0.7:
            print(
                f"  p={r['p_in_scope']:.2f} conf={r['confidence']:.2f}"
                f" expected={r['option']:<20} got={r['choice']:<20} {r['text']}"
            )
    latencies = sorted(r["latency_s"] for r in rows)
    p95 = latencies[int(0.95 * (len(latencies) - 1))]
    counted = [r["input_tokens"] for r in rows if r["input_tokens"] is not None]
    tokens = sum(counted)
    print(
        f"\nLatency p50 {statistics.median(latencies):.2f}s  p95 {p95:.2f}s;"
        f" input tokens {tokens} ({len(counted)}/{len(rows)} rows reported usage);"
        f" estimated cost ${tokens * USD_PER_INPUT_TOKEN:.5f} (free tier: $0)"
    )


if __name__ == "__main__":
    main()
