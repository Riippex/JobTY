# JobTY

> Local AI job-search assistant, being stabilized for assisted and automatic applications.

[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)
[![Python](https://img.shields.io/badge/Python-3.11+-blue.svg)](https://www.python.org/)
[![Next.js](https://img.shields.io/badge/Next.js-16.2.4-black.svg)](https://nextjs.org/)
[![FastAPI](https://img.shields.io/badge/FastAPI-0.165.0-green.svg)](https://fastapi.tiangolo.com/)
[![PRs Welcome](https://img.shields.io/badge/PRs-welcome-brightgreen.svg)](CONTRIBUTING.md)

---

## What is JobTY?

JobTY is an open-source local job-search assistant with profile/CV management, LLM evaluation, a dashboard, and experimental Playwright job-board plugins. The project is undergoing a reliability refactor; universal autonomous applications are not a supported release today.

**Assisted mode** requires review and approval for each application. **Automatic mode** uses a run policy to submit eligible forms. Both modes share the persistent evaluation and application pipeline and have offline fixture coverage.

See [discovery sources](docs/discovery_sources.md) for access evidence and [Computrabajo validation](docs/m3_board_certification.md) for the tested form scope and live certification gate.

**Local-first:** profiles and history are stored locally. Cloud LLM providers receive the inputs sent to them; browser automation contacts job boards. Ollama can process model inputs locally, but provider fallback settings must also be considered.

---

## Features

- **CV Parser** — extracts skills, stack, and experience from your PDF using LLMs
- **Job Scorer** — rates each offer against your profile (0–100 fit score with reasoning)
- **Company Researcher (incomplete)** — LLM summary service exists; dashboard API and sourced research are pending
- **Browser Automation (experimental)** — Computrabajo has fixture coverage for quick apply, confirmation and uncertain outcomes
- **Live Dashboard** — real-time feed of what the agent is doing via WebSocket
- **LLM Agnostic** — works with OpenAI, Groq, or local Ollama models
- **Plugin System** — independent board adapters; registry wiring currently lives in the runner

| Workflow | Verification |
|----------|--------------|
| Profiles, manual vacancy import and persistent history | Local SQLite and backend tests |
| Evaluation and assisted/automatic applications | Offline tests using fixture vacancies, a fake model and simulated boards |
| Computrabajo discovery | Read-only live sample documented in the board validation notes |
| Computrabajo assisted submission | Quick-apply form covered by fixtures. Live submission certification is pending |
| Indeed and other application forms | Experimental |

---

## Tech Stack

| Layer | Technology |
|-------|-----------|
| Frontend | Next.js 16.2.4 + Tailwind CSS + TypeScript |
| Backend | FastAPI (Python 3.11+) |
| Automation | Optional Playwright plugins |
| AI | OpenAI / Groq / Ollama (switchable) |
| Database | SQLite |
| Infra | Docker + Docker Compose |

---

## Quick Start

### Local core without Chromium

Use Python 3.11+ and Node.js 20.9+. The core starts with SQLite and can import and display vacancies without a model or job-board account.

```bash
git clone https://github.com/Riippex/JobTY.git
cd JobTY
```

Start the backend from `back/`. On Windows PowerShell:

```powershell
cd back
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements-core.txt
.\.venv\Scripts\python.exe -m uvicorn app.main:app --host 127.0.0.1 --port 8000
```

On macOS or Linux, use `python3 -m venv .venv` and replace `.\.venv\Scripts\python.exe` with `.venv/bin/python`.

In a second terminal, start the frontend from the repository root:

```bash
cd front
npm ci
npm run dev -- --hostname 127.0.0.1
```

Open [the dashboard](http://127.0.0.1:3000) or check [backend health](http://127.0.0.1:8000/health). The native database is `back/data/jobty.db`. Earlier databases at another path can be opened by setting `DATABASE_URL` to their existing location before starting. JobTY backs up the database before applying pending migrations.

### Offline demo

From `back/`, use the virtual environment's Python to install the test dependencies and run the scripted demo. The tests create their own SQLite databases and simulate model results, browser pages and submission outcomes.

```bash
python -m pip install -r requirements-test.txt
python -m pytest -q tests/test_m2_modes_and_runs.py tests/test_m3_certified_board_and_sessions.py tests/test_m4_release_verification.py
```

### Live models and browser login

For live CV parsing and evaluation, configure a model in Settings. Ollama needs a running local server and a downloaded model. Cloud providers need their SDKs and credentials. The full `back/requirements.txt` installs the SDKs and Playwright. For a native Chromium installation, run `python -m playwright install chromium` from the same virtual environment.

The full Docker setup includes Chromium and the login viewer. From the repository root, copy `.env.example` to `.env` and run `docker compose up --build`. Open Settings, choose the profile, and use **Connect** for Computrabajo. Complete login in the [local noVNC viewer](http://127.0.0.1:6080/vnc.html) and verify the account status in Settings. See the [pending live certification procedure](docs/m3_board_certification.md#remaining-live-interactive-gate-note).

---

## Using Ollama (no API key required)

```bash
ollama pull llama3
```

In your `.env`:

```bash
LLM_PROVIDER=ollama
OLLAMA_BASE_URL=http://host.docker.internal:11434
OLLAMA_MODEL=llama3
```

---

## Configuration

Environment variables seed installation defaults. Saved Settings take precedence for those settings. Run-specific overrides take precedence over applicable profile and installation defaults. For native environment configuration, add `--env-file ../.env` to the backend command after creating the file. See [`.env.example`](.env.example) for the variable reference.

Key options:

| Variable | Default | Description |
|----------|---------|-------------|
| `LLM_PROVIDER` | `openai` | `openai`, `groq`, `anthropic`, `gemini`, or `ollama` |
| `MAX_APPLICATIONS_PER_RUN` | `20` in Compose | Installation default for the submission cap. Profile preference and run override take precedence |
| `ENABLED_BOARDS` | `indeed,computrabajo` | Comma-separated list of job boards |
| `PLAYWRIGHT_HEADLESS` | `true` | Set to `false` to watch the bot in action |
| `NEXT_PUBLIC_API_URL` | `http://localhost:8000` | Browser-facing API URL. Compose derives it from `BACKEND_PORT` unless configured explicitly |
| `NEXT_PUBLIC_WS_URL` | Derived from API URL | Optional WebSocket URL override. The client adds a single `/ws` suffix |

For a native frontend, place public frontend overrides in `front/.env.local`. Rebuild the frontend image after changing public URLs in Compose.

---

## Project Structure

```
JobTY/
├── back/               # FastAPI backend
│   └── app/
│       ├── routers/    # REST endpoints
│       ├── services/   # Business logic + AI layer
│       ├── plugins/    # Job board plugins
│       └── models/     # Pydantic models
├── front/              # Next.js dashboard
│   └── src/
│       ├── app/        # App Router pages
│       ├── components/ # React components
│       └── hooks/      # Custom hooks (WebSocket, API)
├── docs/               # Public documentation
├── docker-compose.yml
└── .env.example
```

---

## Roadmap

- [ ] M0 — Restore history API, payload contracts and baseline checks
- [ ] M1 — Persist/import vacancies and separate evaluation from state
- [ ] M1a — Verify official MCP/API access (Indeed first), then implement one usable discovery source
- [ ] M2 — Shared assisted/automatic executor and durable runs
- [ ] M3 — Certify one real board and supported application forms
- [ ] M4 — Reproducible local release and documented support matrix

Detailed tasks and acceptance gates: [recovery plan](docs/internal/plan_jobty.md).

---

## Contributing

Contributions are welcome from developers of all backgrounds and languages.

Please read [CONTRIBUTING.md](CONTRIBUTING.md) before opening a pull request.

Key points:
- Open an issue before starting significant work
- One feature or fix per PR
- Tests are required for new services and plugins

---

## License

This project is licensed under the **MIT License** — see the [LICENSE](LICENSE) file for details.

---

## Disclaimer

This tool is intended for personal use to assist with legitimate job applications. Use it responsibly and in accordance with the terms of service of each job board. The authors are not responsible for misuse or account bans resulting from excessive automated activity.
