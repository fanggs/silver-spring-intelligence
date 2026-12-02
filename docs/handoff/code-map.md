# Code map: where things live

CivicLens has three parts: a database file, a Python API that answers
questions from it, and a plain web page. No framework, no build step.

```
silver-spring-intelligence/
├── page/            The website (HTML, CSS, plain JavaScript, Leaflet map)
├── answers/         The API: question in, checked answer out (FastAPI, Python)
├── data/            silverspring.db, the SQLite database (committed, ~67 MB)
├── get_data/        Scripts that build and refresh the database
├── evals/           Tests and the four release questions
├── docs/            Notes on data and fixes; this handoff
├── .github/workflows/  Weekly data refresh and keep-awake jobs
├── render.yaml      How Render runs the two services
└── ARCHITECTURE.md  The full design, the rules, and dead ends
```

## How a question is answered

1. **Page** (`page/script.js`) sends the question, plus the last three turns
   of the conversation, to `POST /ask/stream`.
2. **Query step** (`answers/main.py`): Claude reads the database description
   (`answers/schema.py`, cached so it is cheap) and writes one SQL query.
3. **Guard** (`answers/sql_guard.py`): the query must be a single read-only
   `SELECT` on known tables. It runs with an 8-second limit and 200 rows.
4. **Code adds the standard pieces**: neighborhood profile and competitor
   counts for decision questions (`answers/area_profile.py`), Census margin
   of error checks (`answers/reliability.py`).
5. The page shows the map and data first, then **the answer step** has Claude
   write the text from the returned rows only.
6. **Number check** (`answers/main.py`): every figure in the text must match a
   returned value; sentences with unmatched figures are removed.
7. Answers are cached for 24 hours (`answers/response_cache.py`).

## Where to change common things

| I want to change… | File |
| --- | --- |
| Words, layout or buttons on the page | `page/index.html`, `page/style.css` |
| Colours and light/dark theme | `page/theme.css`, `page/theme.js` |
| Map behaviour, charts, history, follow-ups | `page/script.js` |
| The About or Feedback page | `page/about.html`, `page/feedback.html` |
| The example questions | `page/index.html` (`data-question=` buttons) |
| What the AI is told about the data | `answers/schema.py`, `answers/*_context.py` |
| How answers are written (tone, verdicts, next steps) | prompts in `answers/main.py` |
| The decision-question profile (income, renters, transit…) | `answers/area_profile.py` |
| Which model is used | `ANTHROPIC_MODEL` on Render, or `MODEL` in `answers/main.py` |
| Neighborhood names and their Census tracts | `places` table, built by `get_data/fetch_places.py` |
| A new data source | a fetch script in `get_data/`, then `schema.py` so the AI knows it |
| What the weekly refresh does | `get_data/refresh.py` and `.github/workflows/refresh-data.yml` |

## Data

`data/silverspring.db` is one SQLite file. Main tables: `tract_data` and
`tract_history` (Census estimates per area), `businesses` (OpenStreetMap
listings), `places` (neighborhood names to Census tracts), `acs_measures`
(extra Census measures), and county tables for crime, permits and crashes.
`get_data/README.md` explains how each is built and refreshed.

## Run it on your computer

```bash
python3 -m venv .venv
.venv/bin/pip install -r answers/requirements.txt
echo "ANTHROPIC_API_KEY=your-key" > .env      # never commit this file
.venv/bin/python -m uvicorn answers.main:app --port 8000
# second terminal:
python3 -m http.server 5500 --directory page
```

Open http://localhost:5500. On localhost the page talks to your local API
automatically.

## Tests

| Command | What it checks | Costs money? |
| --- | --- | --- |
| `.venv/bin/python -m unittest discover -s evals -p 'test_*.py'` | About 250 unit tests | No |
| `python3 evals/run.py --label NAME --release COMMIT` | The four release questions from UXU, against the live API | About 1 cent |
| `python -m evals.follow_ups` | Follow-up questions are understood | A few cents |

See `evals/README.md` for the rest.
