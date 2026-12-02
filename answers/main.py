"""
CivicLens bridge.

Sits between Sid's database (get_data/) and Aryan's page (page/).

  question  ->  Claude writes SQL  ->  we run it read-only  ->  answer + sources

The model writes the QUERY. The database produces the NUMBERS. Claude never
invents a figure, which is what makes every answer traceable to a source.
"""
from __future__ import annotations

import json
import math
from collections import Counter
import queue
import re
import os
import sqlite3
import threading
import time
from contextlib import closing
from contextvars import ContextVar, copy_context
from datetime import datetime, timezone
from pathlib import Path

import anthropic
from fastapi import FastAPI, Request, Response
from fastapi.encoders import jsonable_encoder
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import StreamingResponse
from pydantic import BaseModel

from answers.schema import SCHEMA_DESCRIPTION, COVERAGE_BLURB
from answers.sql_guard import run, UnsafeQuery
from answers.community_context import CRIME_GROUPS, catalog, crime_group, schema_context, used_sources, notes as community_notes
from answers import area_profile, demographic_context, insight_context, reliability
from answers.response_cache import AnswerCache

PROJECT_ROOT = Path(__file__).resolve().parents[1]
DATABASE_PATH = str(PROJECT_ROOT / "data" / "silverspring.db")
GAP_LOG_PATH = PROJECT_ROOT / "logs" / "question-gaps.jsonl"
# Haiku 5.5: measured on 18 test questions (Nov 16, 2026) it stated no wrong
# figure in 36 answers and cost about $0.0013 a question, a tenth of Sonnet 5.
# It is slower (about 8 s), so the page shows progress while it works.
MODEL = (os.getenv("ANTHROPIC_MODEL") or "claude-haiku-5-5")


def _load_env() -> None:
    """Read .env without needing python-dotenv."""
    env = PROJECT_ROOT / ".env"
    if not env.exists():
        return
    for line in env.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


_load_env()
MODEL = os.getenv("ANTHROPIC_MODEL") or MODEL
client = None
answer_cache = AnswerCache()
stage_timings = ContextVar('stage_timings', default=None)
# Set by /ask/stream: called with each step's name so the page can show it.
progress_listener = ContextVar('progress_listener', default=None)


def _progress(stage, **extra):
    listener = progress_listener.get()
    if listener is not None:
        listener({"stage": stage, **extra})

app = FastAPI(title="CivicLens")
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
    expose_headers=['Server-Timing', 'X-CivicLens-Cache', 'X-CivicLens-Revision'],
)


# ---------------------------------------------------------- background work
# Only on the deployed service (Render sets RENDER=true), never in tests.

KEEP_AWAKE_SECONDS = 600     # Render's free plan sleeps after 15 idle minutes
def _background():
    """Keep the free server awake by calling its own public address every
    10 minutes; Render counts that as a visit."""
    import urllib.request
    url = (os.getenv("RENDER_EXTERNAL_URL") or "").rstrip("/")
    while url:
        time.sleep(KEEP_AWAKE_SECONDS)
        try:
            urllib.request.urlopen(f"{url}/health", timeout=30).read()
        except Exception as exc:
            print(f"CIVICLENS_KEEP_AWAKE_ERROR {type(exc).__name__}: {exc}", flush=True)


@app.on_event("startup")
def _start_background():
    if os.getenv("RENDER") == "true" or os.getenv("CIVICLENS_BACKGROUND") == "1":
        threading.Thread(target=copy_context().run, args=(_background,), daemon=True,
                         name="civiclens-background").start()


@app.middleware('http')
async def measure_request(request, call_next):
    stages = []
    token = stage_timings.set(stages)
    start = time.perf_counter()
    try:
        response = await call_next(request)
        stages.append(('total', (time.perf_counter() - start) * 1000))
        response.headers['Server-Timing'] = ', '.join(f'{name};dur={duration:.1f}' for name, duration in stages)
        response.headers['X-CivicLens-Revision'] = os.getenv('RENDER_GIT_COMMIT', 'local')
        return response
    finally:
        stage_timings.reset(token)


class Turn(BaseModel):
    """An earlier question in the same conversation, the SQL that answered
    it and the opening of its answer (numbers are removed before use)."""
    question: str
    sql: str | None = None
    answer: str | None = None


class Question(BaseModel):
    question: str
    # Earlier questions the user chose to follow up on, oldest first. Only
    # the questions and their SQL are used, never earlier answers or rows,
    # so the query step still sees no number from the database.
    context: list[Turn] | None = None


MAX_CONTEXT_TURNS = 3
_RESTATED = re.compile(r"^\s*--\s*question:\s*(.+?)\s*$", re.I | re.M)


_NUMBERS = re.compile(r"[$%]?\d[\d,.]*%?|[$%]")


def _answer_lead(text):
    """The first sentence of an earlier answer with every number removed, so
    a follow-up like 'who lives there?' can find the place the answer named
    while the query step still sees no figure from the database."""
    first = re.split(r"(?<=[.!?])\s", " ".join(str(text or "").split()), maxsplit=1)[0]
    words = " ".join(_NUMBERS.sub(" ", first).split())
    return words[:240]


def _context_turns(q):
    """The last few earlier turns, trimmed to a safe size; [] for a fresh question."""
    turns = []
    for turn in (q.context or [])[-MAX_CONTEXT_TURNS:]:
        text = " ".join(str(turn.question or "").split())[:500]
        if text:
            turns.append((text, str(turn.sql or "").strip()[:4000], _answer_lead(turn.answer)))
    return turns


def _sql_prompt(schema_prefix, question, turns=()):
    """The query step's prompt. Without earlier turns it is exactly the
    prompt used before follow-ups existed."""
    follow = ""
    if turns:
        follow = (
            "Earlier questions in this conversation, oldest first, with the SQL that answered each "
            "and how its answer began (numbers left out):\n"
            + "".join(f"{i}. {text}\n   SQL: {sql or '(none)'}\n"
                      + (f"   Answer began: {lead}\n" if lead else "")
                      for i, (text, sql, lead) in enumerate(turns, 1))
            + "\nThe user question below follows up on them. First write one line, "
            "'-- question: <the user question rewritten so it stands alone>', in plain everyday words "
            "the user would use (it is shown to them), with no table, column or code names. Carry over from the "
            "earlier questions only what the new question leaves unsaid (the place, the kind of "
            "business, the measure, the period); anything the new question names replaces the "
            "earlier one. Words like 'there', 'that area' or 'that one' can point to a place or thing "
            "named in the most recent answer (e.g. the area it recommended): use that name. "
            "When earlier questions named different places or topics, carry over only "
            "the most recent one, never several. If it starts a new topic, write it unchanged. Never put a number in it "
            "that is not in the questions. Then write the SQL for the rewritten question.\n\n"
        )
    return (
        schema_prefix + follow +
        f"User question: {question}\n\n"
        "Write the SQLite SELECT query that answers it, plus up to 3 evidence queries when the "
        "guidance above calls for them, each after its own '-- evidence: <label>' line. Output only "
        "the SQL, no explanation and no markdown fences. If the question cannot be "
        "answered from these tables, output exactly: CANNOT_ANSWER"
    )


def _split_restated(text, fallback):
    """(restated question, text without that line). The restated question
    must be one sensible line; otherwise the user's own words are used."""
    match = _RESTATED.search(text or "")
    if not match:
        return fallback, text
    restated = " ".join(match.group(1).split())
    rest = (text[:match.start()] + text[match.end():]).strip()
    if not (3 <= len(restated) <= 300):
        restated = fallback
    return restated, rest


class ModelNotConfigured(RuntimeError):
    """The data is available, but no inference provider has been configured."""


class ModelTruncated(RuntimeError):
    """The model hit max_tokens: its text may be cut off and must not be used."""


# The model thinks before it writes (adaptive thinking is on by default for
# this model). Effort sets how much. Measured on the eval questions: "medium"
# wrote correct, runnable SQL every time; "low" failed a two-table query and
# missed venues; the default "high" spent up to 1,570 tokens on one query,
# which overran the old 1,500-token cap and returned no text at all. The cap
# is a ceiling, not a charge: only tokens actually used are billed.
# Rechecked on Haiku 5.5: "low", or thinking turned off, answered faster but
# counted crimes for the wrong area and lost the main number from answers.
# Rechecked Nov 27 (20 questions, blind Opus judge, three rounds): "low" for
# the writing step saves about 1.5 s typical and 4 s on the slowest answers,
# and thinking off saves more, but both scored lower; thinking off also wrote
# wrong directions ("rose from 189 to 188"). Both stay at "medium". The
# environment variables allow a measured change without a code edit.
SQL_EFFORT, SQL_MAX_TOKENS = os.getenv("CIVICLENS_SQL_EFFORT") or "medium", 8000
ANSWER_EFFORT, ANSWER_MAX_TOKENS = os.getenv("CIVICLENS_ANSWER_EFFORT") or "medium", 4000

# Time limits, so one slow model call can't turn into a minutes-long wait.
# A query step has taken at most ~24 s and a writing step ~10 s in testing.
# A repair cutoff of 20 s turned a fixable query into a refusal, so it is 30.
# A second try only starts early enough to finish: a query repair within
# REPAIR_DEADLINE seconds of the question, a number-check rewrite within
# REWRITE_DEADLINE. Otherwise the first draft is used, with any sentence
# whose numbers fail the check removed, as before.
SQL_TIMEOUT, ANSWER_TIMEOUT = 40.0, 25.0
REPAIR_DEADLINE, REWRITE_DEADLINE = 30.0, 30.0



def _ask_claude(prompt: str, max_tokens: int = 700, *, effort: str | None = None,
                cache_prefix: str | None = None, stage: str = "summary_model",
                timeout: float = 60.0) -> str:
    """One model call. Returns the text, or raises; never returns cut-off text.

    cache_prefix: a leading part of `prompt` that is identical on every
    request (the database description, about 9,000 tokens). It is sent as
    its own block marked for prompt caching, so repeat questions within a
    few minutes read it at a tenth of the input price.
    """
    global client
    if client is None:
        key = os.getenv("ANTHROPIC_API_KEY", "").strip()
        if not key:
            raise ModelNotConfigured("Configure ANTHROPIC_API_KEY to enable natural-language answers")
        client = anthropic.Anthropic(api_key=key, timeout=60.0, max_retries=0)
    content = prompt
    if cache_prefix and prompt.startswith(cache_prefix) and len(prompt) > len(cache_prefix):
        content = [{"type": "text", "text": cache_prefix, "cache_control": {"type": "ephemeral"}},
                   {"type": "text", "text": prompt[len(cache_prefix):]}]
    if effort == "off":
        # No thinking at all: the model writes the answer straight away.
        options = {"thinking": {"type": "disabled"}}
    else:
        options = {"output_config": {"effort": effort}} if effort else {}
    started = time.perf_counter()
    try:
        resp = client.messages.create(
            model=MODEL,
            timeout=timeout,
            max_tokens=max_tokens,
            messages=[{"role": "user", "content": content}],
            **options,
        )
        return _reply_text(resp)
    finally:
        stages = stage_timings.get()
        if stages is not None:
            stages.append((stage, (time.perf_counter() - started) * 1000))


def _reply_text(resp):
    if getattr(resp, "stop_reason", None) == "max_tokens":
        raise ModelTruncated("the model's response hit max_tokens and may be cut off")
    # The response can contain thinking blocks before the text block, so
    # never assume content[0] is the answer — find the first text block.
    for block in resp.content:
        if getattr(block, "type", None) == "text":
            return block.text.strip()
    for block in resp.content:                 # older SDKs: no .type
        text = getattr(block, "text", None)
        if text:
            return text.strip()
    raise RuntimeError("model returned no text block")


def _run_query(sql, **options):
    start = time.perf_counter()
    try:
        return run(DATABASE_PATH, sql, **options)
    finally:
        stages = stage_timings.get()
        if stages is not None:
            stages.append(('database', (time.perf_counter() - start) * 1000))


# ---------------------------------------------------------------- endpoints

@app.get("/")
def index():
    """Landing route so the bare URL explains itself instead of 404ing."""
    return {
        "service": "CivicLens API",
        "what": "Public community data for Silver Spring and Montgomery County, Maryland.",
        "endpoints": {
            "GET  /health": "service + database status",
            "GET  /tracts": "Tract approximation of Silver Spring as GeoJSON (?scope=county for all tracts)",
            "GET  /boundary": "the Silver Spring CDP outline as GeoJSON",
            "GET  /businesses": "Mapped listings in the Silver Spring tract approximation (?scope=county for all county listings)",
            "POST /ask": "ask a question in plain English -> answer, sources, and the SQL we ran",
            "GET  /docs": "interactive API explorer",
            "GET  /coverage": "installed primary and supplementary datasets, dates, and limitations",
        },
        "sources": [
            "ACS 5-Year Estimates 2020-2024, U.S. Census Bureau",
            "Census TIGER/Line tract boundaries, 2024",
            "OpenStreetMap via Overpass API",
        ],
    }


# Render sets RENDER_GIT_COMMIT on every deploy. Reporting it lets anyone
# confirm which version is live with one request instead of guessing from
# changed behavior.
RUNNING_COMMIT = (os.environ.get("RENDER_GIT_COMMIT") or "local")[:7]


@app.get("/health")
def health():
    """Alive check, the running commit, and whether the database is present."""
    try:
        conn = sqlite3.connect(f"file:{DATABASE_PATH}?mode=ro", uri=True)
        placeholders = ",".join("?" * len(SILVER_SPRING_GEOIDS))
        args = tuple(SILVER_SPRING_GEOIDS)
        tracts = conn.execute("SELECT COUNT(*) FROM tract_data").fetchone()[0]
        biz = conn.execute("SELECT COUNT(*) FROM businesses").fetchone()[0]
        ss_tracts = conn.execute(
            f"SELECT COUNT(*) FROM tract_data WHERE geoid IN ({placeholders})", args
        ).fetchone()[0]
        ss_biz = conn.execute(
            f"SELECT COUNT(*) FROM businesses WHERE geoid IN ({placeholders})", args
        ).fetchone()[0]
        conn.close()
        return {
            "ok": True,
            "commit": RUNNING_COMMIT,
            "model": MODEL,
            "silver_spring": {"tracts": ss_tracts, "businesses": ss_biz},
            "county": {"tracts": tracts, "businesses": biz},
        }
    except Exception as exc:
        return {"ok": False, "commit": RUNNING_COMMIT, "error": str(exc)}


@app.get('/coverage')
def coverage():
    """Report the installed datasets and honest source limitations without AI."""
    with sqlite3.connect(f"file:{DATABASE_PATH}?mode=ro", uri=True) as conn:
        conn.row_factory = sqlite3.Row
        primary = [dict(r) for r in conn.execute('SELECT * FROM data_sources ORDER BY dataset_id')]
    return {'primary_sources': primary, 'community_sources': catalog(DATABASE_PATH),
            'demographic_measures': demographic_context.measures(DATABASE_PATH),
            'geography_note': 'Census place, current tract, and original partner tract geographies are distinct.'}


def _scope_clause(scope: str):
    """
    Silver Spring is what the map is for, so it is the default everywhere.
    ?scope=county opens the rest of the county up for comparison work.
    """
    if scope == "county":
        return "", ()
    placeholders = ",".join("?" * len(SILVER_SPRING_GEOIDS))
    return f" AND geoid IN ({placeholders})", tuple(SILVER_SPRING_GEOIDS)


@app.get("/tracts")
def tracts(scope: str = "silver-spring", geoids: str | None = None):
    """
    Tract boundaries as GeoJSON, for the map to draw. Silver Spring only by
    default — drawing all 232 county tracts put a second, bigger outline
    around a map that is supposed to be about one town.
    Geometry only plus a few display values — no AI involved.
    """
    clause, args = _scope_clause(scope)
    if geoids is not None:
        # Specific tracts (up to 50), e.g. an answer's area just outside
        # Silver Spring that the default map does not draw.
        wanted = [g for g in geoids.split(",") if re.fullmatch(r"\d{11}", g.strip())][:50]
        clause = f" AND geoid IN ({','.join('?' * len(wanted))})" if wanted else " AND 0"
        args = tuple(g.strip() for g in wanted)
    conn = sqlite3.connect(f"file:{DATABASE_PATH}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    rows = conn.execute(
        """SELECT geoid, tract_name, geometry_geojson, population_count,
                  median_income, foreign_born_count, source_url
           FROM tract_data WHERE geometry_geojson IS NOT NULL""" + clause,
        args,
    ).fetchall()
    # "Census Tract 7025.01" means nothing to a person standing in it, so send
    # the names it is actually known by. Districts first - they are the names
    # on the signage - then the neighbourhoods.
    names = {}
    for r in conn.execute(
        """SELECT geoid, name FROM places WHERE kind != 'planning area'
           ORDER BY CASE WHEN kind = 'district' THEN 0 ELSE 1 END, name"""
    ):
        names.setdefault(r["geoid"], []).append(r["name"])
    conn.close()

    features = []
    for r in rows:
        try:
            geom = json.loads(r["geometry_geojson"])
        except (TypeError, json.JSONDecodeError):
            continue
        features.append({
            "type": "Feature",
            "geometry": geom,
            "properties": {
                "geoid": r["geoid"],
                "tract_name": r["tract_name"],
                "place_names": names.get(r["geoid"], []),
                "area_label": _area_labels().get(r["geoid"]),
                "population_count": r["population_count"],
                "median_income": r["median_income"],
                "foreign_born_count": r["foreign_born_count"],
                "source_url": r["source_url"],
            },
        })
    return {"type": "FeatureCollection", "features": features}


@app.get("/boundary")
def boundary():
    """The Silver Spring outline, so the map can show what 'here' means."""
    return json.loads(BOUNDARY_PATH.read_text())


@app.get("/businesses")
def businesses(limit: int = 10000, scope: str = "silver-spring"):
    """Business points for the map pins. Silver Spring only by default."""
    clause, args = _scope_clause(scope)
    conn = sqlite3.connect(f"file:{DATABASE_PATH}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    rows = conn.execute(
        """SELECT business_id, name, category, category_group, latitude, longitude,
                  geoid, source_name, source_url
           FROM businesses
           WHERE latitude IS NOT NULL AND longitude IS NOT NULL""" + clause +
        " LIMIT ?",
        args + (limit,),
    ).fetchall()
    conn.close()
    points = [dict(r) for r in rows]
    # Street address for the map popup, from place_locations (OpenStreetMap).
    lookup = _place_lookup(point["source_url"] for point in points)
    shared = _shared_names()
    for point in points:
        place = lookup.get(_osm_ref(point["source_url"]))
        for key in ("address", "address_basis", "opening_hours", "website", "phone"):
            point[key] = place.get(key) if place else None
        # A name used by more than one place in the county (a chain branch,
        # a bike-share dock): the page's Google Maps link then searches near
        # the dot instead of by name alone.
        point["name_shared"] = (point.get("name") or "").strip().lower() in shared
    # Returns a plain array so the map can iterate it directly.
    return points


