# CivicLens — architecture

How this system works and, more importantly, **why it is arranged this way**.

Split into two parts on purpose:

- **Principles** are load-bearing. Change them deliberately or not at all.
- **Current implementation** is expected to change. Last true: **Nov 2026**.

---

# Part 1 — Principles

## 1. The model never states a number it did not get from the data

This is the whole product. Everything else is detail.

A language model asked "how many businesses are in Fenton Village" will answer
from its weights, and a wrong number looks exactly like a right one. So the
model is never allowed to produce the figure. It produces the *instructions for
finding* the figure, the database executes them, and the returned rows are the
answer.

> A model that writes numbers can hallucinate one.
> A model that writes a query cannot — the query either runs or it doesn't.

**What this constrains, regardless of implementation:**

- Whatever generates the answer text may only see values that came back from
  the data layer in that same request.
- No step may invent, estimate, round into existence, or infer a figure.
- If the data can't answer the question, the correct output is a refusal, not a
  best guess.

**What it does NOT constrain:** which model, which provider, how many calls,
what query language, what database. All of that is free to change. The
guarantee is about information flow, not technology.

**If you change the pipeline, ask this one question:** *can the text the user
reads contain a number that did not come out of the database in this request?*
If yes, the change broke the product, however well it works otherwise.

## 2. Every answer traces back to a published source

Each answer names the exact table it came from, on the geography it covers.
Not "the Census" — *ACS 5-Year 2020-2024, Table B19013, for these 19 tracts.*

This only works because **provenance is recorded at ingest**. Every row in the
database carries its source name, source URL, vintage, and retrieval date. That
cannot be bolted on later: if the pipeline doesn't record where a row came
from, nothing downstream can reconstruct it.

A citation must also **state its arithmetic**. An answer summing 19 tracts and
a source page showing one tract look like a contradiction unless the citation
says "summed across Silver Spring's 19 census tracts." This cost us a judge's
confidence once; it is not cosmetic.

## 3. Generated queries are untrusted input

The model writes code that runs against the database. Treat it as hostile,
regardless of how reasonable it looks.

Validation lives in `answers/sql_guard.py` and is deliberately layered, so no
single check is the only thing standing between a generated string and the
data. If the storage layer changes, the validation moves with it.

---

# Part 2 — Current implementation

*Everything below is how it works as of Nov 2026 and is expected to change.*

## The request path

```
question
   |
   v
[1] Claude writes SQL        model: claude-haiku-5-5, effort medium, max_tokens 8000
   |                         input: schema prompt (cached) + question
   |                         output: the main SELECT, plus up to 3 labelled
   |                         "-- evidence:" SELECTs for decision questions
   |                         (demand, supply, access, risk, trend, benchmark),
   |                         or "CANNOT_ANSWER"
   v
[2] sql_guard.validate()     model is now OUT of the loop
   |
   v
[3] read-only execution      file:...?mode=ro, 8s timeout, max 200 rows
   |                         a query SQLite rejects gets ONE repair: the model
   |                         sees the error and rewrites it
   v
[4] Claude phrases it        effort medium, max_tokens 4000
   |                         input: question + up to 25 returned rows as JSON
   |                         + exact totals computed by code
   |                         instruction: use ONLY these numbers
   |                         a draft with an unreturned number is rewritten once
   v
answer + sources + the SQL itself
```

Where the time goes (Nov 27, 20 questions, warm server): the database takes
milliseconds; the schema prompt (~24,500 tokens) is read from the prompt
cache. Almost all of the wait is the model writing: the query step writes
1,000-5,600 tokens (thinking plus SQL, 4-21 s) and the writing step
400-2,000 (2-10 s). Typical answer ~11 s, slowest one in ten ~22 s.

Time limits: the query call gets 40 s and the writing call 25 s. A repair
only starts within 20 s of the question and a rewrite within 30 s;
otherwise the first draft is used, with sentences whose numbers fail the
check removed. This caps the worst case at about 85 seconds
instead of four 60 s calls in a row.

