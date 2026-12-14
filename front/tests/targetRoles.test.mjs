import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";
import ts from "typescript";

const source = readFileSync(new URL("../src/lib/targetRoles.ts", import.meta.url), "utf8");
const transpiled = ts.transpileModule(source, {
  compilerOptions: {
    module: ts.ModuleKind.ESNext,
    target: ts.ScriptTarget.ES2022,
  },
}).outputText;

const {
  applyRoleSuggestionsResult,
  formatLanguageLabel,
  mergeAcceptedRole,
  normalizeLanguageCode,
  normalizeLanguageList,
  resolveInitialSearchLanguages,
  sanitizeTargetRoles,
} = await import(
  `data:text/javascript;base64,${Buffer.from(transpiled, "utf8").toString("base64")}`
);

test("normalizeLanguageCode normalizes names, accents, locales, and levels", () => {
  assert.equal(normalizeLanguageCode("Spanish"), "es");
  assert.equal(normalizeLanguageCode("Español (Nativo)"), "es");
  assert.equal(normalizeLanguageCode("es-CO"), "es");
  assert.equal(normalizeLanguageCode("English C1"), "en");
  assert.equal(normalizeLanguageCode("Inglés - Avanzado"), "en");
  assert.equal(normalizeLanguageCode("Português"), "pt");
  assert.equal(normalizeLanguageCode("   "), "");
});

test("resolveInitialSearchLanguages proposes CV languages only when never configured (null/undefined)", () => {
  const proposedFromUndefined = resolveInitialSearchLanguages(undefined, [
    "Spanish (Native)",
    "English (C1)",
  ]);
  assert.deepEqual(proposedFromUndefined, { languages: ["es", "en"], proposedFromCv: true });

  const proposedFromNull = resolveInitialSearchLanguages(null, [
    "Spanish (Native)",
    "English (C1)",
  ]);
  assert.deepEqual(proposedFromNull, { languages: ["es", "en"], proposedFromCv: true });

  // Explicitly disabled all languages ([]) MUST NOT silently re-propose CV languages
  const explicitlyDisabledAll = resolveInitialSearchLanguages([], ["Spanish", "English"]);
  assert.deepEqual(explicitlyDisabledAll, { languages: [], proposedFromCv: false });

  const preserved = resolveInitialSearchLanguages(["es"], ["Spanish", "English"]);
  assert.deepEqual(preserved, { languages: ["es"], proposedFromCv: false });
});

test("sanitizeTargetRoles trims values, normalizes language keys, and drops empty entries", () => {
  const cleaned = sanitizeTargetRoles([
    {
      title: "  Ingeniero   de IA ",
      variants: { Spanish: " Ingeniero de IA ", English: " AI Engineer ", fr: "   " },
    },
    {
      title: "",
      variants: { es: "Desarrollador Backend Python" },
    },
    {
      title: "   ",
      variants: { es: "" },
    },
  ]);

  assert.deepEqual(cleaned, [
    {
      title: "Ingeniero de IA",
      variants: { es: "Ingeniero de IA", en: "AI Engineer" },
    },
    {
      title: "Desarrollador Backend Python",
      variants: { es: "Desarrollador Backend Python" },
    },
  ]);
});

test("mergeAcceptedRole merges duplicates without mutating original array", () => {
  const existing = [
    {
      title: "Ingeniero de IA",
      variants: { es: "Ingeniero de IA" },
    },
  ];
  const merged = mergeAcceptedRole(existing, {
    title: "Ingeniero de IA",
    variants: { es: "Ingeniero de IA", en: "AI Engineer" },
  });

  // Original state stays untouched
  assert.deepEqual(existing[0].variants, { es: "Ingeniero de IA" });
  assert.deepEqual(merged, [
    {
      title: "Ingeniero de IA",
      variants: { es: "Ingeniero de IA", en: "AI Engineer" },
    },
  ]);

  const withSecond = mergeAcceptedRole(merged, {
    title: "Desarrollador Backend Python",
    variants: { es: "Desarrollador Backend Python", en: "Python Backend Developer" },
  });
  assert.equal(withSecond.length, 2);
});

test("normalizeLanguageList deduplicates and formatLanguageLabel returns readable labels", () => {
  assert.deepEqual(normalizeLanguageList(["Spanish", "es-CO", "English", "en"]), ["es", "en"]);
  assert.equal(formatLanguageLabel("es"), "Español (es)");
  assert.equal(formatLanguageLabel("en"), "English (en)");
  assert.equal(formatLanguageLabel("jp"), "JP");
});

test("applyRoleSuggestionsResult never re-enables disabled search_languages when suggestions arrive", () => {
  const currentPrefs = {
    search_languages: [],
    target_roles: [
      { title: "Ingeniero de IA", variants: { es: "Ingeniero de IA", en: "AI Engineer" } },
    ],
  };

  const next = applyRoleSuggestionsResult(
    { prefs: currentPrefs, cvLanguages: [] },
    {
      suggested_roles: [
        {
          title: "Desarrollador Backend Python",
          variants: { es: "Desarrollador Backend Python", en: "Python Backend Developer" },
        },
      ],
      suggested_languages: ["es", "en"],
      cv_languages: ["es", "en"],
    }
  );

  assert.deepEqual(next.prefs.search_languages, []);
  assert.equal(next.prefs, currentPrefs);
  assert.equal(next.suggestions.length, 1);
  assert.deepEqual(next.cvLanguages, ["es", "en"]);
});
