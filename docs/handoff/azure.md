# Moving to Azure

UXU has a **$2,000-a-year Microsoft for Nonprofits Azure grant**, valid to
**Nov 28, 2027**. It can pay for two things CivicLens uses today on other
services:

| | Today | On Azure | Grant covers it? |
| --- | --- | --- | --- |
| Hosting the API | Render free tier, kept awake by a ping job | **App Service**, Basic B1, "Always On" | Yes |
| The AI model | Claude Haiku 5.5 via Anthropic, about $0.002 a question | **Azure OpenAI** model in Microsoft Foundry | Yes |
| Claude on Azure | | Sold through the Azure Marketplace by Anthropic | **No**, billed separately |

You can do either move on its own. Hosting is the easy, low-risk one. The
model switch needs testing first.

## Before anything: set a budget alert

Azure portal → **Cost Management → Budgets → Add**. Set the budget to about
$150 a month with an email alert at 80%. The grant stops at $2,000; past that
UXU's card is charged.

## Part 1: host the API on App Service (about $13 a month)

Why: no sleeping, no 45-second wake-up, no keep-awake job, and support from
Microsoft. The website (`page/`) can stay on Render's free static hosting, or
move to Azure Static Web Apps (free tier).

1. Azure portal → **Create a resource → Web App**.
   - Publish: **Code**. Runtime: **Python 3.12**. Region: **East US**.
   - Pricing plan: **Basic B1**.
2. Web App → **Settings → Configuration**:
   - **Startup command:**
     `python -m uvicorn answers.main:app --host 0.0.0.0 --port 8000`
   - **General settings → Always On: On.**
   - **Environment variables:** add `ANTHROPIC_API_KEY` (and any others from
     [render.md](render.md#change-the-api-key)).
3. Web App → **Deployment Center** → Source: **GitHub** → this repository,
   branch `main`. Azure adds a GitHub Actions workflow that deploys on every
   merge, just like Render does now. Set the build to install
   `answers/requirements.txt`.
4. Open `https://<your-app>.azurewebsites.net/health`. It should show
   `"ok": true` and the latest commit.
5. Run the four release questions against the new address:
   `python3 evals/run.py --base-url https://<your-app>.azurewebsites.net --label azure-1`
6. Change `API_BASE_URL` near the top of `page/script.js` to the Azure address
   and merge. The live page now uses Azure.
7. Watch it for a week, then delete `.github/workflows/keep-awake.yml` and the
   Render API service.

Microsoft's guide:
[Deploy a Python (FastAPI) web app to Azure App Service](https://learn.microsoft.com/azure/app-service/quickstart-python).

## Part 2: switch the model to Azure OpenAI (optional, test first)

Why: the grant would pay for questions, so UXU has no separate AI bill.
Risk: a different model may answer worse. Every candidate must pass the same
checks the current model passed.

1. Azure portal → **Microsoft Foundry** → create a project → **Deploy a
   model**. The build team's best candidate was **GPT-6.1 Terra** (similar
   speed to Haiku, stronger on benchmarks, about 10x the price per token, so
   roughly $0.02 to $0.03 a question). Note the endpoint and key.
2. Change `_ask_claude` in `answers/main.py` to call the Azure model. It is
   the only function that talks to the model. Keep the two-step flow (query,
   then answer) and the number check exactly as they are.
3. Test on a branch, on your computer:
   - the unit tests;
   - the four release questions (`evals/run.py`);
   - the follow-up chains (`evals/follow_ups.py`);
   - a blind side-by-side against the current answers (`evals/blind_pairs.py`).
4. Switch only if the new model gets the same facts right with no extra wrong
   figures. Speed and price are secondary to that.

Microsoft's guide:
[Get started with Azure OpenAI in Microsoft Foundry](https://learn.microsoft.com/azure/ai-foundry/openai/).
