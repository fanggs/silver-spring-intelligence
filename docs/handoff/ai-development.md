# Developing CivicLens with AI tools

Most of CivicLens was built with AI coding agents (Claude Code and Codex)
working in this repository. You can keep developing it the same way, even
without deep Python or JavaScript experience, if you give the agent the
right context and keep the checks below.

## Tools

| Tool | What it is | Link |
| --- | --- | --- |
| Claude Code | Anthropic's coding agent: terminal, desktop app, VS Code | https://claude.com/claude-code |
| Codex | OpenAI's coding agent | https://openai.com/codex |
| GitHub Copilot | Code suggestions inside VS Code | https://github.com/features/copilot |

Open the agent **in the repository folder** so it can read the code, run the
tests and make a branch.

## Give it context

Agents read a rules file at the start of every session: `CLAUDE.md` for
Claude Code, `AGENTS.md` for Codex. Create one at the top of the repository
(it is listed in `.gitignore`, so it stays on your computer) and paste this:

```markdown
# CivicLens: rules for coding agents

Read ARCHITECTURE.md and docs/handoff/ before changing anything.

## The rule that does not bend
The user must never read a number that did not come out of the database in
that same request. Before any change to the answer path, ask: could the text
on screen now contain a figure the database didn't produce? If yes, don't.

## Working rules
- Fix problems generally. Never special-case one question's wording.
- Work on a branch and open a pull request. Merging to main deploys the site.
- Before calling anything done:
  1. .venv/bin/python -m unittest discover -s evals -p 'test_*.py'
  2. python3 evals/run.py --label <name> --release <commit>
  3. After merge, /health "commit" matches the merge.
- Check page changes on a phone width (375px) and a computer width
  (1440px), in light and dark mode.
- Never put API keys in a file in the repo. The repo is public.
- Keep test runs that call the AI small: each question costs money.
```

The other files the agent should read:

- [`ARCHITECTURE.md`](../../ARCHITECTURE.md): how it works, why, and dead
  ends already tried (Part 3) so the agent doesn't repeat them.
- [`code-map.md`](code-map.md): which file does what.
- [`evals/README.md`](../../evals/README.md): what each test checks.

## How to ask for a change

Describe what a user sees, not the code. Good requests:

- "On a phone, the example questions overflow the screen. Make them fit."
- "Add a new example question about grocery stores in Long Branch."
- "When someone asks about parking, the answer says it has no data. Add the
  county's parking data and make it answerable."

Then ask the agent to show it working: run the tests, run the four release
questions, and take screenshots at phone and computer widths. Read the
pull request before merging.

## Prompts that help

- "Explain how a question flows through the code, file by file."
- "Before changing anything, tell me which files this touches and why."
- "Write a test that fails now and passes after your fix."
- "Check this change against the one rule in CLAUDE.md."

## Learn more

- Claude Code docs: https://docs.claude.com/en/docs/claude-code/overview
- Claude API (model, prompt caching, pricing): https://docs.claude.com
- FastAPI tutorial: https://fastapi.tiangolo.com/tutorial/
- Leaflet map library: https://leafletjs.com/reference.html
- SQLite: https://www.sqlite.org/lang_select.html
