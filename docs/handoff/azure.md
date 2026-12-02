# Moving to Azure and a GPT model

**The plan:** run CivicLens on UX University's **Microsoft for Nonprofits
Azure grant** ($2,000 a year, valid to **Nov 28, 2027**). That means two
moves:

1. **The AI model:** from Claude Haiku 5.5 (Anthropic, billed separately) to a
   **GPT model in Azure OpenAI**, which the grant pays for. The build team's
   pick is **GPT-6.1 Terra**.
2. **Hosting:** the API from Render's free tier to **Azure App Service**, which
   is always on.

Until the model switch is live, the site keeps running on the current
Claude key (a team member's free credit). If that runs out first, a small
Anthropic key on Render is the stopgap ([render.md](render.md#change-the-api-key)).

## Step 0: billing (Yao)

The grant was claimed on Nov 28, 2026. To use it:

1. Finish the Azure setup from Microsoft's email (portal link). **Yao adds
   UXU's card.** The grant is used first; the card is only charged past it.
2. Azure portal → **Cost Management → Budgets → Add**: about **$150 a month**,
   email alert at 80%.

Nothing below can start until this is done.

## Why GPT-6.1 Terra

| | Claude Haiku 5.5 (today) | GPT-6.1 Terra | GPT-6 Luna |
| --- | --- | --- | --- |
| Paid by | Anthropic bill | **Azure grant** | Azure grant |
| Benchmark score (Artificial Analysis) | 37 | **51** | 28 |
| Speed | baseline | about the same | faster |
| Price per million tokens (in / out) | $0.10 / $0.50 | about $1 / $5 | lower |
| Estimated cost per question | ~$0.002 | **~$0.02 to $0.03** | lower |

Terra scored highest and is about as fast as Haiku. Luna is cheaper but
scored lower, and accuracy matters more here than speed. Terra prices come
from third-party listings (Nov 29, 2026); check the Azure pricing page when
you deploy.

**What the grant buys:** after hosting (~$156 a year), about $1,840 is left
for questions. At $0.02 to $0.03 each, that is roughly **60,000 to 90,000
questions a year**. Repeated questions within 24 hours are free (cached).

## Step 1: deploy the model

1. Azure portal → **Microsoft Foundry** → create a project in **East US**.
2. **Model catalog → GPT-6.1 Terra → Deploy**, deployment type **Global
   Standard** (or **US Data Zone** to keep data in the US).
   Some accounts need access enabled per project; if you get a 403, request
   it on the model's page.
3. Note the **endpoint**, **key** and **deployment name**.

Guide: [Azure OpenAI in Microsoft Foundry](https://learn.microsoft.com/azure/ai-foundry/openai/).

## Step 2: change the code

The change is small because one function talks to the model:
`_ask_claude` in `answers/main.py`. Everything else (the query guard, the
number check, the cache) stays as it is.

- Add an Azure OpenAI client next to the Anthropic one, using the official
  `openai` Python package's Azure client, and a setting such as
  `MODEL_PROVIDER=azure` so you can switch back instantly.
- Map the settings: `max_tokens` → the GPT max output setting; `effort`
  (`medium` today) → GPT's reasoning effort; `effort="off"` → lowest
  reasoning.
- **Prompt caching:** Claude needs a `cache_control` marker; Azure OpenAI
  caches automatically when the start of the prompt repeats exactly. The code
  already puts the ~24,500-token database description first and unchanged,
  so keep it that way.
- Errors: `anthropic.APIConnectionError` is caught in `answers/main.py`; catch
  the OpenAI equivalent too.
- New Render (or App Service) settings: `AZURE_OPENAI_ENDPOINT`,
  `AZURE_OPENAI_API_KEY`, `AZURE_OPENAI_DEPLOYMENT`. Never in a file.

## Step 3: tune it for GPT

The prompts were written and tested for Claude. A different model follows
instructions differently, so expect some answers to get worse at first.
Fix that with **prompts and tests, not by special-casing questions**.

1. **Measure first.** On a branch, with the new model:
   - unit tests: `.venv/bin/python -m unittest discover -s evals -p 'test_*.py'`
   - UXU's four questions: `python3 evals/run.py --base-url http://127.0.0.1:8000 --label terra-1`
   - follow-ups: `python -m evals.follow_ups --label terra-1`
   - decisions vs facts: `python evals/verdict_check.py terra-1`
   - a **blind comparison** against today's answers: `evals/blind_pairs.py`
     (a judge sees two answers labelled A and B and scores them without
     knowing which model wrote which).
2. **Read the failures.** Typical GPT differences: SQL in another dialect
   (it must be SQLite), extra explanation around the SQL, markdown fences,
   different rounding, or a longer answer.
3. **Change the prompt, not the question.** Add a rule or a short worked
   example to the prompt in `answers/main.py` or `answers/schema.py` that
   fixes the whole kind of failure, then re-run step 1. Keep going until the
   numbers match or beat Claude's.
4. **Switch** only when the four questions pass, follow-ups resolve, and the
   blind comparison shows no extra wrong figures. Speed and price come second.

### Fine-tuning?

Probably not needed, and try it last. Prompt changes are free, instant and
easy to undo; fine-tuning costs money, needs hundreds of good examples and
must be redone for each new model. Consider it only if one kind of SQL
mistake keeps happening after prompt fixes, and only if Foundry supports
fine-tuning for the model you deployed. The training data would be pairs of
question → correct SQL, collected from eval runs the team has checked.

### Let your AI tools do the work

This whole switch is a good job for a coding agent (Claude Code, Codex or
GitHub Copilot in agent mode). Open it in the repository and paste:

```text
Read ARCHITECTURE.md and docs/handoff/azure.md. On a new branch, add Azure
OpenAI (deployment in AZURE_OPENAI_DEPLOYMENT) as a second model provider
behind a MODEL_PROVIDER setting, changing only _ask_claude and its error
handling in answers/main.py. Keep the query guard, number check and cache
unchanged. Then run the unit tests, the four release questions, the
follow-up chains and verdict_check against a local server using the Azure
model, and show me every answer that got worse compared with the Claude run.
Propose prompt changes that fix each kind of failure without naming specific
questions, apply them one at a time, and re-run after each. Never put keys
in files.
```

Review the pull request it opens, and merge only after the checks above.

## Step 4: host the API on App Service (about $13 a month)

Why: no sleeping, no 45-second wake-up, no keep-awake job. The page
(`page/`) can stay on Render's free static hosting or move to Azure Static
Web Apps (free tier).

1. Azure portal → **Create a resource → Web App**. Publish: **Code**.
   Runtime: **Python 3.12**. Region: **East US**. Plan: **Basic B1**.
2. **Configuration**: startup command
   `python -m uvicorn answers.main:app --host 0.0.0.0 --port 8000`;
   **Always On: On**; add the environment variables from Step 2.
3. **Deployment Center** → GitHub → this repository, branch `main`. Azure
   adds a workflow that deploys on every merge, like Render does now.
4. Check `https://<your-app>.azurewebsites.net/health`, then run
   `python3 evals/run.py --base-url https://<your-app>.azurewebsites.net --label azure-1`.
5. Change `API_BASE_URL` near the top of `page/script.js` to the Azure
   address and merge.
6. After a quiet week, delete `.github/workflows/keep-awake.yml` and the
   Render API service.

Guide: [Deploy a Python (FastAPI) web app to Azure App Service](https://learn.microsoft.com/azure/app-service/quickstart-python).