_SHARED_NAMES = None


def _shared_names():
    """Lower-cased business names that occur more than once in the county."""
    global _SHARED_NAMES
    if _SHARED_NAMES is None:
        with closing(sqlite3.connect(f"file:{DATABASE_PATH}?mode=ro", uri=True)) as con:
            _SHARED_NAMES = {name for (name,) in con.execute(
                "SELECT LOWER(TRIM(name)) FROM businesses WHERE name IS NOT NULL "
                "GROUP BY LOWER(TRIM(name)) HAVING COUNT(*) > 1")}
    return _SHARED_NAMES


@app.post("/ask")
def ask(q: Question, response: Response = None, request: Request = None):
    # Direct Python checks bypass the HTTP cache. Evaluations can explicitly
    # request fresh model output using Cache-Control: no-cache.
    key = None
    if response is not None:
        key = _cache_key(q)
        cached = None if _bypass_cache(request) or key is None else answer_cache.get(key)
        response.headers['X-CivicLens-Cache'] = 'HIT' if cached is not None else 'MISS'
        if cached is not None:
            return cached
    result = _answer(q)
    if key is not None:
        answer_cache.put(key, result)
    return result


def _cache_key(q):
    # A follow-up's words mean different things in different conversations,
    # so its earlier turns are part of the key. A fresh question's key is
    # unchanged.
    turns = _context_turns(q)
    text = q.question if not turns else json.dumps([turns, q.question.strip()])
    try:
        return answer_cache.key(DATABASE_PATH, MODEL, text)
    except OSError:
        return None


def _bypass_cache(request):
    return request is not None and 'no-cache' in request.headers.get('cache-control', '').lower()


@app.post("/ask/stream")
def ask_stream(q: Question, request: Request = None):
    """The same answer as /ask, sent as newline-delimited JSON.

    While the answer is worked out, one line per step ({"stage": "query"},
    then "database", "answer", and "rewrite" if a draft failed the number
    check), so the page can say what is happening. The last line is
    {"result": <exactly what /ask returns>} or {"error": "..."}.
    """
    key = _cache_key(q)
    cached = None if _bypass_cache(request) or key is None else answer_cache.get(key)
    events = queue.Queue()

    def work():
        progress_listener.set(events.put)
        try:
            result = _answer(q)
            if key is not None:
                answer_cache.put(key, result)
            events.put({"result": result})
        except Exception as exc:  # the page shows its own message
            print(f"CIVICLENS_STREAM_ERROR {type(exc).__name__}: {exc}", flush=True)
            events.put({"error": "The server could not answer this question right now."})
        finally:
            events.put(None)

    if cached is not None:
        events.put({"result": cached})
        events.put(None)
    else:
        threading.Thread(target=copy_context().run, args=(work,), daemon=True).start()

    def lines():
        while (event := events.get()) is not None:
            yield json.dumps(jsonable_encoder(event)) + "\n"

    return StreamingResponse(lines(), media_type="application/x-ndjson", headers={
        "Cache-Control": "no-store", "X-Accel-Buffering": "no",
        "X-CivicLens-Cache": "HIT" if cached is not None else "MISS"})


def _answer_question(q: Question):
    """Plain-English question -> real answer, with the SQL and sources shown."""
    question = q.question.strip()
    if not question:
        return _cannot("Please ask a question.")
    turns = _context_turns(q)
    started = time.perf_counter()

    # 1. Claude writes the query. It never writes the numbers.
    # The database description is the same on every request, so it leads the
    # prompt and is cached; only the question part changes.
    schema_prefix = (
        f"{SCHEMA_DESCRIPTION}\n\n{schema_context(DATABASE_PATH)}\n\n{demographic_context.schema_context(DATABASE_PATH)}\n\n"
        f"{insight_context.schema_context(DATABASE_PATH)}\n\n"
    )
    sql_prompt = _sql_prompt(schema_prefix, question, turns)
    _progress("query")
    try:
        sql = _ask_claude(sql_prompt, max_tokens=SQL_MAX_TOKENS, effort=SQL_EFFORT,
                          cache_prefix=schema_prefix, stage="query_model", timeout=SQL_TIMEOUT)
    except ModelNotConfigured:
        return _cannot("AI answers are not configured. The data is available, but an administrator must configure the model key before questions can run.")
    except ModelTruncated:
        _log_gap(question, "model_truncated")
        return _cannot("That question needed a longer query than I can write in one go. Try asking for one thing at a time.")
    except anthropic.APIConnectionError as exc:
        _log_gap(question, "model_error", type(exc).__name__)
        return _cannot("Could not reach the language model. Please try again in a moment.")
    except Exception as exc:
        _log_gap(question, "model_error", f"{type(exc).__name__}: {exc}")
        return _cannot("The language model did not return a usable answer. Please try again or rephrase the question.")

    if turns:
        # A follow-up is answered as the stand-alone question the model
        # wrote, so everything below (place matching, code-written counts,
        # the answer step) works exactly as for a fresh question.
        restated, sql = _split_restated(sql, question)
        if restated != question:
            asked_question.set(restated)
            question = restated

    if "CANNOT_ANSWER" in sql.upper():
        # The model judged that no installed table can answer this. This is
        # the clearest sign of a dataset worth adding.
        _log_gap(question, "no_data_for_question")
        return _cannot()

    # Several queries may come back: the main one first, then evidence
    # queries for the other factors a decision needs. Each is validated and
    # run exactly like the main one; the model never sees their numbers
    # until the database has produced them.
    sql, supply_request = area_profile.parse_supply(sql)
    sql, profile_request = area_profile.parse_profile(sql)
    sql, evidence_blocks = _evidence_blocks(sql)
    profile_area = _profile_area(question, profile_request)
    supply_used = supply_main = False
    if supply_request is not None:
        # Existing competitors per profile area, counted by code from the
        # model's listing SELECT (see area_profile.supply_sql). With no main
        # query of its own it is the main result; otherwise it is evidence.
        supply = _supply_sql(question, supply_request, profile_area)
        supply_used = bool(supply)
        if supply and not sql.strip():
            sql, supply_main = supply, True
        elif supply:
            evidence_blocks = ([(area_profile.SUPPLY_LABEL + ": " + supply_request["label"], supply)]
                               + list(evidence_blocks))[:MAX_EVIDENCE]
    if not sql.strip() and profile_request is not None and not evidence_blocks:
        # The profile was all the model asked for: it becomes the main result.
        sql, profile_request = area_profile.profile_sql(), None

    # 2. Validate and run it read-only against the real database.
    _progress("database")
    sql = _quote_when_column(sql)
    evidence_blocks = [(label, _quote_when_column(block)) for label, block in evidence_blocks]
    attempt, split_tried = 0, False
    while True:
        try:
            rows, executed_sql = _run_query(sql)
            break
        except UnsafeQuery as exc:
            _log_gap(question, "unsafe_query", str(exc), sql)
            return _cannot("I couldn't safely prepare an answer. Please rephrase the question; this does not mean the data is missing.", sql=sql)
        except sqlite3.Error as exc:
            # Several whole queries written back to back, without their
            # '-- evidence:' lines, are separated by code: the first is the
            # main query, the rest are evidence. No second model call.
            split = None if split_tried else _separate_statements(sql)
            split_tried = True
            if split:
                _log_gap(question, "query_split_locally", str(exc), sql)
                sql, extra = split
                evidence_blocks = (list(evidence_blocks) + extra)[:MAX_EVIDENCE]
                continue
            # A query that SQLite rejects (e.g. ORDER BY a name a UNION does
            # not have) gets one repair: the model sees the error and fixes
            # it. A second failure is reported as before.
            _log_gap(question, "query_error" if attempt else "query_error_repairing", str(exc), sql)
            if attempt or time.perf_counter() - started > REPAIR_DEADLINE:
                return _cannot("I couldn't retrieve the requested information. Please try a more specific question; this does not establish a data gap.", sql=sql)
            _progress("repair")
            try:
                sql = _ask_claude(sql_prompt + f"\n\nThis query failed in SQLite with the error "
                                  f"\"{exc}\":\n{sql}\nWrite a corrected query. Output only the SQL.",
                                  max_tokens=SQL_MAX_TOKENS, effort=SQL_EFFORT,
                                  cache_prefix=schema_prefix, stage="query_model",
                                  timeout=SQL_TIMEOUT)
            except Exception as repair_exc:
                _log_gap(question, "model_error", type(repair_exc).__name__, sql)
                return _cannot("I couldn't retrieve the requested information. Please try a more specific question; this does not establish a data gap.", sql=sql)
            _, sql = _split_restated(sql, question)
            if "CANNOT_ANSWER" in sql.upper():
                _log_gap(question, "no_data_for_question")
                return _cannot()
            sql, repaired_profile = area_profile.parse_profile(sql)
            sql, repaired_evidence = _evidence_blocks(sql)
            sql = _quote_when_column(sql)
            evidence_blocks = evidence_blocks or [(label, _quote_when_column(block))
                                                  for label, block in repaired_evidence]
            profile_request = profile_request or repaired_profile
            attempt, split_tried, supply_main = 1, False, False

    zero_records = False
    if not rows:
        # A query over records (listings, crimes, permits) that finds none
        # has answered the question: there are 0 in the data. Said only when
        # every named place exists; an estimate table that returns nothing
        # means a wrong filter, not 0, so it keeps the old message.
        missing = _missing_places(executed_sql)
        if missing:
            _log_gap(question, "place_not_found", missing, executed_sql)
            return _cannot(f"I couldn't find a place called {missing[0]} in the data. Try a nearby "
                           "neighborhood or district name.", sql=sql)
        if not _counts_records_only(executed_sql):
            _log_gap(question, "no_rows", None, executed_sql)
            return _cannot("No data matched that question.", sql=sql)
        _log_gap(question, "zero_records", None, executed_sql)
        rows, zero_records = [{"matching_records": 0}], True

    rows = _neutral_union_columns(rows, executed_sql)
    # Each listed place gets its street address and map location from
    # place_locations, in code: the model never selects or joins addresses.
    rows, locations = _attach_places(rows, executed_sql)

    evidence = _run_evidence(question, evidence_blocks)
    if profile_request is not None:
        evidence = _run_profile(question, profile_request, profile_area) + evidence
    evidence_sql = "\n".join(item["sql"] for item in evidence)
    notes = _answer_notes(executed_sql, rows, question)
    for item in evidence:
        notes += [note for note in _answer_notes(item["sql"], item["rows"], question) if note not in notes]
    # Tell the user plainly when the list was cut off. It goes first so the
    # page always shows it right under the answer.
    hit_limit = _result_limit(rows, executed_sql, question=question)
    if hit_limit:
        notes = [limited_results_note(hit_limit)] + notes

    # Pass display precision to the model while keeping the raw query values.
    # A yearly series is short and its last years are the point, so the
    # model sees all of it rather than the first 25 rows.
    trend = _trend_visual(executed_sql, rows)
    display_rows = []
    for row in rows[:60 if trend else 25]:
        display_row = dict(row)
        for column, value in row.items():
            if isinstance(value, float):
                if _is_percentage(column):
                    display_row[column] = round(value, 1)
                elif "income" in column:
                    display_row[column] = round(value)
        display_rows.append(display_row)
    display_rows = _with_area_names(display_rows)
    evidence_display = [dict(item, display=_with_area_names([_display_precision(row) for row in item["rows"][:30]]))
                        for item in evidence]
    # Every row the answer may cite a number from: the main query and the evidence.
    citable_rows = display_rows + [row for item in evidence_display for row in item["display"]]
    citable_sql = executed_sql + ("\n" + evidence_sql if evidence_sql else "")
    listing_counts = _grouped_business_counts(question, executed_sql, rows)
    summary = None
    next_step = None
    calculations = []
    if listing_counts and not evidence and not zero_records:
        items = [f"{count:,} {label} listings" for label, count in listing_counts]
        totals = items[0] if len(items) == 1 else ", ".join(items[:-1]) + " and " + items[-1]
        summary = f"OpenStreetMap shows {totals} in the selected area."
    if summary is None and not evidence and not zero_records:
        summary = _place_count(question, executed_sql, rows)
    if summary is None and not evidence and not zero_records:
        summary = _demographic_count(question, executed_sql, rows)
    if summary is None and not evidence and not zero_records:
        summary = _single_listing_count(question, executed_sql, rows)
        # A bare count says nothing about whether it is a lot: the same
        # listings per resident here and in the rest of Silver Spring, by code.
        benchmark = _listing_benchmark(question, executed_sql, rows) if summary else None
        if benchmark:
            item, sentence = benchmark
            summary = f"{summary} {sentence}"
            evidence = evidence + [item]
            citable_sql += "\n" + item["sql"]
    if summary is None:
        answer_prompt = (
            f"Question: {question}\n\n"
            f"These rows came back from the database:\n"
            f"{json.dumps(display_rows, indent=2)}\n\n"
            + "".join(f"Supporting evidence, {item['label']} (another query on the same database):\n"
                      f"{json.dumps(item['display'], indent=2)}\n\n" for item in evidence_display)
            + _filtered_area_note(executed_sql, rows)
            + f"Notes displayed separately: {' '.join(notes)}\n\n"
            + (f"A line chart of these yearly counts is shown under your answer. {trend['note'] or ''} "
               "Never call a change into or out of a year that is not full a rise or a fall; compare "
               "full years. "
               if trend else "")
            + ("Every listed place is shown below your answer in a list with its street address, and "
               "clicking it shows it on the map. Do not repeat addresses in your answer: name a few "
               "places if useful, and say their addresses are in the list below and they are ringed on the map. "
               if locations and sum(1 for place in locations if place) <= MAX_LISTED_PLACES else "") +
            "If two rows are different names for the same area (the same geoid, or identical figures), "
            "treat them as one area called by both names and do not comment on it. "
            "Never state latitude or longitude coordinates. Name an area only by its 'area' "
            "value, written exactly (e.g. 'Northwest Park / Oakview'); never write 'Census tract', 'tract' or a "
            "tract number. "
            + ("Opening hours are OpenStreetMap text as mapped: hours with no day names mean every "
               "day; a missing value means the hours are not mapped (unknown), never that the place "
               "is closed. Say how many places have no hours mapped, using the exact count given "
               "below, instead of leaving them out; never count them yourself. Say hours should "
               "be checked before visiting. "
               if any("opening_hours" in key.lower() for key in rows[0]) else
               "Do not mention opening hours. ") +
            "Never write an age range or any other number that is not a value in the rows "
            "(say 'employed residents', not 'residents aged 16+'). "
            "Lead with the direct answer in everyday language. Open with 'Yes', 'No', 'Maybe' or "
            "'Probably' only when the question itself asks a yes-or-no question or for a decision; "
            "never in front of an answer to what, how many, who, where or which. If the question asks whether data "
            "exists on something specific, answer that first, whatever order the rows are in. "
            "Write category codes as plain words (sports_centre is 'sports centre') and large "
            "numbers with thousands separators. Write every count in digits, never as a word "
            "('6', not 'six'). Never count rows yourself, for example how many of the listed "
            "venues are hotels: state such a count only if a row or the exact totals give it, "
            "otherwise name the items without a number. Never repeat a number from the "
            "question: say 'your event', not 'a 50-person event'. For a yes/no question "
            "with a number in it, answer with the returned figure alone: for 'more than 60 "
            "restaurants?' write 'No: N mapped restaurant listings' with N from the rows, never 'fewer than 60' or "
            "'not more than 60'. Write the next step without "
            "numbers ('call a few of the hotels', not 'call 2-3'). If the question asks for "
            "something the rows cannot show, such as capacity, say plainly that it is missing "
            "and still name the matching places. For a lookup or trend, use one "
            "short sentence with the requested totals or rates. Keep names, margins of error, "
            "and extra numbers in the supporting data unless asked for them. "
            "If a measure is missing, say what is missing before any related fact. "
            "For a decision or planning question, give a brief assessment with the strongest "
            "relevant finding and the key unknown. Then add a separate line starting with "
            "'Next step:' followed by one specific, doable action that helps resolve that unknown. "
            "Say who to contact or where to look, what to ask or observe, and how it helps decide. "
            "For example, if demand is unknown, name a specific thing to ask potential customers. "
            "If planning an event, give the organizer a specific question to ask prospective "
            "attendees that will help choose the topic, venue, or format. Avoid generic advice "
            "like 'do market research' and avoid assuming the user can get private sales data. "
            "Do not add a next step to an ordinary lookup. "
            + ("The neighborhood profile is background for every kind of business: cite only the 2 "
               "measures from it that matter most for this question, never a run-down of its columns, "
               "and for each say in a few words how it bears on this decision (who the customers or "
               "users are, whether they can reach or afford it); leave out a measure whose link you "
               "cannot state, and never cite one that points against your verdict as support. "
               "If the question asks for a decision (whether to do something) or where to do it, open "
               "with a clear verdict (yes, no, or which area) before any figure. Crime per "
               "1,000 residents overstates risk where many people work but few live (high jobs per "
               "1,000 residents): if you cite crime for such an area, say so. "
               if any(item["label"] == area_profile.PROFILE_LABEL for item in evidence) else "")
            + ("The query found no matching records (matching_records is 0). It searched with "
               f"these filter values: {_filter_words(executed_sql)}. Say plainly that none are in "
               "the data for what was asked, in the area asked about, using 0 or 'no', and name "
               "what was searched for in everyday words (bowling alleys, not '%bowl%'); say the "
               "source can be incomplete, so this is not proof that none exist. "
               if zero_records else "")
            + ("When the question asks whether to do something ('should I', 'is it worth', 'would it "
               "work', 'is it a good place for'), the first words of your answer are the verdict itself, "
               "such as 'Yes', 'No', 'Probably', 'Probably not' or 'Maybe', followed by the one-line "
               "reason; when it asks where or which area, they are the name of the area you recommend; "
               "only then the figures, never an area's figures first. When it asks for facts instead "
               "(what, how many, who, which places), answer those directly and do not give a verdict. "
               "Match the verdict's strength to the evidence: 'Yes' or 'No' only when at least two "
               "findings point the same way and none against; 'Probably' or 'Probably not' when they "
               "lean one way; 'Maybe' when they are mixed or the case rests on listing counts alone. "
               "A rate of existing places above the benchmark can mean an established market or more "
               "competition, and one below can mean an opening or a thin market: say which reading you "
               "lean to and which other finding supports it, or say the count alone cannot tell. "
               "Never treat more existing places, by itself, as a reason a new one would succeed. "
               + _sparse_supply_note(rows if supply_main else
                                     next((item["rows"] for item in evidence
                                           if item["label"].startswith(area_profile.SUPPLY_LABEL)), []))
               if supply_used else "")
            + ("Use plain text, under 120 words in total. Supporting evidence is given, so synthesise it: "
               "first a one-sentence direct answer or verdict; then 2-3 short sentences, each giving one "
               "finding that bears on the decision with its comparison (this area vs Silver Spring, the "
               "county or a peer place), using the evidence; then the most important unknown. When the "
               "evidence points both ways, say which way it leans and why. Do not list every number. "
               "Write it as flowing prose: never label the parts ('Verdict:', 'Finding:', 'Unknown:'). "
               if evidence else "Use plain text, under 55 words total. ") +
            "For a business idea, discuss only the requested business type unless the user asks "
            "about related types. Give the mapped count and leave any rating of competition "
            "out unless the results include a meaningful benchmark. Describe map results "
            "as mapped listings. Counts alone cannot establish demand, "
            "foot traffic, event interest, or whether a business is open. Do not call counts a proxy for those measures, even if a returned label does. "
            "Compare areas of different size by the returned rates or shares, never by raw counts: do "
            "not call one area's count more, fewer, higher or lower than the count for a bigger area or "
            "for an area that contains it. If no rate is returned, give each count without saying "
            "which is more. Income and renter share "
            "do not establish housing prices. Put boundary and source caveats only in the separate notes. "
            "Those notes describe the source datasets, not these rows: never call a "
            "returned count countywide or unfiltered because a note mentions the source coverage. "
            "Do not restate them "
            "or claim statistical significance unless the query tested it. Use only "
            "numerical values in the display rows, with digits and without further "
            "rounding. Never do arithmetic yourself. When the answer needs any calculation "
            "(a difference, ratio, share, percentage, percentage-point or percent change, "
            "or a per-person rate), write it as [[calc: expression]] using only numbers that "
            "appear in the rows or the exact totals, with + - * / and parentheses, "
            "and code will compute it exactly. Example: '[[calc: 6475 / 46937 * 100]]% of commuters'. "
            "For a decrease, write the calculation so the result is positive and say 'fell by' "
            "(e.g. 'fell by [[calc: 24.6 - 13.8]] percentage points'), never 'dropped by -10.8'. "
            "Only calculate what is meaningful: never add or average medians, rates, "
            "percentages or margins of error. Do not turn missing rows or a limited list into "
            "zero. Do not mention SQL or databases."
        )
        # Code does all arithmetic, exactly. The model may only describe a
        # calculation over returned numbers; a number it works out itself is
        # rejected by the guard below.
        total_facts, total_values = _exact_totals(rows, executed_sql, question=question)
        if hit_limit:
            known = (f" The full number of matches is {hit_limit['total']:,}; state it."
                     if hit_limit.get("total") else
                     " The full number of matches is unknown; do not guess it.")
            answer_prompt += (
                f" Only the first {hit_limit['shown']:,} matching rows were returned, so the list "
                "is not complete." + known + f" The user sees all {hit_limit['shown']:,} returned rows "
                f"in a table; you are shown only the first {len(display_rows):,}, so never say "
                f"{len(display_rows):,} are shown. Still answer the question: "
                "say plainly that these are the first results, then summarise what they show. "
                "Never present the shown rows as everything."
            )
            total_values = set(total_values) | {float(hit_limit["shown"])}
        elif len(rows) > len(display_rows):
            answer_prompt += (
                f" You are shown the first {len(display_rows):,} of {len(rows):,} rows; the user "
                "can see all of them in the table. Do not describe only the rows you see as if "
                "they were everything."
            )
        if total_facts:
            answer_prompt += (
                " Exact totals already computed from every returned row: "
                + " ".join(total_facts)
                + " If you state a total, use one of these exactly."
            )
        # A count that mixes several kinds of place gets its own breakdown
        # from the database, so the answer names what the places are (5
        # hotels, 2 community centres) rather than a label the model invented.
        breakdown_facts, breakdown_values = _category_breakdowns(executed_sql, rows)
        if breakdown_facts:
            answer_prompt += (
                " Breakdowns by type, counted by the database: " + " ".join(breakdown_facts)
                + " When you mention such a count, give it with this breakdown, e.g. "
                "'8 possible venues: 5 hotels, 2 community centres and 1 events venue'. "
                "Name each kind as the data does. The data has no capacity or meeting-room "
                "information, so call hotels and community centres possible venues and never "
                "call a hotel a conference venue."
            )
            total_values = set(total_values) | breakdown_values
        # Small-area Census estimates have wide margins: code tests which
        # differences are real, so a 10.0% vs 9.9% "highest" is called a tie.
        try:
            with closing(sqlite3.connect(f"file:{DATABASE_PATH}?mode=ro", uri=True)) as con:
                tie_rows = reliability.attach_margins(rows[:len(display_rows)], con)
        except sqlite3.Error:
            tie_rows = rows[:len(display_rows)]
        tie_text, tie_values = reliability.tie_facts(tie_rows,
                                                     [reliability.label_of(r) for r in display_rows])
        if tie_text:
            answer_prompt += tie_text
            total_values = set(total_values) | tie_values
        period_text, period_values = _period_note(executed_sql, rows)
        if period_text:
            answer_prompt += period_text
            total_values = set(total_values) | period_values
        if set(_sql_geoids(executed_sql)) == set(SILVER_SPRING_GEOIDS):
            # Both models misread these as "tracts that may not be Silver
            # Spring", or picked the middle tract as the area's median.
            answer_prompt += (" These rows are the areas this app uses for Silver Spring: "
                              "call them areas of Silver Spring, never places that may lie elsewhere.")
            if any("income" in key.lower() for key in rows[0]):
                answer_prompt += (" The data has no single median income for Silver Spring as a whole: "
                                  "give the range across its areas, and never present one area's value, "
                                  "the middle area or any average as Silver Spring's median.")
        # Partial-year dates come from the source catalog, so they may be said.
        trend_numbers = {float(n) for n in re.findall(r"\d+", (trend or {}).get("note") or "")}
        operands = (_returned_numbers(rows) | _returned_numbers(display_rows) | set(total_values)
                    | {n for item in evidence for n in _returned_numbers(item["rows"])})
        last_sections = None
        calculations = []
        for attempt in range(2):
            if attempt == 0:
                # The data is in: send everything code builds from the rows
                # (map, chart, tables, sources) now, so the page shows it
                # while the sentence is written. The preview has no summary:
                # every number in it is a database value, as in the answer.
                preview = _result(
                    question, executed_sql, rows, locations, listing_counts, evidence,
                    [_no_tract_words(note) for note in notes], citable_sql, None, None, [])
                preview["headline"] = _supply_headline(supply_request, profile_area, rows) if supply_main else None
                _progress("answer", preview=preview)
            else:
                _progress("rewrite")
            try:
                response = _ask_claude(answer_prompt, max_tokens=ANSWER_MAX_TOKENS, effort=ANSWER_EFFORT,
                                       timeout=ANSWER_TIMEOUT)
            except Exception as exc:
                _log_gap(question, "model_error", type(exc).__name__, executed_sql)
                break
            response, calculations = _apply_calculations(_plain_text(response), operands)
            computed = {c["result"] for c in calculations if "result" in c}
            allowed_extra = set(total_values) | computed | trend_numbers
            sections = re.split(r"\s*(?:\*\*)?\bnext steps?(?:\*\*)?\s*:\s*(?:\*\*)?\s*", response, maxsplit=1, flags=re.IGNORECASE)
            candidate = sections[0].strip()
            last_sections = sections
            unverified = []
            if candidate and _uses_returned_numbers(candidate, citable_rows, citable_sql, allowed_extra, unverified):
                summary = candidate
                if len(sections) == 2:
                    next_step = sections[1].strip() or None
                break
            if attempt == 0 and time.perf_counter() - started > REWRITE_DEADLINE:
                # Out of time for a second draft: keep the sentences whose
                # numbers check (below) rather than make the user wait.
                _log_gap(question, "rewrite_skipped_deadline", None, executed_sql)
                break
            if attempt == 0:
                named = ", ".join(unverified)
                answer_prompt += (f" Your last answer stated {named or 'a figure'}, which the rows do not "
                                  "support (a number repeated from the question counts too). Rewrite it: use "
                                  "only figures exactly as returned or [[calc: ...]], give each kind's real count "
                                  "instead of 'a', and never say counts suggest foot traffic, demand or interest. "
                                  "Write it as a fresh answer for the user: never mention a previous answer, a "
                                  "rewrite, or what you can or cannot see. "
                                  "Your last answer was: " + response)
        if summary is None and last_sections:
            # Both attempts stated at least one figure the database did not
            # return. Keep only the sentences whose every number checks, so
            # the rule still holds and the user still gets the parts that do.
            summary = _verified_sentences(last_sections[0], citable_rows, citable_sql, allowed_extra)
            dropped = [s for s in _split_sentences(last_sections[0])
                       if not _uses_returned_numbers(s, citable_rows, citable_sql, allowed_extra)]
            _log_gap(question, "trimmed_answer" if summary else "no_verified_answer",
                     {"dropped_sentences": dropped, "calculations": calculations}, executed_sql)
            summary = _restore_lead(last_sections[0], summary, rows, evidence)
            if summary and len(last_sections) == 2:
                next_step = last_sections[1].strip() or None
        if summary is None:
            summary = "Open the supporting data for the results."
        if next_step and not _uses_returned_numbers(next_step, citable_rows, citable_sql, allowed_extra if last_sections else total_values, claims=False):
            _log_gap(question, "dropped_next_step", next_step, executed_sql)
            next_step = None

    cleaned = _no_meta_sentences(summary)
    if cleaned != summary:
        _log_gap(question, "dropped_meta", {"before": summary, "after": cleaned}, executed_sql)
    summary, next_step = cleaned, _no_meta_sentences(next_step)
    summary = _anchor_dangling_start(summary, rows)
    summary, next_step = _no_tract_words(summary), _no_tract_words(next_step)
    notes = [_no_tract_words(note) for note in notes]
    return _result(question, executed_sql, rows, locations, listing_counts, evidence, notes,
                   citable_sql, summary, next_step, calculations)


