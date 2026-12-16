# GEO Growth Agent

A local workbench for measuring how AI assistants describe a business, reviewing the sources behind those answers and testing changes to published content. The interface is primarily in Chinese. The question generator and three social caption formats support English.

[Experiment workflow · 中文](docs/WORKFLOW.md) · [License](LICENSE)

| Stage | Available in this edition |
| --- | --- |
| Prepare | Create a subject, add verified facts and approved imagery, then select a stable question panel. |
| Measure | Run model API samples or enter answers and displayed citations from a fresh consumer chat. These are separate datasets. |
| Diagnose | Review mentions, recommendations, citation completeness and missing sources by platform and question family. |
| Publish | Prepare an English TikTok photo caption, Instagram caption or X post. A human reviews, publishes and registers the permalink. These receipts stay pending until an authorized readback connector exists. |
| Learn | For verified publications, compare treatment and control questions at days 7 and 14. Only eligible day-7 comparisons inform the new feedback loop. |

## Source and permissions

This is proprietary, source-available software. The [license](LICENSE) allows inspection, local non-commercial evaluation and proposed changes submitted to the project. Commercial use, hosting for others and redistribution require separate permission, subject to the platform rights described in the license. Third-party dependencies retain their own terms.

源码可查看，允许在本地做非商业评估，也可向项目贡献修改。商用、对外托管和另行分发须取得授权。提交前请阅读[许可全文](LICENSE)，仅提交你有权按该许可贡献的代码和合成数据。

## Local setup

Use Python 3.12, uv, Docker with Compose, Node.js 24 and pnpm 12. Run commands from the repository root. The default database listens on loopback port 55449. Keep the development service on your machine. Use one API process per database. A second instance must not interrupt active work. The shared local access token does not provide tenant isolation.

~~~sh
cp -n .env.example .env
docker compose -f deploy/compose.dev.yml up -d
cd backend
uv sync --locked
uv run --locked playwright install chromium
uv run --locked --env-file ../.env alembic upgrade head
uv run --locked --env-file ../.env uvicorn geo.api.app:app --host 127.0.0.1 --port 8029
~~~

Start with an empty workspace. Create a subject in the UI or set `GEO_SUBJECT_NAME` and optionally `GEO_SUBJECT_WEBSITE` and `GEO_SUBJECT_REGION` in the local `.env`. From `backend/` run `uv run --locked python ../scripts/bootstrap_subject.py`. It reuses an existing name without changing its facts or settings. It performs no crawling or model calls. Website ingestion is read-only and sends extracted data to the selected runtime provider when you request it.

