# TestRobin


**Repo layout note:** `website/` is the static product website (REQ-592/593 — Next.js static export, deployed to AWS Amplify via `make deploy-website`), fully independent of the application deploy (`deploy/aws/deploy-fargate.sh`).

AI-powered test execution automation for regulated industries. Write test steps in plain English, TestRobin navigates web applications autonomously using AI vision (screenshot → coordinate clicking, model via the platform), executes actions, and verifies results. ALCOA+ evidence trail with before/after screenshots.

## Architecture

The engine (`backend/agent_orchestrator.agent_execute_run`) is transport-agnostic — two interchangeable "browsers" satisfy one contract (REQ-586):

- **Headless (DEFAULT):** an in-process Playwright Chromium page on the backend (`backend/headless_driver.py`). No install, runs server-side; this is what "Execute" uses by default + the live side-by-side view (REQ-585). A **No-Silent-Green guardrail** flags any wall it can't reach (login page with no session, popup/dialog/download, SSRF-blocked nav) with a "use the extension" message — never a silent pass.
- **Extension (opt-in):** the Chrome extension over WebSocket — runs in the **user's own browser**, the only path to targets behind their login/session or on their internal network. Opt in via the dashboard "Use my own browser (extension)" toggle.
- **Backend**: FastAPI — compiles scripts, runs the vision pipeline (screenshot → AI → coordinates), verifies results. Model routed via the platform (`AGENT_PROVIDER=platform`) by design. Since 2026-10-11 the AWS deployment calls OpenAI directly (`AGENT_PROVIDER=openai`, `AGENT_MODEL=gpt-5.4`) because the platform is switched off since 2026-10-03.
- **Dashboard**: React 18 — script editor, live execution view, evidence reports.

## Key Principles

- **Zero trust**: every action verified by AI after execution (before/after screenshot comparison)
- **Stop on first failure**: pharma compliance — no partial test passes
- **Vision-only**: no DOM selectors, no CSS matching — pure screenshot + AI vision
- **Deploy from main only**: `make deploy` enforces

## Quick Start

1. Open **testrobin.ai** (or testrobin.9robots.ai), sign in
2. Create an application, write test steps in plain English in the Script Editor
3. Click **Execute** — runs **headless** by default (server-side, no install); watch the live side-by-side view + click pointer
4. To test something behind your login or on your internal network, tick **"Use my own browser (extension)"** first (load the extension unpacked from `extension/`, click Connect)
5. Use **Folders** to organize saved cases independently of their applications. Create nested folders, move cases, and choose **Run folder** to execute descendants sequentially with individual results and reports.

## Deploy

```bash
# Must be on main branch with clean working directory
make deploy
```