def _result(question, executed_sql, rows, locations, listing_counts, evidence, notes,
            citable_sql, summary, next_step, calculations):
    """What /ask returns. Everything except the summary and next step is
    built by code from the returned rows, so the page can show it as soon as
    the data is back (see the "answer" step in /ask/stream)."""
    _table, _headers = _to_label_value(rows)
    highlights, scope, geography = _map_selection(question, executed_sql, rows)
    return {
        "answer": " ".join(filter(None, (summary, next_step, *notes))),
        "summary": summary,
        "next_step": next_step,
        "notes": notes,
        "visual": _answer_visual(executed_sql, rows, listing_counts),
        "statistic": _answer_statistic(rows),
        "supporting_data": _supporting_data(_with_area_names(rows), locations),
        "listing_details": _listing_details(executed_sql, rows),
        "highlight_geoids": highlights,
        "highlight_scope": scope,
        "geography": geography,
        "table": _table,
        "table_headers": _headers,
        "rows": rows,
        "sources": _sources(citable_sql, highlights, rows),
        "sql": executed_sql,
        # Other queries the answer drew on, each with its own rows, so every
        # figure in the answer can be found in a table below it.
        "evidence": [{"label": item["label"], "sql": item["sql"], "rows": item["rows"],
                      "supporting_data": _supporting_data(_with_area_names(item["rows"]))} for item in evidence],
        # Every calculation shown in the answer, with the exact expression
        # over returned numbers, so any figure can be re-checked by hand.
        "calculations": calculations,
    }


# ---------------------------------------------------------------- helpers

def _map_selection(question, executed_sql, rows):
    """Which tracts the map lights up, and how. Depends only on the query and
    its rows, so the page can show it while the answer is still being written."""
    # Aggregate queries (e.g. GROUP BY category) carry no geoid, so fall
    # back to any place named in the question itself.
    highlights = list(dict.fromkeys(str(r["geoid"]) for r in rows
                                    if re.fullmatch(r"24031\d{6}", str(r.get("geoid")))))
    if not highlights:
        highlights = _sql_geoids(executed_sql) or _place_geoids(question)
    # An answer with no place in it is an answer about Silver Spring as a
    # whole, so show that rather than leaving the map inert. The frontend
    # draws this scope softly instead of as a selection.
    if not highlights:
        highlights = list(SILVER_SPRING_GEOIDS)
    # Whether the model filtered to Silver Spring itself or we defaulted to
    # it, the answer is about the area rather than a selection inside it, so
    # the map should wash it rather than light 19 tracts up like results.
    scope = "area" if set(highlights) == set(SILVER_SPRING_GEOIDS) else "selection"
    geography = _answer_geography(executed_sql, rows, highlights)
    if geography['kind'] == 'census_place':
        highlights, scope = [], 'boundary'
    return highlights, scope, geography


# The rewrite step shows the model its own failed draft, and it sometimes
# answers the correction instead of the user ("My last answer was wrong...",
# "I can see only the first part"). Those sentences are about us, not the
# data, so they are dropped. Dropping a sentence never adds a number.
_META_SENTENCE = re.compile(
    r"\b(?:my|the|your)\s+(?:last|previous|earlier|first)\s+(?:answer|response|draft)\b"
    r"|\bI\s+(?:can|could)\s+(?:only\s+)?see\b|\bI\s+(?:am|was)\s+(?:only\s+)?shown\b"
    r"|\brewrit(?:e|ten|ing)\b",
    re.I)


_EVIDENCE_MARK = re.compile(r"^\s*--\s*evidence\s*:\s*(.*)$", re.I | re.M)
MAX_EVIDENCE = 3


def _evidence_blocks(text):
    """Split the model's output into the main query and labelled evidence queries.

    Text before the first '-- evidence:' line is the main query. A block
    with no SQL in it is dropped; the guard still checks every query."""
    text = re.sub(r"```(?:sql)?", "", text or "")
    marks = list(_EVIDENCE_MARK.finditer(text))
    if not marks:
        return text.strip(), []
    main = text[:marks[0].start()].strip()
    blocks = []
    for index, mark in enumerate(marks):
        end = marks[index + 1].start() if index + 1 < len(marks) else len(text)
        body = text[mark.end():end].strip().rstrip(";").strip()
        if re.match(r"(?is)^(?:select|with)\b", body):
            blocks.append((mark.group(1).strip()[:120] or "Supporting evidence", body))
    if not main and blocks:
        # The model labelled its main query too.
        main = blocks.pop(0)[1]
    return main, blocks[:MAX_EVIDENCE]


# Two community tables have a column named `when`, an SQL keyword, so it must
# be written "when". The model often writes it bare, and SQLite rejects the
# whole query, which used to cost a second full model call to repair. Code
# quotes it instead: a bare `when` used as a value (followed by a comparison,
# a comma, a closing bracket, AS ...) is the column; CASE WHEN <expression>
# never is, because a condition follows that keyword.
_WHEN_TABLES = re.compile(r"\b(?:community_crime|community_ped_struck)\b", re.I)
_BARE_WHEN = re.compile(r"(?<![\"\w])(\.?)when\b(?=\s*(?:\)|,|>=|<=|<>|!=|=|<|>|\|\||\bIS\b|\bNOT\b|"
                        r"\bBETWEEN\b|\bAS\b|\bLIKE\b|\bIN\b|\bAND\b|\bOR\b|\bASC\b|\bDESC\b|\bFROM\b|$))", re.I)


def _quote_when_column(sql):
    if not sql or not _WHEN_TABLES.search(sql):
        return sql
    return _BARE_WHEN.sub(lambda m: m.group(1) + '"when"', sql)


_STATEMENT_START = re.compile(r"^[ \t]*(?:WITH|SELECT)\b", re.I | re.M)


def _prepares(sql):
    """True if SQLite accepts `sql` as one whole statement (nothing is run)."""
    try:
        with closing(sqlite3.connect(f"file:{DATABASE_PATH}?mode=ro", uri=True)) as con:
            con.execute("EXPLAIN " + sql)
        return True
    except sqlite3.Error:
        return False


def _separate_statements(sql):
    """Several complete queries written one after another, without the
    '-- evidence:' lines between them, as (main, [(label, query), ...]).

    SQLite rejects the whole text ('syntax error near SELECT'), which used to
    cost a second full model call. The text is cut only where SQLite itself
    accepts the part before the cut as a complete statement, so a sub-SELECT
    or the SELECT after a WITH is never split off. A part with no FROM is not
    data and is dropped. Every part still goes through the guard before it
    runs. None unless at least two queries come out.
    """
    sql = re.sub(r"```(?:sql)?", "", sql or "")
    starts = [m.start() for m in _STATEMENT_START.finditer(sql)] + [len(sql)]
    queries, begin, label = [], None, None
    for start in starts:
        if begin is None:
            begin = start
            continue
        piece = sql[begin:start]
        body = re.sub(r"(?m)^\s*--.*$", "", piece).strip().rstrip(";").strip()
        if body and _prepares(body):
            if re.search(r"\bFROM\b", body, re.I):
                queries.append((label or "Supporting evidence", body))
            comments = re.findall(r"^\s*--\s*(.+)$", piece, re.M)
            label = comments[-1].strip()[:120] if comments else None
            begin = start
    if begin is not None and begin < len(sql):
        return None                        # text left over that is not a query
    if len(queries) < 2:
        return None
    return queries[0][1], queries[1:]


# Tables of individual records: no row back means 0 of them. Estimate tables
# (Census, jobs, rents) are not here: an empty result there is a filter that
# matched nothing, not a zero.
_RECORD_TABLE = re.compile(r"^(?:businesses|place_locations|community_(?!tract_)\w+|county_(?!rental_survey)\w+)$")
_TABLE_REF = re.compile(r"\b(?:FROM|JOIN)\s+\"?([A-Za-z_]\w*)\"?", re.I)
_REAL_TABLES = None


