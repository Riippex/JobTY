import {
  buildWebSocketUrl as normalizeWebSocketUrl,
  type AgentRunStatus,
} from "./feedSync";

export type { AgentRunStatus };

export const API_URL =
  process.env.NEXT_PUBLIC_API_URL ?? "http://localhost:8000";
export const WS_URL =
  process.env.NEXT_PUBLIC_WS_URL ?? "ws://localhost:8000";

export function buildWebSocketUrl(baseUrl: string = WS_URL): string {
  return normalizeWebSocketUrl(baseUrl);
}

export class ApiError extends Error {
  constructor(public readonly status: number, message: string) {
    super(message);
    this.name = "ApiError";
  }
}

function parseErrorBody(status: number, statusText: string, body: string): string {
  try {
    const parsed = JSON.parse(body) as { detail?: string };
    if (parsed.detail) return parsed.detail;
  } catch {
    // not JSON — fall through
  }
  return body ? `${status} ${statusText}: ${body}` : `${status} ${statusText}`;
}

async function apiFetch<T>(
  path: string,
  options?: RequestInit
): Promise<T> {
  const res = await fetch(`${API_URL}${path}`, {
    headers: { "Content-Type": "application/json", ...options?.headers },
    ...options,
  });

  if (!res.ok) {
    const body = await res.text().catch(() => "");
    throw new ApiError(res.status, parseErrorBody(res.status, res.statusText, body));
  }

  if (res.status === 204) {
    return undefined as T;
  }

  return res.json() as Promise<T>;
}

// ---- Profiles ----

export type SalaryPeriod = "year" | "month" | "hour";

export interface Preferences {
  keywords: string[];
  locations: string[];
  remote_only: boolean;
  min_salary: number | null;
  salary_currency?: string | null;
  salary_period?: SalaryPeriod | null;
  max_applications_per_run: number;
  job_types: string[];
}

export interface Profile {
  id: number;
  name: string;
  preferences: Preferences;
  is_active: boolean;
  created_at?: string;
}

export interface CVInfo {
  filename: string;
  parsed: boolean;
  skills: string[];
  uploaded_at?: string;
}

export interface CVParsed {
  skills: string[];
  languages: string[];
  experience_years: number;
  education: string[];
  summary: string;
}

export function fetchProfiles(): Promise<Profile[]> {
  return apiFetch<Profile[]>("/profiles");
}

export function fetchProfile(name: string): Promise<Profile> {
  return apiFetch<Profile>(`/profiles/${encodeURIComponent(name)}`);
}

export function createProfile(
  name: string,
  preferences: Preferences
): Promise<Profile> {
  return apiFetch<Profile>("/profiles", {
    method: "POST",
    body: JSON.stringify({ name, preferences }),
  });
}

export function updateProfile(
  name: string,
  preferences: Preferences
): Promise<Profile> {
  return apiFetch<Profile>(`/profiles/${encodeURIComponent(name)}`, {
    method: "PATCH",
    body: JSON.stringify({ preferences }),
  });
}

export function deleteProfile(name: string): Promise<void> {
  return apiFetch<void>(`/profiles/${encodeURIComponent(name)}`, {
    method: "DELETE",
  });
}

export function activateProfile(name: string): Promise<Profile> {
  return apiFetch<Profile>(
    `/profiles/${encodeURIComponent(name)}/activate`,
    { method: "PUT" }
  );
}

export async function uploadCV(name: string, file: File): Promise<CVInfo> {
  const form = new FormData();
  form.append("file", file);

  const res = await fetch(
    `${API_URL}/profiles/${encodeURIComponent(name)}/cv`,
    { method: "POST", body: form }
  );

  if (!res.ok) {
    const body = await res.text().catch(() => "");
    throw new Error(parseErrorBody(res.status, res.statusText, body));
  }

  return res.json() as Promise<CVInfo>;
}

