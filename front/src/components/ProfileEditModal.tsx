"use client";

import { useEffect, useRef, useState } from "react";
import type { CVParsed, Preferences, Profile, TargetRole } from "@/lib/api";
import {
  ApiError,
  fetchCVParsed,
  parseCVFromPDF,
  suggestProfileRoles,
  updateCVParsed,
  updateProfile,
} from "@/lib/api";
import {
  COMMON_SEARCH_LANGUAGES,
  formatLanguageLabel,
  mergeAcceptedRole,
  normalizeLanguageCode,
  normalizeLanguageList,
  resolveInitialSearchLanguages,
  sanitizeTargetRoles,
} from "@/lib/targetRoles";

type Tab = "preferences" | "cv";

interface Props {
  profile: Profile;
  onClose: () => void;
  onSaved: () => Promise<void>;
}

// ── Shared primitives ─────────────────────────────────────────────────────────

function Label({ children }: { children: React.ReactNode }) {
  return (
    <label className="text-sm font-medium" style={{ color: "var(--text-primary)" }}>
      {children}
    </label>
  );
}

function TagInput({
  tags,
  onAdd,
  onRemove,
  placeholder,
  color = "blue",
}: {
  tags: string[];
  onAdd: (v: string) => void;
  onRemove: (v: string) => void;
  placeholder: string;
  color?: "blue" | "indigo";
}) {
  const [input, setInput] = useState("");

  function commit() {
    const v = input.trim();
    if (v && !tags.includes(v)) onAdd(v);
    setInput("");
  }

  const tagStyle =
    color === "blue"
      ? { background: "rgba(59,130,246,0.12)", color: "var(--accent)", border: "1px solid rgba(59,130,246,0.25)" }
      : { background: "rgba(99,102,241,0.12)", color: "#818cf8", border: "1px solid rgba(99,102,241,0.25)" };

  return (
    <div className="space-y-2">
      <div className="flex gap-2">
        <input
          type="text"
          value={input}
          onChange={(e) => setInput(e.target.value)}
          onKeyDown={(e) => { if (e.key === "Enter" || e.key === ",") { e.preventDefault(); commit(); } }}
          placeholder={placeholder}
          className="flex-1 px-3 py-2 rounded-lg text-sm outline-none"
          style={{ background: "var(--bg-elevated)", border: "1px solid var(--border)", color: "var(--text-primary)" }}
        />
        <button
          type="button"
          onClick={commit}
          className="px-3 py-2 rounded-lg text-sm font-medium"
          style={{ background: "var(--bg-elevated)", color: "var(--text-secondary)", border: "1px solid var(--border)" }}
        >
          Add
        </button>
      </div>
      {tags.length > 0 && (
        <div className="flex flex-wrap gap-1.5">
          {tags.map((t) => (
            <span key={t} className="text-xs px-2.5 py-1 rounded-full flex items-center gap-1.5" style={tagStyle}>
              {t}
              <button type="button" onClick={() => onRemove(t)} className="hover:opacity-70 leading-none">×</button>
            </span>
          ))}
        </div>
      )}
    </div>
  );
}

function Toggle({ on, onToggle, label }: { on: boolean; onToggle: () => void; label: string }) {
  return (
    <div className="flex items-center justify-between">
      <span className="text-sm font-medium" style={{ color: "var(--text-primary)" }}>{label}</span>
      <button
        type="button"
        aria-label={label}
        aria-pressed={on ? "true" : "false"}
        onClick={onToggle}
        className="relative w-11 h-6 rounded-full transition-colors shrink-0"
        style={{ background: on ? "var(--accent)" : "var(--bg-elevated)", border: "1px solid var(--border)" }}
      >
        <span
          className="absolute top-0.5 w-5 h-5 rounded-full transition-all"
          style={{ background: on ? "white" : "var(--text-muted)", left: on ? "calc(100% - 22px)" : "2px" }}
        />
      </button>
    </div>
  );
}

// ── Target roles & search languages helpers ──────────────────────────────────