def _real_tables():
    global _REAL_TABLES
    if _REAL_TABLES is None:
        with closing(sqlite3.connect(f"file:{DATABASE_PATH}?mode=ro", uri=True)) as con:
            _REAL_TABLES = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type IN ('table', 'view')")}
    return _REAL_TABLES


def _counts_records_only(sql):
    """True when every database table the query reads (other than places,
    which only names the area) holds individual records, and nothing like
    HAVING could have removed rows that exist."""
    if not sql or re.search(r"\bHAVING\b", sql, re.I):
        return False
    tables = {t for t in _TABLE_REF.findall(sql) if t in _real_tables()} - {"places"}
    return bool(tables) and all(_RECORD_TABLE.match(t) for t in tables)


def _filter_words(sql):
    """The text values a query filtered on (categories, names), for describing
    an empty result. Tract ids are left out."""
    words = [w for w in dict.fromkeys(re.findall(r"'([^']{2,60})'", sql or ""))
             if not re.fullmatch(r"\d{5,}", w)]
    return "; ".join(f"'{w}'" for w in words[:8]) or "(none)"


def _missing_places(sql):
    """Names in the query's place lookups (SELECT geoid FROM places WHERE ...)
    that match no row, so an empty result is not mistaken for a zero."""
    missing = []
    for match in re.finditer(r"\(\s*SELECT\s+(?:DISTINCT\s+)?(?:\w+\.)?geoid\s+FROM\s+places\b", sql or "", re.I):
        depth, end = 0, None
        for index in range(match.start(), len(sql)):
            depth += {"(": 1, ")": -1}.get(sql[index], 0)
            if depth == 0:
                end = index
                break
        if end is None:
            continue
        lookup = sql[match.start() + 1:end]
        try:
            found, _ = _run_query(lookup)
        except (UnsafeQuery, sqlite3.Error):
            continue
        if not found:
            names = re.findall(r"'([^']{2,80})'", lookup)
            missing.append(names[0].strip("%") if names else "that area")
    return missing


def _run_evidence(question, blocks):
    found = []
    for label, block in blocks:
        try:
            rows, executed = _run_query(block)
        except UnsafeQuery as exc:
            _log_gap(question, "unsafe_evidence_query", str(exc), block)
            continue
        except sqlite3.Error as exc:
            _log_gap(question, "evidence_query_error", str(exc), block)
            continue
        if rows:
            found.append({"label": _no_tract_words(label), "sql": executed, "rows": _neutral_union_columns(rows, executed)})
    return found


def _profile_area(question, request):
    """The asked-about area of a '-- profile:' line, as (tract geoids, name).

    The model names the area with a SELECT of its tract geoids; that query
    goes through the same guard as any other. With no area, or if it fails,
    the result is (None, None): every Silver Spring area.
    """
    if not request or not request.get("area_sql"):
        return None, None
    try:
        rows, _ = _run_query(request["area_sql"])
    except (UnsafeQuery, sqlite3.Error) as exc:
        _log_gap(question, "profile_area_error", str(exc), request["area_sql"])
        return None, None
    selected = [str(row.get("geoid")) for row in rows if row.get("geoid")] or None
    # With no name before the SELECT, the place named in it labels the rows,
    # so the answer can say "Long Branch", never "the asked-about area".
    named = re.findall(r"'([^']{2,80})'", request["area_sql"])
    name = request.get("name") or (named[0].strip("%").strip() if named else None)
    return selected, (name or None) if selected else None


def _supply_sql(question, request, area):
    """The code-built supply query, with the rate unit chosen so no rate
    rounds to 0 (per 1,000 residents, or per 10,000 when one would), or None
    if the model's listing SELECT does not run."""
    selected, name = area
    for per in (1000, 10000):
        sql = area_profile.supply_sql(request["listing_sql"], request["label"], selected, name, per)
        try:
            rows, _ = _run_query(sql)
        except (UnsafeQuery, sqlite3.Error) as exc:
            _log_gap(question, "supply_error", str(exc), request["listing_sql"])
            return None
        rates = [row.get(f"listings_per_{per}_residents") for row in rows if row.get("listing_count")]
        if per == 10000 or not any(rate is not None and rate < 0.1 for rate in rates):
            return sql
    return sql


_BENCHMARKS = ("Rest of Silver Spring", "Silver Spring (all 19 areas)")
SPARSE_LISTINGS = 3


def _sparse_supply_note(rows):
    """A prompt note when the supply rows find almost none of this kind in all
    of Silver Spring: then 0 in an area says the category is barely mapped,
    not that there is a gap. Decided from the rows, never the question."""
    rows = [r for r in rows or [] if isinstance(r, dict) and type(r.get("listing_count")) is int]
    whole = next((r for r in rows if r.get("area") == _BENCHMARKS[1]), None)
    rest = next((r for r in rows if r.get("area") == _BENCHMARKS[0]), None)
    # The asked-about area is its group row, or its one tract row; with no
    # area asked about there are only Silver Spring's tract rows.
    groups = [r for r in rows if not r.get("geoid") and r.get("area") not in _BENCHMARKS]
    tracts = [r for r in rows if r.get("geoid")]
    own = sum(r["listing_count"] for r in (groups or (tracts if len(tracts) == 1 else [])))
    if whole is not None:
        # Silver Spring, plus an asked-about area outside it.
        total = whole["listing_count"] + own
    elif rest is not None:
        total = rest["listing_count"] + own
    else:
        return ""
    if total >= SPARSE_LISTINGS:
        return ""
    return ("Almost no listings of this kind are mapped in all of Silver Spring, so this category is "
            "probably under-mapped in OpenStreetMap: do not call a zero a gap, an opening or a lack of "
            "competition, and do not base the verdict on the count; say the map data is too thin to "
            "judge existing supply. ")


def _supply_headline(request, area, rows):
    """A one-line factual headline from the code-built supply rows, shown
    while the full answer is written (the answer replaces it). Every number
    is a value in the rows. None when the rows do not have the usual shape.
    """
    if not request or not rows:
        return None
    per = next((int(k.rsplit("_", 2)[-2]) for k in rows[0] if k.startswith("listings_per_")), None)
    rate_key = f"listings_per_{per}_residents"
    what = re.split(r"\s*[(,:]|\s+in\s+|\s+counted\b|\s+mapped\b", request["label"], maxsplit=1)[0].strip()
    what = re.sub(r"\s+listings?$", "", what).strip()
    if not per or not what or re.search(r"\d", what):
        return None

    def rate(row):
        value = row.get(rate_key)
        return None if value is None else f"{value:g}"
    benchmark = next((r for r in rows if r.get("area") in _BENCHMARKS), None)
    selected, name = area
    if selected and name and benchmark:
        own = next((r for r in rows if r.get("area") == name), None)
        if own is None and len([r for r in rows if r.get("geoid")]) == 1:
            own = next(r for r in rows if r.get("geoid"))
        if own is None or rate(own) is None or rate(benchmark) is None:
            return None
        bench = "the rest of Silver Spring" if benchmark["area"] == _BENCHMARKS[0] else "Silver Spring overall"
        count = own.get("listing_count")
        return (f"{name}: {count:,} mapped listing{'s' if count != 1 else ''} for {what} "
                f"({rate(own)} per {per:,} residents), against {rate(benchmark)} per {per:,} in {bench}.")
    if not selected and benchmark:
        areas = [r for r in _with_area_names([dict(r) for r in rows if r.get("geoid")]) if r.get(rate_key) is not None]
        if not areas or rate(benchmark) is None:
            return None
        top = max(areas, key=lambda r: r[rate_key])
        none = sum(1 for r in areas if not r.get("listing_count"))
        if not top.get("listing_count"):
            return f"No mapped listings for {what} in any Silver Spring area."
        return (f"Silver Spring: {benchmark['listing_count']:,} mapped listings for {what} "
                f"({rate(benchmark)} per {per:,} residents); most per resident in {top['area']} "
                f"({rate(top)}); none mapped in {none:,} of {len(areas):,} areas.")
    return None


def _run_profile(question, request, area=None):
    """The standard neighborhood profile the model asked for with '-- profile'.

    If the area cannot be found, the profile covers all of Silver Spring
    rather than being dropped.
    """
    selected, name = area if area is not None else _profile_area(question, request)
    sql = area_profile.profile_sql(selected, name)
    try:
        rows, executed = _run_query(sql)
    except (UnsafeQuery, sqlite3.Error) as exc:
        _log_gap(question, "profile_error", str(exc), sql)
        return []
    if not rows:
        return []
    return [{"label": area_profile.PROFILE_LABEL, "sql": executed, "rows": rows}]


def _display_precision(row):
    out = dict(row)
    for column, value in row.items():
        if isinstance(value, float):
            if _is_percentage(column):
                out[column] = round(value, 1)
            elif "income" in column or "rent" in column or "value" in column:
                out[column] = round(value)
    return out


_DANGLING_START = re.compile(r"^(?:Those|These|They|Them|That|This|It|Its)\b")


# ------------------------------------------------- periods and lost leads

_ISO_DATE = re.compile(r"^((?:19|20)\d{2})-(\d{2})-(\d{2})")
_DATE_FILTER = re.compile(r"(?:\bwhen\b\"?|\bdate\w*|\byear\w*|strftime\s*\([^)]*\))\s*(?:>=|>|<=|<|BETWEEN|=|IN)", re.I)
PERIOD_NOTE_DAYS = 400


def _period_note(sql, rows):
    """(prompt text, numbers) telling the answer step what period a count of
    dated records covers, when it is more than about a year. Read from the
    dates the query returned or, when it returned none and did not filter by
    date, from the source catalog. ("", set()) otherwise."""
    from datetime import date
    dates = []
    for row in rows or []:
        for key, value in row.items():
            if isinstance(value, str) and re.search(r"earliest|latest|first|last|min|max|when|date", key, re.I):
                m = _ISO_DATE.match(value)
                if m:
                    try:
                        dates.append(date(*map(int, m.groups())))
                    except ValueError:
                        pass
    if not dates and sql and not _DATE_FILTER.search(sql):
        for source in catalog(DATABASE_PATH):
            table = source.get("table_name") or ""
            if source.get("first_record") and re.search(rf"\b{re.escape(table)}\b", sql):
                try:
                    dates += [date.fromisoformat(source["first_record"][:10]), date.fromisoformat(source["last_record"][:10])]
                except (TypeError, ValueError):
                    pass
    if len(dates) < 2:
        return "", set()
    first, last = min(dates), max(dates)
    days = (last - first).days
    if days <= PERIOD_NOTE_DAYS:
        if days < 28:
            return "", set()
        return (f" These counts cover dated records from {first.isoformat()} to {last.isoformat()}: say the "
                "period when you give a count or rate from them (e.g. 'in the 12 months to November 2026')."), \
            {float(first.year), float(last.year), 12.0}
    years = round(days / 365.25)
    text = (f" These counts cover dated records from {first.isoformat()} to {last.isoformat()}, about "
            f"{years} years, not one year. Whenever you give a count or rate from them, say this period "
            "(e.g. 'from 2017 to 2026'), and never present it as a yearly or recent figure.")
    return text, {float(years), float(first.year), float(last.year)}


_VERDICT = re.compile(r"^\s*(Yes|No|Probably not|Probably|Maybe|Likely|Unlikely)\b", re.I)


def _restore_lead(draft, summary, rows, evidence=()):
    """Put the recommended area back when trimming dropped the sentence that
    named it. The number check may cut "Probably X: it has 0 pharmacies for
    5,630 residents" for one figure, leaving an answer that never says where.
    Code then opens with the verdict and the area name, both taken from the
    draft and the area name also from the returned rows. No number is added."""
    if not draft or not summary:
        return summary
    sentences = _split_sentences(draft)[:2]
    verdict = next((m.group(1) for m in (_VERDICT.match(x) for x in sentences) if m), None)
    if not verdict:
        return summary
    names = set()
    for item_rows in [rows, *[item.get("rows") or [] for item in evidence]]:
        for row in _with_area_names([dict(r) for r in item_rows if isinstance(r, dict)]):
            for key in ("area", "area_name", "name", "tract_name", "geography_name"):
                if isinstance(row.get(key), str) and len(row[key]) > 3:
                    names.add(row[key].strip())
    lead = " ".join(sentences)
    named = sorted((n for n in names if n in lead and n not in summary
                    and n not in _BENCHMARKS and not re.search(r"\d", n)), key=len, reverse=True)
    if not named:
        return summary
    opening = f"{verdict[0].upper()}{verdict[1:]}: {named[0]}."
    kept = _split_sentences(summary)
    if kept and re.fullmatch(r"\s*(Yes|No|Probably not|Probably|Maybe|Likely|Unlikely)[.!]?\s*", kept[0], re.I):
        kept = kept[1:]
    return " ".join([opening, *kept])


def _anchor_dangling_start(text, rows):
    """Give an answer back the total it refers to when trimming removed it.

    Dropping a sentence (an unverified figure, or rewrite chatter) can leave
    "Those include 7-Eleven, Aldi..." with nothing for "those" to mean. The
    total comes from the query's own total_count, so no new number appears.
    """
    if not text or not _DANGLING_START.match(text):
        return text
    total = rows[0].get("total_count") if rows else None
    if type(total) is int and total > 0:
        listings = any(key in rows[0] for key in ("name", "category", "osm_amenity", "osm_shop", "osm_leisure", "osm_office", "osm_tourism", "osm_craft"))
        return f"The data returned {total:,} {'matching mapped listings' if listings else 'matching results'}. {text}"
    # No total to anchor it: the opening sentence points at a figure that was
    # trimmed ("That makes it 1.8 times..."), so it is dropped if others remain.
    sentences = _split_sentences(text)
    return " ".join(sentences[1:]) if len(sentences) > 1 else text


def _no_meta_sentences(text):
    if not text:
        return text
    kept = [s for s in _split_sentences(text) if not _META_SENTENCE.search(s)]
    return " ".join(kept) or text

_PLACE_NAME_CACHE = {}


def _place_names_by_geoid():
    """geoid -> the names people actually use for it, districts first."""
    if _PLACE_NAME_CACHE:
        return _PLACE_NAME_CACHE
    try:
        conn = sqlite3.connect(f"file:{DATABASE_PATH}?mode=ro", uri=True)
        for geoid, name in conn.execute(
            """SELECT geoid, name FROM places WHERE kind != 'planning area'
               ORDER BY CASE WHEN kind = 'district' THEN 0 ELSE 1 END, name"""
        ):
            _PLACE_NAME_CACHE.setdefault(geoid, []).append(name)
        conn.close()
    except sqlite3.Error:
        pass
    return _PLACE_NAME_CACHE


_AREA_LABELS = {}
_TRACT_NAME = re.compile(r"^\s*census tract\s+(\d+(?:\.\d+)?)\b", re.I)


def _area_labels():
    """geoid -> what to call a Census tract on screen. Never "Census Tract 7016.02".

    1. The neighbourhoods inside it, districts first ("Northwest Park / Oakview").
    2. Else the closest named place, if within 1 km ("near Oakview").
    3. Else the town most of its mapped business addresses give, with the most
       common street so two areas of one town differ ("Gaithersburg, around
       Quince Orchard Road").
    4. Else "near" the town of the closest area that has one.
    """
    if _AREA_LABELS:
        return _AREA_LABELS
    try:
        with closing(sqlite3.connect(f"file:{DATABASE_PATH}?mode=ro", uri=True)) as conn:
            tracts = conn.execute("SELECT geoid, centroid_latitude, centroid_longitude FROM tract_data").fetchall()
            points = conn.execute("SELECT name, latitude, longitude FROM places "
                                  "WHERE latitude IS NOT NULL AND longitude IS NOT NULL").fetchall()
            addresses = conn.execute(
                "SELECT b.geoid, pl.address FROM businesses b JOIN place_locations pl "
                "ON pl.source_url = b.source_url WHERE b.geoid IS NOT NULL AND pl.address LIKE '%, MD%'").fetchall()
    except sqlite3.Error:
        return _AREA_LABELS

    def km(lat1, lon1, lat2, lon2):
        return math.hypot((lat1 - lat2) * 111.0, (lon1 - lon2) * 111.0 * math.cos(math.radians(lat1)))

    towns, streets = {}, {}
    for geoid, address in addresses:
        parts = [part.strip() for part in address.split(",")]
        town = next((parts[i - 1] for i, part in enumerate(parts) if i and re.match(r"MD\b", part)), None)
        street = re.sub(r"^\d+[A-Za-z-]*\s+", "", parts[0]).replace("_", " ")
        if town:
            towns.setdefault(geoid, Counter())[town] += 1
        if street and street != parts[0]:
            streets.setdefault(geoid, Counter())[street] += 1

    names = _place_names_by_geoid()
    labels = {}
    for geoid, lat, lon in tracts:
        if names.get(geoid):
            # Slashes keep one area one unit in a list of several areas.
            labels[geoid] = " / ".join(list(dict.fromkeys(names[geoid]))[:3])
            continue
        if lat is not None and points:
            name, plat, plon = min(points, key=lambda p: km(lat, lon, p[1], p[2]))
            if km(lat, lon, plat, plon) <= 1.0:
                labels[geoid] = f"near {name}"
                continue
        if towns.get(geoid):
            town = towns[geoid].most_common(1)[0][0]
            street = streets.get(geoid) and streets[geoid].most_common(1)[0][0]
            labels[geoid] = f"{town}, around {street}" if street else f"{town} area"
    for geoid, lat, lon in tracts:
        if geoid not in labels and lat is not None:
            known = [(g, la, lo) for g, la, lo in tracts if towns.get(g) and la is not None]
            if known:
                g = min(known, key=lambda t: km(lat, lon, t[1], t[2]))[0]
                labels[geoid] = f"near {towns[g].most_common(1)[0][0]}"
    # Long roads cross several areas ("Silver Spring, around Georgia
    # Avenue"). Tell repeats apart by their second street, then by direction
    # from the middle of the areas that share the name.
    centres = {g: (la, lo) for g, la, lo in tracts if la is not None}
    for attempt in ("street", "direction"):
        groups = {}
        for geoid, label in labels.items():
            groups.setdefault(label, []).append(geoid)
        for label, geoids in groups.items():
            if len(geoids) < 2:
                continue
            for geoid in geoids:
                if attempt == "street" and ", around " in label and len(streets.get(geoid, ())) > 1:
                    labels[geoid] = f"{label} and {streets[geoid].most_common(2)[1][0]}"
                elif attempt == "direction" and geoid in centres:
                    mid_lat = sum(centres[g][0] for g in geoids if g in centres) / len(geoids)
                    mid_lon = sum(centres[g][1] for g in geoids if g in centres) / len(geoids)
                    north = (centres[geoid][0] - mid_lat) * 111.0
                    east = (centres[geoid][1] - mid_lon) * 111.0 * math.cos(math.radians(mid_lat))
                    heading = ["east", "north-east", "north", "north-west", "west",
                               "south-west", "south", "south-east"][round(math.degrees(math.atan2(north, east)) / 45) % 8]
                    labels[geoid] = f"{label} ({heading})"
    _AREA_LABELS.update(labels)
    return _AREA_LABELS


