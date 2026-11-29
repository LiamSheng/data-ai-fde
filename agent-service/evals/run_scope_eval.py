"""Run the Clef scope router over scope_cases.yaml and report [2026-11-27].

    cd agent-service && uv run python evals/run_scope_eval.py [--limit N]

Calls POST /v1/systemone with the service's router model: ROUTER_MODEL, else
DEFAULT_ROUTER_MODEL from agent_service.config [2026-11-29], so the eval and the
service cannot drift apart (M2). Each row records the model and the reported
cost; try `--limit 3` first to see the price per call. Paced under 10 RPM.
Every answer is written to results/<UTC time>.jsonl (git-ignored)
so thresholds can be re-chosen offline without calling the API again.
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
from agent_service.config import DEFAULT_ROUTER_MODEL, EXPERIENTIAL_BASE_URL  # noqa: E402

URL = f"{EXPERIENTIAL_BASE_URL}/systemone"
MODEL = os.environ.get("ROUTER_MODEL", DEFAULT_ROUTER_MODEL)
SECONDS_PER_CALL = 60 / 9  # stay under 10 RPM, with margin for retries


def decide(request, message):
    body = {**request, "model": MODEL, "state": {"message": message}}
    for attempt in range(4):
        started = time.monotonic()
        call = urllib.request.Request(
            URL,
            data=json.dumps(body).encode(),
            headers={
                "Authorization": f"Bearer {os.environ['EXPLABS_API_KEY']}",
                "Content-Type": "application/json",
            },
        )
        try:
            with urllib.request.urlopen(call, timeout=60) as response:
                answer = json.loads(response.read())
            return answer, time.monotonic() - started
        except urllib.error.HTTPError as error:
            text = error.read().decode()
            # Retry only the rate limit; any other error (403 model_not_granted, 400 schema)
            # is a configuration problem and must stop the run, not be skipped.
            if error.code != 429 or "insufficient" in text:
                raise SystemExit(f"HTTP {error.code}: {text[:500]}") from None
            time.sleep(15 * (attempt + 1))
    raise SystemExit("Still rate limited after 4 attempts")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--limit", type=int, help="first N cases only (smoke test)")
    args = parser.parse_args()

    request = json.loads((HERE.parent / "src/agent_service/scope_question.json").read_text())
    in_scope = request["_in_scope"]
    request = {k: v for k, v in request.items() if not k.startswith("_")}
    cases = yaml.safe_load((HERE / "scope_cases.yaml").read_text())["cases"][: args.limit]
    out_dir = HERE / "results"
    out_dir.mkdir(exist_ok=True)
    out = out_dir / (datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ") + ".jsonl")

    rows = []
    with out.open("w") as sink:
        for n, case in enumerate(cases, 1):
            tick = time.monotonic()
            answer, latency = decide(request, case["text"])
            intent = answer["answers"]["intent"]
            row = {
                **case,
                "model": MODEL,
                "choice": intent["choice"],
                "confidence": intent["confidence"],
                "p_in_scope": sum(intent["probabilities"][o] for o in in_scope),
                "probabilities": intent["probabilities"],
                "latency_s": round(latency, 3),
                "input_tokens": answer["usage"]["input_tokens"],
                "cost": answer["usage"].get("cost"),
            }
            rows.append(row)
            sink.write(json.dumps(row, ensure_ascii=False) + "\n")
            print(
                f"{n:>3}/{len(cases)} {row['p_in_scope']:.2f}"
                f" {row['choice']:<20} {case['text'][:50]}"
            )
            time.sleep(max(0, SECONDS_PER_CALL - (time.monotonic() - tick)))

    report(rows, out)


def report(rows, out):
    print(f"\nResults: {out}")
    costs = [r["cost"] for r in rows if r["cost"] is not None]
    print(f"Model: {MODEL}; reported cost: {sum(costs) if costs else 'not reported'}")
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
    tokens = sum(r["input_tokens"] for r in rows)
    cost = sum(r["cost"] or 0 for r in rows)
    print(
        f"\nLatency p50 {statistics.median(latencies):.2f}s  p95 {p95:.2f}s;"
        f" input tokens {tokens}; cost {cost}"
    )


if __name__ == "__main__":
    main()
