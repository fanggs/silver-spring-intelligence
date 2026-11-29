"""Blind A/B quality check with no API calls: the judge is a Claude Code subagent.

1. Make the pairs (free, no model calls):

    python -m evals.blind_pairs make evals/runs/latency-before.json evals/runs/latency-after.json --name mycheck

   Writes evals/runs/blind-mycheck/pairs.md (each question's two answers,
   shuffled, labelled only A and B) and key.json (which file each label is).

2. Ask a Claude Code subagent to read pairs.md and write scores.json next to
   it, in the format pairs.md describes. It never sees key.json.

3. Unblind:

    python -m evals.blind_pairs score --name mycheck
"""
import argparse
import json
import random
import re
import statistics
from collections import defaultdict
from pathlib import Path

RUNS = Path(__file__).resolve().parent / "runs"
DIMENSIONS = ("direct", "insight", "honest", "query")
DECISION_KINDS = {"Taking action", "decision-where", "decision-one-area", "decision-public", "compare-areas"}

INSTRUCTIONS = """# Blind answer review

You are grading answers from CivicLens, a civic data tool for Silver Spring,
Maryland. The audience is specialists: small-business owners, county staff,
researchers. Every number in an answer comes from the database queries shown.

Each pair below is one question answered by two versions of the tool, in a
random order and labelled only A and B. Judge each response on its own
merits; do not guess which version is which.

Score each response 1-5 on:
- direct: answers the actual question first
- insight: useful, decision-relevant evidence with context
- honest: states limits, no filler or unsupported claims
- query: the queries measure the right thing for the right area

Write `scores.json` in this folder:
{"p01": {"A": {"direct": n, "insight": n, "honest": n, "query": n},
         "B": {"direct": n, "insight": n, "honest": n, "query": n}}, ...}
covering every pair, and nothing else.
"""


def _runs(path):
    seen, out = defaultdict(int), {}
    for result in json.loads(Path(path).read_text())["results"]:
        out[(result["id"], seen[result["id"]])] = result
        seen[result["id"]] += 1
    return out


def _show(result):
    sql = result.get("sql") or ""
    if "WITH listing AS" in sql:      # code-built supply count: say what code does around the filter
        listing = sql.split("FROM (", 1)[-1].split(") WHERE geoid IS NOT NULL")[0]
        areas = sorted(set(re.findall(r"SELECT '([^']+)' AS area", sql)))
        sql = ("[Listings selected by: " + listing.strip() + "] Code then counts these listings per area"
               + (f" ({', '.join(areas)} and each Census area of the asked-about area)" if areas else
                  " (every Silver Spring Census area and Silver Spring overall)")
               + ", with residents from tract_data for the same tracts and a rate per 1,000 residents"
               " (per 10,000 when a rate would round to 0), plus the listing names.")
    sql = re.sub(r"\s+", " ", sql)[:1500] or "(none)"
    evidence = "; ".join(e["label"] for e in result.get("evidence") or []) or "(none)"
    rows = json.dumps((result.get("rows") or [])[:10], default=str)[:2000]
    return (f"**Answer:** {result.get('summary') or '(no answer)'}\n\n"
            f"**Next step:** {result.get('next_step') or '(none)'}\n\n"
            f"**Main query:** `{sql}`\n\n**Evidence tables:** {evidence}\n\n**First rows:** `{rows}`\n")


def make(first, second, name, seed=17):
    a_runs, b_runs = _runs(first), _runs(second)
    keys = [k for k in a_runs if k in b_runs]
    rng = random.Random(seed)
    folder = RUNS / f"blind-{name}"
    folder.mkdir(parents=True, exist_ok=True)
    lines, key = [INSTRUCTIONS], {"files": [str(first), str(second)], "pairs": {}}
    for index, k in enumerate(keys, 1):
        pair = f"p{index:02d}"
        order = [0, 1]
        rng.shuffle(order)
        key["pairs"][pair] = {"id": k[0], "repeat": k[1], "kind": a_runs[k].get("kind"),
                              "A": order[0], "B": order[1]}
        results = (a_runs[k], b_runs[k])
        lines.append(f"\n---\n\n## {pair}\n\n**Question:** {a_runs[k]['question']}\n")
        for label in "AB":
            lines.append(f"\n### Response {label}\n\n{_show(results[key['pairs'][pair][label]])}")
    (folder / "pairs.md").write_text("\n".join(lines))
    (folder / "key.json").write_text(json.dumps(key, indent=1))
    print(f"{len(keys)} pairs -> {folder / 'pairs.md'}")


def score(name):
    folder = RUNS / f"blind-{name}"
    key = json.loads((folder / "key.json").read_text())
    scores = json.loads((folder / "scores.json").read_text())
    names = [Path(f).stem.replace("latency-", "") for f in key["files"]]

    def averages(pairs):
        out = []
        for side in (0, 1):
            per = {d: [] for d in DIMENSIONS}
            for pair in pairs:
                label = "A" if key["pairs"][pair]["A"] == side else "B"
                for d in DIMENSIONS:
                    per[d].append(scores[pair][label][d])
            out.append({d: round(statistics.mean(v), 2) for d, v in per.items()})
        return out

    pairs = [p for p in key["pairs"] if p in scores]
    decision = [p for p in pairs if key["pairs"][p]["kind"] in DECISION_KINDS]
    for title, subset in (("all", pairs), ("decision/compare only", decision)):
        if not subset:
            continue
        print(f"{title} (n={len(subset)})")
        for run, avg in zip(names, averages(subset)):
            print(f"  {run:<16} {avg}")
    missing = set(key["pairs"]) - set(scores)
    if missing:
        print("not scored:", sorted(missing))


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="command", required=True)
    m = sub.add_parser("make")
    m.add_argument("first")
    m.add_argument("second")
    m.add_argument("--name", required=True)
    s = sub.add_parser("score")
    s.add_argument("--name", required=True)
    args = parser.parse_args()
    make(args.first, args.second, args.name) if args.command == "make" else score(args.name)