def _tract_geoids_by_name():
    """"7016.02" -> geoid, for rows that carry a tract name but no geoid."""
    return {str(int(geoid[5:9])) + ("." + geoid[9:] if geoid[9:] != "00" else ""): geoid
            for geoid in _area_labels()}


def _with_area_names(rows):
    """Rows as the model sees them: each tract named by its area, no tract numbers.

    "Census Tract 7016.02; Montgomery County; Maryland" becomes "Northwest Park
    / Oakview", so the answer can only name the area. A row with a geoid
    but no tract name gets an "area" value instead.
    """
    labels, by_number = _area_labels(), _tract_geoids_by_name()
    out = []
    for row in rows:
        new, named = {}, False
        for key, value in row.items():
            if key in ("tract_code", "source_tract_id"):
                continue
            match = _TRACT_NAME.match(value) if isinstance(value, str) else None
            if match:
                number = match.group(1)
                # A 2010 tract ("7016") was later split ("7016.01", "7016.02"):
                # name it by the first current area it became.
                parts = [g for n, g in sorted(by_number.items()) if n.startswith(number + ".")]
                geoid = (str(row.get("geoid") or "") or by_number.get(number)
                         or next((g for g in parts if not labels.get(g, "near").startswith("near")), "")
                         or next(iter(parts), ""))
                if labels.get(geoid):
                    new["area" if key == "tract_name" else key] = labels[geoid]
                    named = True
                    continue
            new[key] = value
        geoid = str(row.get("geoid") or "")
        if not named and labels.get(geoid):
            new = {"area": labels[geoid], **new}
        out.append(new)
    return out


_TRACT_WORDS = [(re.compile(r"\bcensus tracts\b", re.I), "Census areas"),
                (re.compile(r"\bcensus tract\b", re.I), "Census area"),
                (re.compile(r"\btracts\b"), "areas"), (re.compile(r"\btract\b"), "area"),
                (re.compile(r"\bTracts\b"), "Areas"), (re.compile(r"\bTract\b"), "Area")]


def _no_tract_words(text):
    """Last line of defence: an answer never says "tract" to a reader."""
    if not text:
        return text
    for pattern, plain in _TRACT_WORDS:
        text = pattern.sub(plain, text)
    return text


def _grouped_business_counts(question, sql, rows):
    """Read comparable listing counts from the returned rows."""
    if not (re.match(r"^how many\b", question, re.IGNORECASE)
            and re.search(r"\bbusinesses\b", sql, re.IGNORECASE)
            and re.search(r"\bcount\s*\(", sql, re.IGNORECASE)
            and 1 <= len(rows) <= 6):
        return None
    if re.search(r"\b(compare|versus|trend|between|which|names?|list them|by tract|by neighborhood)\b", question, re.IGNORECASE):
        return None
    types = [row.get("category") for row in rows]
    if not all(isinstance(category, str) and category.strip() for category in types):
        return None
    if len(set(types)) != len(types) or any("geoid" in row for row in rows):
        return None
    items = []
    for row, category in zip(rows, types):
        counts = [value for key, value in row.items()
                  if (key == "count" or key.endswith("_count")) and type(value) is int and value >= 0]
        if len(counts) != 1:
            return None
        label = "café" if category == "cafe" else category.replace("_", " ")
        items.append((label, counts[0]))
    return items


def _place_count(question, sql, rows):
    """Render a direct Census place lookup without adding a numerical claim."""
    if not (re.match(r"^how many\b", question, re.IGNORECASE) and len(rows) == 1
            and re.search(r"\bfrom\s+place_data\b", sql, re.IGNORECASE)
            and not re.search(r"\b(join|union|tract_data|tract_history|industry_employment)\b", sql, re.IGNORECASE)
            and not re.search(r"\b(compare|versus|between|and|by)\b", question, re.IGNORECASE)):
        return None
    row = rows[0]
    estimates = [column for column in ("female_count", "male_count", "population_count")
                 if type(row.get(column)) is int and row[column] >= 0]
    # A sex count may come with the total population, its denominator.
    if len(estimates) == 2 and "population_count" in estimates:
        estimates.remove("population_count")
    geoid = re.findall(r"\bgeoid\s*=\s*'(\d+)'", sql, re.I)
    if not estimates and len(set(geoid)) == 1:
        # The query renamed the column (female_count AS female_estimate):
        # read the place's own row and take the estimate whose value it returned.
        with sqlite3.connect(f'file:{DATABASE_PATH}?mode=ro', uri=True) as con:
            con.row_factory = sqlite3.Row
            found = con.execute("SELECT female_count, female_margin_of_error, male_count, male_margin_of_error, "
                                "population_count, population_margin_of_error FROM place_data WHERE geoid = ?",
                                (geoid[0],)).fetchone()
        returned = {v for v in row.values() if type(v) is int}
        matches = [c for c in ("female_count", "male_count", "population_count")
                   if found and found[c] in returned]
        if len(matches) == 2 and "population_count" in matches:
            matches.remove("population_count")
        if len(matches) == 1:
            estimates = matches
            row = {k: found[k] for k in found.keys()}
    if len(estimates) != 1:
        return None
    column = estimates[0]
    estimate = f"{row[column]:,}"
    moe = row.get(column.removesuffix("_count") + "_margin_of_error")
    margin = f" (margin of error ±{moe:,})" if type(moe) is int and moe >= 0 else ""
    if column == "population_count":
        return f"Silver Spring has an estimated population of {estimate} people{margin}."
    sex = column.removesuffix("_count")
    prefix = "Self-identified gender is not measured by this dataset. " if re.search(r'identif|gender', question, re.I) else ''
    total = row.get("population_count")
    share = (f", {100 * row[column] / total:.1f}% of the {total:,} residents"
             if type(total) is int and total > 0 else "")
    return prefix + f"The Census estimates that {estimate} Silver Spring residents are classified as {sex}{margin}{share}."


def _demographic_count(question, sql, rows):
    """Format one fully covered returned demographic estimate without inference."""
    if not (re.match(r'^how many\b', question, re.I) and len(rows) == 1
            and 'demographic_estimates' in sql.lower()):
        return None
    row = rows[0]
    value = row.get('estimate')
    if type(value) is not int or value < 0 or not row.get('label') or not row.get('acs_vintage'):
        return None
    if row.get('available_tracts') != row.get('requested_tracts'):
        return None
    if re.search(r'\bsum\s*\(', sql, re.I) and row.get('requested_tracts') is None:
        return None
    if demographic_context.is_place(sql, rows):
        area = 'the official Silver Spring Census place'
    else:
        with sqlite3.connect(f'file:{DATABASE_PATH}?mode=ro', uri=True) as con:
            names = [r[0] for r in con.execute('SELECT DISTINCT name FROM places ORDER BY LENGTH(name) DESC')]
        place = next((name for name in names if name.lower() in question.lower()), None)
        area = 'the area used to approximate ' + place if place else 'the selected areas'
    label = ', '.join(reversed(str(row['label']).split(' > ')))
    return f"{row['acs_vintage']} estimates {value:,} residents classified as {label} in {area}."


def _answer_geography(sql, rows, highlights):
    """Separate official place estimates from a place-name point's tract."""
    text = sql.lower()
    point_or_tract = re.search(r'\b(?:businesses|tract_data|tract_history|community_\w+)\b', text)
    official = 'place_data' in text or ('industry_employment' in text and _official_industry(text, rows)) or demographic_context.is_place(sql, rows)
    returned_ids = {str(r['geoid']) for r in rows if r.get('geoid') is not None}
    mixed = re.search(r'\bunion\b', text) or any(r.get('geography_type') not in (None, 'place') for r in rows)
    if official and not point_or_tract and not mixed and returned_ids <= {'2472450'}:
        return {'kind': 'census_place', 'id': '2472450', 'label': 'Silver Spring Census place',
                'approximate': False, 'boundary_url': '/boundary'}
    return {'kind': 'tract_approximation', 'geoids': highlights,
            'label': 'Whole Census areas', 'approximate': True}


def _single_listing_count(question, sql, rows):
    """Avoid a second model call for an unambiguous single count."""
    if not (re.match(r'^how many\b', question, re.I) and len(rows) == 1
            and re.search(r'\bfrom\s+businesses\b', sql, re.I)
            and not re.search(r'\b(?:union|group\s+by|join)\b', sql, re.I)):
        return None
    counts = [(key, value) for key, value in rows[0].items()
              if (key == 'count' or key.endswith('_count')) and type(value) is int]
    if len(counts) != 1:
        return None
    key, count = counts[0]
    label = key.removesuffix('_count').removesuffix('_listing').replace('_', ' ')
    if label in ('count', 'business', 'listing'):
        # A generic column name: name what the query actually filtered on
        # (osm_amenity = 'restaurant' -> "restaurant"), so 43 restaurants are
        # never described as 43 businesses. Only one exact filter qualifies.
        filters = re.findall(r"\b(?:osm_amenity|osm_shop|osm_leisure|osm_tourism|osm_office|osm_craft|category)\s*=\s*'([a-z_]+)'", sql, re.I)
        if len(set(filters)) != 1:
            # A pattern filter (category LIKE '%bowl%') has no exact name in
            # code; "0 mapped business listings" would not say what was
            # counted, so the answer step writes this one.
            return None
        label = filters[0].replace('_', ' ')
    with sqlite3.connect(f'file:{DATABASE_PATH}?mode=ro', uri=True) as con:
        names = [r[0] for r in con.execute('SELECT DISTINCT name FROM places ORDER BY LENGTH(name) DESC')]
    name = next((n for n in names if n.lower() in question.lower()), None)
    area = f'the area used to approximate {name}' if name else 'the selected areas'
    return f'There are {count:,} mapped {label} listings in {area}.'


def _top_level_split(text, word):
    """Split text on a keyword outside parentheses and quotes."""
    parts, depth, quote, start = [], 0, False, 0
    pattern = re.compile(rf"\b{word}\b", re.I)
    i = 0
    while i < len(text):
        ch = text[i]
        if ch == "'":
            quote = not quote
        elif not quote and ch == "(":
            depth += 1
        elif not quote and ch == ")":
            depth -= 1
        elif not quote and depth == 0:
            match = pattern.match(text, i)
            if match and (i == 0 or not (text[i - 1].isalnum() or text[i - 1] == "_")):
                parts.append(text[start:i])
                start = i = match.end()
                continue
        i += 1
    parts.append(text[start:])
    return [part.strip() for part in parts]


_AREA_FILTER = re.compile(r"^(?:\w+\.)?geoid\s*(?:=\s*'(\d{11})'|IN\s*\((.*)\))$", re.I | re.S)


def _listing_benchmark(question, sql, rows):
    """For "how many X in <area>", the same listings counted per resident in
    the area and in the rest of Silver Spring, by the code-built supply query.

    The count query's WHERE is split, in code, into its area filter (a geoid
    condition) and the rest (what is counted). Returns (evidence item,
    sentence) or None. The sentence's rates are values in the supply rows,
    and it is used only when the supply query recounts the area to exactly
    the number already on screen.
    """
    text = sql.strip().rstrip(';')
    match = re.search(r"\bFROM\s+businesses(?:\s+(?:AS\s+)?(?!WHERE\b)(\w+))?\s+WHERE\s+(.+)$", text, re.I | re.S)
    counts = [v for k, v in rows[0].items() if (k == 'count' or k.endswith('_count')) and type(v) is int]
    if not match or len(rows) != 1 or len(counts) != 1 or re.search(r"\b(?:ORDER|LIMIT|GROUP|HAVING)\b", match[2], re.I):
        return None
    where = match[2]
    if len(_top_level_split(where, "OR")) != 1:
        return None
    terms = _top_level_split(where, "AND")
    areas = [(i, _AREA_FILTER.match(t)) for i, t in enumerate(terms) if _AREA_FILTER.match(t)]
    if len(areas) != 1 or len(terms) < 2:
        return None
    index, found = areas[0]
    rest = " AND ".join(t for i, t in enumerate(terms) if i != index)
    if re.search(r"\bgeoid\b", rest, re.I):
        return None
    inner = found[2] or ""
    if found[1]:
        selected = [found[1]]
    elif re.match(r"^\s*(?:select|with)\b", inner, re.I):
        try:
            area_rows, _ = _run_query(inner)
        except (UnsafeQuery, sqlite3.Error):
            return None
        selected = [str(r.get("geoid")) for r in area_rows if r.get("geoid")]
    else:
        selected = re.findall(r"'(\d{11})'", inner)
    selected = list(dict.fromkeys(selected))
    if not selected or set(selected) >= set(SILVER_SPRING_GEOIDS):
        return None
    with sqlite3.connect(f'file:{DATABASE_PATH}?mode=ro', uri=True) as con:
        names = [r[0] for r in con.execute('SELECT DISTINCT name FROM places ORDER BY LENGTH(name) DESC')]
    name = next((n for n in names if n.lower() in question.lower()), None)
    alias = f" {match[1]}" if match[1] else ""
    listing_sql = f"SELECT geoid, name, source_url FROM businesses{alias} WHERE {rest}"
    label = next((v for k, v in rows[0].items() if k in ("label", "metric", "counted") and isinstance(v, str)),
                 None) or "Matching listings"
    supply = _supply_sql(question, {"listing_sql": listing_sql, "label": label}, (selected, name))
    if not supply:
        return None
    try:
        supply_rows, executed = _run_query(supply)
    except (UnsafeQuery, sqlite3.Error):
        return None
    per = next((int(k.rsplit("_", 2)[-2]) for k in supply_rows[0] if k.startswith("listings_per_")), None) if supply_rows else None
    if not per:
        return None
    rate_key = f"listings_per_{per}_residents"
    own = (next((r for r in supply_rows if not r.get("geoid") and r.get("area") not in _BENCHMARKS), None)
           if len(selected) > 1 else next((r for r in supply_rows if r.get("geoid")), None))
    bench = next((r for r in supply_rows if r.get("area") in _BENCHMARKS), None)
    if (not own or not bench or own.get("listing_count") != counts[0]
            or own.get(rate_key) is None or bench.get(rate_key) is None):
        return None
    where_bench = "the rest of Silver Spring" if bench["area"] == _BENCHMARKS[0] else "Silver Spring overall"
    sentence = (f"That is {own[rate_key]:g} per {per:,} residents, against {bench[rate_key]:g} per "
                f"{per:,} in {where_bench}.")
    item = {"label": f"{area_profile.SUPPLY_LABEL}: {label}", "sql": executed,
            "rows": _neutral_union_columns(supply_rows, executed)}
    return item, sentence


# The page lists an answer's places only up to this many (page/script.js
# MAX_ANSWER_PLACES); past it the answer must not point at a list.
MAX_LISTED_PLACES = 60


def _listing_details(sql, rows=None):
    """Expose the records behind a count, using the count's own filter.

    "How many restaurants are in Fenton Village?" returns one number. The
    same WHERE clause, run again, lists the places that number counted, so
    the page can name them and ring them on the map. A single COUNT(*) over
    businesses or venues qualifies, ungrouped or grouped ("cafes and bars":
    one count per kind, and the list must add up to their sum). Anything
    else (COUNT(DISTINCT), JOIN, UNION, HAVING, several counts) could list a
    different set than the figures on screen. A code-built supply query
    (decision questions) is handled by _supply_listing_details.
    """
    supply = _supply_listing_details(sql, rows)
    if supply is not None:
        return supply
    text = sql.strip().rstrip(';')
    if (len(re.findall(r'\bCOUNT\s*\(', text, re.I)) != 1
            or not re.search(r'\bCOUNT\s*\(\s*\*\s*\)', text, re.I)
            or not re.match(r'^SELECT\b', text, re.I)
            or re.search(r'\bCOUNT\s*\(\s*DISTINCT\b', text, re.I)
            or re.search(r'\b(?:join|union|having)\b', text, re.I)):
        return None
    grouped = bool(re.search(r'\bgroup\s+by\b', text, re.I))
    match = re.search(r'\bFROM\s+(businesses|community_venues)(?:\s+(?:AS\s+)?(?!WHERE\b)(\w+))?\s+WHERE\s+(.+)',
                      text, re.I | re.S)
    if not match or len(re.findall(r'\bFROM\b', text[:match.start()], re.I)):
        return None
    table, alias = match[1].lower(), match[2] or ''
    where = re.sub(r'\s+(?:GROUP\s+BY|ORDER\s+BY|LIMIT)\b.*$', '', match[3], flags=re.I | re.S)
    extra = ', website AS venue_website' if table == 'community_venues' else ''
    try:
        records, _ = _run_query(f'SELECT name, category, geoid, source_url, latitude, longitude{extra} FROM {table} {alias} WHERE ' + where, max_rows=201)
    except (UnsafeQuery, sqlite3.Error):
        return None
    # The list must be the set the answer counted. If the returned count
    # and the re-run disagree, show nothing rather than a different set.
    if grouped:
        # Every group's count must be there, and the list must be their sum:
        # a LIMIT or a filtered-out group would leave the two apart.
        per_row = [[value for key, value in row.items()
                    if type(value) is int and (key == 'count' or key.endswith('_count'))] for row in rows or ()]
        if not per_row or any(len(counts) != 1 for counts in per_row):
            return None
        if len(records) != sum(counts[0] for counts in per_row):
            return None
    else:
        counts = [value for key, value in (rows[0].items() if rows and len(rows) == 1 else ())
                  if type(value) is int and (key == 'count' or key.endswith('_count'))]
        if len(counts) == 1 and len(records) <= 200 and len(records) != counts[0]:
            return None
    return _with_place_details(records)


def _with_place_details(records):
    """Address, hours, website and phone for each record, then the shape the page reads."""
    lookup = _place_lookup(record.get('source_url') for record in records[:200])
    for record in records[:200]:
        place = lookup.get(_osm_ref(record.get('source_url')))
        for key in ('address', 'address_basis', 'opening_hours', 'website', 'phone'):
            record[key] = place.get(key) if place else None
        venue_website = record.pop('venue_website', None)
        if not record.get('website') and venue_website:
            record['website'] = venue_website
    return {'rows': records[:200], 'truncated': len(records) > 200}


