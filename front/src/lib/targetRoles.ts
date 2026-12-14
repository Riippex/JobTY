export interface TargetRole {
  title: string;
  variants: Record<string, string>;
}

export const COMMON_SEARCH_LANGUAGES: readonly { code: string; label: string }[] = [
  { code: "es", label: "Español (es)" },
  { code: "en", label: "English (en)" },
  { code: "pt", label: "Português (pt)" },
  { code: "fr", label: "Français (fr)" },
  { code: "de", label: "Deutsch (de)" },
];

const LANGUAGE_ALIASES: Record<string, string> = {
  es: "es",
  esp: "es",
  spa: "es",
  spanish: "es",
  espanol: "es",
  castellano: "es",
  en: "en",
  eng: "en",
  english: "en",
  ingles: "en",
  pt: "pt",
  por: "pt",
  portuguese: "pt",
  portugues: "pt",
  fr: "fr",
  fra: "fr",
  fre: "fr",
  french: "fr",
  frances: "fr",
  de: "de",
  deu: "de",
  ger: "de",
  german: "de",
  aleman: "de",
  it: "it",
  ita: "it",
  italian: "it",
  italiano: "it",
};

const LANGUAGE_LABELS: Record<string, string> = {
  es: "Español (es)",
  en: "English (en)",
  pt: "Português (pt)",
  fr: "Français (fr)",
  de: "Deutsch (de)",
  it: "Italiano (it)",
};

export function normalizeLanguageCode(raw: string): string {
  const trimmed = (raw ?? "").trim();
  if (!trimmed) return "";
  const ascii = trimmed
    .normalize("NFKD")
    .replace(/[\u0300-\u036f]/g, "")
    .toLowerCase();
  const primary = ascii.split(/[\(\)\[\],:/|]+|\s+-\s+/)[0]?.trim() ?? "";
  if (!primary) return "";

  const localeBase = primary.split(/[-_]/)[0]?.trim() ?? "";
  if (localeBase && LANGUAGE_ALIASES[localeBase]) {
    return LANGUAGE_ALIASES[localeBase];
  }

  const firstWord = primary.split(/\s+/)[0] ?? "";
  if (firstWord && LANGUAGE_ALIASES[firstWord]) {
    return LANGUAGE_ALIASES[firstWord];
  }

  return primary.replace(/[^a-z0-9-]+/g, "").slice(0, 16);
}

export function normalizeLanguageList(values: readonly string[] | undefined | null): string[] {
  const seen = new Set<string>();
  const out: string[] = [];
  for (const val of values ?? []) {
    const code = normalizeLanguageCode(val);
    if (code && !seen.has(code)) {
      seen.add(code);
      out.push(code);
    }
  }
  return out;
}

export function formatLanguageLabel(code: string): string {
  const norm = normalizeLanguageCode(code);
  return LANGUAGE_LABELS[norm] ?? norm.toUpperCase();
}

export function resolveInitialSearchLanguages(
  savedLanguages: readonly string[] | undefined | null,
  cvLanguages: readonly string[] | undefined | null
): { languages: string[] | null; proposedFromCv: boolean } {
  // Distinguish never-configured (null/undefined) from explicitly disabled all ([])
  if (Array.isArray(savedLanguages)) {
    return { languages: normalizeLanguageList(savedLanguages), proposedFromCv: false };
  }
  const fromCv = normalizeLanguageList(cvLanguages);
  if (fromCv.length > 0) {
    return { languages: fromCv, proposedFromCv: true };
  }
  return { languages: null, proposedFromCv: false };
}

function canonicalRoleKey(text: string): string {
  return text
    .normalize("NFKD")
    .replace(/[\u0300-\u036f]/g, "")
    .toLowerCase()
    .replace(/\s+/g, " ")
    .trim();
}

export function sanitizeTargetRoles(roles: readonly TargetRole[]): TargetRole[] {
  const cleaned: TargetRole[] = [];
  for (const role of roles) {
    const variants: Record<string, string> = {};
    for (const [rawLang, rawTitle] of Object.entries(role.variants ?? {})) {
      const lang = normalizeLanguageCode(rawLang);
      const val = String(rawTitle ?? "").replace(/\s+/g, " ").trim();
      if (lang && val) {
        variants[lang] = val;
      }
    }
    let title = String(role.title ?? "").replace(/\s+/g, " ").trim();
    if (!title) {
      const firstVariant = Object.values(variants)[0];
      if (firstVariant) title = firstVariant;
    }
    if (!title) continue;
    cleaned.push({ title, variants });
  }
  return cleaned;
}

export function mergeAcceptedRole(
  existing: readonly TargetRole[],
  accepted: TargetRole
): TargetRole[] {
  const [cleanAccepted] = sanitizeTargetRoles([accepted]);
  if (!cleanAccepted) return [...existing];

  const acceptedKeys = new Set<string>([
    canonicalRoleKey(cleanAccepted.title),
    ...Object.values(cleanAccepted.variants).map(canonicalRoleKey),
  ]);

  const idx = existing.findIndex((role) => {
    const keys = [
      canonicalRoleKey(role.title),
      ...Object.values(role.variants ?? {}).map(canonicalRoleKey),
    ];
    return keys.some((k) => k && acceptedKeys.has(k));
  });

  if (idx === -1) {
    return [...existing, cleanAccepted];
  }

  return existing.map((role, i) =>
    i === idx
      ? {
          title: cleanAccepted.title || role.title,
          variants: { ...role.variants, ...cleanAccepted.variants },
        }
      : role
  );
}

export function applyRoleSuggestionsResult<
  TPrefs extends { search_languages?: string[] | null; target_roles?: TargetRole[] },
>(
  current: { prefs: TPrefs; cvLanguages: string[] },
  response: {
    suggested_roles: TargetRole[];
    suggested_languages: string[];
    cv_languages: string[];
  }
): {
  prefs: TPrefs;
  suggestions: TargetRole[];
  cvLanguages: string[];
} {
  // Generating suggestions MUST NEVER mutate prefs.search_languages or prefs.target_roles
  return {
    prefs: current.prefs,
    suggestions: response.suggested_roles,
    cvLanguages:
      response.cv_languages.length > 0
        ? normalizeLanguageList(response.cv_languages)
        : current.cvLanguages,
  };
}