function RoleCard({
  role,
  languages,
  onChange,
  actions,
  accent = "default",
}: {
  role: TargetRole;
  languages: string[];
  onChange: (updated: TargetRole) => void;
  actions: React.ReactNode;
  accent?: "default" | "suggestion";
}) {
  const variantLangs = normalizeLanguageList([
    ...languages,
    ...Object.keys(role.variants ?? {}),
  ]);

  function handleVariantChange(lang: string, value: string) {
    const nextVariants = { ...(role.variants ?? {}), [lang]: value };
    const shouldSyncTitle =
      !role.title.trim() ||
      (languages.length > 0 && lang === languages[0] && role.title === (role.variants?.[lang] ?? ""));
    onChange({
      title: shouldSyncTitle ? value : role.title,
      variants: nextVariants,
    });
  }

  return (
    <div
      className="rounded-xl p-3 space-y-2.5"
      style={{
        background: accent === "suggestion" ? "rgba(59,130,246,0.06)" : "var(--bg-elevated)",
        border:
          accent === "suggestion"
            ? "1px solid rgba(59,130,246,0.3)"
            : "1px solid var(--border)",
      }}
    >
      <div className="flex items-center gap-2">
        <input
          type="text"
          value={role.title}
          onChange={(e) => onChange({ ...role, title: e.target.value })}
          placeholder="Primary role title (e.g. Ingeniero de IA)"
          aria-label="Primary role title"
          className="flex-1 px-2.5 py-1.5 rounded-lg text-sm font-medium outline-none"
          style={{
            background: "var(--bg-card)",
            border: "1px solid var(--border)",
            color: "var(--text-primary)",
          }}
        />
        <div className="flex items-center gap-1.5 shrink-0">{actions}</div>
      </div>

      {variantLangs.length > 0 && (
        <div className="grid grid-cols-1 sm:grid-cols-2 gap-2">
          {variantLangs.map((lang) => {
            const isActiveLang = languages.includes(lang);
            return (
              <div key={lang} className="flex items-center gap-1.5">
                <span
                  className="text-[11px] font-semibold uppercase px-2 py-1 rounded shrink-0"
                  title={
                    isActiveLang
                      ? `Active search language: ${formatLanguageLabel(lang)}`
                      : `Inactive language: ${formatLanguageLabel(lang)}`
                  }
                  style={{
                    background: isActiveLang
                      ? "rgba(59,130,246,0.15)"
                      : "rgba(148,163,184,0.12)",
                    color: isActiveLang ? "var(--accent)" : "var(--text-muted)",
                    border: isActiveLang
                      ? "1px solid rgba(59,130,246,0.3)"
                      : "1px solid var(--border)",
                  }}
                >
                  {lang}
                </span>
                <input
                  type="text"
                  value={role.variants?.[lang] ?? ""}
                  onChange={(e) => handleVariantChange(lang, e.target.value)}
                  placeholder={`Title in ${formatLanguageLabel(lang)}`}
                  aria-label={`Variant in ${lang}`}
                  className="flex-1 min-w-0 px-2.5 py-1 rounded-lg text-xs outline-none"
                  style={{
                    background: "var(--bg-card)",
                    border: "1px solid var(--border)",
                    color: isActiveLang ? "var(--text-primary)" : "var(--text-muted)",
                  }}
                />
              </div>
            );
          })}
        </div>
      )}
    </div>
  );
}

// ── Preferences tab ───────────────────────────────────────────────────────────

