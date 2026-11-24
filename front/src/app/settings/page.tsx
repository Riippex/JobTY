"use client";

import Link from "next/link";
import { useEffect, useState } from "react";
import {
  type BoardAuthState,
  type BoardLoginStatus,
  type Profile,
  type Settings,
  connectBoard,
  disconnectBoard,
  fetchBoardLoginStatus,
  fetchProfiles,
  fetchSettings,
  updateSettings,
  verifyBoardSession,
} from "@/lib/api";

const PROVIDERS = ["openai", "groq", "anthropic", "gemini", "ollama"] as const;
const PROVIDER_LABELS: Record<string, string> = {
  openai: "OpenAI",
  groq: "Groq",
  anthropic: "Anthropic",
  gemini: "Gemini",
  ollama: "Ollama (local)",
};
const DEFAULT_MODELS: Record<string, string> = {
  openai: "gpt-4.1",
  groq: "llama-3.3-70b-versatile",
  anthropic: "claude-sonnet-4-6",
  gemini: "gemini-2.5-flash",
  ollama: "llama3",
};

// ── Shared UI primitives ──────────────────────────────────────────────────────

function Section({ title, children }: { title: string; children: React.ReactNode }) {
  return (
    <div className="rounded-xl border p-6 space-y-5" style={{ background: "var(--bg-card)", borderColor: "var(--border)" }}>
      <h2 className="text-base font-semibold" style={{ color: "var(--text-primary)" }}>{title}</h2>
      {children}
    </div>
  );
}

function Field({ label, hint, children }: { label: string; hint?: string; children: React.ReactNode }) {
  return (
    <div className="space-y-1.5">
      <label className="text-sm font-medium" style={{ color: "var(--text-primary)" }}>{label}</label>
      {children}
      {hint && <p className="text-xs" style={{ color: "var(--text-muted)" }}>{hint}</p>}
    </div>
  );
}

function Input({ type = "text", value, onChange, placeholder }: {
  type?: string;
  value: string;
  onChange: (v: string) => void;
  placeholder?: string;
}) {
  return (
    <input
      type={type}
      value={value}
      onChange={(e) => onChange(e.target.value)}
      placeholder={placeholder}
      className="w-full px-3 py-2 rounded-lg text-sm outline-none transition-all"
      style={{ background: "var(--bg-elevated)", border: "1px solid var(--border)", color: "var(--text-primary)" }}
    />
  );
}

function SaveButton({ onSave, saved }: { onSave: () => Promise<void>; saved: boolean }) {
  const [loading, setLoading] = useState(false);

  async function handle() {
    setLoading(true);
    await onSave();
    setLoading(false);
  }

  return (
    <div className="flex items-center gap-3 pt-2">
      <button
        type="button"
        onClick={() => void handle()}
        disabled={loading}
        className="px-4 py-2 rounded-lg text-sm font-semibold transition-opacity disabled:opacity-40"
        style={{ background: "var(--accent)", color: "white" }}
      >
        {loading ? "Saving…" : "Save"}
      </button>
      {saved && <span className="text-sm" style={{ color: "var(--accent)" }}>Saved ✓</span>}
    </div>
  );
}

// ── Page ──────────────────────────────────────────────────────────────────────

const AUTH_STATE_BADGE: Record<BoardAuthState, { label: string; bg: string; color: string }> = {
  unconnected: { label: "Not connected", bg: "rgba(148,163,184,0.14)", color: "#94a3b8" },
  launching: { label: "Launching browser…", bg: "rgba(59,130,246,0.16)", color: "#60a5fa" },
  waiting_for_login: { label: "Waiting for login…", bg: "rgba(59,130,246,0.16)", color: "#60a5fa" },
  verifying: { label: "Verifying account…", bg: "rgba(168,85,247,0.16)", color: "#c084fc" },
  authenticated: { label: "Authenticated", bg: "rgba(34,197,94,0.16)", color: "#4ade80" },
  expired: { label: "Session expired", bg: "rgba(245,158,11,0.16)", color: "#fbbf24" },
  challenge: { label: "Challenge / CAPTCHA", bg: "rgba(239,68,68,0.16)", color: "#f87171" },
  error: { label: "Auth error", bg: "rgba(239,68,68,0.16)", color: "#f87171" },
};

