"""Do answers open with Yes/No/Maybe/Probably only when the question asks for one?

Asks a fixed mix of fact questions (no verdict wanted) and decision
questions (verdict wanted) through the real pipeline and reports how each
answer opens. Makes real model calls (about 2 per question, ~$0.03 a run).

    python evals/verdict_check.py LABEL     (from the repo root)
"""
import json, re, sys, time
sys.path.insert(0, ".")
from answers import main
VERD = re.compile(r"^\s*(Yes|No|Probably not|Probably|Maybe|Likely|Unlikely)\b", re.I)
CASES = [
    # (question, should it open with Yes/No/Maybe/Probably?)
    ("We're planning a small-business workshop in downtown Silver Spring. What venues are nearby and who lives around there?", False),
    ("What venues are in Fenton Village and who lives there?", False),
    ("How many cafes are in Fenton Village compared with the rest of Silver Spring?", False),
    ("Who lives in Long Branch?", False),
    ("How many grocery stores are in Long Branch per resident?", False),
    ("What kinds of businesses are in Ellsworth?", False),
    ("Should I open a bookstore in Fenton Village?", True),
    ("Is Fenton Village a good place for a coffee shop?", True),
    ("Would a gym do well in Downtown Silver Spring?", True),
]
label = sys.argv[1]
out = []
for q, want in CASES:
    t = time.perf_counter()
    r = main._answer(main.Question(question=q))
    a = (r.get("summary") or r.get("answer") or "").strip()
    m = VERD.match(a)
    ok = bool(m) == want
    out.append({"q": q, "want_verdict": want, "opens": m.group(1) if m else None, "ok": ok, "s": round(time.perf_counter() - t, 1), "a": a})
    print(("OK " if ok else "BAD"), f"{out[-1]['s']:5.1f}s", "want" if want else "none", "|", (m.group(1) if m else "-"), "|", q[:60], "->", a[:90])
print(sum(o["ok"] for o in out), "/", len(out))
json.dump(out, open(f"evals/runs/verdicts-{label}.json", "w"), indent=2)
