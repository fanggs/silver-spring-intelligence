"""Which differences between Census estimates are real, by the Census method.

ACS estimates for small areas carry wide 90% margins of error. A ranking
that names one area "highest" at 10.0% when the next is 9.9% claims more
than the data can show. When returned rows carry each estimate's margin of
error, code works out the margin of each derived rate (Census Bureau
formula for a proportion) and tests each difference (two estimates differ
at the 90% level when the gap is larger than the root of the sum of their
squared margins). The answer step is then told which areas are
statistically tied, in words; it never sees a computed margin as a number
to repeat.

The model often leaves margin-of-error columns out of its query, or names
them so they cannot be paired. attach_margins() looks each returned
estimate up in the Census tables by (geoid, value), so the check does not
depend on the model's column choices. Everything else here is pure, and
nothing here matches question text.
"""
import math
import re

_MOE_SUFFIXES = ("_margin_of_error", "_moe")
_RATE_WORDS = re.compile(r"(pct|percent|rate|share|per_\d+)", re.I)
_LABEL_KEYS = ("area", "area_name", "name", "place", "geography_name", "tract_name", "label")


def _number(value):
    return value if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def estimate_pairs(row):
    """{estimate column: its margin-of-error column} found in one row."""
    pairs = {}
    for key in row:
        lower = key.lower()
        suffix = next((s for s in _MOE_SUFFIXES if lower.endswith(s)), None)
        if not suffix:
            continue
        base = key[: -len(suffix)]
        for candidate in (base, base + "_count", base + "_estimate"):
            if candidate in row and candidate != key:
                pairs[candidate] = key
                break
    if "estimate" in row and "margin_of_error" in row:
        pairs["estimate"] = "margin_of_error"
    return pairs


def proportion_moe(num, num_moe, den, den_moe):
    """90% margin of a ratio num/den (Census Bureau formula for a proportion)."""
    if not den:
        return None
    p = num / den
    under = num_moe ** 2 - (p ** 2) * (den_moe ** 2)
    if under < 0:  # the Bureau's fallback: the ratio formula
        under = num_moe ** 2 + (p ** 2) * (den_moe ** 2)
    return math.sqrt(under) / den


def _rate_column(rows, pairs):
    """(rate column, scale, numerator, denominator) where every row's rate is
    scale * numerator / denominator, or None."""
    first = rows[0]
    rates = [k for k in first if _RATE_WORDS.search(k) and k not in pairs and k not in pairs.values()
             and all(_number(r.get(k)) is not None for r in rows)]
    estimates = list(pairs)
    for rate in rates:
        for num in estimates:
            for den in estimates:
                if num == den:
                    continue
                for scale in (100.0, 1.0, 1000.0, 10000.0):
                    ok = True
                    for r in rows:
                        n, d, v = _number(r.get(num)), _number(r.get(den)), _number(r.get(rate))
                        if n is None or d is None or not d or v is None or abs(scale * n / d - v) > 0.051 * max(1, scale / 100):
                            ok = False
                            break
                    if ok:
                        return rate, scale, num, den
    return None


def measured(rows):
    """[(row index, value, moe)] for the rows' one comparable measure, plus its
    column name, or ([], None) when the rows do not carry margins of error."""
    rows = [r for r in rows if isinstance(r, dict)]
    if len(rows) < 2:
        return [], None
    pairs = estimate_pairs(rows[0])
    if not pairs:
        return [], None
    found = _rate_column(rows, pairs)
    out = []
    if found:
        rate, scale, num, den = found
        for i, r in enumerate(rows):
            n_moe, d_moe = _number(r.get(pairs[num])), _number(r.get(pairs[den]))
            if n_moe is None or d_moe is None:
                return [], None
            moe = proportion_moe(r[num], n_moe, r[den], d_moe)
            if moe is None:
                return [], None
            out.append((i, float(r[rate]), scale * moe))
        return out, rate
    # No derived rate: compare the estimate itself when exactly one has a margin.
    if len(pairs) != 1:
        return [], None
    (column, moe_column), = pairs.items()
    for i, r in enumerate(rows):
        value, moe = _number(r.get(column)), _number(r.get(moe_column))
        if value is None or moe is None:
            return [], None
        out.append((i, float(value), float(moe)))
    return out, column


_WIDE_TABLES = ("tract_data", "place_data")


def _lookup_columns(rows):
    """Numeric columns that could be Census estimates (not rates, not margins)."""
    first = rows[0]
    out = []
    for key in first:
        lower = key.lower()
        if lower == "geoid" or _RATE_WORDS.search(key) or any(lower.endswith(s) for s in _MOE_SUFFIXES):
            continue
        if all(_number(r.get(key)) is not None for r in rows):
            out.append(key)
    return out