# The listing step of area_profile.supply_sql, exactly as that code writes it.
_SUPPLY_LISTING = re.compile(
    r"^WITH listing AS \(\n  SELECT DISTINCT geoid, name, source_url FROM \(\n(?P<listing>.+?)\n  \) "
    r"WHERE geoid IS NOT NULL\n\), tract AS \(", re.S)


def _supply_listing_details(sql, rows):
    """The places a decision answer counted, for the answer's own area.

    "Should I open a bookstore in Fenton Village?" runs the code-built supply
    query: listings per area plus a benchmark. Its one-row-per-tract rows are
    the asked-about tracts (every Silver Spring tract when no area was
    asked). The same listing SELECT, limited to those tracts, lists the
    places behind those counts. Returns None when the query is not a supply
    query, and an empty list when the recount disagrees with the counts on
    screen, so nothing different is ever ringed.
    """
    match = _SUPPLY_LISTING.match(sql.strip())
    if not match:
        return None
    tract_rows = [row for row in rows or () if row.get('geoid') and type(row.get('listing_count')) is int]
    geoids = [str(row['geoid']) for row in tract_rows]
    if not geoids or not all(re.fullmatch(r'\d{11}', g) for g in geoids):
        return {'rows': [], 'truncated': False}
    expected = sum(row['listing_count'] for row in tract_rows)
    inside = ", ".join(f"'{g}'" for g in geoids)
    try:
        listed, _ = _run_query(f"SELECT DISTINCT geoid, name, source_url FROM (\n{match['listing']}\n) "
                               f"WHERE geoid IN ({inside})", max_rows=201)
    except (UnsafeQuery, sqlite3.Error):
        return {'rows': [], 'truncated': False}
    if len(listed) > 200:
        return {'rows': [], 'truncated': True}
    if len(listed) != expected:
        return {'rows': [], 'truncated': False}
    urls = [row['source_url'] for row in listed if row.get('source_url')]
    found = {}
    if urls:
        marks = ", ".join("?" * len(urls))
        with sqlite3.connect(f'file:{DATABASE_PATH}?mode=ro', uri=True) as con:
            con.row_factory = sqlite3.Row
            for table, extra in (('community_venues', ', website AS venue_website'), ('businesses', '')):
                for place in con.execute(f"SELECT name, category, geoid, source_url, latitude, longitude{extra} "
                                         f"FROM {table} WHERE source_url IN ({marks})", urls):
                    found[(place['source_url'], place['name'], place['geoid'])] = dict(place)
    records = []
    for row in listed:
        place = found.get((row.get('source_url'), row.get('name'), row.get('geoid')))
        if not place:
            # A place that cannot be found again cannot be ringed; show none
            # rather than fewer than the answer counted.
            return {'rows': [], 'truncated': False}
        records.append(dict(place))
    return _with_place_details(records)


def _is_percentage(column):
    return any(word in column.lower() for word in ("pct", "percent", "share"))


_HIDDEN_FIELDS = {"geoid", "source_url", "state_fips", "county_fips", "tract_code",
                  "latitude", "longitude", "centroid_latitude", "centroid_longitude",
                  "business_id", "geography_type", "duplicate_source_url", "geometry_geojson",
                  "period_start", "period_end", "address_basis",
                  # The same list total on every row; the answer states it once.
                  "total_count"}

_COLUMN_LABELS = {
    "population_count":                    "residents",
    "female_count":                        "female residents (Census sex)",
    "male_count":                          "male residents (Census sex)",
    "employed_residents":                  "employed residents",
    "foreign_born_count":                  "foreign-born residents",
    "median_income":                       "median household income",
    "english_only_at_home_count":          "speak only English at home",
    "non_english_at_home_count":           "speak another language at home",
    "age_18_34_count":                     "residents aged 18-34",
    "occupied_housing_units_count":        "occupied homes",
    "renter_occupied_housing_units_count": "rented homes",
    "public_transit_commuter_count":       "commute by public transit",
    "total_commuter_count":                "commuters",
    "land_area_square_meters":             "sq. meters of land",
    "business_count":                      "businesses",
    "count":                               "businesses",
}
_COLUMN_LABELS.update({
    "acs_vintage": "Census survey years",
    "listing_count": "Mapped listings",
    "measure_label": "Measure",
    "estimate": "Estimate",
    "margin_of_error": "Margin of error (±)",
    "transit_pct": "Public transit commute share",
    "transit_commuters": "Public transit commuters",
    "population_margin_of_error": "Margin of error (±)",
    "female_margin_of_error": "Margin of error (±)",
    "male_margin_of_error": "Margin of error (±)",
})


def _column_label(column):
    # Upper-case the first letter only: str.capitalize() would turn "ACS"
    # into "acs" and "OpenStreetMap" into "Openstreetmap".
    label = _COLUMN_LABELS.get(column, re.sub(r"\bpct\b", "%", column.replace("_", " "))).strip()
    return label[:1].upper() + label[1:]


# Query-written labels carry database jargon ("Restaurants (OSM
# amenity=restaurant)", "Silver Spring CDP"). Say it in words instead.
_JARGON = [
    (re.compile(r"\s*\(OSM\s+(?:amenity|shop|leisure|tourism|office|craft)\s*=\s*[\w;|_-]+\)", re.I), " (OpenStreetMap listings)"),
    (re.compile(r"\bOSM\b"), "OpenStreetMap"),
    (re.compile(r"\bCDP\b"), "(official Census boundary)"),
]


def _plain_label(text):
    for pattern, replacement in _JARGON:
        text = pattern.sub(replacement, text)
    return text


def _display_value(column, value):
    if value is None:
        return "Not available"
    if type(value) not in (int, float):
        text = str(value)
        if column in {'metric', 'label'}:
            text = re.sub(r'\s*\(foot[- ]traffic proxy\)', '', text, flags=re.I).replace('_', ' ')
            text = ', '.join(reversed(text.split(' > ')))
        if column in {'metric', 'label', 'measure', 'measure_label'}:
            text = _plain_label(text)
        return text if len(text) <= 180 else text[:180] + '… (full text below)'
    if _is_percentage(column):
        return f"{value:.1f}%"
    if "income" in column:
        return f"${value:,.0f}"
    return f"{value:,.1f}" if isinstance(value, float) else f"{value:,}"


def _supporting_data(rows, locations=None):
    columns = list(dict.fromkeys(key for row in rows for key in row
                                 if key not in _HIDDEN_FIELDS and "geoid" not in key.lower()))

    def shown(column, value):
        value = _display_value(column, value)
        # Labels the query wrote ("Bookstores in Fenton Village mapped tracts").
        # Names, addresses, hours and links are left exactly as published.
        own_text = re.search(r"name|address|street|hours|website|phone|url|cuisine", column, re.I)
        return _no_tract_words(value) if isinstance(value, str) and not own_text else value

    data = {
        "columns": [_no_tract_words(_column_label(column)) for column in columns],
        "rows": [[shown(column, row.get(column)) for column in columns] for row in rows],
    }
    # One entry per row, aligned with "rows": where that place is, so the page
    # can show it on the map. None for rows that are not a single place.
    if locations and any(locations):
        data["locations"] = locations
    return data


def _answer_statistic(rows):
    if len(rows) != 1:
        return None
    counts = [(key, value) for key, value in rows[0].items()
              if (key in {'count', 'estimate'} or key.endswith('_count')) and type(value) is int and value >= 0
              # How many tracts went into a figure is method, not the answer.
              and not key.startswith('tract')]
    if len(counts) != 1:
        return None
    key, value = counts[0]
    return {'value': value, 'label': _no_tract_words(_display_value('label', rows[0]['label']) if key == 'estimate' and rows[0].get('label') else _column_label(key))}


_YEAR_COLUMN = re.compile(r"(?:^|_)(?:year|yr)$", re.I)
_DATE_TEXT = re.compile(r"\d{4}-\d{2}-\d{2}")
_MONTHS = "Jan Feb Mar Apr May Jun Jul Aug Sep Oct Nov Dec".split()


def _year_of(value):
    if type(value) is int:
        year = value
    elif isinstance(value, str) and re.fullmatch(r"\d{4}", value.strip()):
        year = int(value)
    else:
        return None
    return year if 1900 <= year <= 2100 else None


def _short_date(text):
    year, month, day = (int(part) for part in text[:10].split("-"))
    return f"{_MONTHS[month - 1]} {day}, {year}"


def _partial_years(sql):
    """Years a yearly count only partly covers, and why, from the source's own
    first/last record dates and any date bounds written into the query.

    A year that only has April-December, or January-November, looks like a
    drop on a chart. Every date here comes from the database or the SQL."""
    partial = {}
    for source in used_sources(DATABASE_PATH, sql):
        first, last = source.get("first_record"), source.get("last_record")
        if first and _DATE_TEXT.match(first) and first[5:7] != "01":
            partial.setdefault(int(first[:4]), f"records start {_short_date(first)}")
        if last and _DATE_TEXT.match(last) and last[5:7] != "12":
            partial.setdefault(int(last[:4]), f"records end {_short_date(last)}")
    for op, date in re.findall(r"(>=|<=|>|<)\s*'(\d{4}-\d{2}-\d{2})'", sql or ""):
        month_day = date[5:]
        if op == ">=" and month_day != "01-01" or op == ">" and month_day != "12-31":
            partial.setdefault(int(date[:4]), f"the question's range starts {_short_date(date)}")
        if op == "<=" and month_day != "12-31" or op == "<" and month_day != "01-01":
            partial.setdefault(int(date[:4]), f"the question's range ends {_short_date(date)}")
    return partial


def _trend_visual(sql, rows):
    """One count per calendar year -> a line chart.

    Only drawn for a single series: a year column, one count, and each year
    once (a repeated year means several lines mixed together).
    The points are the returned rows themselves; nothing is computed."""
    if not rows or len(rows) > 60 or "tract_history" in (sql or "").lower():
        return None
    columns = [key for key in rows[0] if key not in _HIDDEN_FIELDS and "geoid" not in key.lower()]
    year_columns = [key for key in columns if _YEAR_COLUMN.search(key)]
    if len(year_columns) != 1:
        return None
    year_column = year_columns[0]

    def numeric(value):
        return type(value) in (int, float) and math.isfinite(value)

    measures = [key for key in columns if key != year_column
                and all(numeric(row.get(key)) or row.get(key) is None for row in rows)
                and any(numeric(row.get(key)) for row in rows)]
    counts = [key for key in measures if "count" in key.lower()]
    if counts:
        measure = counts[0]
    elif len(measures) == 1:
        measure = measures[0]
    else:
        return None
    if _is_percentage(measure) or "income" in measure.lower():
        return None

    # Several series (thefts and assaults by year) repeat each year, which
    # the duplicate check below rejects. A text column that only annotates
    # each year ("partial year") is fine.
    points = {}
    for row in rows:
        year, value = _year_of(row.get(year_column)), row.get(measure)
        if year is None or not numeric(value):
            continue          # undated rows; the answer notes already say so
        if year in points or value < 0:
            return None
        points[year] = value
    if len(points) < 3:
        return None

    partial = _partial_years(sql)
    label = _no_tract_words(_column_label(measure))
    shown = sorted(points)
    partial_shown = [year for year in shown if year in partial]
    note = " ".join(f"{year} is not a full year: {partial[year]}." for year in partial_shown) or None
    return {
        "kind": "line",
        "title": f"{label} by year",
        "measure": label,
        "scale_max": max(points.values()),
        "points": [{"label": str(year), "value": points[year], "display": _display_value(measure, points[year]),
                    "partial": year in partial} for year in shown],
        "note": note,
    }


def _answer_visual(sql, rows, listing_counts):
    trend = _trend_visual(sql, rows)
    if trend:
        return trend
    if listing_counts and len(listing_counts) > 1 and any(value for _, value in listing_counts):
        return {
            "title": "Mapped listings by type",
            "scale_max": max(value for _, value in listing_counts),
            "items": [{"label": label.capitalize(), "value": value, "display": f"{value:,}"}
                      for label, value in listing_counts],
        }
    if not ("tract_history" in sql.lower() and 2 <= len(rows) <= 5):
        return None
    labels = [row.get("acs_vintage") for row in rows]
    if not all(isinstance(label, str) and re.fullmatch(r"ACS \d{4}-\d{4}", label) for label in labels):
        return None
    if len(set(labels)) != len(labels):
        return None
    measures = [column for column in rows[0] if _is_percentage(column)]
    if len(measures) != 1:
        return None
    measure = measures[0]
    values = [row.get(measure) for row in rows]
    if not all(type(value) in (int, float) and math.isfinite(value) and 0 <= value <= 100 for value in values):
        return None
    return {
        "title": _no_tract_words(_column_label(measure)) + " by Census period",
        "scale_max": 100,
        "items": [{"label": label.removeprefix("ACS "), "value": round(value, 1),
                   "display": _display_value(measure, value)} for label, value in sorted(zip(labels, values))],
    }


def _to_label_value(rows):
    """Keep the original two-column response available to existing clients."""
    place_names = _place_names_by_geoid()

    out = []
    header = {"label": "Result", "value": "Value"}
    for r in rows:
        label = None
        value = None
        spare_text = None
        for k, v in r.items():
            if k in _HIDDEN_FIELDS or "geoid" in k.lower():
                continue
            if isinstance(v, str):
                if label is None:
                    label = v.split(";")[0].strip()      # "Census Tract 7016.02"
                elif spare_text is None:
                    spare_text = v                       # e.g. a business category
            elif value is None and isinstance(v, (int, float)) and not isinstance(v, bool):
                value = _display_value(k, v)
        # "Census Tract 7019" is not an answer to "where are the cheapest
        # homes". Say the neighbourhood instead - but only ever in place of a
        # tract number. A business row already has a better label: its name.
        if label is None or "census tract" in label.lower():
            match = _TRACT_NAME.match(label or "")
            geoid = (str(next((v for k, v in r.items() if "geoid" in k.lower() and v), "") or "")
                     or (match and _tract_geoids_by_name().get(match.group(1))) or "")
            label = _area_labels().get(geoid) or label

        # A business row has no meaningful number — its category is the value.
        if value is None and spare_text:
            value = spare_text
        if label is None:
            # Aggregate rows (MIN/MAX/AVG) have no text column — name the
            # measure itself instead of showing a bare number as the label.
            numeric = [k for k, v in r.items()
                       if k not in _HIDDEN_FIELDS and isinstance(v, (int, float))
                       and not isinstance(v, bool)]
            if numeric:
                col = numeric[0]
                label = (col.replace("_", " ")
                            .replace("min ", "lowest ").replace("max ", "highest ")
                            .replace("avg ", "average ").replace("pct ", "% ")
                            .strip().capitalize())
            else:
                label = next((str(v) for k, v in r.items() if k not in _HIDDEN_FIELDS), "Result")
        out.append({"label": _no_tract_words(label), "value": value})

    # Name the columns after what the query actually returned, so the table
    # says "Neighborhood / Foreign-born residents" instead of "Measure / Value".
    if rows:
        first = rows[0]
        keys = [k for k in first if k not in _HIDDEN_FIELDS]
        text_cols = [k for k in keys if isinstance(first[k], str)]
        num_cols = [k for k in keys
                    if isinstance(first[k], (int, float)) and not isinstance(first[k], bool)]
        if text_cols:
            t = text_cols[0]
            header["label"] = ("Neighborhood" if "tract" in t.lower()
                               else "Business" if t == "name"
                               else t.replace("_", " ").capitalize())
        if num_cols:
            c = num_cols[0]
            header["value"] = _column_label(c)
            if _is_percentage(c):
                header["value"] = "Share (%)"
        elif len(text_cols) > 1:
            header["value"] = text_cols[1].replace("_", " ").capitalize()

    return out, header


# Place names used to live in a dict here, which meant exactly one
# neighbourhood could be asked about. They live in the database now.

# Silver Spring is the place this product is about. The database covers the
# whole county so we can say "compared to the county" with real numbers, but
# unless a question points somewhere else, "here" means Silver Spring.
#
# These 19 tracts are the ones whose centroid falls inside the Census
# Designated Place boundary for Silver Spring (GEOID 2472450). They hold
# 81,727 people in the original tract snapshot. This is a proxy, not a CDP estimate.
SILVER_SPRING_GEOIDS = [
    "24031701601", "24031701602", "24031701900", "24031702000",
    "24031702101", "24031702200", "24031702301", "24031702302",
    "24031702401", "24031702402", "24031702501", "24031702502",
    "24031702503", "24031702602", "24031702603", "24031702604",
    "24031702700", "24031702800", "24031702900",
]

BOUNDARY_PATH = PROJECT_ROOT / "data" / "silver_spring_boundary.geojson"


def _sql_geoids(sql: str):
    """
    Pull the tracts the query itself filtered on.

    An aggregate like COUNT(*) GROUP BY category returns no geoid column, so
    the rows can't tell us what to light up - but the WHERE clause can. This
    works for any place the model can resolve, not just the ones we listed.
    """
    seen, out = set(), []
    for g in re.findall(r"\b(24031\d{6})\b", sql or ""):
        if g not in seen:
            seen.add(g)
            out.append(g)
    return out


def _place_geoids(question: str):
    """
    Resolve a place named in the question to its tracts.

    Only a fallback for highlighting: if the model aggregated and returned no
    geoid column, the map would otherwise sit still. Longest name first so
    "Woodside Park" doesn't get answered by "Woodside".
    """
    q = question.lower()
    try:
        conn = sqlite3.connect(f"file:{DATABASE_PATH}?mode=ro", uri=True)
        rows = conn.execute(
            "SELECT name, geoid FROM places ORDER BY LENGTH(name) DESC"
        ).fetchall()
        conn.close()
    except sqlite3.Error:
        return []

    match = next((name.lower() for name, _ in rows if name.lower() in q), None)
    if match is None:
        return []
    return [geoid for name, geoid in rows if name.lower() == match]