function PreferencesTab({
  profileName,
  initial,
  onSave,
}: {
  profileName: string;
  initial: Preferences;
  onSave: (p: Preferences) => Promise<void>;
}) {
  const [prefs, setPrefs] = useState<Preferences>(() => ({
    ...initial,
    target_roles: initial.target_roles ? initial.target_roles.map((r) => ({ ...r, variants: { ...r.variants } })) : [],
    search_languages: Array.isArray(initial.search_languages)
      ? normalizeLanguageList(initial.search_languages)
      : null,
  }));
  const [proposedFromCv, setProposedFromCv] = useState(false);
  const [cvLanguages, setCvLanguages] = useState<string[]>([]);
  const [customLangInput, setCustomLangInput] = useState("");
  const [suggestions, setSuggestions] = useState<TargetRole[]>([]);
  const [suggesting, setSuggesting] = useState(false);
  const [suggestError, setSuggestError] = useState<string | null>(null);
  const [saving, setSaving] = useState(false);
  const [saved, setSaved] = useState(false);
  const [saveError, setSaveError] = useState<string | null>(null);

  // Propose languages from the parsed CV ONLY when search_languages has never been configured (null)
  useEffect(() => {
    let cancelled = false;
    fetchCVParsed(profileName)
      .then((cv) => {
        if (cancelled) return;
        const normalizedCv = normalizeLanguageList(cv.languages);
        setCvLanguages(normalizedCv);
        setPrefs((prev) => {
          const resolved = resolveInitialSearchLanguages(prev.search_languages, normalizedCv);
          if (resolved.proposedFromCv) {
            setProposedFromCv(true);
            return { ...prev, search_languages: resolved.languages };
          }
          return prev;
        });
      })
      .catch(() => {
        // CV not uploaded/parsed yet — manual editing remains fully available
      });
    return () => {
      cancelled = true;
    };
  }, [profileName]);

  const activeLanguages = prefs.search_languages ?? [];
  const allLanguagesDisabled =
    Array.isArray(prefs.search_languages) && prefs.search_languages.length === 0;
  const targetRoles = prefs.target_roles ?? [];

  function setSearchLanguages(next: string[]) {
    setProposedFromCv(false);
    setPrefs((p) => ({ ...p, search_languages: normalizeLanguageList(next) }));
  }

  function toggleLanguage(code: string) {
    if (activeLanguages.includes(code)) {
      setSearchLanguages(activeLanguages.filter((l) => l !== code));
    } else {
      setSearchLanguages([...activeLanguages, code]);
    }
  }

  function addCustomLanguage() {
    const code = normalizeLanguageCode(customLangInput);
    if (code && !activeLanguages.includes(code)) {
      setSearchLanguages([...activeLanguages, code]);
    }
    setCustomLangInput("");
  }

  function handleAddManualRole() {
    const emptyVariants: Record<string, string> = {};
    for (const lang of activeLanguages) {
      emptyVariants[lang] = "";
    }
    setPrefs((p) => ({
      ...p,
      target_roles: [...(p.target_roles ?? []), { title: "", variants: emptyVariants }],
    }));
  }

  function handleUpdateRole(idx: number, updated: TargetRole) {
    setPrefs((p) => ({
      ...p,
      target_roles: (p.target_roles ?? []).map((r, i) => (i === idx ? updated : r)),
    }));
  }

  function handleRemoveRole(idx: number) {
    setPrefs((p) => ({
      ...p,
      target_roles: (p.target_roles ?? []).filter((_, i) => i !== idx),
    }));
  }

  async function handleSuggestRoles() {
    setSuggesting(true);
    setSuggestError(null);
    try {
      const response = await suggestProfileRoles(
        profileName,
        activeLanguages.length > 0 ? activeLanguages : undefined
      );
      setSuggestions(response.suggested_roles);
      if (response.cv_languages.length > 0) {
        setCvLanguages(response.cv_languages);
      }
      if (activeLanguages.length === 0 && response.suggested_languages.length > 0) {
        setSearchLanguages(response.suggested_languages);
      }
      if (response.suggested_roles.length === 0) {
        setSuggestError("The model did not return any role suggestions. You can still add roles manually.");
      }
    } catch (err) {
      setSuggestError(
        err instanceof Error
          ? `${err.message} You can still add or edit target roles manually.`
          : "Could not generate AI role suggestions. You can still add or edit target roles manually."
      );
    } finally {
      setSuggesting(false);
    }
  }

  function handleUpdateSuggestion(idx: number, updated: TargetRole) {
    setSuggestions((prev) => prev.map((r, i) => (i === idx ? updated : r)));
  }

  function handleAcceptSuggestion(idx: number) {
    const chosen = suggestions[idx];
    if (!chosen) return;
    setPrefs((p) => ({
      ...p,
      target_roles: mergeAcceptedRole(p.target_roles ?? [], chosen),
    }));
    setSuggestions((prev) => prev.filter((_, i) => i !== idx));
  }

  function handleDiscardSuggestion(idx: number) {
    setSuggestions((prev) => prev.filter((_, i) => i !== idx));
  }

  function handleAcceptAllSuggestions() {
    setPrefs((p) => ({
      ...p,
      target_roles: suggestions.reduce(
        (acc, role) => mergeAcceptedRole(acc, role),
        p.target_roles ?? []
      ),
    }));
    setSuggestions([]);
  }

  async function handleSave() {
    setSaving(true);
    setSaveError(null);
    try {
      const payload: Preferences = {
        ...prefs,
        target_roles: sanitizeTargetRoles(targetRoles),
        search_languages: Array.isArray(prefs.search_languages)
          ? normalizeLanguageList(prefs.search_languages)
          : null,
      };
      await onSave(payload);
      setPrefs(payload);
      setProposedFromCv(false);
      setSaved(true);
      setTimeout(() => setSaved(false), 2000);
    } catch (err) {
      setSaveError(err instanceof Error ? err.message : "Failed to save preferences");
    } finally {
      setSaving(false);
    }
  }

  const extraLanguages = activeLanguages.filter(
    (code) => !COMMON_SEARCH_LANGUAGES.some((c) => c.code === code)
  );

  return (
    <div className="space-y-5">
      {/* Search languages */}
      <div className="space-y-2">
        <div className="flex items-center justify-between gap-2">
          <Label>Search languages</Label>
          {proposedFromCv && (
            <span
              className="text-[11px] px-2 py-0.5 rounded-full"
              style={{
                background: "rgba(59,130,246,0.12)",
                color: "var(--accent)",
                border: "1px solid rgba(59,130,246,0.25)",
              }}
            >
              Proposed from CV
            </span>
          )}
        </div>
        <p className="text-xs" style={{ color: "var(--text-muted)" }}>
          Controls which language variants are queried during job search. Disabling a language removes its queries from the next run.
        </p>

        <div className="flex flex-wrap gap-1.5">
          {COMMON_SEARCH_LANGUAGES.map((lang) => {
            const active = activeLanguages.includes(lang.code);
            return (
              <button
                key={lang.code}
                type="button"
                aria-pressed={active ? "true" : "false"}
                onClick={() => toggleLanguage(lang.code)}
                className="text-xs px-2.5 py-1 rounded-full font-medium transition-colors"
                style={{
                  background: active ? "rgba(59,130,246,0.18)" : "var(--bg-elevated)",
                  color: active ? "var(--accent)" : "var(--text-secondary)",
                  border: active
                    ? "1px solid rgba(59,130,246,0.4)"
                    : "1px solid var(--border)",
                }}
              >
                {active ? "✓ " : "+ "}
                {lang.label}
              </button>
            );
          })}
          {extraLanguages.map((code) => (
            <span
              key={code}
              className="text-xs px-2.5 py-1 rounded-full flex items-center gap-1.5"
              style={{
                background: "rgba(59,130,246,0.18)",
                color: "var(--accent)",
                border: "1px solid rgba(59,130,246,0.4)",
              }}
            >
              {formatLanguageLabel(code)}
              <button
                type="button"
                onClick={() => toggleLanguage(code)}
                aria-label={`Remove language ${code}`}
                className="hover:opacity-70 leading-none"
              >
                ×
              </button>
            </span>
          ))}
        </div>

        <div className="flex gap-2">
          <input
            type="text"
            value={customLangInput}
            onChange={(e) => setCustomLangInput(e.target.value)}
            onKeyDown={(e) => {
              if (e.key === "Enter") {
                e.preventDefault();
                addCustomLanguage();
              }
            }}
            placeholder="Add another language (e.g. Italian, it)"
            className="flex-1 px-3 py-1.5 rounded-lg text-xs outline-none"
            style={{
              background: "var(--bg-elevated)",
              border: "1px solid var(--border)",
              color: "var(--text-primary)",
            }}
          />
          <button
            type="button"
            onClick={addCustomLanguage}
            className="px-3 py-1.5 rounded-lg text-xs font-medium"
            style={{
              background: "var(--bg-elevated)",
              color: "var(--text-secondary)",
              border: "1px solid var(--border)",
            }}
          >
            Add
          </button>
        </div>

        {allLanguagesDisabled && targetRoles.length > 0 && (
          <p className="text-xs text-amber-400">
            All search languages are disabled. Enable at least one language to run targeted searches for these roles.
          </p>
        )}

        {cvLanguages.length > 0 && activeLanguages.length === 0 && (
          <button
            type="button"
            onClick={() => setSearchLanguages(cvLanguages)}
            className="text-xs underline"
            style={{ color: "var(--accent)" }}
          >
            Use languages detected in CV ({cvLanguages.join(", ")})
          </button>
        )}
      </div>

      {/* Target roles */}
      <div
        className="space-y-3 pt-2 border-t"
        style={{ borderColor: "var(--border)" }}
      >
        <div className="flex flex-wrap items-center justify-between gap-2">
          <div>
            <Label>Target roles</Label>
            <p className="text-xs mt-0.5" style={{ color: "var(--text-muted)" }}>
              Group each role with its localized variants (e.g. Ingeniero de IA / AI Engineer).
            </p>
          </div>
          <div className="flex items-center gap-2">
            <button
              type="button"
              onClick={() => void handleSuggestRoles()}
              disabled={suggesting}
              className="px-3 py-1.5 rounded-lg text-xs font-semibold transition-opacity disabled:opacity-40"
              style={{
                background: "rgba(59,130,246,0.16)",
                color: "var(--accent)",
                border: "1px solid rgba(59,130,246,0.35)",
              }}
            >
              {suggesting ? "Suggesting…" : "Suggest roles with AI"}
            </button>
            <button
              type="button"
              onClick={handleAddManualRole}
              className="px-3 py-1.5 rounded-lg text-xs font-medium"
              style={{
                background: "var(--bg-elevated)",
                color: "var(--text-primary)",
                border: "1px solid var(--border)",
              }}
            >
              + Add role
            </button>
          </div>
        </div>

        {suggestError && (
          <div
            className="px-3 py-2 rounded-lg text-xs"
            style={{
              background: "rgba(239,68,68,0.1)",
              color: "#f87171",
              border: "1px solid rgba(239,68,68,0.25)",
            }}
          >
            {suggestError}
          </div>
        )}

        {/* Pending AI suggestions (explicit review before saving) */}
        {suggestions.length > 0 && (
          <div
            className="rounded-xl p-3 space-y-2.5"
            style={{
              background: "rgba(59,130,246,0.05)",
              border: "1px dashed rgba(59,130,246,0.4)",
            }}
          >
            <div className="flex flex-wrap items-center justify-between gap-2">
              <p className="text-xs font-semibold" style={{ color: "var(--accent)" }}>
                AI suggestions (edit, accept, or discard — nothing is saved until you click Save)
              </p>
              <div className="flex items-center gap-1.5">
                <button
                  type="button"
                  onClick={handleAcceptAllSuggestions}
                  className="px-2.5 py-1 rounded text-xs font-medium"
                  style={{ background: "var(--accent)", color: "white" }}
                >
                  Accept all
                </button>
                <button
                  type="button"
                  onClick={() => setSuggestions([])}
                  className="px-2.5 py-1 rounded text-xs font-medium"
                  style={{
                    background: "var(--bg-elevated)",
                    color: "var(--text-secondary)",
                    border: "1px solid var(--border)",
                  }}
                >
                  Discard all
                </button>
              </div>
            </div>

            <div className="space-y-2">
              {suggestions.map((role, idx) => (
                <RoleCard
                  key={`suggestion-${idx}`}
                  role={role}
                  languages={activeLanguages}
                  accent="suggestion"
                  onChange={(updated) => handleUpdateSuggestion(idx, updated)}
                  actions={
                    <>
                      <button
                        type="button"
                        onClick={() => handleAcceptSuggestion(idx)}
                        className="px-2.5 py-1 rounded-lg text-xs font-semibold"
                        style={{ background: "var(--accent)", color: "white" }}
                      >
                        Accept
                      </button>
                      <button
                        type="button"
                        onClick={() => handleDiscardSuggestion(idx)}
                        className="px-2.5 py-1 rounded-lg text-xs font-medium hover:text-red-400"
                        style={{
                          background: "var(--bg-card)",
                          color: "var(--text-secondary)",
                          border: "1px solid var(--border)",
                        }}
                      >
                        Discard
                      </button>
                    </>
                  }
                />
              ))}
            </div>
          </div>
        )}

        {/* Saved / manually edited target roles */}
        {targetRoles.length === 0 ? (
          <div
            className="rounded-xl px-3 py-3 text-xs"
            style={{
              background: "var(--bg-elevated)",
              color: "var(--text-muted)",
              border: "1px solid var(--border)",
            }}
          >
            No target roles configured yet. Click <strong style={{ color: "var(--text-secondary)" }}>Suggest roles with AI</strong> or{" "}
            <strong style={{ color: "var(--text-secondary)" }}>+ Add role</strong>, or keep using fallback keywords below.
          </div>
        ) : (
          <div className="space-y-2">
            {targetRoles.map((role, idx) => (
              <RoleCard
                key={`role-${idx}`}
                role={role}
                languages={activeLanguages}
                onChange={(updated) => handleUpdateRole(idx, updated)}
                actions={
                  <button
                    type="button"
                    onClick={() => handleRemoveRole(idx)}
                    aria-label={`Remove role ${role.title || idx + 1}`}
                    className="px-2.5 py-1 rounded-lg text-xs font-medium hover:text-red-400"
                    style={{
                      background: "var(--bg-card)",
                      color: "var(--text-muted)",
                      border: "1px solid var(--border)",
                    }}
                  >
                    Remove
                  </button>
                }
              />
            ))}
          </div>
        )}
      </div>

      {/* Legacy fallback keywords */}
      <div
        className="space-y-1.5 pt-2 border-t"
        style={{ borderColor: "var(--border)" }}
      >
        <Label>Job keywords (legacy fallback)</Label>
        <p className="text-xs" style={{ color: "var(--text-muted)" }}>
          Used automatically if no target roles are configured above.
        </p>
        <TagInput
          tags={prefs.keywords}
          onAdd={(v) => setPrefs((p) => ({ ...p, keywords: [...p.keywords, v] }))}
          onRemove={(v) => setPrefs((p) => ({ ...p, keywords: p.keywords.filter((k) => k !== v) }))}
          placeholder="e.g. Python, Backend, Senior"
          color="blue"
        />
      </div>

      <div className="space-y-1.5">
        <Label>Locations</Label>
        <TagInput
          tags={prefs.locations}
          onAdd={(v) => setPrefs((p) => ({ ...p, locations: [...p.locations, v] }))}
          onRemove={(v) => setPrefs((p) => ({ ...p, locations: p.locations.filter((l) => l !== v) }))}
          placeholder="e.g. Bogotá, Medellín, Remote"
          color="indigo"
        />
      </div>

      <Toggle
        label="Remote only"
        on={prefs.remote_only}
        onToggle={() => setPrefs((p) => ({ ...p, remote_only: !p.remote_only }))}
      />

      <div className="space-y-1.5">
        <div className="flex items-center justify-between">
          <Label>Max applications per run</Label>
          <span className="text-sm font-bold" style={{ color: "var(--accent)" }}>
            {prefs.max_applications_per_run}
          </span>
        </div>
        <input
          type="range"
          aria-label="Max applications per run"
          min={1}
          max={50}
          value={prefs.max_applications_per_run}
          onChange={(e) => setPrefs((p) => ({ ...p, max_applications_per_run: Number(e.target.value) }))}
          className="w-full accent-blue-500 h-1.5 rounded-full appearance-none cursor-pointer"
          style={{ background: "var(--border)" }}
        />
        <div className="flex justify-between text-xs" style={{ color: "var(--text-muted)" }}>
          <span>1</span><span>50</span>
        </div>
      </div>

      {saveError && <p className="text-sm text-red-400">{saveError}</p>}

      <div className="flex items-center gap-3 pt-1">
        <button
          type="button"
          onClick={() => void handleSave()}
          disabled={saving}
          className="px-4 py-2 rounded-lg text-sm font-semibold transition-opacity disabled:opacity-40"
          style={{ background: "var(--accent)", color: "white" }}
        >
          {saving ? "Saving…" : "Save"}
        </button>
        {saved && <span className="text-sm" style={{ color: "var(--accent)" }}>Saved ✓</span>}
      </div>
    </div>
  );
}

