"""Run the follow-up chains in follow_up_questions.json through the real pipeline.

Each later question is sent with the earlier turns as context, the way the
page sends them (the stand-alone question each was answered as, its SQL and
its answer, whose numbers the API removes).
Checks the restated question against the chain's expect/forbid words.
Makes real model calls: about 2 per question.

    python -m evals.follow_ups [--only f01-place-swap ...] [--label NAME]
"""
import argparse
import json
import time
from pathlib import Path

from answers import main

HERE = Path(__file__).parent


def run(chains):
    out = []
    for chain in chains:
        context = []
        for turn in chain["turns"]:
            q = main.Question(question=turn["question"], context=[main.Turn(**t) for t in context] or None)
            started = time.perf_counter()
            result = main._answer(q)
            seconds = round(time.perf_counter() - started, 1)
            asked = result.get("asked") or turn["question"]
            lower = asked.lower()
            missing = [group for group in turn.get("expect", []) if not any(w.lower() in lower for w in group)]
            carried = [w for w in turn.get("forbid", []) if w.lower() in lower]
            answered = "coverage" not in result
            ok = answered and not missing and not carried
            answer = (result.get("summary") or result.get("answer") or "").strip()
            out.append({"chain": chain["id"], "question": turn["question"], "asked": asked,
                        "follow_up": bool(context), "ok": ok, "answered": answered,
                        "missing": missing, "carried": carried, "seconds": seconds,
                        "answer": answer})
            print(f"{'OK ' if ok else 'BAD'} {chain['id']:22} {seconds:5.1f}s  {turn['question']!r} -> {asked!r}")
            if not ok:
                print(f"      missing={missing} carried={carried} answered={answered}")
            print(f"      {answer[:160]}")
            context.append({"question": asked, "sql": result.get("sql"), "answer": answer})
    return out


def main_cli():
    parser = argparse.ArgumentParser()
    parser.add_argument("--only", nargs="*")
    parser.add_argument("--label", default="follow-ups")
    args = parser.parse_args()
    chains = json.loads((HERE / "follow_up_questions.json").read_text())["chains"]
    if args.only:
        chains = [c for c in chains if c["id"] in args.only]
    results = run(chains)
    follow = [r for r in results if r["follow_up"]]
    summary = {"follow_ups": len(follow), "ok": sum(r["ok"] for r in follow),
               "mean_seconds_follow_up": round(sum(r["seconds"] for r in follow) / max(1, len(follow)), 1)}
    print(summary)
    runs = HERE / "runs"
    runs.mkdir(exist_ok=True)
    (runs / f"{args.label}.json").write_text(json.dumps({"summary": summary, "results": results}, indent=2))


if __name__ == "__main__":
    main_cli()