# Every stored column traces back to one specific published table. Naming the
# exact table is the difference between "we cite the Census" and evidence a
# judge can open and re-derive themselves.
ACS_TABLES = {
    "population_count": ("B01003", "Total Population"),
    "female_count": ("B01001", "Sex by Age"),
    "male_count": ("B01001", "Sex by Age"),
    "age_18_34_count": ("B01001", "Sex by Age"),
    "foreign_born_count": ("B05001", "Nativity and Citizenship Status"),
    "median_income": ("B19013", "Median Household Income (past 12 months)"),
    "language_population_age_5_plus_count": ("C16001", "Language Spoken at Home"),
    "english_only_at_home_count": ("C16001", "Language Spoken at Home"),
    "non_english_at_home_count": ("C16001", "Language Spoken at Home"),
    "occupied_housing_units_count": ("B25003", "Tenure (owner vs. renter)"),
    "renter_occupied_housing_units_count": ("B25003", "Tenure (owner vs. renter)"),
    "total_commuter_count": ("B08301", "Means of Transportation to Work"),
    "public_transit_commuter_count": ("B08301", "Means of Transportation to Work"),
}

ACS_VINTAGE = "ACS 5-Year Estimates 2020-2024"
ACS_TABLE_URL = "https://data.census.gov/table/ACSDT5Y2024.{code}?g={geo}"

# data.census.gov defaults to the whole United States. Without an explicit
# geography a judge clicking our citation sees 316 million people instead of
# the county we just quoted, so every link carries its geography.
COUNTY_GEO = "050XX00US24031"            # Montgomery County, Maryland
ALL_TRACTS_GEO = "050XX00US24031$1400000"  # every tract inside that county
MAX_LINKED_TRACTS = 20

GEOMETRY_COLUMNS = ("geometry_geojson", "land_area_square_meters",
                    "centroid_latitude", "centroid_longitude")

TIGER_SOURCE = (
    "Census TIGER/Line 2024, Montgomery County tract boundaries",
    "https://www2.census.gov/geo/tiger/GENZ2024/shp/cb_2024_24_tract_500k.zip",
)
OSM_SOURCE = (
    "OpenStreetMap business locations, retrieved via the Overpass API",
    "https://www.openstreetmap.org/copyright",
)


def _census_geo(geoids):
    """
    Point a citation at the same geography the answer covers, and say what
    the reader will find there.

    This matters more than it looks. Our Silver Spring figures are the SUM of
    19 tracts, and no Census page publishes that sum - data.census.gov shows
    one tract at a time. Someone clicking through sees a few hundred people
    where our answer said forty thousand and concludes we made it up. So the
    citation states the arithmetic instead of leaving them to guess.

    We link to the tracts rather than the Silver Spring place page on
    purpose: the place boundary is close to our 19 tracts but not identical,
    so its totals sit a few hundred off ours. A citation that nearly
    reconciles is worse than one that explains itself.
    """
    geoids = [str(g) for g in dict.fromkeys(geoids or []) if g]

    if not geoids:
        return COUNTY_GEO, "Montgomery County, Maryland"

    if set(geoids) == set(SILVER_SPRING_GEOIDS):
        return (",".join(f"1400000US{g}" for g in geoids),
                "whole census tracts used to approximate Silver Spring")

    if len(geoids) > MAX_LINKED_TRACTS:
        return ALL_TRACTS_GEO, f"summed across {len(geoids)} census tracts"

    if len(geoids) == 1:
        return f"1400000US{geoids[0]}", "this census tract"

    return (",".join(f"1400000US{g}" for g in geoids),
            f"summed across these {len(geoids)} census tracts")


CDP_GEO = "160XX00US2472450"


def _official_industry(sql, rows):
    if any(row.get("geography_type") for row in rows):
        return any(row.get("geography_type") == "place" for row in rows)
    return any(str(row.get("geoid")) == "2472450" for row in rows) or bool(
        re.search(r"geography_type\s*=\s*['\"]place['\"]|geoid\s*=\s*['\"]?2472450\b", sql)
    )


def _answer_notes(sql, rows, question):
    query = sql.lower()
    notes = []
    industry_place = "industry_employment" in query and _official_industry(query, rows)
    if 'demographic_estimates' in query:
        if any(row.get('available_tracts') != row.get('requested_tracts') for row in rows):
            notes.append('Some selected areas have missing estimates; the returned figure is incomplete and is not a full-area total.')
        notes.append('Race and Hispanic-origin estimates use ACS 2020-2024. Race-alone categories include Hispanic residents unless an origin is specified; Hispanic origin overlaps race.')
        if demographic_context.is_place(sql, rows):
            notes.append('The Census estimate uses Silver Spring’s official Census boundary.')
        elif _place_geoids(question):
            notes.append('The mapped areas approximate the named neighborhood or district.')
        else:
            notes.append('Race estimates describe the selected areas, not a precise neighborhood boundary.')
    if "place_data" in query or industry_place:
        notes.append("The Census estimate uses Silver Spring’s official Census boundary.")
    if re.search(r"\b(?:female|male)_count\b", query):
        notes.append("The Census estimate describes sex and does not measure self-identified gender.")
    if "industry_employment" in query:
        notes.append("The industry estimate describes employed residents and does not count jobs located here.")
    if re.search(r"\b(?:tract_data|tract_history|businesses|industry_employment)\b", query):
        if _place_geoids(question) and ("places" in query or "businesses" in query):
            notes.append("The mapped areas approximate the named neighborhood or district.")
        elif "place_data" not in query and not industry_place and not re.search(r"\bcounty\b", question.lower()):
            notes.append("This result uses whole Census areas, so its boundary is approximate.")
    if "businesses" in query:
        notes.append("OpenStreetMap listings may be incomplete or out of date.")
    if re.search(r'foot[- ]traffic|demand|proxy', json.dumps(rows), re.I) and 'businesses' in query:
        notes.append('Business listing counts do not measure foot traffic or customer demand.')
    group = crime_group(sql)
    if group:
        notes.append(CRIME_GROUPS[group]["note"])
    return list(dict.fromkeys(notes + community_notes(DATABASE_PATH, sql)))


_NUMBER_WORDS = {"one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7,
                 "eight": 8, "nine": 9, "ten": 10, "twenty": 20, "fifty": 50, "hundred": 100}


def _asked_for_count(question):
    """Numbers the user asked for, as in 'top 5', 'five most', 'first 10'."""
    found = set()
    for word in re.findall(r"\b(?:top|first|largest|biggest|smallest|lowest|highest)\s+(\w+)|\b(\w+)\s+(?:most|least|largest|biggest|highest|lowest)\b", question.lower()):
        token = next(w for w in word if w)
        if token.isdigit():
            found.add(int(token))
        elif token in _NUMBER_WORDS:
            found.add(_NUMBER_WORDS[token])
    return found


def _result_limit(rows, sql, max_rows=200, question=""):
    """How the result was cut off, or None if it is the complete answer.

    A limit is a maximum, so getting exactly that many rows back means the
    database may have stopped early. Returns {"shown": n, "total": t}, where
    total is the true number of matches when the query counted it with
    COUNT(*) OVER () (counted before the cut-off), otherwise None.
    Not a cut-off: fewer rows than the limit, a total_count showing nothing
    is missing, or a limit equal to what the user asked for ("top 5").
    """
    totals = {row.get("total_count") for row in rows}
    total = totals.pop() if len(totals) == 1 and type(next(iter(totals), None)) is int else None
    limit = re.search(r"\blimit\s+(\d+)\s*;?\s*$", sql or "", re.I)
    limit = int(limit.group(1)) if limit else None
    hit = (limit is not None and len(rows) >= limit) or len(rows) >= max_rows
    if not hit:
        return None
    if total is not None and total <= len(rows):
        return None
    if limit is not None and len(rows) == limit and limit in _asked_for_count(question) and total is None:
        return None  # The user asked for exactly this many.
    return {"shown": len(rows), "total": total}


def limited_results_note(cut):
    shown, total = cut["shown"], cut.get("total")
    if total:
        return (f"Showing the first {shown:,} of {total:,} results. "
                f"The other {total - shown:,} aren't listed here.")
    return (f"Only the first {shown:,} results are shown. There may be more "
            "that aren't listed here, so don't treat this as the full list.")


def _exact_totals(rows, sql, max_rows=200, question=""):
    """Totals computed by code from ALL returned rows, never by the model.

    Returns (facts, values): readable lines for the prompt, and the numbers
    an answer may state. Only arithmetic that is exact for this result:
    - how many records came back, but only when nothing was cut off (a
      LIMIT or the row cap means the true count may be higher);
    - the sum of each whole-number count column across rows, so two rows
      of 1 bookstore each are honestly "2 bookstores".
    Medians, rates, percentages and margins of error are never summed:
    adding those gives a number that looks precise and means nothing.
    """
    facts, values = [], set()
    cut_off = _result_limit(rows, sql, max_rows, question) is not None
    if rows and not cut_off and len(rows) > 1:
        if re.search(r"\bgroup\s+by\b", sql or "", re.I):
            facts.append(f"The complete result has {len(rows):,} groups (one row per group, "
                         "e.g. per category). That is a number of groups, not of listings or records.")
        else:
            facts.append(f"{len(rows):,} records were returned (the complete result).")
        values.add(float(len(rows)))
    hours = [key for key in dict.fromkeys(k for row in rows for k in row) if "opening_hours" in key.lower()]
    if rows and not cut_off and hours and not re.search(r"\bgroup\s+by\b", sql or "", re.I):
        unmapped = sum(1 for row in rows if not any(str(row.get(key) or "").strip() for key in hours))
        facts.append(f"{unmapped:,} of the {len(rows):,} listed places have no opening hours mapped "
                     "(unknown, not closed).")
        values |= {float(unmapped), float(len(rows))}
    if len(rows) > 1 and not cut_off:
        for column in dict.fromkeys(key for row in rows for key in row):
            is_count = column == "count" or column.endswith(("_count", "_listings")) or column in {"listings", "listing_count"}
            if not is_count or _is_percentage(column):
                continue
            cells = [row.get(column) for row in rows]
            if all(type(cell) is int for cell in cells):
                total = sum(cells)
                facts.append(f"{_column_label(column)} adds up to {total:,} across all {len(rows):,} rows.")
                values.add(float(total))
    return facts, values


CALC_ERROR = "[calculation unavailable]"
_CALC = re.compile(r"\[\[\s*calc\s*:\s*(.*?)\s*\]\]", re.I | re.S)


def _returned_numbers(rows):
    return {float(v) for row in rows for v in row.values() if type(v) in (int, float)}


SCALE_FACTORS = {100.0, 1000.0, 10000.0, 100000.0}
# "per 1,000 residents" names a unit, not a figure.
_SURVEY_NAME = re.compile(r"\b(?:five|5|one|1)[- ]year\s+(?:ACS\s+)?(?:estimates?|survey|data|averages?|windows?|periods?)\b", re.I)
_PER_SCALE = re.compile(r"\bper\s+(?:1,000|10,000|100,000|1000|10000|100000)\b", re.I)


def _apply_calculations(text, operands):
    """Replace each [[calc: expr]] with its exact result, computed here.

    The model chooses WHAT to calculate; code does the arithmetic. Every
    operand must be a number the database returned (or an exact total
    computed from those rows). The only other constants allowed are scale
    factors: 100 for percentages and 1,000 / 10,000 / 100,000 for rates
    per resident ("cafes per 1,000 residents"). Anything else (an invented operand, a function call,
    division by zero) becomes CALC_ERROR, which the number guard rejects,
    so its sentence is dropped rather than shown.
    Returns (new_text, calculations) where each calculation records the
    expression, the result, or the reason it was refused.
    """
    import ast
    import operator
    ops = {ast.Add: operator.add, ast.Sub: operator.sub,
           ast.Mult: operator.mul, ast.Div: operator.truediv}
    allowed = set(operands) | SCALE_FACTORS
    calculations = []

    def evaluate(node):
        if isinstance(node, ast.Expression):
            return evaluate(node.body)
        if isinstance(node, ast.BinOp) and type(node.op) in ops:
            return ops[type(node.op)](evaluate(node.left), evaluate(node.right))
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.USub):
            return -evaluate(node.operand)
        if isinstance(node, ast.Constant) and type(node.value) in (int, float):
            if float(node.value) not in allowed:
                raise ValueError(f"{node.value} is not a returned number")
            return float(node.value)
        raise ValueError("only + - * / and parentheses are allowed")

    def replace(match):
        expression = match.group(1).replace(",", "").replace("×", "*").replace("÷", "/").replace("−", "-")
        try:
            result = evaluate(ast.parse(expression, mode="eval"))
        except (ValueError, SyntaxError, ZeroDivisionError, RecursionError) as exc:
            calculations.append({"expression": match.group(1), "error": str(exc)})
            return CALC_ERROR
        shown = _format_calculated(result)
        calculations.append({"expression": match.group(1), "result": float(shown.replace(",", ""))})
        return shown

    return _CALC.sub(replace, text), calculations


def _format_calculated(value):
    """Whole numbers with thousands separators; anything else to 1 decimal."""
    if abs(value - round(value)) < 1e-9:
        return f"{int(round(value)):,}"
    return f"{value:,.1f}"


_CATEGORY_FILTER = re.compile(
    r"((?:\w+\.)?category)\s*(?:IN\s*\(([^)]*)\)|=\s*('[^']*'))", re.I)


def _count_parts(sql):
    """Each single-row COUNT in the query, with its table, filter and categories.

    Only plain parts qualify: one COUNT, no GROUP BY, a WHERE clause and a
    category filter. Anything else is skipped rather than guessed at.
    """
    parts = []
    for text in re.split(r"\bUNION\s+ALL\b", sql or "", flags=re.I):
        if not re.search(r"\bCOUNT\s*\(", text, re.I) or re.search(r"\bGROUP\s+BY\b", text, re.I):
            continue
        clause = re.search(r"\bFROM\s+(.+?)\bWHERE\b(.+)$", text, re.I | re.S)
        category = _CATEGORY_FILTER.search(text)
        if not clause or not category:
            continue
        where = re.sub(r"\b(?:ORDER\s+BY|LIMIT)\b.*$", "", clause.group(2), flags=re.I | re.S).strip()
        values = re.findall(r"'([^']*)'", category.group(2) or category.group(3))
        rest = re.sub(r"\s+", " ", where.replace(category.group(0), "")).strip().lower()
        parts.append({"from": clause.group(1).strip(), "where": where, "column": category.group(1),
                      "categories": set(values), "scope": (clause.group(1).split()[0].lower(), rest)})
    return parts


def _row_label(rows, value):
    """The text label of the one returned row holding this count, if exactly one does."""
    matches = [row for row in rows if any(type(v) is int and v == value for v in row.values())]
    if len(matches) != 1:
        return None
    texts = [v for k, v in matches[0].items() if isinstance(v, str) and "url" not in k and k != "geoid"]
    return texts[0] if texts else None


def _category_breakdowns(sql, rows):
    """Database-counted breakdowns for counts that mix several kinds of place.

    For a COUNT filtered to several categories (category IN ('hotel', ...)),
    re-run the same filter grouped by category, read-only, and keep it only
    if the parts add up to the count the query returned. Also flag a count
    whose categories sit entirely inside another count over the same table
    and area, so a total and its own part are never presented as separate.
    Returns (facts for the prompt, numbers the answer may state).
    """
    facts, values = [], set()
    parts = _count_parts(sql)
    for part in parts:
        if len(part["categories"]) < 2:
            continue
        breakdown_sql = (f"SELECT {part['column']} AS category, COUNT(*) AS n FROM {part['from']} "
                         f"WHERE {part['where']} GROUP BY {part['column']} ORDER BY n DESC, 1")
        try:
            counted, _ = _run_query(breakdown_sql)
        except Exception:
            continue
        total = sum(r["n"] for r in counted)
        if not counted or total not in {v for row in rows for v in row.values() if type(v) is int}:
            continue  # Does not reconcile with the returned count: say nothing.
        label = _row_label(rows, total)
        kinds = ", ".join(f"{r['n']:,} {str(r['category']).replace('_', ' ')}" for r in counted)
        facts.append(f"The {total:,}" + (f" in '{label}'" if label else "") + f" are: {kinds}.")
        values.update(float(r["n"]) for r in counted)
        part["total"], part["label"] = total, label
    for inner in parts:
        for outer in parts:
            if (inner is not outer and outer.get("total") and inner["scope"] == outer["scope"]
                    and inner["categories"] < outer["categories"]):
                name = ", ".join(sorted(c.replace("_", " ") for c in inner["categories"]))
                facts.append(f"The {name} count is already included in the {outer['total']:,}"
                             + (f" ('{outer['label']}')" if outer["label"] else "")
                             + ": never present them as separate groups or add them together.")
    return facts, values


def _plain_text(text):
    """Strip markdown the page would show literally: **Yes** -> Yes, # headings, bullets."""
    text = re.sub(r"\*\*(.+?)\*\*|__(.+?)__", lambda m: m.group(1) or m.group(2), text)
    text = re.sub(r"(?<![\w*])\*(?!\s)(.+?)(?<!\s)\*(?![\w*])", r"\1", text)
    return re.sub(r"(?m)^\s*(?:#{1,6}\s+|[-*•]\s+)", "", text)


_OSM_REF = re.compile(r"(?:^|openstreetmap\.org/)((?:node|way|relation)/\d+)$")
# A query that groups places, or keeps one sample link per group, returns rows
# that each stand for many places: no single address is true for them.
_GROUPED_PLACES = re.compile(r"\bGROUP\s+BY\b|\b(?:MIN|MAX|GROUP_CONCAT)\s*\(\s*(?:DISTINCT\s+)?"
                             r"(?:\w+\.)?(?:source_url|osm_id|name)\b", re.I)


def _osm_ref(value):
    match = _OSM_REF.search(str(value or "").strip())
    return match.group(1) if match else None


def _place_lookup(urls):
    """place_locations rows for these OSM links or ids, keyed by osm_ref."""
    refs = sorted({ref for ref in map(_osm_ref, urls) if ref})
    found = {}
    if not refs:
        return found
    try:
        with closing(sqlite3.connect(f"file:{DATABASE_PATH}?mode=ro", uri=True)) as con:
            con.row_factory = sqlite3.Row
            for start in range(0, len(refs), 500):
                chunk = refs[start:start + 500]
                for row in con.execute("SELECT * FROM place_locations WHERE osm_ref IN (%s)" % ",".join("?" * len(chunk)), chunk):
                    found[row["osm_ref"]] = dict(row)
    except sqlite3.Error:
        return {}  # An older database without place_locations: answer without addresses.
    return found