In a second terminal, start the workbench at [127.0.0.1:5299](http://127.0.0.1:5299).

~~~sh
cd web
pnpm install --frozen-lockfile
pnpm dev
~~~

## Configure your first experiment

Choose a chat model available to your API account. Edit the root `.env` locally, then restart the backend. A web chat subscription alone does not configure the API.

| Provider | `GEO_RUNTIME_PROVIDER` | Key and model variables | `GEO_API_SURFACES` | Manual surface |
| --- | --- | --- | --- | --- |
| [OpenAI](https://developers.openai.com/api/docs/quickstart) | `openai` | `OPENAI_API_KEY`, `OPENAI_MODEL` | `openai_api` | `chatgpt_manual` |
| [Claude](https://platform.claude.com/docs/en/api/openai-sdk) | `anthropic` | `ANTHROPIC_API_KEY`, `ANTHROPIC_MODEL` | `claude_api` | `claude_manual` |
| [Gemini](https://ai.google.dev/gemini-api/docs/openai) | `gemini` | `GEMINI_API_KEY`, `GEMINI_MODEL` | `gemini_api` | `gemini_manual` |
| [Grok](https://docs.x.ai/docs/guides/chat) | `xai` | `XAI_API_KEY`, `XAI_MODEL` | `grok_api` | `grok_manual` |

The runtime provider handles planning, extraction, writing and evaluation. Use a chat model supporting JSON output and tools for these tasks. Each API surface has its own provider and model. The standard schedule uses the first configured API surface. Select additional ones explicitly in the monitoring page. `GEO_QUERY_LANGUAGE=en` requests English customer questions. Review local terminology and proper names before freezing the panel.

* The four international API adapters use Chat Completions without web tools. They can measure mentions and recommendations. Citation coverage is unknown. Use manual entry for consumer search answers, with complete source links where available.
* The optional DeepSeek search and Qwen integrations remain separate. No historical campaign data is included. No automatic monitoring schedule is installed during setup.
* Begin with one low-cost question. Set vendor spending controls and adjust [accounting estimates](config/budget.yaml) before scheduling. Calls share one in-flight billing slot. A single response can cross the daily limit. Unknown charges can block new calls until reconciled. Keep scheduled retrieval, retests and resume disabled until reviewed. Cost estimates use a single token rate and can differ from vendor charges.
* TikTok and Instagram require approved photos. X uses a conservative 240-character ASCII caption including spaces and the call to action. The internal title is excluded. No social account tokens or automatic social posting are required. The website is read-only. Production publishing is disabled.
* Use a separate local browser profile, database, API keys and test environment for each installation. Only submit material you are authorized to share with the model providers.

### Retests and publishing approvals

Leave `GEO_RETEST_API_BASELINE` and `GEO_AUTO_RETEST` at `0` for offline evaluation. The first can spend API credits on queued pre-publication samples even when automatic retests are off. Enabling both also schedules eligible drafts for baseline sampling. The [workflow guide](docs/WORKFLOW.md) describes the four settings and how to refresh a stale publishing preview.

Comparing compatible v1/v2 mention judgments uses saved text locally. Original answers and judgments remain intact. Unverified publication times and mismatched content versions stay out of effect learning.

## Tests and contributions

~~~sh
# Requires Docker, uv, Python 3.12, Node 24 and pnpm 12.28.0. No provider key needed.
./scripts/verify.sh
# Shorter alternatives after dependency installation
./scripts/test.sh
./scripts/test.sh --browser
git add -p
git diff --cached --check
python3 scripts/check_share.py
~~~

The full check installs locked packages, lints and type-checks the UI, runs offline tests and synthetic benchmarks, then launches the production UI against a disposable API. The test script creates and removes a disposable PostgreSQL container. On Linux install browser system dependencies first. Bare pytest also excludes live tests and requires `GEO_TEST_DATABASE_URL`. Both suites **truncate tables**. Use only disposable databases with names ending in `_test`. Live tests require a separately initialized `GEO_LIVE_TEST_DATABASE_URL` and an explicit `uv run python -m pytest -m live` from `backend/`. They can incur costs, access the configured website (the two site tests require an explicit name and URL) and use a browser.

Work on a short-lived branch and open a pull request with the problem, evidence, change and verification. Review the staged diff and new files by hand. The share check is a pattern scan, so also check business names, account identifiers and real responses. Keep credentials, private materials, profiles, exports, logs and backups outside Git. Use synthetic fixtures for regressions.

### Reproducing CI

The [workflow](.github/workflows/ci.yml) runs on standard Ubuntu 24.04 GitHub-hosted runners for public repositories only. It checks pushes to `main` and pull requests targeting `main`. It requests read-only repository contents, uses no application secrets and cancels stale runs. A manual run on GitHub uses the same checks. CI provisions uv 0.12.16, Python 3.12, Node.js 24 and pnpm 12.28.0. It uses the runner's sandboxed Chrome and Docker. Locally the script installs Playwright Chromium unless you set `GEO_BROWSER_CHANNEL=chrome` to use installed Google Chrome. Initial dependency and container downloads require network access.

Each run starts without a project `.env`, model keys, previous database, login profile, or restored build cache. Migrations run on fresh loopback-only PostgreSQL containers. Browser fixtures use synthetic answers, local sessions and mocked publishing. Do not upload run directories or test screenshots. Application data still needs persistent storage in regular use.

## Code map

| Path | Responsibility |
| --- | --- |
| [backend/geo](backend/geo) | FastAPI, task workers, scheduling, storage and reporting |
| [backend/geo/platforms](backend/geo/platforms) | API and browser sampling, pacing and account protection |
| [backend/geo/observations](backend/geo/observations) | Samples, manual input, protocol checks and retests |
| [backend/geo/planning](backend/geo/planning) | Channel selection, paired controls and attribution |
| [backend/geo/publish](backend/geo/publish) | Format validation, approvals, registration and readback |
| [web/src](web/src) | React workbench |
| [config](config) | Model routing, budgets, surfaces and channel formats |
