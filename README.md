# TestRobin

AI-powered test execution automation for regulated industries. Write test steps in plain English, TestRobin navigates web applications autonomously using AI vision (GPT-5.4 screenshot → coordinate clicking), executes actions, and verifies results. ALCOA+ evidence trail with before/after screenshots.

## Architecture

Chrome Extension (thin client) ↔ WebSocket ↔ FastAPI backend (orchestrator + vision pipeline) → OpenAI API (GPT-5.4)

- **Extension**: captures screenshots, executes coordinate-based actions (click_at, type_at), reads DOM
- **Backend**: compiles scripts, runs vision pipeline (screenshot → AI → coordinates), verifies results
- **Dashboard**: React 18 — script editor, execution view, evidence reports

## Key Principles

- **Zero trust**: every action verified by AI after execution (before/after screenshot comparison)
- **Stop on first failure**: pharma compliance — no partial test passes
- **Vision-only**: no DOM selectors, no CSS matching — pure screenshot + AI vision
- **Deploy from main only**: `make deploy` enforces

## Quick Start

1. Install Chrome extension: load unpacked from `extension/`
2. Open testrobin.9robots.ai, sign in
3. Create an application, write test steps in Script Editor
4. Click Execute — extension takes over the browser tab

## Deploy

```bash
# Must be on main branch with clean working directory
make deploy
```

