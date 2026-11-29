"""Time every stage of real answers, in process, to find slow questions.

    .venv/bin/python -m evals.latency --label before --repeat 2 --workers 4

Runs the questions in evals/questions.json, speed_questions.json and
latency_questions.json through the real pipeline (real model calls, no
cache) and records, per question: total seconds, when the data preview was
ready, and every model call (step, seconds, input/output tokens). Writes
evals/runs/latency-<label>.json. Costs real model calls.
"""
import argparse
import json
import statistics
import contextvars
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from answers import main

EVALS = Path(__file__).resolve().parent
_calls = contextvars.ContextVar('latency_calls', default=None)


def questions():
    items = []
    for name in ("questions.json", "speed_questions.json", "latency_questions.json"):
        for item in json.loads((EVALS / name).read_text()):
            items.append({"id": item["id"], "kind": item.get("kind") or item.get("category")
                          or item.get("audience"), "question": item["question"]})
    return items


def _instrument():
    main._ask_claude("hi", max_tokens=16) if main.client is None else None
    create = main.client.messages.create

    def timed(*args, **kwargs):
        start = time.perf_counter()
        resp = create(*args, **kwargs)
        state = _calls.get()
        if state is not None:
            calls, started = state
            usage = getattr(resp, "usage", None)
            calls.append({"done": round(time.perf_counter() - started, 2),
                "at": round(start - started, 2),
                "seconds": round(time.perf_counter() - start, 2),
                "max_tokens": kwargs.get("max_tokens"),
                "input": getattr(usage, "input_tokens", None),
                "cache_read": getattr(usage, "cache_read_input_tokens", None),
                "output": getattr(usage, "output_tokens", None),
            })
        return resp
    main.client.messages.create = timed


def ask(item):
    calls, started = [], time.perf_counter()
    _calls.set((calls, started))
    events = []
    token = main.progress_listener.set(
        lambda e: events.append((round(time.perf_counter() - started, 2), e.get("stage"))))
    try:
        result = main._answer_question(main.Question(question=item["question"]))
        error = None
    except Exception as exc:
        result, error = {}, f"{type(exc).__name__}: {exc}"
    finally:
        main.progress_listener.reset(token)
    total = round(time.perf_counter() - started, 2)
    preview = next((at for at, stage in events if stage == "answer"), None)
    return {**item, "total": total, "preview": preview, "stages": events, "calls": calls,
            "error": error, "status": result.get("status") if isinstance(result, dict) else None,
            "summary": result.get("summary") if isinstance(result, dict) else None,
            "next_step": result.get("next_step") if isinstance(result, dict) else None,
            "sql": result.get("sql") if isinstance(result, dict) else None,
            "evidence": [{"label": e.get("label"), "rows": e.get("rows", [])[:30]}
                         for e in (result.get("evidence") or [])] if isinstance(result, dict) else [],
            "rows": (result.get("rows") or [])[:30] if isinstance(result, dict) else []}


def report(results):
    totals = sorted(r["total"] for r in results)
    def pct(p):
        return totals[min(len(totals) - 1, int(p * len(totals)))]
    print(f"n={len(totals)} median={statistics.median(totals):.1f}s p90={pct(0.9):.1f}s "
          f"max={totals[-1]:.1f}s over20={sum(t > 20 for t in totals)}")
    for r in sorted(results, key=lambda r: -r["total"])[:15]:
        calls = " | ".join(f"{c['seconds']}s/{c['output']}t" for c in r["calls"])
        print(f"{r['total']:5.1f}s  {r['id']:<22} {calls}  {[s for _, s in r['stages']]}")


def main_cli():
    parser = argparse.ArgumentParser()
    parser.add_argument("--label", required=True)
    parser.add_argument("--repeat", type=int, default=1)
    parser.add_argument("--workers", type=int, default=4)
    parser.add_argument("--only", nargs="*")
    args = parser.parse_args()
    _instrument()
    items = [q for q in questions() if not args.only or q["id"] in args.only] * args.repeat
    with ThreadPoolExecutor(args.workers) as pool:
        results = list(pool.map(ask, items))
    out = EVALS / "runs" / f"latency-{args.label}.json"
    out.parent.mkdir(exist_ok=True)
    out.write_text(json.dumps({"model": main.MODEL, "results": results}, indent=1, default=str))
    report(results)
    print(out)


if __name__ == "__main__":
    main_cli()
