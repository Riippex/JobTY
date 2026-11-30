# Milestone M3 — Board Certification and Supported Form Scope

Updated: 2026-11-24. Records the selected M3 target board, exact supported versus unsupported form boundaries, live read-only discovery sample evidence, sanitized fixture verification, and remaining interactive live-submission prerequisites.

## Selected Target Board: Computrabajo (`https://{cc}.computrabajo.com`)

**Why Computrabajo was selected for M3:**
- Primary regional job board for Colombia/LATAM (`co`, `mx`, `ar`, `pe`, `cl`) with explicit country configuration already present in JobTY Settings.
- Live read-only discovery (`https://co.computrabajo.com/trabajo-de-{slug}`) returned `HTTP 200` without anti-bot blocks and exposes complete Schema.org `JobPosting` JSON-LD on detail pages (title, company, location, full description, employment type, and structured COP/month salary).
- Legacy `ComputrabajoBoard` had critical defects documented in [refactor_audit.md](refactor_audit.md) that are now fixed:
  - Old URL format (`www.computrabajo.com.co/empleos?q=...`) redirected to the homepage and returned 0 listings; replaced with current `https://{cc}.computrabajo.com/trabajo-de-{slug}` (+ `-teletrabajo` / `-en-{location}`).
  - Old card scraping reused detached DOM handles across `page.goto()` + `page.go_back()`; now collects stable vacancy URLs first (`extract_result_urls`) and strips `#lc=...` list-tracking fragments before fetching detail pages.
  - Old plugin conflated `max_applications_per_run` with discovery count and silently returned `[]` on errors; now separates `max_results` discovery limits from submission caps and returns explicit `ok | empty | partial | blocked | auth_required | selector_changed | rate_limited | network_error` statuses.
  - Old plugin clicked `Enviar` and returned `True` without checking confirmation; now requires an explicit post-submit confirmation signal (`verify_submission_confirmation`) to return `confirmed` and conservatively records unverified clicks as `unknown`.

## Supported vs. Unsupported Form Scope (Do Not Generalize)

| Form / Page Case | Classification | Outcome | Dispatched | Behavior |
|---|---|---|---|---|
| Computrabajo on-site quick-apply form (optional CV upload, optional phone, no unanswered required custom questions) + explicit post-submit confirmation signal (`apply-confirmation`, `"Postulación enviada"`, visible `Postulado` tag) | Supported | `confirmed` | `True` | Marks vacancy `applied` with `confirmation_verified=True` and signal evidence |
| Supported form where Submit was clicked, but post-submit page shows no verifiable confirmation signal | Uncertain | `unknown` | `True` | Persists `unknown` attempt; blocks retries until user reconciles |
| On-site form with required custom screening questions (`textarea[required]`, `select[required]`, `input[required]`) not covered by approved candidate answers | Unsupported | `manual` | `False` | Marks vacancy `manual_required` and lists exact missing required field labels |
| Listing redirecting to an external employer ATS host (non-`computrabajo` domain) | Unsupported | `manual` | `False` | Marks vacancy `manual_required` with target external host |
| Listing with no on-site apply button / no submit form | Unsupported | `manual` | `False` | Marks vacancy `manual_required` |
| CAPTCHA / reCAPTCHA / hCaptcha / Cloudflare Turnstile challenge | Blocked | `blocked` | `False` | Marks profile session `challenge` and surfaces actionable error |
| Login wall / expired session redirect (`/login`, `/acceso`, `login-form`) | Auth required | `blocked` | `False` | Marks profile session `expired` (`auth_required=True`) |

Indeed (`IndeedBoard`) remains **uncertified / experimental** in M3 and continues mapping bare `apply() -> True` to `unknown`.

## Live Read-Only Discovery Sample (2026-11-24)

Executed against live `co.computrabajo.com` with `ComputrabajoBoard(country="com.co").discover(...)` (strictly read-only HTTP GET; zero login, zero external submissions):

- **Query 1:** `keywords=["python"], locations=["Colombia"], remote_only=False, max_results=3`
  - URL requested: `https://co.computrabajo.com/trabajo-de-python`
  - Result: `status="ok"`, `total_fetched=20`, `matched_count=3`
  - Sample extracted vacancies:
    1. `Desarrollador FullStack Python, Kafka, AWS - Medellín` — `Adecco Colombia S.A.` — `Medellín, Antioquia, Colombia` — `4,500,000 COP/month` — `full-time` — `desc_len=1000`
    2. `Digital Process Engineer (Python and Integration Developer) - Americas Digital Center` — `Holcim ABS` — `Medellín, Antioquia, Colombia` — undisclosed salary (`0 COP/month` in JSON-LD; caught during sample and fixed to `None` so deterministic salary filters treat it as unknown) — `full-time` — `desc_len=3814`
    3. `Desarrollador Python y Microsoft 365 Azure - Ing. Tecnología e innovacón` — `ALFREDO LOPEZ Y CIA` — `Cali, Valle del Cauca, Colombia` — `4,000,000 COP/month` — `full-time` — `desc_len=1609`
- **Query 2 (empty results probe):** `keywords=["xyzqwerty999999"], locations=["Colombia"]`
  - URL requested: `https://co.computrabajo.com/trabajo-de-xyzqwerty999999`
  - Result: `status="empty"`, `matched_count=0`, `message="Computrabajo reported zero matching offers"` — cleanly distinguished from `selector_changed`.

## Sanitized HTML Fixtures Verified

Stored under `back/tests/fixtures/computrabajo/` (zero personal data, zero cookies, zero credentials):

- `results_ok.html` — multi-card search results with `#lc=...` fragments
- `results_empty.html` — explicit zero-results page
- `results_selector_changed.html` — HTTP 200 redesigned markup with neither cards nor empty marker
- `detail_ok.html` — detail page with Schema.org `JobPosting` JSON-LD and `Aplicar` button
- `form_supported.html` — supported on-site quick-apply form
- `form_unsupported_questions.html` — on-site form with required custom screening questions
- `confirmation_ok.html` — explicit post-submit confirmation page (`Postulación enviada` / `Postulado`)
- `blocked_captcha.html` — reCAPTCHA security challenge page
- `session_expired.html` — login wall / expired session page

## Session Isolation & Headed-Login Handoff

- `SessionManager(board, profile_name=...)` isolates cookies/metadata under `data/sessions/<profile>/<board>_session.json` + `.meta.json`.
- Session validity is determined by live authenticated DOM checks (`authenticated | expired | challenge | unconnected`), never by file age alone.
- `GET/POST/DELETE /agent/login/{board}?profile=<name>` and `POST /agent/login/{board}/verify?profile=<name>` expose non-blocking headed-login progress and a visible noVNC link (`NOVNC_URL` or `http://localhost:6080/vnc.html` when `DISPLAY` is configured in Docker) in Settings.

## Remaining Live Interactive Gate Note

No live application was submitted to a real employer during automated test execution (local test environment does not install Chromium/Playwright and automated runs never send real applications without an explicitly selected vacancy and authenticated user account). To complete a live user-selected assisted submission:

1. Start JobTY locally with Playwright Chromium or via Docker Compose (`http://localhost:6080/vnc.html` for noVNC).
2. In **Settings → Job Board Connections**, select your profile and click **Connect** on Computrabajo, complete login in the browser/noVNC window, and confirm the badge transitions to **Authenticated**.
3. Run discovery (`POST /discovery/run` with `computrabajo` or Assisted run), inspect an eligible vacancy, click **Approve inputs**, then click **Apply approved** and verify the persisted `confirmed` attempt and `confirmation_signal` evidence.