export function fetchCV(name: string): Promise<CVInfo> {
  return apiFetch<CVInfo>(`/profiles/${encodeURIComponent(name)}/cv`);
}

export function fetchCVParsed(name: string): Promise<CVParsed> {
  return apiFetch<CVParsed>(`/cv/${encodeURIComponent(name)}/parsed`);
}

export function updateCVParsed(name: string, data: CVParsed): Promise<CVParsed> {
  return apiFetch<CVParsed>(`/cv/${encodeURIComponent(name)}/parsed`, {
    method: "PUT",
    body: JSON.stringify(data),
  });
}

export function parseCVFromPDF(name: string): Promise<CVParsed> {
  return apiFetch<CVParsed>(`/cv/${encodeURIComponent(name)}/parse`, {
    method: "POST",
  });
}

// ---- Agent ----

export interface CurrentJob {
  title: string;
  company: string;
  url: string;
  source?: string | null;
}

export interface AgentStatusResponse {
  status: AgentRunStatus;
  current_job: CurrentJob | null;
  jobs_applied: number;
  errors: string[];
  started_at: string | null;
  stopped_at: string | null;
  profile: string | null;
}

export function fetchAgentStatus(): Promise<AgentStatusResponse> {
  return apiFetch<AgentStatusResponse>("/agent/status");
}

export function startAgent(profile_name: string): Promise<{ detail: string }> {
  return apiFetch<{ detail: string }>("/agent/start", {
    method: "POST",
    body: JSON.stringify({ profile_name }),
  });
}

export function stopAgent(): Promise<{ detail: string }> {
  return apiFetch<{ detail: string }>("/agent/stop", { method: "POST" });
}

// ---- Settings ----

export interface Settings {
  llm_provider: "openai" | "groq" | "anthropic" | "gemini" | "ollama";
  openai_api_key: string;
  openai_model: string;
  groq_api_key: string;
  groq_model: string;
  anthropic_api_key: string;
  anthropic_model: string;
  gemini_api_key: string;
  gemini_model: string;
  ollama_base_url: string;
  ollama_model: string;
  playwright_headless: boolean;
  playwright_slow_mo: number;
  playwright_timeout: number;
  max_applications_per_run: number;
  enabled_boards: string[];
  discovery_sources?: string[];
  greenhouse_boards?: string[];
  computrabajo_country: string;
}

export interface BoardLoginStatus {
  board: string;
  connected: boolean;
  expires_at: string | null;
}

export function fetchBoardLoginStatus(board: string): Promise<BoardLoginStatus> {
  return apiFetch<BoardLoginStatus>(`/agent/login/${board}`);
}

export function connectBoard(board: string): Promise<{ ok: boolean; board: string }> {
  return apiFetch<{ ok: boolean; board: string }>(`/agent/login/${board}`, { method: "POST" });
}

export function disconnectBoard(board: string): Promise<{ ok: boolean; board: string }> {
  return apiFetch<{ ok: boolean; board: string }>(`/agent/login/${board}`, { method: "DELETE" });
}

export function fetchSettings(): Promise<Settings> {
  return apiFetch<Settings>("/settings");
}

export function updateSettings(data: Partial<Settings>): Promise<Settings> {
  return apiFetch<Settings>("/settings", {
    method: "PUT",
    body: JSON.stringify(data),
  });
}

// ---- Jobs ----

export type VacancyStatus =
  | "saved"
  | "shortlisted"
  | "rejected"
  | "manual_required"
  | "applied";
export type JobStatus = VacancyStatus;
export type EvaluationStatus = "pending" | "scored" | "needs_profile" | "failed";

export interface JobEvaluationBreakdown {
  score: number | null;
  reasons: string[];
  concerns: string[];
  recommendation: "apply" | "skip" | "maybe" | null;
  deterministic_notes: string[];
  deterministic_rejected: boolean;
  provider: string | null;
  model: string | null;
  prompt_version: string | null;
  legacy: boolean;
}