def _attach_places(rows, sql):
    """Add each listed place's street address and map location, in code.

    Only when every row is one place (no grouping, no sample link per
    group). The address comes from place_locations (OpenStreetMap: the
    place's own tags, or the building it sits inside); a place with no
    mapped address keeps None and is still shown on the map by its
    coordinates. Null placeholder columns the query invented are dropped.
    Returns (rows, locations) with locations aligned to rows.
    """
    if not rows or _GROUPED_PLACES.search(sql or ""):
        return rows, None

    def ref_of(row):
        return next(filter(None, (_osm_ref(row.get(key)) for key in ("source_url", "duplicate_source_url", "osm_id"))), None)

    lookup = _place_lookup(ref_of(row) for row in rows)
    enriched, locations = [], []
    for row in rows:
        new = {key: value for key, value in row.items() if "placeholder" not in key.lower()}
        place = lookup.get(ref_of(row))
        if place:
            for key in [k for k in new if "address" in k.lower() and new[k] in (None, "")]:
                del new[key]
            new["address"] = place["address"] or new.get("address")
            new["address_basis"] = place["address_basis"] if place["address"] else None
        latitude = row.get("latitude") if isinstance(row.get("latitude"), (int, float)) else (place or {}).get("latitude")
        longitude = row.get("longitude") if isinstance(row.get("longitude"), (int, float)) else (place or {}).get("longitude")
        name = next((v for k, v in row.items() if "name" in k.lower() and isinstance(v, str) and v.strip()), None)
        located = isinstance(latitude, (int, float)) and isinstance(longitude, (int, float))
        locations.append({
            "name": name or (place or {}).get("name"),
            "address": new.get("address"),
            "address_basis": new.get("address_basis"),
            "latitude": latitude, "longitude": longitude,
            "source_url": "https://www.openstreetmap.org/" + ref_of(row) if ref_of(row) else None,
            **{key: (place or {}).get(key) for key in ("opening_hours", "website", "phone")},
        } if located else None)
        enriched.append(new)
    return enriched, (locations if any(locations) else None)


def _neutral_union_columns(rows, sql):
    """Rename a measure column that holds different measures to 'value'.

    A UNION ALL takes its column names from its first part, so venue counts
    stacked under a retail-employment row come back named
    'employed_residents', and 496 retail workers under bookstores come back
    named 'listing_count'. When the parts read different tables, a numeric
    column filled in every row is a mixed measure: name it 'value' so the
    model and the table on screen don't mislabel it, and so code never adds
    the rows up (2 bookstores + 496 residents is not a total of anything).
    """
    parts = re.split(r"\bUNION\s+ALL\b", sql or "", flags=re.I)
    tables = {match.group(1).lower() for part in parts
              for match in [re.search(r"\bFROM\s+(\w+)", part, re.I)] if match}
    if len(parts) < 2 or len(tables) < 2 or not rows:
        return rows
    mixed = [key for key in rows[0]
             if key != "value" and "url" not in key
             and all(type(row.get(key)) in (int, float) for row in rows)]
    if len(mixed) != 1 or "value" in rows[0]:
        return rows
    return [{("value" if key == mixed[0] else key): v for key, v in row.items()} for row in rows]


def _split_sentences(text):
    """Split at '. ', '! ', '? ' and line breaks; '3.5' and 'U.S.' stay whole."""
    return [s.strip() for s in re.split(r"(?<=[.!?])\s+|\n+", text) if s.strip()]


def _log_gap(question, reason, detail=None, sql=None):
    """Record a question the app could not fully answer, and why.

    Reasons: no_data_for_question (no table covers it: the strongest hint a
    dataset is missing), no_rows, query_error, unsafe_query, model_error,
    trimmed_answer (some sentences dropped), no_verified_answer, and
    dropped_next_step. Printed as one JSON line prefixed CIVICLENS_GAP, which
    shows up in the Render logs, and appended to logs/question-gaps.jsonl
    when running locally. Summarise with: python -m evals.gaps
    """
    record = {"at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
              "question": question, "reason": reason, "detail": detail, "sql": sql}
    line = json.dumps(record, default=str)
    print("CIVICLENS_GAP " + line, flush=True)
    path = os.environ.get("CIVICLENS_GAP_LOG") or (None if os.environ.get("RENDER") else str(GAP_LOG_PATH))
    if path:
        try:
            Path(path).parent.mkdir(parents=True, exist_ok=True)
            with open(path, "a", encoding="utf-8") as handle:
                handle.write(line + "\n")
        except OSError:
            pass  # Logging must never break an answer.


def _verified_sentences(text, rows, sql=None, extra=()):
    """The sentences of `text` that use only returned figures, or None."""
    sentences = _split_sentences(text)
    kept = [s for s in sentences if _uses_returned_numbers(s, rows, sql, extra)]
    # A lone fragment like "Yes." or "Here is what we found:" is not an answer.
    if not kept or not any(len(s.split()) >= 6 for s in kept):
        return None
    return " ".join(kept)


_UNITS = {"two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7, "eight": 8,
          "nine": 9, "ten": 10, "eleven": 11, "twelve": 12, "thirteen": 13, "fourteen": 14,
          "fifteen": 15, "sixteen": 16, "seventeen": 17, "eighteen": 18, "nineteen": 19,
          "dozen": 12}
_TENS = {"twenty": 20, "thirty": 30, "forty": 40, "fifty": 50, "sixty": 60,
         "seventy": 70, "eighty": 80, "ninety": 90}
_ONES = {"one": 1, **{k: v for k, v in _UNITS.items() if v < 10}}
_NUMBER_WORD = re.compile(
    r"\b(?:(?P<tens>" + "|".join(_TENS) + r")(?:[\s-](?P<ones>" + "|".join(_ONES) + r"))?"
    r"|(?P<unit>" + "|".join(_UNITS) + r"))(?:\s+(?P<scale>hundred|thousand))?\b", re.I)


def _word_numbers(text):
    """Counts written as words ('six hotels', 'twenty-one', 'three hundred').

    A word number is a figure like any other, so it must pass the same check
    as digits. 'one' alone is not read as a count: it is far more often
    'one step' or 'no one' than a statistic.
    """
    found = set()
    for match in _NUMBER_WORD.finditer(text):
        if match.group("tens"):
            value = _TENS[match.group("tens").lower()] + _ONES.get((match.group("ones") or "").lower(), 0)
        else:
            value = _UNITS[match.group("unit").lower()]
        scale = (match.group("scale") or "").lower()
        value *= 100 if scale == "hundred" else 1000 if scale == "thousand" else 1
        found.add(float(value))
    return found


_DEFINITIONS = None


def _definition_numbers(sql):
    """Digits in the names and Census labels of real columns and measures the SQL uses."""
    global _DEFINITIONS
    if _DEFINITIONS is None:
        _DEFINITIONS = {}
        try:
            with closing(sqlite3.connect(f"file:{DATABASE_PATH}?mode=ro", uri=True)) as con:
                tables = [r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")]
                for table in tables:
                    for column in con.execute(f'PRAGMA table_info("{table}")'):
                        if re.search(r"\d", column[1]):
                            _DEFINITIONS[column[1]] = column[1]
                if "acs_measure_labels" in tables:
                    for measure, label in con.execute("SELECT measure, label FROM acs_measure_labels WHERE measure NOT LIKE '%:%'"):
                        _DEFINITIONS[measure] = f"{measure} {label}"
        except sqlite3.Error:
            pass
    found = set()
    for name, text in _DEFINITIONS.items():
        if re.search(rf"\b{re.escape(name)}\b", sql or ""):
            found.update(float(n.replace(",", "")) for n in re.findall(r"\d[\d,]*", text.replace("_", " ")))
    return found


def _uses_returned_numbers(answer, rows, sql=None, extra=(), missing=None, claims=True):
    """Reject new written numbers, including values copied from the question.

    Numbers count whether written as digits ('6') or as words ('six').
    One exception: a calendar year that the executed query itself filtered on
    (e.g. '2025-01-01' in a date range). That year names the scope the
    database answered for; it is not a statistic, so "In 2025, ..." passes.
    """
    pattern = r"(?<![\w.])[+−-]?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?"

    def numbers(value):
        digits = {float(match.replace(",", "").replace("−", "-")) for match in re.findall(pattern, value)}
        return digits | _word_numbers(value)

    if CALC_ERROR in answer:
        if missing is not None:
            missing.append("a [[calc: ...]] that used a number not in the rows (use only returned numbers)")
        return False
    allowed = {float(value) for row in rows for value in row.values() if type(value) in (float, int)}
    allowed.update(extra)
    if sql:
        for literal in re.findall(r"'([^']*)'", sql):
            allowed.update(float(year) for year in re.findall(r"(?<!\d)((?:19|20)\d{2})(?=-\d{2}(?:-\d{2})?(?!\d))", literal))
            # ZIP codes the query filtered on name its scope, like a year.
            allowed.update(float(zip_code) for zip_code in re.findall(r"^(20[89]\d{2})$", literal.strip()))
            # So does a date window ('-12 months'): "in the last 12 months".
            allowed.update(float(n) for n in re.findall(r"^[+-]?(\d+) (?:days?|months?|years?)$", literal.strip(), re.I))
        # Numbers that define a measure the query used ("children under 5",
        # "65 and over", "30% or more of income on rent"): they come from the
        # schema and the Census labels, not from the model.
        allowed.update(_definition_numbers(sql))
        # A year the query filtered on as a number (year = 2023, IN (2018, 2023)).
        allowed.update(float(year) for year in re.findall(
            r"\byear\s*(?:=|>=|<=|>|<|IN\s*\(|BETWEEN)\s*((?:19|20)\d{2})(?:\s*(?:,|AND)\s*((?:19|20)\d{2}))?", sql, re.I)
            for year in year if year)
    for row in rows:
        for key, value in row.items():
            # Dates, source capacity text and other returned descriptive fields
            # are evidence too. Exclude URLs/opaque IDs as numerical claims.
            if isinstance(value, str) and key not in {"source_url", "duplicate_source_url", "geoid", "source_tract_id", "business_id", "osm_id", "incident_id"}:
                allowed.update(numbers(value))
    # "five-year estimate" names the Census survey (ACS 5-Year), not a figure.
    unsupported = numbers(_SURVEY_NAME.sub("survey", _PER_SCALE.sub("per", answer))) - allowed
    problems = [_format_calculated(n) for n in sorted(unsupported)]
    if claims:
        # A next step is advice on what to find out ("ask how busy foot
        # traffic is"), not a claim, so only its numbers are checked.
        problems += _understated_counts(answer, rows) + _unsupported_inferences(answer)
    if missing is not None:
        missing.extend(problems)
    return not problems


def _understated_counts(answer, rows):
    """'a hotel' when a returned row says there are 5 hotels.

    No number appears, so the digit check cannot see it, but "a hotel"
    tells the reader there is one. Each row with one count above 1 and a
    text label gives (kind, count); writing that kind with 'a', 'an',
    'one' or 'a single' is reported.
    """
    found = []
    for row in rows:
        # total_count (COUNT(*) OVER ()) is the size of the whole list, not of
        # this row's kind: a list of 7 venues has one community centre in it.
        counts = [v for k, v in row.items() if type(v) is int and "id" not in k
                  and k != "geoid" and not k.startswith("total")]
        # Judge by value, not column name: a query may put a category in a
        # column it called geoid. Skip only URLs and ID-like digit strings.
        labels = [v for k, v in row.items() if isinstance(v, str) and "url" not in k
                  and not v.startswith("http") and not v.strip().isdigit()]
        if len(counts) != 1 or counts[0] < 2 or not labels:
            continue
        for label in labels:
            kind = re.sub(r"\(.*?\)", "", label.rsplit(":", 1)[-1]).replace("_", " ").strip().lower()
            if len(kind) < 3 or len(kind.split()) > 3:
                continue
            if re.search(r"\b(?:an?|one|a single)\s+" + re.escape(kind) + r"\b", answer, re.I):
                found.append(f"'a {kind}' (the data has {counts[0]:,})")
    return found


_INFERS = re.compile(r"\b(?:suggest\w*|indicat\w*|impl(?:y|ies|ied|ying)|signs? of|points? to|"
                     r"reflect\w*|evidence of|proxy|shows? (?:strong|solid|high|healthy))\b", re.I)
_UNMEASURED = re.compile(r"\b(?:foot traffic|pedestrian traffic|demand|busy|busier|popular\w*|"
                         r"vibrant|thriving|strong market|healthy market|customer base|appetite|"
                         r"interest in|attendance|turnout)\b", re.I)
_ASSERTED = re.compile(r"\b(?:strong|solid|high|heavy|good|healthy|steady|robust|significant|great|"
                       r"plenty of|lots of|ample|busy)\s+(?:\w+\s+){0,2}?(?:foot traffic|pedestrian traffic|"
                       r"demand|customer base|interest|attendance|turnout)", re.I)
_EXISTS = re.compile(r"\b(?:foot traffic|pedestrian traffic|demand|customer base|interest)\s+"
                     r"(?:\w+\s+){0,2}?(?:exists|is (?:there|present|high|strong|solid|good|healthy|steady))", re.I)
_HEDGED = re.compile(r"\b(?:unknown|not|no|cannot|can't|without|unclear|isn't|aren't|doesn't|"
                     r"don't|won't|unmeasured|missing|n't)\b", re.I)


def _unsupported_inferences(answer):
    """Sentences that treat counts as proof of foot traffic, demand or interest.

    Listing counts cannot show any of those, and the prompt says so. A
    sentence saying they are unknown passes; one saying 78 restaurants
    'suggest solid foot traffic' is reported.
    """
    found = []
    for sentence in _split_sentences(answer):
        # Judge each clause on its own: "foot traffic exists, but demand is
        # unknown" still claims foot traffic in its first half.
        for clause in re.split(r",?\s+(?:but|while|although|though|whereas|yet)\s+|;|\s[—–-]\s|—", sentence):
            if (((_INFERS.search(clause) and _UNMEASURED.search(clause)) or _ASSERTED.search(clause)
                    or _EXISTS.search(clause)) and not _HEDGED.search(clause)):
                found.append(f"an unsupported claim ('{clause.strip()[:80]}')")
                break
    return found


def _sources(sql, geoids, rows):
    """Attach Census links for the actual level of geography and each data vintage."""
    text = (sql or "").lower()
    geo, geo_note = _census_geo(geoids)
    out, seen = [], set()

    def add(label, url):
        if url not in seen:
            seen.add(url)
            out.append({"label": _no_tract_words(label), "url": url})

    def census(code, title, geography, note, year=2024):
        add(f"ACS {year - 4}-{year}, Table {code}, {title} ({note})",
            ACS_TABLE_URL.format(code=code, geo=geography).replace("ACSDT5Y2024", f"ACSDT5Y{year}"))

    for code in demographic_context.source_tables(sql, rows):
        title = 'Race' if code == 'B02001' else 'Hispanic or Latino Origin by Race'
        place = demographic_context.is_place(sql, rows)
        census(code, title, CDP_GEO if place else geo,
               'official Silver Spring Census place' if place else geo_note)

    is_place = "place_data" in text
    uses_tracts = not is_place or bool(re.search(r"\btract_(?:data|history)\b", text))
    for column, (code, title) in ACS_TABLES.items():
        if not re.search(rf"\b{column}\b", text):
            continue
        if is_place and code in {"B01003", "B01001"}:
            census(code, title, CDP_GEO, "official Silver Spring Census place")
        if uses_tracts:
            census(code, title, geo, geo_note)
            if "tract_history" in text:
                census(code, title, geo, geo_note, 2020)
    if "industry_employment" in text:
        industry_place = _official_industry(text, rows)
        if industry_place:
            census("C24050", "Industry by Occupation", CDP_GEO, "residents of the official Silver Spring Census place")
        if not industry_place or any(row.get("geography_type") == "tract" for row in rows):
            census("C24050", "Industry by Occupation", geo, geo_note)
    if any(column in text for column in GEOMETRY_COLUMNS):
        add(*TIGER_SOURCE)
    if "businesses" in text:
        add(*OSM_SOURCE)
    if re.search(r"\bplaces\b", text):
        add("Downtown district and neighborhood mappings use whole tracts",
            "https://montgomeryplanning.org/planning/communities/east-county/silver-spring/silver-spring-downtown-plan/")
    for source in used_sources(DATABASE_PATH, sql):
        if source['retrieved_at']:
            # Refreshed straight from the publisher (get_data.refresh_county).
            add(f"{source['label']} ({source['data_vintage'] or 'source data'}, retrieved {str(source['retrieved_at'])[:10]})", source['source_url'])
        else:
            add(source['label']+' (partner snapshot; '+str(source['data_vintage'] or 'source date unconfirmed')+')', source['source_url'])
    if not out:
        census("B01003", "Total Population", CDP_GEO if is_place else geo,
               "official Silver Spring Census place" if is_place else geo_note)
    return out


_AREA_KEYS = {"area", "area_name", "name", "place", "neighborhood", "neighbourhood", "label",
              "tract_name", "geography_name", "district"}


def _filtered_area_note(sql, rows):
    """When the query limited its rows to a named place (geoid IN (SELECT
    geoid FROM places WHERE name = ...)) but no row names an area, say so:
    otherwise the answer step doubts the rows cover the area asked about."""
    if not rows or not isinstance(rows[0], dict):
        return ""
    if {k.lower() for k in rows[0]} & _AREA_KEYS:
        return ""
    names = []
    for clause in re.findall(r"FROM\s+places\s+WHERE(.*?)\)\s*(?:\)|AND|OR|GROUP|ORDER|$)", sql or "", re.I | re.S):
        clause = re.sub(r"\bkind\s*(?:=|IN)\s*\(?\s*'[^']*'(?:\s*,\s*'[^']*')*\s*\)?", " ", clause, flags=re.I)
        names += [n.strip("% ") for n in re.findall(r"'([^']{2,80})'", clause)]
    names = list(dict.fromkeys(n for n in names if n))
    if not names:
        return ""
    joined = " and ".join(names)
    return (f"The query limited these rows to {joined} (its filter selects that area's Census tracts), "
            f"so they describe {joined} even though no row names it. Do not say the rows might not "
            "cover it.\n\n")


asked_question = ContextVar("asked_question", default=None)


def _answer(q: Question):
    """_answer_question plus, for a follow-up, the stand-alone question it
    was answered as ("asked"), so the page can show what was answered."""
    token = asked_question.set(None)
    try:
        result = _answer_question(q)
        asked = asked_question.get()
        if asked and isinstance(result, dict):
            result = {**result, "asked": asked}
        return result
    finally:
        asked_question.reset(token)


def _cannot(message: str | None = None, sql: str | None = None):
    return {
        "answer": message or "I can't answer that from the data I have.",
        "highlight_geoids": [],
        "highlight_scope": "none",
        "table": [],
        "sources": [],
        "sql": sql,
        "coverage": COVERAGE_BLURB,
    }
