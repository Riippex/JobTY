# JobTY Discovery Sources and M1a Spike Evidence

Updated: 2026-11-24. Records live read-only access verification and per-source discovery versus submission capabilities for Milestone M1a.

## Live Access Spike (2026-11-24)

### 1. Indeed Official Remote MCP — `access_unverified` (Read-Only OAuth Required)

Live read-only HTTP checks run on 2026-11-24:

- `GET https://docs.indeed.com/mcp` -> `HTTP 403` to automated client requests.
- `GET https://mcp.indeed.com/claude/mcp` -> `HTTP 401` with `WWW-Authenticate: Bearer error="invalid_token", resource_metadata="https://mcp.indeed.com/.well-known/oauth-protected-resource/claude/mcp"`.
- `GET https://mcp.indeed.com/.well-known/oauth-protected-resource/claude/mcp` -> `HTTP 200`:
  - `resource`: `https://mcp.indeed.com/claude/mcp`
  - `authorization_servers`: `["https://secure.indeed.com"]`
  - `scopes_supported`: `["job_seeker.company.details.read", "job_seeker.jobs.search", "job_seeker.profile.read", "offline_access"]`
- `GET https://secure.indeed.com/.well-known/oauth-authorization-server` -> `HTTP 200`:
  - OAuth 2.1 Authorization Code + PKCE (`S256`)
  - `authorization_endpoint`: `https://secure.indeed.com/oauth/v2/authorize`
  - `token_endpoint`: `https://apis.indeed.com/oauth/v2/tokens`
  - `registration_endpoint`: `https://secure.indeed.com/oauth/v2/register`
  - `client_id_metadata_document_supported`: `true`

**Conclusions:**

1. Indeed's official MCP scopes are **strictly read-only** (`search`, `profile.read`, `company.details.read`). No application submission scope is advertised.
2. Independent local-only FastAPI client enrollment (`http://localhost:8000`) is not authorized without interactive user OAuth 2.1 consent and verified client registration / HTTPS CIMD hosting.
3. JobTY records `indeed_mcp` explicitly as `access_unverified` (never fake zero matches) and proceeds with directly accessible documented API feeds without blocking core recovery.

### 2. Remotive Public API — Verified Read-Only Discovery (`HTTP 200`)

Live read-only probe on 2026-11-24:

- `GET https://remotive.com/api/remote-jobs` -> `HTTP 200`, `15` public listings returned (`job-count: 15`, `total-job-count: 15`).
- Fields returned per listing: `id`, `url`, `title`, `company_name`, `category`, `tags`, `job_type`, `publication_date`, `candidate_required_location`, `salary`, `description` (HTML).
- Documented constraints in `0-legal-notice`:
  - 24-hour public delay; provider advises **at most 4 fetches per day**. JobTY enforces a 6-hour local snapshot cache (`data/cache/remotive_snapshot.json`) and runs per-profile bounded filters locally.
  - Mandatory attribution to Remotive and preservation of the Remotive listing URL.
- **Observed Colombia / LATAM / unknown eligibility coverage (`n = 15`, 2026-11-24):**
  - `Worldwide`: **6** (`40.0%`) — classified `eligible` (verify contractor/tax terms)
  - Explicit `LATAM / Colombia / Americas`: **2** (`13.3%`, `"LATAM, Europe, USA, Canada, APAC"`) — classified `eligible`
  - Restricted non-LATAM (`USA`, `USA, Canada`, `Europe/US/APAC/Mexico` without Colombia/LATAM): **7** (`46.7%`) — classified `ineligible` for Colombia/LATAM targets
  - Unspecified / unknown location: **0** (`0.0%`) — retained as `unknown` when present so human review is preserved

### 3. Greenhouse Public Job Board API — Verified Explicit Employer Catalog (`HTTP 200`)

Live read-only probe on 2026-11-24:

- `GET https://boards-api.greenhouse.io/v1/boards/greenhouse/jobs` -> `HTTP 200`, `24` listings (`id`, `title`, `company_name`, `absolute_url`, `location`, `first_published`, `updated_at`; `?content=true` returns full HTML descriptions).
- Per-company board token model: requires an explicit employer catalog (`greenhouse_boards` in Settings or request override) rather than global vacancy search.
- Candidate-side application submission via API is **not supported** (Greenhouse's write POST API requires an employer secret key).

---

## Source Capability Matrix

| Source ID | Discovery | Submission (`can_apply`) | Browser Required | Auth / Constraints | Health / Failure Isolation |
|---|---|---|---|---|---|
| `remotive` | Yes (`GET /api/remote-jobs`, 6h cache) | No (`False`) | No | None; mandatory Remotive attribution & URL; max 4 fetches/day | `ok`, `empty`, `partial` (stale cache on 429/network), `rate_limited`, `invalid_payload`, `network_error` |
| `greenhouse` | Yes (`boards-api.greenhouse.io`, explicit employer catalog) | No (`False`) | No | Explicit employer tokens (`greenhouse_boards`); 1h per-board cache | Per-board isolation (`partial` when one board fails and others succeed) |
| `indeed_mcp` | Unverified (`access_unverified`) | No (`False`) | No | Official OAuth 2.1 + PKCE/CIMD read-only scopes; no submission scope | Explicit `access_unverified`; never blocks healthy sources |
| `indeed` | Experimental Playwright adapter | Experimental (uncertified until M3) | Yes | Optional browser session | `CaptchaDetectedError` isolated to affected board |
| `computrabajo` | Experimental Playwright adapter | Experimental (uncertified until M3) | Yes | Optional browser session | `CaptchaDetectedError` isolated to affected board |
| `manual` (`POST /jobs`) | User-provided URL + description | Manual / M2 assisted | No | None | Always available fallback |