def _candidates(con, geoids, values):
    """{(geoid, value): {source: moe}} from every Census table with margins."""
    found = {}
    marks = ",".join("?" * len(geoids))
    vmarks = ",".join("?" * len(values))
    for table, cols in (("acs_measures", "geography_type || '|' || acs_vintage || '|' || measure"),
                        ("demographic_estimates", "geography_type || '|' || acs_vintage || '|' || measure")):
        sql = (f"SELECT geoid, estimate, margin_of_error, '{table}|' || {cols} FROM {table} "
               f"WHERE geoid IN ({marks}) AND estimate IN ({vmarks}) AND margin_of_error IS NOT NULL")
        for geoid, est, moe, source in con.execute(sql, [*geoids, *values]):
            found.setdefault((geoid, float(est)), {})[source] = float(moe)
    for table in _WIDE_TABLES:
        names = [r[1] for r in con.execute(f"PRAGMA table_info({table})")]
        pairs = []
        for name in names:
            if name.endswith("_margin_of_error"):
                base = name[: -len("_margin_of_error")]
                if base + "_count" in names:
                    pairs.append((base + "_count", name))
        if not pairs:
            continue
        select = ", ".join(f"{a}, {b}" for a, b in pairs)
        for row in con.execute(f"SELECT geoid, {select} FROM {table} WHERE geoid IN ({marks})", geoids):
            for k, (a, _) in enumerate(pairs):
                est, moe = row[1 + 2 * k], row[2 + 2 * k]
                if est is not None and moe is not None:
                    found.setdefault((row[0], float(est)), {})[f"{table}|{a}"] = float(moe)
    return found


def attach_margins(rows, con):
    """Copies of rows with a margin of error added for each column the Census
    tables confirm, matched by geoid and value. A column counts only when
    one source (same table, geography, vintage and measure) holds every
    row's value, so a coincidental match cannot pair a column. Margins the
    model returned for those columns are replaced by the database's.
    Rows are returned unchanged when nothing can be confirmed."""
    rows = [r for r in rows if isinstance(r, dict)]
    if len(rows) < 2 or not all(isinstance(r.get("geoid"), str) for r in rows):
        return rows
    columns = _lookup_columns(rows)
    if not columns:
        return rows
    geoids = sorted({r["geoid"] for r in rows})
    values = sorted({float(r[c]) for r in rows for c in columns})
    found = _candidates(con, geoids, values)
    margins = {}
    for column in columns:
        common = None
        for r in rows:
            sources = set(found.get((r["geoid"], float(r[column])), {}))
            common = sources if common is None else common & sources
            if not common:
                break
        if not common:
            continue
        per_row = [{found[(r["geoid"], float(r[column]))][s] for s in common} for r in rows]
        if all(len(m) == 1 for m in per_row):  # every matching source agrees
            margins[column] = [next(iter(m)) for m in per_row]
    if not margins:
        return rows
    replaced = {moe for est, moe in estimate_pairs(rows[0]).items() if est in margins}
    out = []
    for i, r in enumerate(rows):
        copy = {k: v for k, v in r.items() if k not in replaced}
        for column, moes in margins.items():
            copy[column + "_moe"] = moes[i]
        out.append(copy)
    return out


def differs(a, b):
    """True when two (value, moe) estimates differ at the 90% level."""
    return abs(a[0] - b[0]) > math.sqrt(a[1] ** 2 + b[1] ** 2)


def label_of(row):
    for key in _LABEL_KEYS:
        if isinstance(row.get(key), str) and row[key].strip():
            return row[key].strip()
    return None


def tie_facts(rows, names=None):
    """Sentences for the answer prompt about which differences are real, and
    the counts they contain (so the answer may repeat them). names: the
    display name of each row, in order (defaults to the row's own label).

    Returns ("", set()) when the rows carry no margins of error.
    """
    values, column = measured(rows)
    if not values:
        return "", set()
    names = names or [label_of(r) for r in rows]
    if any(not names[i] for i, _, _ in values):
        return "", set()
    readable = column.replace("_", " ")
    if len(values) == 2:
        (i, a, ma), (j, b, mb) = values
        if differs((a, ma), (b, mb)):
            return (f" Census margins of error were checked by code for {readable}: the difference between "
                    f"{names[i]} and {names[j]} is statistically significant at the 90% level, so you may say "
                    "which is higher."), set()
        return (f" Census margins of error were checked by code for {readable}: the difference between "
                f"{names[i]} and {names[j]} is NOT statistically significant at the 90% level. Say the two "
                "are statistically similar (the gap is within the margin of error); do not say one is "
                "higher or lower, though you may give both estimates."), set()
    top = max(values, key=lambda v: v[1])
    bottom = min(values, key=lambda v: v[1])
    facts, numbers = [], set()
    for end, word in ((top, "highest"), (bottom, "lowest")):
        tied = [names[i] for i, v, m in values if i != end[0] and not differs((v, m), (end[1], end[2]))]
        if not tied:
            facts.append(f"{names[end[0]]} has the {word} {readable}, and it is statistically "
                         f"significant against every other area (90% level).")
            continue
        numbers.add(float(len(tied)))
        shown = "; ".join(tied[:6]) + ("; and others" if len(tied) > 6 else "")
        facts.append(f"{names[end[0]]} has the {word} estimate, but {len(tied)} other area(s) are "
                     f"statistically tied with it (within the margin of error, 90% level): {shown}.")
    return (" Census margins of error were checked by code for " + readable + ". " + " ".join(facts)
            + " When the question asks which is highest or lowest, say which area has the highest "
            "(or lowest) estimate and, if others are tied with it, say how many are within the margin "
            "of error, so it cannot be called the clear highest (or lowest). Do not state any margin of "
            "error as a number."), numbers