When the data is back and the answer still has to be written, `/ask/stream`
sends everything code builds from the rows (map selection, chart, statistic,
tables, sources) with the `answer` step, with no summary. The page shows it
under "Here is the data. Writing a short summary…" while the sentence is
written (Nov 28: first data on screen at a median of 10.9 s against 15.9 s
for the full answer). Every number in the preview is a database value.

Two calls, with the database between them. The call that sees the question
never sees a number; the call that writes the sentence only sees numbers the
database produced.

`CANNOT_ANSWER` is a sentinel, not a vibe. Refusal is a code path the first
call can take, and step 2 checks for it explicitly.

## The guard (`answers/sql_guard.py`, 80 lines)

Seven checks, in order:

1. Strip markdown fences the model sometimes wraps SQL in
2. Reject empty queries
3. Must start with `SELECT` or `WITH` (CTEs are legitimate)
4. Reject any `;` — blocks `SELECT 1; DROP TABLE x`
5. Banned-keyword regex: INSERT, UPDATE, DELETE, DROP, ALTER, CREATE, REPLACE,
   TRUNCATE, ATTACH, DETACH, PRAGMA, VACUUM, REINDEX, GRANT, EXEC
6. Connection opened read-only at the SQLite level (`mode=ro`), so writes are
   physically impossible even if a check were bypassed
7. Progress-handler timeout (8s) and a 200-row cap, so a runaway query can't
   hang the service

## Stack

| Layer | What | Owner |
|---|---|---|
| Ingest | `get_data/` — Census ACS, TIGER, OpenStreetMap, M-NCPPC | Siddharth |
| Storage | `data/silverspring.db` — SQLite, provenance on every row | Siddharth |
| API + AI | `answers/` — FastAPI, two-call bridge, guard, citations | Alan |
| Frontend | `page/` — Leaflet map, no build step | Aryan |

## Deployment

Both services on the Render account `tools@uxuniversity.io`, free tier.

```
Frontend   https://civiclens-pzpt.onrender.com       static site, publish dir: page
API        https://civiclens-api-ack0.onrender.com   web service
Domain     uxucivic.com                              added, pending DNS
```

The frontend selects the local API on port 8000 when served on localhost.
The public frontend uses the Render URL configured in `page/script.js`.

Free-tier API sleeps after 15 minutes idle and takes ~45 seconds to wake
(measured Nov 27). The API keeps itself awake: on Render (`RENDER=true`) a
background thread calls its own public `/health` every 10 minutes, which
Render counts as a visit. `.github/workflows/keep-awake.yml` does the same
from outside as a backup, but GitHub ran none of its scheduled pings in the
first hour, so it can't be relied on alone. One always-on free service uses
~720 of the account's 750 free hours a month. A paid plan or an always-on
host makes both unnecessary.

**Answer cache.** Answers are kept for a day, keyed on the question, the
model and the database file's identity, so a data refresh or deploy starts
fresh and any repeated question is instant. Nothing is pre-answered: every
question takes the same path. Release checks send `Cache-Control: no-cache`. If the server is asleep anyway, the page says it is
starting instead of looking stuck, and waits up to 90 s for map layers and
120 s for an answer.

## Data

Sources and vintages are recorded in the `data_sources` table:

```
ACS 2020-2024          tract and official place estimates, sex, industry,
                       income, language, housing, commuting
ACS 2016-2020          same fields, earlier vintage — this is what makes
                       "what's changing" possible
Census TIGER 2024      tract boundary geometry
OpenStreetMap          mapped businesses and amenities by original tag
OpenStreetMap          neighborhood place points
M-NCPPC                official Silver Spring CBD boundary
```

The official Silver Spring Census Designated Place (GEOID 2472450) has a
published population estimate in `place_data`. The map's selected whole tracts
approximate that area. `industry_employment` identifies its place and tract
estimates separately. Industry figures describe employed residents. Census sex
estimates do not measure self-identified gender.

**Places.** OpenStreetMap place points resolve to their containing tract. The
seven downtown planning districts retain the project's reviewed tract mappings
and their method. These mappings approximate district geography. Counts over
those mappings describe whole tracts and depend on OpenStreetMap coverage.

