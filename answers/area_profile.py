"""The standard neighborhood profile for decision questions, built in code.

"Where should I open X?" and "Is Y a good place for Z?" need the same
background on every area: who lives there, how many people work there, how
easy it is to reach, and recent crime, each next to a fair benchmark. The
query model used to plan and write that evidence itself on every question,
which was most of the wait (thousands of thinking tokens). Now it writes one
line instead:

    -- profile
    -- profile: Long Branch: SELECT geoid FROM places WHERE name = 'Long Branch'

and this module builds the profile query. The model still writes the part
specific to the question (competitors, venues, rents). Every number in the
profile comes from the database in the same request, like any other query.
No question text is matched here.
"""
import re

from .insight_context import SILVER_SPRING_TRACTS

PROFILE_MARK = re.compile(r"^\s*--\s*profile\b[ \t]*:?[ \t]*(.*)$", re.I | re.M)
PROFILE_LABEL = "Neighborhood profile (residents, jobs, transit and crime, with a Silver Spring benchmark)"
ACS_VINTAGE = "ACS 2020-2024"
JOBS_YEAR = 2023

_MEASURES = ("population", "age_under_18", "age_65_plus", "households", "median_household_income",
             "households_income_150k_plus", "households_income_under_35k", "poverty_universe", "below_poverty", "occupied_units",
             "renter_occupied", "households_for_vehicles", "households_no_vehicle")


def parse_profile(text):
    """Find the model's profile line. Returns (text without it, request or None).

    The request is {"name": str|None, "area_sql": str|None}. With no area,
    the profile covers every Silver Spring area.
    """
    match = PROFILE_MARK.search(text or "")
    if not match:
        return text, None
    rest = match.group(1).strip().rstrip(";").strip()
    name, area_sql = None, None
    found = re.search(r"(?is)\b(select|with)\b", rest)
    if found:
        area_sql = rest[found.start():].strip()
        name = rest[:found.start()].strip().rstrip(":=").strip() or None
    elif rest:
        name = rest
    # Only the profile line itself is removed: SQL after it belongs to the
    # next block (the model may put evidence queries after the profile).
    line_end = match.end()
    cleaned = (text[:match.start()] + text[line_end:]).strip()
    return cleaned, {"name": (name or "")[:80] or None, "area_sql": area_sql}


def _quoted(geoids):
    return ", ".join(f"'{g}'" for g in geoids)


