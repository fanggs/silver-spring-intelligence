# Render: running the live site

CivicLens runs as two services on [Render](https://dashboard.render.com),
both on the free plan, in UXU's shared tools workspace. Both are defined in
[`render.yaml`](../../render.yaml).

| Service | What it is | URL |
| --- | --- | --- |
| `civiclens` (static site) | The page people see: the files in `page/` | https://uxucivic.com (also https://civiclens-pzpt.onrender.com) |
| `civiclens-api` (web service) | The Python API that answers questions | https://civiclens-api-ack0.onrender.com |

## How deploys work

Merging a pull request into `main` on GitHub deploys both services
automatically. There is no manual step. A deploy takes 2 to 5 minutes.

Check it worked: open
[`/health`](https://civiclens-api-ack0.onrender.com/health). It shows
`"ok": true` and the `commit` that is running. That commit should match the
merge you just made (the first 7 characters of its id).

The page's files are cached by the browser. When you change `style.css` or
`script.js`, also change the `?v=` tag after them in `page/index.html`,
`about.html` and `feedback.html`, or visitors keep the old version.

## Change the API key

Today the API needs one secret: `ANTHROPIC_API_KEY`. After the switch to
GPT on Azure ([azure.md](azure.md)) the Azure OpenAI settings go here
instead, the same way.

To replace the Claude key (for example as a stopgap if the current credit
runs out before the Azure switch):

1. Create a key at [console.anthropic.com](https://console.anthropic.com)
   under UXU's own organization, and add billing and a spend limit.
2. Render → `civiclens-api` → **Environment** → edit `ANTHROPIC_API_KEY` →
   paste the new key → **Save, rebuild and deploy**.
3. When the deploy finishes, ask the live site a new question to confirm it
   answers.

Never put a key in a file in this repository. The repository is public.

Other optional settings on the same page:

| Variable | Default | What it does |
| --- | --- | --- |
| `ANTHROPIC_MODEL` | `claude-haiku-5-5` | Which Claude model answers |
| `CIVICLENS_SQL_EFFORT`, `CIVICLENS_ANSWER_EFFORT` | `medium` | How hard the model thinks. Lower was tested and gave worse answers. |
| `CENSUS_API_KEY` | none | Only for the data refresh (set in GitHub, not Render) |

## Logs and restarts

- **Logs:** Render → `civiclens-api` → **Logs**. Each question shows its
  timing and any error.
- **Restart:** Render → `civiclens-api` → **Manual Deploy** → *Deploy latest
  commit*. A restart also empties the 24-hour answer cache.
- **Roll back:** Render → **Events** → pick an earlier deploy → *Rollback*.
  Or revert the pull request on GitHub, which redeploys.

## Keeping it awake

Free Render services sleep after 15 minutes without visitors, and waking
takes about 45 seconds. The GitHub workflow
[`keep-awake.yml`](../../.github/workflows/keep-awake.yml) calls `/health`
every 10 minutes to prevent that. It only fits in the free plan's 750 hours
a month while the API is the workspace's only free web service. On a paid
plan (Render Starter, about $7 a month) or on Azure with "Always On", delete
that workflow.

## Data updates

[`refresh-data.yml`](../../.github/workflows/refresh-data.yml) runs every
Monday. It refreshes crime, permits, pedestrian incidents and the business
listings, checks for a new Census release, runs every test, and only then
commits the new database, which deploys. If a source needs a person, it opens
a "Data refresh needs attention" issue on GitHub. Run it by hand from
GitHub → **Actions** → *Weekly data refresh* → *Run workflow*.

## The domain

`uxucivic.com` points at the static site: `www` is a CNAME to
`civiclens-pzpt.onrender.com` and the root `@` is an A record to
`216.24.57.1` (Render's address). Both are set at the domain registrar.
Render → `civiclens` → **Settings → Custom Domains** shows whether they verify.

If the API ever moves to a new address, update `API_BASE_URL` near the top of
`page/script.js` or the page stops answering.