// ── CV Summary tab ────────────────────────────────────────────────────────────

const EMPTY_CV: CVParsed = {
  skills: [],
  languages: [],
  experience_years: 0,
  education: [],
  summary: "",
};

function CVSummaryTab({ profileName }: { profileName: string }) {
  const [cv, setCv] = useState<CVParsed>(EMPTY_CV);
  const [loadedProfile, setLoadedProfile] = useState<string | null>(null);
  const [parsing, setParsing] = useState(false);
  const [saving, setSaving] = useState(false);
  const [saved, setSaved] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [notParsed, setNotParsed] = useState(false);

  useEffect(() => {
    let cancelled = false;
    fetchCVParsed(profileName)
      .then((data) => {
        if (cancelled) return;
        setCv(data);
        setNotParsed(false);
        setError(null);
        setLoadedProfile(profileName);
      })
      .catch((err: unknown) => {
        if (cancelled) return;
        if (err instanceof ApiError && err.status === 404) {
          setNotParsed(true);
          setError(null);
        } else {
          setError(err instanceof Error ? err.message : "Failed to load CV summary");
        }
        setLoadedProfile(profileName);
      });

    return () => {
      cancelled = true;
    };
  }, [profileName]);

  const loading = loadedProfile !== profileName;

  async function handleParse() {
    setParsing(true);
    setError(null);
    try {
      const data = await parseCVFromPDF(profileName);
      setCv(data);
      setNotParsed(false);
    } catch (err) {
      setError(err instanceof Error ? err.message : "Parsing failed");
    } finally {
      setParsing(false);
    }
  }

  async function handleSave() {
    setSaving(true);
    setError(null);
    try {
      await updateCVParsed(profileName, cv);
      setSaved(true);
      setTimeout(() => setSaved(false), 2000);
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to save");
    } finally {
      setSaving(false);
    }
  }

  if (loading) {
    return <p className="text-sm py-4 text-center" style={{ color: "var(--text-muted)" }}>Loading…</p>;
  }

  if (notParsed) {
    return (
      <div className="flex flex-col items-center gap-4 py-8 text-center">
        <p className="text-sm" style={{ color: "var(--text-secondary)" }}>
          The CV hasn&apos;t been parsed yet. Parse it with the LLM to generate the summary the agent will use to answer application questions.
        </p>
        {error && <p className="text-sm text-red-400">{error}</p>}
        <button
          type="button"
          onClick={() => void handleParse()}
          disabled={parsing}
          className="px-4 py-2 rounded-lg text-sm font-semibold transition-opacity disabled:opacity-40"
          style={{ background: "var(--accent)", color: "white" }}
        >
          {parsing ? "Parsing…" : "Parse CV with LLM"}
        </button>
      </div>
    );
  }

  return (
    <div className="space-y-5">
      <div className="px-3 py-2 rounded-lg text-xs" style={{ background: "var(--hover-bg-strong)", color: "var(--text-secondary)", border: "1px solid var(--border)" }}>
        This is what the agent sends to the LLM as context when answering application questions. Edit it to improve accuracy.
      </div>

      <div className="space-y-1.5">
        <Label>Professional summary</Label>
        <textarea
          value={cv.summary}
          onChange={(e) => setCv((c) => ({ ...c, summary: e.target.value }))}
          rows={4}
          className="w-full px-3 py-2 rounded-lg text-sm outline-none resize-none"
          style={{ background: "var(--bg-elevated)", border: "1px solid var(--border)", color: "var(--text-primary)" }}
        />
      </div>

      <div className="space-y-1.5">
        <Label>Skills</Label>
        <TagInput
          tags={cv.skills}
          onAdd={(v) => setCv((c) => ({ ...c, skills: [...c.skills, v] }))}
          onRemove={(v) => setCv((c) => ({ ...c, skills: c.skills.filter((s) => s !== v) }))}
          placeholder="e.g. Python, React, Docker"
          color="blue"
        />
      </div>

      <div className="space-y-1.5">
        <Label>Languages</Label>
        <TagInput
          tags={cv.languages}
          onAdd={(v) => setCv((c) => ({ ...c, languages: [...c.languages, v] }))}
          onRemove={(v) => setCv((c) => ({ ...c, languages: c.languages.filter((l) => l !== v) }))}
          placeholder="e.g. English, Spanish"
          color="indigo"
        />
      </div>

      <div className="space-y-1.5">
        <Label>Education</Label>
        <TagInput
          tags={cv.education}
          onAdd={(v) => setCv((c) => ({ ...c, education: [...c.education, v] }))}
          onRemove={(v) => setCv((c) => ({ ...c, education: c.education.filter((e) => e !== v) }))}
          placeholder="e.g. BSc Computer Science"
          color="blue"
        />
      </div>

      <div className="space-y-1.5">
        <div className="flex items-center justify-between">
          <Label>Years of experience</Label>
          <span className="text-sm font-bold" style={{ color: "var(--accent)" }}>{cv.experience_years}</span>
        </div>
        <input
          type="range"
          aria-label="Years of experience"
          min={0}
          max={30}
          value={cv.experience_years}
          onChange={(e) => setCv((c) => ({ ...c, experience_years: Number(e.target.value) }))}
          className="w-full accent-blue-500 h-1.5 rounded-full appearance-none cursor-pointer"
          style={{ background: "var(--border)" }}
        />
        <div className="flex justify-between text-xs" style={{ color: "var(--text-muted)" }}>
          <span>0</span><span>30</span>
        </div>
      </div>

      {error && <p className="text-sm text-red-400">{error}</p>}

      <div className="flex items-center gap-3 pt-1">
        <button
          type="button"
          onClick={() => void handleSave()}
          disabled={saving}
          className="px-4 py-2 rounded-lg text-sm font-semibold transition-opacity disabled:opacity-40"
          style={{ background: "var(--accent)", color: "white" }}
        >
          {saving ? "Saving…" : "Save"}
        </button>
        {saved && <span className="text-sm" style={{ color: "var(--accent)" }}>Saved ✓</span>}
        <button
          type="button"
          onClick={() => void handleParse()}
          disabled={parsing}
          className="ml-auto px-3 py-2 rounded-lg text-xs font-medium transition-opacity disabled:opacity-40"
          style={{ background: "var(--bg-elevated)", color: "var(--text-secondary)", border: "1px solid var(--border)" }}
        >
          {parsing ? "Re-parsing…" : "Re-parse from PDF"}
        </button>
      </div>
    </div>
  );
}