**Downtown** (Nov 29) means the county's Downtown Plan area, `places.name =
'Silver Spring Downtown'` (5 tracts). OpenStreetMap also has a point named
'Downtown Silver Spring', which sits in one of those tracts; matching the
user's wording to it counted about a fifth of downtown (0 gyms instead of
3). The prompt defines downtown and prefers an official area over a point
for the same place.

A complete rebuild writes and validates a separate database file before
replacing the output. See [the data pipeline](get_data/README.md).

## Map highlighting

`highlight_geoids` in the response, resolved in this order:

1. `geoid` column in the returned rows
2. geoid literals found in the executed SQL (aggregates return no geoid column,
   but the WHERE clause knows)
3. a place named in the question, matched longest-name-first
4. fall back to all 19 Silver Spring tracts

### Ringed places (`listing_details`, Dec 2)

The places an answer counted are listed under it and ringed on the map.
`_listing_details` re-runs the count's own filter to list them, for three
shapes of query: one `COUNT(*)` ("43 restaurants"), a grouped `COUNT(*)`
("5 bars, 8 cafés": the list must equal the sum of the groups), and the
code-built supply query behind decision answers ("Should I open a
bookstore…": the listing SELECT limited to the asked-about tracts, which must
recount to their `listing_count`). If the recount differs, nothing is ringed,
so a ring never marks a place the answer did not count. Rings are yellow
(`#ffd21f`) with a dark outline, a colour no dot or shading uses, and pulse
three times when drawn (not with reduced motion).

## Yearly trend chart

When the returned rows are one count per calendar year (a `year` column,
3+ years, each year once), `_trend_visual` turns them into `visual.kind =
"line"` and the page draws it. The points are the returned rows; nothing is
computed. The chart has no axis numbers, only the returned values for the
highest and latest years, because a rounded axis step is a number the
database didn't produce.

Years a source only partly covers are marked from `community_sources`
first/last record dates and from date bounds in the SQL (records ending
Nov 19 make that year partial). The phrasing step is told which years are
partial and sees all the yearly rows, not just the first 25.

---

## Evidence queries and context data (Nov 23)