function BoardConnection({
  board,
  label,
  profileName,
}: {
  board: string;
  label: string;
  profileName?: string;
}) {
  const [loginStatus, setLoginStatus] = useState<BoardLoginStatus | null>(null);
  const [busyAction, setBusyAction] = useState<"connect" | "verify" | "disconnect" | null>(null);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    let active = true;
    fetchBoardLoginStatus(board, profileName)
      .then((status) => {
        if (active) setLoginStatus(status);
      })
      .catch((err) => {
        if (active) setError(err instanceof Error ? err.message : "Failed to load status");
      });
    return () => {
      active = false;
    };
  }, [board, profileName]);

  // Poll live headed-login progress while login is active
  useEffect(() => {
    if (!loginStatus?.in_progress) return;
    const timer = window.setInterval(() => {
      fetchBoardLoginStatus(board, profileName)
        .then(setLoginStatus)
        .catch(console.error);
    }, 2000);
    return () => window.clearInterval(timer);
  }, [board, profileName, loginStatus?.in_progress]);

  async function handleConnect() {
    setBusyAction("connect");
    setError(null);
    try {
      const status = await connectBoard(board, profileName);
      setLoginStatus(status);
    } catch (err) {
      setError(err instanceof Error ? err.message : "Connection failed");
    } finally {
      setBusyAction(null);
    }
  }

  async function handleVerify() {
    setBusyAction("verify");
    setError(null);
    try {
      const status = await verifyBoardSession(board, profileName);
      setLoginStatus(status);
    } catch (err) {
      setError(err instanceof Error ? err.message : "Verification failed");
    } finally {
      setBusyAction(null);
    }
  }

  async function handleDisconnect() {
    setBusyAction("disconnect");
    setError(null);
    try {
      const status = await disconnectBoard(board, profileName);
      setLoginStatus(status);
    } catch (err) {
      setError(err instanceof Error ? err.message : "Disconnect failed");
    } finally {
      setBusyAction(null);
    }
  }

  const authState: BoardAuthState = loginStatus?.auth_state ?? "unconnected";
  const badge = AUTH_STATE_BADGE[authState] ?? AUTH_STATE_BADGE.unconnected;
  const verifiedAt = loginStatus?.verified_at
    ? new Date(loginStatus.verified_at).toLocaleString([], {
        hour: "2-digit",
        minute: "2-digit",
        month: "short",
        day: "numeric",
      })
    : null;

  return (
    <div
      className="flex flex-col gap-2 p-3 rounded-lg"
      style={{ background: "var(--bg-elevated)", border: "1px solid var(--border)" }}
    >
      <div className="flex items-center justify-between gap-3">
        <div className="space-y-1 min-w-0">
          <div className="flex items-center gap-2 flex-wrap">
            <p className="text-sm font-medium" style={{ color: "var(--text-primary)" }}>
              {label}
            </p>
            <span
              className="text-[11px] font-medium px-2 py-0.5 rounded-full"
              style={{ background: badge.bg, color: badge.color }}
            >
              {badge.label}
            </span>
          </div>
          <p className="text-xs" style={{ color: "var(--text-muted)" }}>
            {loginStatus?.message ||
              (loginStatus?.connected && verifiedAt
                ? `Verified ${verifiedAt}`
                : "Profile-isolated session — connect before applying on this board")}
          </p>
          {error && <p className="text-xs text-red-400">{error}</p>}
        </div>

        <div className="flex items-center gap-2 shrink-0">
          {loginStatus?.has_session_file && !loginStatus?.in_progress && (
            <button
              type="button"
              onClick={() => void handleVerify()}
              disabled={busyAction !== null}
              className="px-2.5 py-1.5 rounded-lg text-xs font-medium disabled:opacity-50"
              style={{
                background: "var(--bg-card)",
                color: "var(--text-secondary)",
                border: "1px solid var(--border)",
              }}
            >
              {busyAction === "verify" ? "Verifying…" : "Verify"}
            </button>
          )}
          {loginStatus?.connected ? (
            <button
              type="button"
              onClick={() => void handleDisconnect()}
              disabled={busyAction !== null}
              className="px-3 py-1.5 rounded-lg text-xs font-medium transition-opacity disabled:opacity-50"
              style={{
                background: "rgba(239,68,68,0.12)",
                color: "#f87171",
                border: "1px solid rgba(239,68,68,0.3)",
              }}
            >
              Disconnect
            </button>
          ) : (
            <button
              type="button"
              onClick={() => void handleConnect()}
              disabled={busyAction !== null || Boolean(loginStatus?.in_progress)}
              className="px-3 py-1.5 rounded-lg text-xs font-semibold transition-opacity disabled:opacity-50"
              style={{ background: "var(--accent)", color: "white" }}
            >
              {loginStatus?.in_progress || busyAction === "connect"
                ? "Waiting for login…"
                : authState === "expired" || authState === "challenge"
                  ? "Reconnect"
                  : "Connect"}
            </button>
          )}
        </div>
      </div>

      {loginStatus?.in_progress && loginStatus.viewer_url && (
        <div
          className="flex items-center justify-between gap-2 px-2.5 py-2 rounded text-xs"
          style={{ background: "rgba(59,130,246,0.1)", color: "#93c5fd" }}
        >
          <span>Open the browser viewer to complete sign-in:</span>
          <a
            href={loginStatus.viewer_url}
            target="_blank"
            rel="noopener noreferrer"
            className="font-semibold underline shrink-0"
          >
            Open noVNC Viewer ↗
          </a>
        </div>
      )}
    </div>
  );
}

