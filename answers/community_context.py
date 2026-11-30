"""Describe the installed supplemental data to the existing text-to-SQL flow.

The catalog comes from the actual SQLite schema and source registry. There is
no question keyword router, fixed answer, or second database query language.
"""
from contextlib import closing
import json
import re
import sqlite3
from pathlib import Path


# Fixed crime groupings, so "theft" means the same categories every time it is
# asked. These are the FBI's own NIBRS groups, which is where the county's
# category names come from.
CRIME_GROUPS = {
    "theft": {
        "label": "Larceny/theft offenses (FBI NIBRS group)",
        "categories": ("All other Larceny", "From Coin/Operated Machine or Device", "Pocket/picking",
                       "Purse-snatching", "Shoplifting", "Theft From Motor Vehicle", "Theft from Building",
                       "Theft of Motor Vehicle Parts or Accessories"),
        "note": ("Theft here means the FBI's larceny/theft offenses: shoplifting, theft from cars and "
                 "buildings, car parts, pickpocketing, purse-snatching, coin machines and other larceny. "
                 "Motor vehicle theft, robbery, burglary and identity theft are separate categories."),
    },
    "violent": {
        "label": "Violent crime (FBI definition)",
        "categories": ("Aggravated Assault", "Forcible Rape", "Murder and Nonnegligent Manslaughter", "Robbery"),
        "note": ("Violent crime here follows the FBI definition: murder, rape, robbery and aggravated "
                 "assault. Simple assault is not included."),
    },
}


def crime_group(sql):
    """The fixed group a query used, if its literals include that whole group."""
    if "community_crime" not in (sql or ""):
        return None
    literals = set(re.findall(r"'([^']*)'", sql))
    for key, group in CRIME_GROUPS.items():
        if set(group["categories"]) <= literals:
            return key
    return None


def crime_definitions():
    lines = ["CRIME DEFINITIONS ARE FIXED. For community_crime, use exactly these category",
             "lists, never your own LIKE patterns, so the same question always counts the",
             "same offenses:"]
    for key, group in CRIME_GROUPS.items():
        listed = ", ".join("'" + c + "'" for c in group["categories"])
        lines.append(f"- {key}: category IN ({listed}); label it '{group['label']}'")
    lines += [
        '"Theft", "thefts", "stealing" and "larceny" mean the theft list. Car or vehicle',
        "theft means category = 'Motor Vehicle Theft'; car break-ins mean 'Theft From",
        "Motor Vehicle'. Burglary, robbery and identity theft are their own categories:",
        "use them only when the question names them. \"Violent crime\" means the violent",
        "list; \"property crime\" means against = 'Property'.",
    ]
    return "\n".join(lines)


SQL_KEYWORD_COLUMNS = {'when', 'order', 'group', 'from', 'to', 'select', 'where', 'case'}


def connect(path):
    con = sqlite3.connect(Path(path).resolve().as_uri()+'?mode=ro', uri=True)
    con.row_factory = sqlite3.Row
    return con


def catalog(path):
    """Every registered source table: the partner/county community tables and
    the context tables added by get_data.fetch_insights (same columns)."""
    out = []
    with closing(connect(path)) as con:
        for registry in ('community_sources', 'insight_sources'):
            if con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (registry,)).fetchone():
                out += [dict(r) for r in con.execute(f'SELECT * FROM {registry} ORDER BY source_id')]
    return out