def profile_sql(selected=None, name=None):
    """SQL for the profile. selected: tract geoids of the asked-about area, or None."""
    ss = list(SILVER_SPRING_TRACTS)
    selected = [g for g in dict.fromkeys(selected or []) if re.fullmatch(r"\d{11}", g)]
    inside = bool(selected) and set(selected) <= set(ss)
    tracts = ss if not selected or inside else list(dict.fromkeys(ss + selected))
    pivots = ",\n    ".join(f"MAX(CASE WHEN measure = '{m}' THEN estimate END) AS {m}" for m in _MEASURES)
    base = f"""WITH acs AS (
  SELECT geoid,
    {pivots}
  FROM acs_measures
  WHERE geography_type = 'tract' AND acs_vintage = '{ACS_VINTAGE}' AND geoid IN ({_quoted(tracts)})
  GROUP BY geoid
), jobs AS (
  SELECT geoid, total_jobs FROM jobs_by_tract WHERE geography_type = 'tract' AND year = {JOBS_YEAR}
), stations AS (
  SELECT geoid, COUNT(*) AS n FROM community_stations GROUP BY geoid
), stops AS (
  SELECT geoid, COUNT(*) AS n FROM community_bus_stops GROUP BY geoid
), crime AS (
  SELECT geoid, COUNT(DISTINCT incident_id) AS n FROM community_crime
  WHERE against <> 'Not a Crime' AND "when" > date((SELECT MAX("when") FROM community_crime), '-12 months')
  GROUP BY geoid
), tract AS (
  SELECT t.geoid, t.tract_name, a.*, j.total_jobs,
         -- Transit and crime records cover Silver Spring and its edges only:
         -- elsewhere they are unknown (NULL), not zero.
         CASE WHEN t.geoid IN ({_quoted(ss)}) THEN COALESCE(s.n, 0) END AS stations,
         CASE WHEN t.geoid IN ({_quoted(ss)}) THEN COALESCE(b.n, 0) END AS stops,
         CASE WHEN t.geoid IN ({_quoted(ss)}) THEN COALESCE(c.n, 0) END AS crimes
  FROM tract_data t
  JOIN acs a ON a.geoid = t.geoid
  LEFT JOIN jobs j ON j.geoid = t.geoid
  LEFT JOIN stations s ON s.geoid = t.geoid
  LEFT JOIN stops b ON b.geoid = t.geoid
  LEFT JOIN crime c ON c.geoid = t.geoid
)"""

    def columns(area, geoid, residents, median_income):
        return f"""{area} AS area, {geoid} AS geoid,
  {residents} AS residents,
  SUM(households) AS households,
  {median_income} AS median_household_income,
  ROUND(100.0 * SUM(age_under_18) / NULLIF({residents}, 0), 1) AS pct_under_18,
  ROUND(100.0 * SUM(age_65_plus) / NULLIF({residents}, 0), 1) AS pct_65_plus,
  ROUND(100.0 * SUM(households_income_150k_plus) / NULLIF(SUM(households), 0), 1) AS pct_households_income_150k_plus,
  ROUND(100.0 * SUM(households_income_under_35k) / NULLIF(SUM(households), 0), 1) AS pct_households_income_under_35k,
  ROUND(100.0 * SUM(below_poverty) / NULLIF(SUM(poverty_universe), 0), 1) AS pct_below_poverty,
  ROUND(100.0 * SUM(renter_occupied) / NULLIF(SUM(occupied_units), 0), 1) AS pct_renter_households,
  ROUND(100.0 * SUM(households_no_vehicle) / NULLIF(SUM(households_for_vehicles), 0), 1) AS pct_households_no_vehicle,
  SUM(total_jobs) AS jobs_located_{JOBS_YEAR},
  ROUND(1000.0 * SUM(total_jobs) / NULLIF({residents}, 0), 1) AS jobs_per_1000_residents,
  SUM(stations) AS transit_stations,
  SUM(stops) AS bus_stops,
  ROUND(1000.0 * SUM(crimes) / NULLIF({residents}, 0), 2) AS crime_incidents_last_12_months_per_1000_residents"""

    def tract_row(where, label=None):
        # A one-tract area is labelled with the name the user asked about, not
        # the tract (whose nearest neighbourhood name can be a different place).
        area = repr(label) if label else "tract_name"
        return f"SELECT {columns(area, 'geoid', 'SUM(population)', 'MAX(median_household_income)')}\nFROM tract WHERE {where} GROUP BY geoid"

    def group_row(label, where):
        # A median cannot be combined across areas, so group rows leave it empty.
        return f"SELECT {columns(repr(label), 'NULL', 'SUM(population)', 'NULL')}\nFROM tract WHERE {where}"

    in_ss = f"geoid IN ({_quoted(ss)})"
    if not selected:
        parts = [tract_row(in_ss), group_row("Silver Spring (all 19 areas)", in_ss)]
    else:
        in_sel = f"geoid IN ({_quoted(selected)})"
        label = (name or "Asked-about area").replace("'", "")
        # Each tract of the area, then the area as a whole when it has several.
        parts = [tract_row(in_sel, label if name and len(selected) == 1 else None)]
        if len(selected) > 1:
            parts.append(group_row(label, in_sel))
        if inside:
            parts.append(group_row("Rest of Silver Spring", f"{in_ss} AND geoid NOT IN ({_quoted(selected)})"))
        else:
            parts.append(group_row("Silver Spring (all 19 areas)", in_ss))
    return base + "\n" + "\nUNION ALL\n".join(parts)


SUPPLY_MARK = re.compile(r"^[ \t]*--[ \t]*supply\b[ \t]*:?[ \t]*(.*)$", re.I | re.M)
SUPPLY_LABEL = "Existing places of this kind per area"
_NEW_STATEMENT = re.compile(r"^\s*(?:--|select\b|with\b)", re.I)


def parse_supply(text):
    """Find the model's '-- supply: <what>: SELECT geoid, name, source_url ...' line.

    Returns (text without it, {"label": str, "listing_sql": str} or None).
    The SELECT may run on over following lines, up to a blank line, a
    comment line, or a line that starts a new query.
    """
    match = SUPPLY_MARK.search(text or "")
    if not match:
        return text, None
    end = match.end()
    lines = [match.group(1)]
    for line in text[end:].split("\n")[1:]:
        if not line.strip() or _NEW_STATEMENT.match(line):
            break
        lines.append(line)
        end += len(line) + 1
    rest = "\n".join(lines).strip().rstrip(";").strip()
    found = re.search(r"(?is):\s*(select|with)\b", rest) or re.search(r"(?is)\b(select)\b", rest)
    if not found:
        return text, None
    start = found.start(1)
    label = rest[:start].strip().rstrip(":").strip() or "Matching listings"
    cleaned = (text[:match.start()] + text[end:]).strip()
    return cleaned, {"label": label[:120], "listing_sql": rest[start:].strip()}