// ── Modal shell ───────────────────────────────────────────────────────────────

export default function ProfileEditModal({ profile, onClose, onSaved }: Props) {
  const [tab, setTab] = useState<Tab>("preferences");
  const overlayRef = useRef<HTMLDivElement>(null);

  function handleOverlayClick(e: React.MouseEvent<HTMLDivElement>) {
    if (e.target === overlayRef.current) onClose();
  }

  async function handleSavePrefs(prefs: Preferences) {
    await updateProfile(profile.name, prefs);
    await onSaved();
  }

  const tabs: { id: Tab; label: string }[] = [
    { id: "preferences", label: "Preferences" },
    { id: "cv", label: "CV Summary" },
  ];

  return (
    <div
      ref={overlayRef}
      onClick={handleOverlayClick}
      className="fixed inset-0 z-50 flex items-center justify-center p-4"
      style={{ background: "rgba(0,0,0,0.6)", backdropFilter: "blur(4px)" }}
    >
      <div
        className="w-full max-w-2xl rounded-2xl border flex flex-col"
        style={{
          background: "var(--bg-card)",
          borderColor: "var(--border)",
          maxHeight: "88vh",
        }}
      >
        {/* Header */}
        <div className="flex items-center justify-between px-6 py-4 border-b shrink-0" style={{ borderColor: "var(--border)" }}>
          <div>
            <h2 className="text-base font-semibold" style={{ color: "var(--text-primary)" }}>
              Edit profile
            </h2>
            <p className="text-xs mt-0.5" style={{ color: "var(--text-muted)" }}>{profile.name}</p>
          </div>
          <button
            type="button"
            onClick={onClose}
            aria-label="Close"
            className="w-8 h-8 flex items-center justify-center rounded-lg transition-colors hover:bg-red-500/15 hover:text-red-400"
            style={{ color: "var(--text-muted)" }}
          >
            ×
          </button>
        </div>

        {/* Tabs */}
        <div className="flex gap-1 px-6 pt-4 pb-0 shrink-0">
          {tabs.map((t) => (
            <button
              key={t.id}
              type="button"
              onClick={() => setTab(t.id)}
              className="px-4 py-2 rounded-t-lg text-sm font-medium transition-colors"
              style={{
                background: tab === t.id ? "var(--bg-elevated)" : "transparent",
                color: tab === t.id ? "var(--text-primary)" : "var(--text-muted)",
                borderBottom: tab === t.id ? "2px solid var(--accent)" : "2px solid transparent",
              }}
            >
              {t.label}
            </button>
          ))}
        </div>

        {/* Body */}
        <div className="flex-1 overflow-y-auto px-6 py-5">
          {tab === "preferences" ? (
            <PreferencesTab
              profileName={profile.name}
              initial={profile.preferences}
              onSave={handleSavePrefs}
            />
          ) : (
            <CVSummaryTab profileName={profile.name} />
          )}
        </div>
      </div>
    </div>
  );
}