A decision question ("should I open a gym", "where should the county put a
pantry") needs several facts side by side and a benchmark, which one query
rarely gives. So the query step may return up to four SELECTs: the main one
first (it drives the map, chart and places exactly as before) and up to three
labelled evidence queries. Each goes through the same guard and read-only
execution; a failing evidence query is logged and skipped. The answer step
sees all their rows, and the number check accepts a figure only if it is in
one of them. Principle 1 is unchanged: every number still comes out of the
database in that request. Each evidence table is shown under the answer.

Comparisons are fair by construction (Nov 27): a rate divides a count by the
population of the same tracts it counted; a district inside Silver Spring is
compared with the *rest* of Silver Spring, not the whole that contains it;
rates use one unit per answer (per 1,000, or per 10,000 when smaller), so none
rounds to 0; and the answer compares areas of different size by rate, never
by raw count. Measured on 10 comparison questions, twice: mismatched
denominators 2 -> 0; blind judge query 3.0-3.1 -> 3.6-4.0, insight
2.7-2.8 -> 3.1-3.3; the 20 general questions unchanged.

**Neighborhood profile (Nov 28, `answers/area_profile.py`).** Decision
questions were the slow class: 20-34 s, against 6-11 s for everything else,
because the model planned and wrote 2-3 evidence queries for demand, access
and risk on every one (3,000-7,000 output tokens, most of it thinking; time
tracks output tokens at ~250/s). Those facts are the same for any business,
so code now builds them. The model writes one line, `-- profile` (every
Silver Spring area plus a Silver Spring row) or `-- profile: <name>: SELECT
geoid FROM places WHERE ...` (one area plus 'Rest of Silver Spring', or
Silver Spring when the area is outside it), and keeps writing the
question-specific main query (competitors, venues). The profile is a fixed
query through the same guard: residents, households, median income (single
areas only; medians don't add), shares under 18, 65+, below poverty,
income mix, renters, no-vehicle households, jobs located and per 1,000
residents, transit stations, bus stops, and distinct crime incidents in the
last 12 months per 1,000 residents. Transit and crime records cover Silver
Spring and its edges only, so outside areas get NULL there, never 0. If the
area SELECT fails, the profile covers all of Silver Spring. The answer step
is told to cite only the 2 profile measures that matter and to flag
crime-per-resident in job-heavy areas. Measured on the 20 questions plus 4
new decision questions, twice each, against the current version twice: the
query step for decision questions went from a median of 16.6-17.5 s to
9.8 s; whole decision questions 26.6-27.6 s -> 20.8-23.0 s; others
unchanged. Blind judge overall: direct 4.27 -> 4.42, insight 3.02 -> 3.15,
honest 3.58 -> 3.73, query 3.98 -> 4.06; decision questions insight
3.17 -> 3.67. What's left on those questions is the answer step (~8-10 s)
and the occasional number-check rewrite.

**Supply line (Nov 29, `area_profile.supply_sql`).** After the profile, the
decision questions were still the slow class (21 of 112 answers over 20 s,
all of them decision or area-comparison questions), because the main query
rebuilt the same comparison every time: the area and the rest of Silver
Spring, residents, a count of the business type, a rate. Code now builds
it. The model writes `-- supply: <what is counted>: SELECT geoid, name,
source_url FROM ... WHERE <filter>` and code counts those listings in the
profile's areas, with residents from the same tracts, a rate per 1,000
(per 10,000 when one would round to 0) and the names (25 or fewer). It is
the main query when the model writes no other. An area named only inside
the profile SELECT ('Long Branch') labels the rows, so answers never say
"the asked-about area". Answers using it must open with the verdict. On
the 11 decision questions plus Yao's four, twice each: the query step for
decision questions 13.6 s -> 4.4 s median; whole answers median 20.9 s ->
13.0 s, slowest 35.6 s -> 17.6 s, over 20 s 19/32 -> 0/32. Blind Opus
judge, same 32: direct 4.44 vs 4.34, insight 3.19 vs 3.19, honest 3.38 vs
3.47, query 3.59 vs 3.50 (decision-only query 3.55 vs 3.20: the model's
category filters vary between runs either way).

**Headline first (Nov 29).** When the supply count is the main result, the
data preview carries a one-line headline written by code from those rows
("Fenton Village: 2 mapped listings for bookstores (1.87 per 10,000
residents), against 0.14 per 10,000 in the rest of Silver Spring."). The
page shows it as the answer until the full answer replaces it: a decision
answer's first line at a median of 4.3 s, the full answer ~13 s. Every
number in it is a row value.

**Query errors fixed in code (Nov 29).** Two kinds of SQLite error used to
cost a second full model call (12-17 s): several whole queries written back
to back without their `-- evidence:` lines (code now cuts them where SQLite
itself accepts the part before the cut, first = main, rest = evidence), and
the column `when` in community_crime / community_ped_struck, an SQL keyword
(code quotes it where it is used as a value; the schema shows it as
`"when"`). The number check also accepts "five-year estimate" (the survey's
name) and a date window the query used ("last 12 months" for
`'-12 months'`), as it already did for filtered years and ZIP codes.

**Zero is an answer (Nov 29).** A query that reads only record tables
(businesses, community_*, county_* records) and returns no rows has found
0 of them, so the answer says "no bowling alleys are in the data for
Fenton Village (0)" with the source caveat, instead of "No data matched".
Not for estimate tables (Census, jobs, rents): an empty lookup there is a
filter that matched nothing, and "0 residents" would be a false figure.
Every `SELECT geoid FROM places WHERE ...` in the query is run first; a
place that matches nothing is named ("I couldn't find a place called X").
Code-written count sentences only name a count when the filter names it
exactly (`osm_amenity = 'restaurant'`); a pattern filter goes to the answer
step, so a count is never called "business listings".

**Lookups with context, ties by margin of error (Nov 29).** A bare count
("43 restaurants") does not say whether that is a lot. For a single listing
count in an area, code splits the count's WHERE into its area filter and
the rest, runs the supply query on the rest, and adds a sentence from those
rows ("That is 4.02 per 1,000 residents, against 0.48 per 1,000 in the rest
of Silver Spring"), only when the supply query recounts the area to the
same number. Census place counts add their margin of error and share of
residents, read from `place_data` by value when the query renamed the
column. When returned rows carry Census margins of error,
`answers/reliability.py` computes each derived rate's margin (Census
proportion formula), tests differences at the 90% level, and tells the
answer step in words which areas are statistically tied ("tied with 15
other areas"), so a 10.0% vs 9.9% ranking is not called a clear highest.
No model call added. Blind judge, same 32 answers: direct 4.53 -> 4.66,
insight 3.44 -> 3.84, honest 3.75 -> 3.88, query 3.78 -> 3.97; mean time
13.2 -> 12.7 s. Since Nov 30 the check no longer depends on the model
returning margin columns: `reliability.attach_margins` looks each returned
estimate up in `acs_measures`, `demographic_estimates`, `tract_data` and
`place_data` by (geoid, value), and pairs a column only when one source
(table, geography, vintage, measure) holds every row's value. Margins the
model returned for those columns are replaced by the database's. Business
counts never match (checked across 40 categories).

**Verdicts that match the evidence (Nov 29).** With a supply count the
answer step is told how strong a verdict the evidence allows ('Yes'/'No'
only when two findings agree and none disagree; 'Maybe' when it rests on
counts alone), that a high rate of existing places can mean an established
market or more competition (say which, and what else supports it), and to
tie each profile measure it cites to the decision. When the supply rows
find almost nothing of the kind in all of Silver Spring, code adds a note
that the category is under-mapped, so a 0 is not called a gap. Wording
avoids "demand": the claim guard rightly rejects "strong demand", and the
first draft of this prompt doubled rewrites (3 -> 6) until reworded (2).
Blind judge, 32 answers: honest 3.75 -> 4.25, query 3.62 -> 3.69, insight
3.56 -> 3.44, direct 4.53 -> 4.22; without two answers broken by unrelated
failures (a rejected query, a trimmed verdict) honest 3.70 -> 4.37, direct
4.53 -> 4.43. Mean time 13.0 s both.

**Follow-ups that point at the answer; unlabelled area rows (Dec 2).** Found
while building the demo history. (1) "who lives there?" after "Where would a
food pantry help most?" was read as Silver Spring, because follow-ups only
saw earlier questions. Each earlier turn now also carries the first
sentence of its answer, with every number removed (`_answer_lead`, done in
the API whatever the page sends), so "there" resolves to the area the answer
named while the query step still sees no database figure. (2) A query that
filters to a place (`geoid IN (SELECT geoid FROM places WHERE name = ...)`)
but returns no area column made the answer step say "the rows don't name
Fenton Village"; `_filtered_area_note` now tells it which area the filter
selected. (3) Two names for one Census area are treated as one area,
without comment. Follow-up chains 11/11 (new chain f10), verdict check 9/9.

**"Open in Google Maps" opens the place (Dec 2).** It used to open bare
coordinates. With a street address the link searches "name, address"
anchored on the dot (`/maps/search/<query>/@lat,lng,18z`), adding "Silver
Spring, MD" when the address has no state. The links were checked in
Google Maps (hidden same-origin frames, 4 at a time) until Google started
showing its unusual-traffic check after 97; the check stopped there and
was not worked around. Of 73 checked, 68 opened the right listing (most
within 30 m) and 5 one 2-3 km away (a different branch, or a business
Google lists at a newer address). `page/gmaps-checks.json` holds those 5
(`pin`: the link opens a pin at the dot) and the places without an address
that checked out (`verified`: name search kept). Name searches for places
without an address were wrong 3 times in 14, so unverified ones open a pin
at the dot. Rechecking the rest needs the Google Places API (a key with
billing; ~480 lookups fit in its free monthly credit).

**Asked-about areas keep their name; outside areas get drawn (Dec 2).** A
one-tract area in the profile or supply rows used to be labelled by its
tract, which the answer step turned into that tract's nearest neighbourhood
name: "What about Takoma Langley?" was answered about "New Hampshire
Gardens". A one-tract area is now labelled with the name asked about
(several-tract areas already had a named total row). And the map draws only
Silver Spring's 19 tracts, so an area outside it had nothing to highlight:
`/tracts?geoids=...` now returns specific tracts, and the page fetches the
outlines an answer highlights but the map lacks. Business dots still cover
Silver Spring only, so the map's place count reads 0 there.

**Verdicts only when asked (Dec 2).** The instruction to open with a verdict
used to switch on when certain data came back (a supply count or the
neighborhood profile), so a fact question that happened to pull that data
could open with "Yes." ("What venues are nearby and who lives around
there?"). Now the answer step opens with Yes/No/Probably/Maybe only when
the question asks whether to do something, with the recommended area when
it asks where or which area, and answers fact questions (what, how many,
who) directly. `evals/verdict_check.py` asks 6 fact and 3 decision
questions: 8/9 before (the workshop question said "Yes"), 9/9 after;
"where" questions still lead with the area and decision follow-ups keep
their verdict.

**Periods, exact categories, kept leads (Nov 30).** Dated tables (crime,
permits, crashes) default to the 12 months up to their last record unless
the question names a period; `_period_note` tells the answer step the
period the returned dates cover, and flags a span over about a year so a
nine-year total is never read as yearly. The query prompt lists every
`businesses.category` value and requires `category IN (...)` with exact
values, never LIKE on a stem (bike-share docks are not bike shops; charity
shops are not food pantries). When the number check trims the sentence that
named the recommended area, `_restore_lead` reopens the answer with the
draft's verdict and that area name (both checked against the rows), adding
no number. No model call added.

**Past questions (Dec 1).** The page keeps each user's last 20 answers in
their own browser (`localStorage`, key `civiclens.history.v1`) and lists the
latest 5 under "Try a question". Clicking one redraws the saved answer
instantly, with no model call, under a note that it is a saved copy and
that asking again gets current data. Nothing is sent to or stored on the
server, so there is no login and history does not follow a user to
another device; Safari may clear it after about a week without a visit.
Refusals and errors are not saved; asking the same question again moves it
to the top. Syncing across devices would need sign-in and a persistent
database (the free Render server's disk is wiped on every deploy).

**Follow-up questions (Dec 1).** After an answer the page offers "Follow
up" (the default) or "New question". A follow-up sends the last 3 answered
questions, each as the stand-alone question it was answered as, with its
SQL (`context` in the request), never earlier answers or rows, so the query
step still sees no database number. With context, the query step first
writes one line, `-- question: <the question made to stand alone>`,
carrying over only what the new question leaves unsaid and, when earlier
questions differ, only the most recent place or topic. Code strips that
line and answers the restated question exactly like a fresh one (place
matching, code-written counts, the answer step), and returns it as
`asked`; the page shows "Follow-up, answered as: ..." so a wrong
carry-over is visible. Still one query call and one writing call. A fresh
question's prompt and cache key are byte-for-byte what they were before
(`evals/test_follow_ups.py`); a follow-up's cache key includes its earlier
turns. `python -m evals.follow_ups` runs the chains in
`evals/follow_up_questions.json` (written before the feature): 10 of 10
follow-ups restated correctly, mean 9.5 s.

**Recent conversations card (Dec 2).** "Your recent conversations" is its
own card (`#answerHistory`, grid area `history`): under the answer card in
the left column on wide screens, with the pinned map spanning both rows;
last, after the map, on one-column layouts. A Hide/Show link in its header
folds it to the header; it opens on every page load.

**Map under the open answer on narrow screens; hideable filters (Dec 2).**
At 1100 px and below (one column), `placeMap()` moves the map panel into
the open turn of the conversation, right under its answer, and back to its
column when the layout widens; Leaflet re-measures after each move. A
"Hide" link in the "Show on map" box's header hides it and gives the map
its space; while hidden, a "Filters" button on the map's top-right corner
brings it back. The filters show on every page load, on every screen;
hiding them lasts until the page is reloaded.

**Map pinned beside the answers (Dec 2).** On screens wide enough for the
two columns (over 1100 px), the map panel is `position: sticky` just below
the sticky menu bar and capped to the screen height, so a long conversation
never scrolls it away. When a new answer arrives, or a question in the
thread is opened, the page scrolls that question to just under the menu if
it is off screen or low on it, which puts it beside the map. The menu's
height is measured into `--header-h` (it is taller on phones). Narrower
screens stack the map below as before and only get the scrolling.

**Thread layout (Dec 2).** A conversation reads as a numbered thread: a
number per turn and a line joining them; turns after the first carry a
"Follow-up" label; earlier turns are light (question, two lines of answer,
"Show full answer", shaded on hover); the open turn's full answer uses
the panel's full width, like a one-question answer, and is the one the map
shows. Opening an earlier turn expands it
in place, so the order never moves. A one-question conversation shows no
numbers or line.

**Simpler conversation controls (Dec 1, later).** The two-way Follow up /
New question switch and the "Follow-up" tags were confusing, so: a fresh
page shows only the question box with example questions as a horizontal
row of cards under it. Mid-conversation the examples hide and one line
says "Continuing from <newest question>" with a New question button. The
next question always continues from the newest answer, as in any chat;
opening an older card is only for looking back. History lists whole
conversations ("<first question> · 3 questions · date").

**Conversation on screen (Dec 1).** A thread shows like a chat: earlier
questions stack as cards (question, written answer, "Show map and data"),
and one answer is open in full below its question, with the map, places,
chart and supporting data. There is one map, so it always shows the open
answer; clicking a card opens that answer and a follow-up then continues
from it (new turns are added at the end). Cards reuse answers already in
the browser: no model call. History entries carry a `threadId`, so
reopening any question brings its whole thread back. The restated
follow-up question is shown to users, so the prompt asks for plain words
with no table, column or code names.

**Timing.** `python -m evals.latency --label NAME --repeat 2` runs every
eval question through the real pipeline and records each step's seconds and
tokens (`evals/latency_questions.json` holds 36 held-out questions of every
kind). It makes real model calls: keep runs small.

**Quality check without API cost.** `python -m evals.blind_pairs make
BEFORE.json AFTER.json --name X` writes the two runs' answers as shuffled
A/B pairs (`evals/runs/blind-X/pairs.md`, key kept apart); a Claude Code
subagent reads only pairs.md and writes scores.json; `score --name X`
unblinds. A judge must see the whole query: shown only the model's
one-line supply filter, it scored decision queries 3.6 -> 3.05; shown what
code builds around it, 3.7 -> 3.75 (Nov 29, same 32 answers).

Context tables, built by `get_data/fetch_insights.py` and registered in
`insight_sources` (same columns as `community_sources`, so the prompt
describes them automatically; guidance in `answers/insight_context.py`):

| Table | Source | Answers |
|---|---|---|
| `acs_measures` + `acs_measure_labels` | Census API, ACS 2016-2020 and 2020-2024, every county tract, every Maryland place, ZIP areas, counties, state, US | rent, home value, rent burden, poverty, unemployment, age, degrees, commute, cars, broadband, limited English, languages, occupation, industry; comparisons with Bethesda, Rockville, the county |
| `jobs_by_tract` | LEHD LODES 8 workplace data, 2018 and 2023 | jobs located here by sector, pay and age (daytime population) |
| `business_patterns` | County Business Patterns 2018-2023 by ZIP and county | establishments by detailed industry, change over time, per resident |
| `county_commercial_permits` | dataMontgomery i26v-w6bd | big projects, new construction |
| `county_crashes`, `county_crash_nonmotorists` | dataMontgomery bhju-22kf, n7fk-dce5 | crashes by time, light, severity, pedestrians and cyclists |
| `county_parking_facilities` | dataMontgomery rd7s-ntxu | public garage and lot capacity |
| `county_food_businesses` | dataMontgomery inspections (5pue-gfbe, dkrp-gr48) | food businesses with first/latest inspection (openings, closures) |
| `county_rental_survey` | dataMontgomery 65hk-6zwc | average rent by building and unit type, 2016-2022 |
| `county_liquor_licenses` | dataMontgomery c6rw-fazn | licensed restaurants, bars, stores |
| `county_development_pipeline` | Montgomery Planning pipeline layer | approved, unbuilt homes and space |
| `places` (kind 'planning area') | Montgomery Planning master/sector plan boundaries | named areas such as Long Branch, Takoma/Langley |

These are loaded once, not by the weekly refresh. Rerun with
`python -m get_data.fetch_insights [--only NAME ...]`.

---

# Part 3 — Things we tried that don't work

Permanent. These cost hours; don't rediscover them.

**Thinking off for the writing step is faster and wrong** (Nov 27). It cut
the step from ~800 output tokens to ~180, but answers said things like
"violent crime has risen, from 189 to 188" and opened with a misplaced
"No:". The number check can't catch a wrong direction. Effort "low" for
either step saved 1-2 s and scored slightly lower in three blind rounds.

**Merging the two model calls is not possible** without breaking Principle 1:
the call that writes the sentence must see the rows, which don't exist until
the query has run. Lookups that code can phrase (counts) already skip the
second call.

**Thinking off for the query step** (Nov 27) cut the typical answer from
18 s to 7 s and gave wrong numbers: the female-population question returned
the total population, violent crime was counted with no area filter. The
query step needs its thinking.

**Writing the main query and the evidence queries in two parallel calls**
saved nothing: the evidence call does all the same thinking and takes as
long as the original single call.

**Two quick drafts without thinking, used when they agree** (Nov 28), raced
against the usual query. Agreement caught real errors (42 vs 43 restaurants),
but "one draft's numbers inside the other's" let a narrower draft drop part
of the question (Bethesda in a Silver Spring vs Bethesda question), and with
exact agreement required it fired on 4 of 28 questions, did not move the
median, and dropped a caveat the usual path gave. Removed.

**Compact rows for the writing step** (Nov 29): sending the rows as a
table instead of indented JSON cut its input 23% but not its time (it
thought slightly longer; 2 of 20 decision answers went over 20 s).
Reverted. The writing step's time is its thinking, not its reading.

**Racing identical model calls** (Nov 29): sending each call twice and
taking the first reply cut answers over 20 s from 21 to 8 of 112, but the
first copy to finish is the one that thought least. Fewer decision answers
used the profile (18 -> 16 of 20), answers were shorter, and one answered
Yao's female-residents question with the total population. Removed.

**Pre-answering the page's example questions** made those five instant but
nothing else; removed in favour of the general day-long cache.

**Prompt-cache misses are not a speed cost.** A miss on the ~24,800-token
prompt starts within ~0.5-0.8 s, the same as a hit.

**Streaming the answer text** would show sentences before the number check
has passed them. The page shows each step and the map selection instead.

**Shorthand for the 19 Silver Spring tract ids** (model writes one word, code
expands it) cut query output by only ~8% and scored slightly lower; reverted.

**ACS 2019 cannot be used for trends.** It predates the 2020 tract redraw, so
geoids don't line up across it. 2016-2020 and 2020-2024 share boundaries.

**B16001 is not published at tract level.** We pulled it for language data and
got 232 empty rows with no error anywhere. Use **C16001**. The general lesson:
*an empty column is more dangerous than an error* — write invariant checks on
ingest rather than trusting that success means success.

**`median_income = 250001` is not a number.** It's the Census top-code for
"higher than we publish." Excluding it revealed the real spread: $47,227 to
$201,591.

**Census citation links default to the United States.** A link like
`data.census.gov/table/ACSDT5Y2024.C16001` opens on the whole country and is
useless as evidence. Add the geography parameter: `?g=050XX00US24031` for the
county, `?g=1400000US<geoid>` for a tract.

**Fenton Village is not the four tracts you'd guess.** The hand-drawn version
included a tract contributing 4.4% of the district and missed three worth ~25%.
Use the namesake-street-clipped-to-CBD method.

**Manual Render setup does not apply `render.yaml`.** A static site created
through the dashboard needs the `/` → `/index.html` rewrite added by hand, or
the root 404s while every other path works.

**The Census API wants the 5-digit place code.** `for=place:72450&in=state:24`,
not the 7-digit GEOID `2472450`; the wrong form returns an empty body, not an
error.

**County inspection records changed vocabulary in July 2024.** The older
dataset says Restaurant / Carry Out / Market, the newer says Food Service
Facility, and the same business is spelled differently across the two. Match
on normalized address plus first name word, and compare by `category`.

**Every ACS cell for every Maryland place made the database 194 MB.** The
file is committed to git (GitHub's hard limit is 100 MB). Detail tables are
kept only for local places, labels live in `acs_measure_labels`, and there are
no indexes on `acs_measures` (a scan takes milliseconds). It is 66 MB now.