def supply_sql(listing_sql, label, selected=None, name=None, per=1000):
    """Count the model's listings in the same areas as the profile, in code.

    listing_sql returns one row per listing with geoid, name and source_url.
    Rows: each asked-about tract, the area total when it has several, and
    the benchmark ('Rest of Silver Spring', or Silver Spring when the area is
    outside it); with no area, every Silver Spring area and Silver Spring.
    Each row has residents (tract_data, the same tracts as the count), the
    count, a rate per `per` residents and, for 25 or fewer, the names.
    """
    ss = list(SILVER_SPRING_TRACTS)
    selected = [g for g in dict.fromkeys(selected or []) if re.fullmatch(r"\d{11}", g)]
    inside = bool(selected) and set(selected) <= set(ss)
    tracts = ss if not selected or inside else list(dict.fromkeys(ss + selected))
    what = label.replace("'", "")
    base = f"""WITH listing AS (
  SELECT DISTINCT geoid, name, source_url FROM (
{listing_sql}
  ) WHERE geoid IS NOT NULL
), tract AS (
  SELECT geoid, tract_name, population_count, source_url FROM tract_data WHERE geoid IN ({_quoted(tracts)})
)"""

    def row(area, geoid, where):
        inner = f"l.geoid IN (SELECT geoid FROM tract WHERE {where})"
        return f"""SELECT {area} AS area, {geoid} AS geoid, '{what}' AS counted,
  SUM(population_count) AS residents,
  (SELECT COUNT(*) FROM listing l WHERE {inner}) AS listing_count,
  ROUND({per}.0 * (SELECT COUNT(*) FROM listing l WHERE {inner}) / NULLIF(SUM(population_count), 0), 2) AS listings_per_{per}_residents,
  (SELECT CASE WHEN COUNT(*) <= 25 THEN GROUP_CONCAT(name, '; ') END FROM listing l WHERE {inner}) AS listing_names,
  COALESCE((SELECT MIN(source_url) FROM listing l WHERE {inner}), MIN(source_url)) AS source_url
FROM tract WHERE {where}"""

    def tract_rows(where, label=None):
        # One row per tract, most listings first. A one-tract area is labelled
        # with the name the user asked about, not the tract.
        area_col = repr(label) if label else "t.tract_name"
        return [f"""SELECT * FROM (SELECT {area_col} AS area, t.geoid AS geoid, '{what}' AS counted,
  t.population_count AS residents,
  (SELECT COUNT(*) FROM listing l WHERE l.geoid = t.geoid) AS listing_count,
  ROUND({per}.0 * (SELECT COUNT(*) FROM listing l WHERE l.geoid = t.geoid) / NULLIF(t.population_count, 0), 2) AS listings_per_{per}_residents,
  (SELECT CASE WHEN COUNT(*) <= 25 THEN GROUP_CONCAT(name, '; ') END FROM listing l WHERE l.geoid = t.geoid) AS listing_names,
  COALESCE((SELECT MIN(source_url) FROM listing l WHERE l.geoid = t.geoid), t.source_url) AS source_url
FROM tract t WHERE t.{where} ORDER BY listing_count DESC, t.geoid)"""]

    in_ss = f"geoid IN ({_quoted(ss)})"
    if not selected:
        parts = tract_rows(in_ss) + [row("'Silver Spring (all 19 areas)'", "NULL", in_ss)]
    else:
        in_sel = f"geoid IN ({_quoted(selected)})"
        area = (name or "Asked-about area").replace("'", "")
        parts = tract_rows(in_sel, area if name and len(selected) == 1 else None)
        if len(selected) > 1:
            parts.append(row(repr(area), "NULL", in_sel))
        if inside:
            parts.append(row("'Rest of Silver Spring'", "NULL", f"{in_ss} AND geoid NOT IN ({_quoted(selected)})"))
        else:
            parts.append(row("'Silver Spring (all 19 areas)'", "NULL", in_ss))
    return base + "\n" + "\nUNION ALL\n".join(parts)


PROMPT_GUIDANCE = """
NEIGHBORHOOD PROFILE. For a decision, recommendation, "should I", "where", "is it a good idea", needs or
planning question, do NOT write evidence queries for demand, access or risk. Write one line instead and
the code adds a standard profile from this database: residents, households, median household income,
shares under 18 and 65+, income mix, share below poverty, renters, households with no vehicle, jobs located there and per
1,000 residents, transit stations (Metro, MARC, transit centers), bus stops and reported crime incidents in the last 12 months per 1,000 residents, with a
fair benchmark row ('Rest of Silver Spring' for an area inside Silver Spring, else Silver Spring overall).
  -- profile
      (every Silver Spring area, one row each, plus a Silver Spring row; use for "where in Silver Spring")
  -- profile: <area name>: SELECT geoid FROM places WHERE ...
      (one asked-about area: the SELECT returns its tract geoids, as you would use in an IN (...) filter)
Put the profile line after the main query. Your main query answers the specific part: existing
competitors or similar places per area (per 1,000 or 10,000 residents), venues, rents, permits. Add a
'-- evidence:' query only for a factor the profile does not cover (e.g. parking, rents, trend, crashes).
SUPPLY LINE. When the specific part is existing competitors or similar places in the same areas as
the profile, do not write that query yourself. Write one line and code counts them per profile area
(the asked-about area and its benchmark, or every Silver Spring area), with residents, a rate per
1,000 or 10,000 residents and the names:
  -- supply: <what is counted>: SELECT geoid, name, source_url FROM businesses WHERE <filter>
The SELECT returns one row per listing (any table with geoid, name and source_url columns works).
With a supply line and a profile line, write no other main query.
""".strip()