export default function SettingsPage() {
  const [settings, setSettings] = useState<Settings | null>(null);
  const [profiles, setProfiles] = useState<Profile[]>([]);
  const [selectedProfile, setSelectedProfile] = useState<string>("");
  const [llmSaved, setLlmSaved] = useState(false);
  const [botSaved, setBotSaved] = useState(false);

  const [computrabajoCountry, setComputrabajoCountry] = useState("com.co");

  // LLM state
  const [provider, setProvider] = useState<Settings["llm_provider"]>("openai");
  const [apiKey, setApiKey] = useState("");
  const [model, setModel] = useState("");
  const [ollamaUrl, setOllamaUrl] = useState("");

  // Bot state
  const [headless, setHeadless] = useState(true);
  const [slowMo, setSlowMo] = useState(0);
  const [timeout, setTimeout_] = useState(30);
  const [maxApps, setMaxApps] = useState(10);
  const [boards, setBoards] = useState<string[]>(["indeed", "computrabajo"]);

  useEffect(() => {
    fetchSettings().then((s) => {
      setSettings(s);
      setProvider(s.llm_provider);
      setModel(
        s[`${s.llm_provider}_model` as keyof Settings] as string ||
        DEFAULT_MODELS[s.llm_provider]
      );
      setOllamaUrl(s.ollama_base_url);
      setHeadless(s.playwright_headless);
      setSlowMo(s.playwright_slow_mo);
      setTimeout_(Math.round(s.playwright_timeout / 1000));
      setMaxApps(s.max_applications_per_run);
      setBoards(s.enabled_boards);
      setComputrabajoCountry(s.computrabajo_country);
    }).catch(console.error);
    fetchProfiles()
      .then((list) => {
        setProfiles(list);
        const active = list.find((p) => p.is_active) ?? list[0];
        if (active) setSelectedProfile(active.name);
      })
      .catch(console.error);
  }, []);

  function toggleBoard(board: string) {
    setBoards((prev) =>
      prev.includes(board) ? prev.filter((b) => b !== board) : [...prev, board]
    );
  }

  async function saveLLM() {
    const modelKey = `${provider}_model` as keyof Settings;
    const keyKey = `${provider}_api_key` as keyof Settings;
    const updates: Partial<Settings> = {
      llm_provider: provider,
      [modelKey]: model,
      ollama_base_url: ollamaUrl,
    };
    if (apiKey) updates[keyKey] = apiKey as never;
    await updateSettings(updates);
    setApiKey("");
    setLlmSaved(true);
    setTimeout(() => setLlmSaved(false), 2000);
  }

  async function saveBot() {
    await updateSettings({
      playwright_headless: headless,
      playwright_slow_mo: slowMo,
      playwright_timeout: timeout * 1000,
      max_applications_per_run: maxApps,
      enabled_boards: boards,
    });
    setBotSaved(true);
    setTimeout(() => setBotSaved(false), 2000);
  }

  if (!settings) {
    return (
      <div className="flex items-center justify-center h-full" style={{ color: "var(--text-muted)" }}>
        Loading…
      </div>
    );
  }

  const currentMaskedKey = settings[`${provider}_api_key` as keyof Settings] as string;

  return (
    <div className="max-w-2xl mx-auto py-8 px-6 space-y-6">
      <div className="flex items-center gap-3">
        <Link
          href="/"
          className="flex items-center justify-center w-8 h-8 rounded-lg transition-colors"
          style={{ background: "var(--bg-elevated)", border: "1px solid var(--border)", color: "var(--text-secondary)" }}
          aria-label="Back to dashboard"
        >
          <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round">
            <path d="M19 12H5M12 5l-7 7 7 7"/>
          </svg>
        </Link>
        <h1 className="text-xl font-bold" style={{ color: "var(--text-primary)" }}>Settings</h1>
      </div>

      {/* LLM Provider */}
      <Section title="LLM Provider">
        <Field label="Provider">
          <div className="flex flex-wrap gap-2">
            {PROVIDERS.map((p) => (
              <button
                key={p}
                type="button"
                onClick={() => {
                  setProvider(p);
                  setModel(DEFAULT_MODELS[p]);
                  setApiKey("");
                }}
                className="px-3 py-1.5 rounded-lg text-sm font-medium transition-all"
                style={{
                  background: provider === p ? "var(--accent)" : "var(--bg-elevated)",
                  color: provider === p ? "white" : "var(--text-secondary)",
                  border: `1px solid ${provider === p ? "var(--accent)" : "var(--border)"}`,
                }}
              >
                {PROVIDER_LABELS[p]}
              </button>
            ))}
          </div>
        </Field>

        {provider !== "ollama" && (
          <Field
            label="API Key"
            hint={currentMaskedKey ? `Current: ${currentMaskedKey} — leave blank to keep unchanged` : "No key saved yet"}
          >
            <Input
              type="password"
              value={apiKey}
              onChange={setApiKey}
              placeholder="Paste new key to update…"
            />
          </Field>
        )}

        {provider === "ollama" && (
          <Field label="Ollama Base URL" hint="Use host.docker.internal instead of localhost inside Docker">
            <Input value={ollamaUrl} onChange={setOllamaUrl} />
          </Field>
        )}

        <Field label="Model" hint={`Default: ${DEFAULT_MODELS[provider]}`}>
          <Input value={model} onChange={setModel} placeholder={DEFAULT_MODELS[provider]} />
        </Field>

        <SaveButton onSave={saveLLM} saved={llmSaved} />
      </Section>

      {/* Bot Settings */}
      <Section title="Bot Settings">
        <Field label="Job boards">
          <div className="flex gap-4">
            {["indeed", "computrabajo"].map((board) => (
              <label key={board} className="flex items-center gap-2 cursor-pointer">
                <input
                  type="checkbox"
                  checked={boards.includes(board)}
                  onChange={() => toggleBoard(board)}
                  className="accent-blue-500 w-4 h-4"
                />
                <span className="text-sm capitalize" style={{ color: "var(--text-primary)" }}>{board}</span>
              </label>
            ))}
          </div>
        </Field>

        <Field label="Max applications per run" hint={`${maxApps} application${maxApps !== 1 ? "s" : ""} per run`}>
          <input
            type="range"
            min={1}
            max={50}
            value={maxApps}
            onChange={(e) => setMaxApps(Number(e.target.value))}
            aria-label="Max applications per run"
            className="w-full accent-blue-500 h-1.5 rounded-full appearance-none cursor-pointer"
            style={{ background: "var(--border)" }}
          />
          <div className="flex justify-between text-xs mt-1" style={{ color: "var(--text-muted)" }}>
            <span>1 (safe dev)</span><span>50</span>
          </div>
        </Field>

        <div className="flex items-center justify-between">
          <Field label="Headless mode" hint="Disable to watch the browser during development">
            <span />
          </Field>
          <button
            type="button"
            onClick={() => setHeadless((h) => !h)}
            aria-label={headless ? "Disable headless mode" : "Enable headless mode"}
            aria-pressed={headless}
            className="relative w-11 h-6 rounded-full transition-colors shrink-0"
            style={{ background: headless ? "var(--accent)" : "var(--bg-elevated)", border: "1px solid var(--border)" }}
          >
            <span
              className="absolute top-0.5 w-5 h-5 rounded-full transition-all"
              style={{ background: headless ? "white" : "var(--text-muted)", left: headless ? "calc(100% - 22px)" : "2px" }}
            />
          </button>
        </div>

        <Field label={`Slow Mo — ${slowMo}ms`} hint="Delay between browser actions (useful for debugging)">
          <input
            type="range"
            min={0}
            max={500}
            step={50}
            value={slowMo}
            onChange={(e) => setSlowMo(Number(e.target.value))}
            aria-label="Slow Mo delay in milliseconds"
            className="w-full accent-blue-500 h-1.5 rounded-full appearance-none cursor-pointer"
            style={{ background: "var(--border)" }}
          />
        </Field>

        <Field label={`Action timeout — ${timeout}s`} hint="Max time to wait for a browser action before failing">
          <input
            type="range"
            min={5}
            max={120}
            step={5}
            value={timeout}
            onChange={(e) => setTimeout_(Number(e.target.value))}
            aria-label="Action timeout in seconds"
            className="w-full accent-blue-500 h-1.5 rounded-full appearance-none cursor-pointer"
            style={{ background: "var(--border)" }}
          />
        </Field>

        <SaveButton onSave={saveBot} saved={botSaved} />
      </Section>

      {/* Job Board Connections */}
      <Section title="Job Board Connections">
        <p className="text-xs px-3 py-2 rounded-lg" style={{ background: "var(--hover-bg-strong)", color: "var(--text-secondary)", border: "1px solid var(--border)" }}>
          Sessions are isolated per profile and verified against live account state rather than file age. Click Connect to launch headed sign-in (or open the noVNC viewer inside Docker) — no passwords are stored.
        </p>

        {profiles.length > 0 && (
          <Field label="Profile for board sessions">
            <select
              value={selectedProfile}
              onChange={(e) => setSelectedProfile(e.target.value)}
              aria-label="Profile for board sessions"
              className="w-full px-3 py-2 rounded-lg text-sm outline-none"
              style={{
                background: "var(--bg-elevated)",
                border: "1px solid var(--border)",
                color: "var(--text-primary)",
              }}
            >
              {profiles.map((p) => (
                <option key={p.id} value={p.name}>
                  {p.name}
                  {p.is_active ? " (active)" : ""}
                </option>
              ))}
            </select>
          </Field>
        )}

        <div className="space-y-3">
          <BoardConnection
            board="computrabajo"
            label="Computrabajo (M3 target board)"
            profileName={selectedProfile || undefined}
          />
          <BoardConnection
            board="indeed"
            label="Indeed (experimental)"
            profileName={selectedProfile || undefined}
          />
        </div>

        <Field label="Computrabajo country" hint="Domain suffix used for search and apply">
          <div className="flex flex-wrap gap-2">
            {[
              { code: "com.co", label: "Colombia" },
              { code: "com.mx", label: "México" },
              { code: "com.ar", label: "Argentina" },
              { code: "com.pe", label: "Perú" },
              { code: "cl",     label: "Chile" },
            ].map(({ code, label }) => (
              <button
                key={code}
                type="button"
                onClick={() => setComputrabajoCountry(code)}
                className="px-3 py-1.5 rounded-lg text-sm font-medium transition-all"
                style={{
                  background: computrabajoCountry === code ? "var(--accent)" : "var(--bg-elevated)",
                  color: computrabajoCountry === code ? "white" : "var(--text-secondary)",
                  border: `1px solid ${computrabajoCountry === code ? "var(--accent)" : "var(--border)"}`,
                }}
              >
                {label}
              </button>
            ))}
          </div>
        </Field>

        <SaveButton
          onSave={async () => {
            await updateSettings({ computrabajo_country: computrabajoCountry });
          }}
          saved={false}
        />
      </Section>
    </div>
  );
}