export interface Job {
  id: number;
  profile_id: number;
  url: string;
  normalized_url: string;
  source: string;
  title: string;
  company: string;
  description: string;
  location: string | null;
  salary_text: string | null;
  salary_min: number | null;
  salary_max: number | null;
  salary_currency: string | null;
  salary_period: SalaryPeriod | null;
  remote: boolean | null;
  job_type: string | null;
  score: number | null;
  status: VacancyStatus;
  evaluation_status: EvaluationStatus;
  evaluation: JobEvaluationBreakdown | null;
  reason: string | null;
  last_error: string | null;
  legacy_status: string | null;
  application_provenance: string | null;
  applied_at: string | null;
  created_at: string;
  updated_at: string | null;
}

export interface JobImportPayload {
  profile_name: string;
  url: string;
  title: string;
  company: string;
  description: string;
  source?: string;
  location?: string | null;
  salary_text?: string | null;
  salary_min?: number | null;
  salary_max?: number | null;
  salary_currency?: string | null;
  salary_period?: SalaryPeriod | null;
  remote?: boolean | null;
  job_type?: string | null;
}

export interface JobEvaluateResponse {
  job: Job;
  cached: boolean;
}

export function fetchJobs(profileName: string): Promise<Job[]> {
  return apiFetch<Job[]>(`/jobs?profile=${encodeURIComponent(profileName)}`);
}

export function fetchJobDetail(jobId: number, profileName: string): Promise<Job> {
  return apiFetch<Job>(`/jobs/${jobId}?profile=${encodeURIComponent(profileName)}`);
}

export function importJob(payload: JobImportPayload): Promise<Job> {
  return apiFetch<Job>("/jobs", {
    method: "POST",
    body: JSON.stringify(payload),
  });
}

export function evaluateJob(
  jobId: number,
  profileName: string,
  force = false
): Promise<JobEvaluateResponse> {
  return apiFetch<JobEvaluateResponse>(
    `/jobs/${jobId}/evaluate?profile=${encodeURIComponent(profileName)}`,
    {
      method: "POST",
      body: JSON.stringify({ force }),
    }
  );
}

// ---- Discovery ----

export type SourceHealthStatus =
  | "ok"
  | "empty"
  | "partial"
  | "auth_required"
  | "blocked"
  | "rate_limited"
  | "selector_changed"
  | "invalid_payload"
  | "network_error"
  | "access_unverified";

export interface SourceCapabilities {
  can_discover: boolean;
  can_apply: boolean;
  requires_browser: boolean;
  requires_auth: boolean;
  attribution_required: boolean;
  attribution_label: string | null;
}

export interface SourceHealth {
  source: string;
  status: SourceHealthStatus;
  capabilities: SourceCapabilities;
  configured: boolean;
  last_checked_at: string | null;
  last_success_at: string | null;
  cached: boolean;
  stale: boolean;
  total_fetched: number;
  matched_count: number;
  queries_run: string[];
  message: string | null;
  retry_after_seconds: number | null;
  coverage: Record<string, number>;
}

export interface DiscoveryRunPayload {
  profile_name: string;
  sources?: string[];
  max_results_per_source?: number;
  evaluate?: boolean;
  greenhouse_boards?: string[];
}

export interface DiscoveryRunResponse {
  profile_name: string;
  saved_count: number;
  new_count: number;
  evaluated_count: number;
  source_results: SourceHealth[];
  jobs: Job[];
  coverage_summary: Record<string, number>;
}

export function fetchDiscoverySources(): Promise<SourceHealth[]> {
  return apiFetch<SourceHealth[]>("/discovery/sources");
}

export function runDiscovery(
  payload: DiscoveryRunPayload
): Promise<DiscoveryRunResponse> {
  return apiFetch<DiscoveryRunResponse>("/discovery/run", {
    method: "POST",
    body: JSON.stringify(payload),
  });
}