def schema_context(path):
    registered = catalog(path)
    if not registered:
        return ''
    parts = ['ADDITIONAL DATA ACTUALLY INSTALLED IN THIS SQLITE DATABASE:']
    with closing(connect(path)) as con:
        for source in registered:
            table = source['table_name']
            if not re.fullmatch(r'(?:community|county)_[a-z_]+|acs_measures|jobs_by_tract|business_patterns', table):
                continue
            if not con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone():
                continue
            columns = [(r['name'],r['type']) for r in con.execute('PRAGMA table_info("'+table+'")')]
            # A column named after an SQL keyword must be written in double
            # quotes ("when"), or SQLite rejects the whole query.
            parts.append('TABLE '+table+' ('+', '.join(('"'+k+'"' if k.lower() in SQL_KEYWORD_COLUMNS else k)+' '+t for k,t in columns)+')')
            if any(k.lower() in SQL_KEYWORD_COLUMNS for k,_ in columns):
                parts.append('Write the date column as "when", in double quotes, everywhere (SELECT, WHERE, strftime): bare when is an SQL keyword.')
            parts.append(source['label']+': '+source['coverage_note'])
            parts.append('Coverage: '+source['geography']+'. Source retrieval date: '+str(source['retrieved_at'] or 'unknown')+'. Data vintage: '+str(source['data_vintage'] or 'unknown')+'. Import time is NOT a source date.')
            for key in ('category', 'land_use', 'usecode', 'worktype', 'report_type', 'person_type',
                        'injury_severity', 'bedroom_type', 'business_type', 'license_type', 'district', 'light'):
                if key in {k for k,_ in columns}:
                    values = [r[0] for r in con.execute(f'SELECT "{key}" FROM "{table}" WHERE "{key}" IS NOT NULL GROUP BY "{key}" ORDER BY COUNT(*) DESC LIMIT 12')]
                    parts.append(key+' examples (not an exhaustive list): '+json.dumps(values))
            if source.get('first_record'):
                parts.append('Dated records: '+source['first_record']+' through '+source['last_record']+'. Some rows may be undated. '
                             'For a count or rate, unless the question names a period or asks about change over time, '
                             "count only the 12 months up to the last dated record (date >= date('"+source['last_record']+"', '-12 months')), "
                             'and return the earliest and latest dates counted as earliest_record and latest_record.')
        if con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='businesses'").fetchone():
            kinds = con.execute('SELECT category, COUNT(*) FROM businesses GROUP BY category ORDER BY category').fetchall()
            parts.append('Every businesses.category value (listings in the county): '
                         + '; '.join(f'{k} {n}' for k, n in kinds))
        names = [r[0] for r in con.execute('SELECT DISTINCT name FROM places ORDER BY name')]
        parts.append('Known named places in places: '+json.dumps(names))
    parts.append(crime_definitions())
    parts.append('''
Use these tables whenever their fields can answer the question. Counts, lists,
rankings, combinations, comparisons, and rephrased questions are all permitted.
Do not refuse because a question does not match an example. Query available
rows; a missing optional field is not a reason to discard otherwise useful results.
For an e-commerce panel return the requested retail industry evidence and, if
helpful, relevant venues/access from the new tables, with clear labels. A UNION
ALL with consistent labelled columns can combine evidence from different tables.
Do not substitute venue counts for retail employment.
When counting places of several kinds (for example venues that are hotels,
community centres and events venues), return one row per category with
GROUP BY category, so each kind is counted and named by the data itself.
Never return a combined count and also a count of one of its parts as separate
rows: hotels inside a venue total must not appear again as their own row.
The venue data has no capacity or meeting-room information for any venue.
Every community point table has latitude, longitude and geoid linked from its
coordinates to the CURRENT tract_data geometry. Use geoid IN (SELECT geoid
FROM places WHERE ...) for named districts; use the normal Silver Spring tract
scope for unqualified local questions. Null geoid means no containing primary
tract: do not count those records as mapped county tract records.
community_tract_metrics uses source_tract_id on 2010 geography, not current
geoid. community_tract_geometry stores its original geometry_geojson and
geography_vintage. Join these two only using source_tract_id. Never join 2010
source_tract_id directly to tract_data.geoid or substitute undated estimates for
the dated primary Census measures. Extra poverty, burden and vulnerability
metrics remain available with that explicit geographic and vintage limitation.
community_parcels is the rectangular parcel download, without point locations
or current geoid. Do not describe it as all county parcels or use it to infer rents.
community_businesses is overlapping supplementary OSM objects with cuisine and
unnamed listings; use businesses for standard business counts. Use the supplement
for fields absent from businesses, label its narrower coverage, and never add
its totals to businesses. An absent map listing is not proof of no business.
Crime has multiple rows per incident: COUNT(DISTINCT incident_id) counts distinct
reported incidents; COUNT(*) counts rows/offenses. Always label which. Time
series must expose the relevant date range and incomplete-year limitations.
For change over time in dated records (crime, permits, pedestrian-struck),
return one row per calendar year: a column named year, the count column, and
MIN/MAX of the date for that year, ordered by year, with undated rows left out.
Keep it to one count per year unless the question compares several kinds.
Treat venue capacity as unverified source text; NULL is unknown, not zero.
Do not make a statistical or causal recommendation from simple correlations.
Always include source_url or join community_sources using source_id.
''')
    return '\n'.join(parts)


def used_sources(path, sql):
    return [s for s in catalog(path) if re.search(r'\b'+re.escape(s['table_name'])+r'\b', sql or '',re.I)]


def notes(path, sql):
    from answers.insight_context import SHORT_NOTES
    out=[]
    for source in used_sources(path, sql):
        if source['table_name'] in SHORT_NOTES:
            out.append(SHORT_NOTES[source['table_name']])
            if source['table_name'].startswith('county_') and re.search(r'\bplaces\b', sql or ''):
                out.append('Records are placed in Census areas by their location. Named district totals use whole Census areas, so they are approximate, not a precise district boundary.')
            continue
        out.append(source['label']+': '+source['coverage_note'])
        if not source['retrieved_at'] or not source['data_vintage']:
            out.append('The partner snapshot has no confirmed source retrieval date or data vintage; record dates and import time are different.')
        if source['source_id'] in ('venues','bus_stops','stations','permits','ped_struck','crime','businesses'):
            out.append('Records are placed in Census areas by their location. Named district totals use whole Census areas, so they are approximate, not a precise district boundary.')
        if source['source_id']=='tract_metrics':
            out.append('These additional demographic measures use the older 2010 Census areas; they cannot be directly compared with current estimates.')
        if source.get('undated_rows'):
            out.append('Some records have no date and are excluded from dated comparisons.')
    return list(dict.fromkeys(out))
