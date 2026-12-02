# CivicLens handoff

Everything UX University needs to run, fix and grow CivicLens after the
build team hands it over (December 2026).

| Guide | Read it when |
| --- | --- |
| [Render: running the live site](render.md) | You need to change the API key, restart, read logs or check a deploy |
| [Code map: where things live](code-map.md) | You want to change something and need to know which file |
| [Moving to Azure and a GPT model](azure.md) | Setting up the Azure grant, switching to GPT-6.1 Terra, tuning it, and always-on hosting |
| [Developing with AI tools](ai-development.md) | You want Claude Code, Codex or similar to make changes safely |
| [`ARCHITECTURE.md`](../../ARCHITECTURE.md) | You need the full technical design and the reasons behind it |

## The one rule

**Never show a number that did not come out of the database in that same
request.** The AI writes a database query and phrases the answer; the numbers
always come from the query's results, and a check removes any figure the
data did not return. Models, hosting and code can all change. This rule
should not.

## First week: what UXU needs to own

| Item | Why it matters | Where |
| --- | --- | --- |
| **Azure billing, then the GPT switch** | The live site runs on a build-team member's free Claude credit. The plan is GPT-6.1 Terra on UXU's Azure grant, once Yao adds the card. | [azure.md](azure.md) |
| GitHub repository admin | Merging to `main` deploys the site. Someone at UXU should own the repo. | GitHub → Settings → Collaborators |
| Render account access | Both services and their settings live there. | [render.md](render.md) |
| The `uxucivic.com` domain | DNS points at Render; renew it with the registrar. | [render.md](render.md#the-domain) |
| A refresh owner | The weekly data job opens a GitHub issue when a source changes. Someone should read it. | [render.md](render.md#data-updates) |
| An Azure budget alert | Stops surprise bills past the grant. | [azure.md](azure.md#step-0-billing-yao) |

## What it costs today

| Item | Cost |
| --- | --- |
| AI model today (Claude Haiku 5.5) | About $0.002 per question, so about $2 per 1,000 questions. Repeated questions within 24 hours are free (cached). |
| AI model after the switch (GPT-6.1 Terra) | Estimated $0.02 to $0.03 per question, paid by the Azure grant: roughly 60,000 to 90,000 questions a year. |
| Hosting (Render free tier) | $0. Works because a GitHub job pings the API every 10 minutes so it doesn't sleep. |
| Data refresh (GitHub Actions) | $0 on a public repository. |
| Azure grant | $2,000 a year, valid to Nov 28, 2027. Covers Azure hosting and Azure OpenAI models, **not** Claude. |

## Before you ship any change

1. Run the tests: `.venv/bin/python -m unittest discover -s evals -p 'test_*.py'`
2. Run the four release questions: `python3 evals/run.py --label <name> --release <commit>`
3. After merging, open `https://civiclens-api-ack0.onrender.com/health` and
   check `commit` matches the merge.
