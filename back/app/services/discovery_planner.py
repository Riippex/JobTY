"""Bounded query-variant planning and geographic eligibility classification.

Prevents concatenating all keywords into a single overly restrictive query or
dropping secondary locations, and classifies Colombia/LATAM/Worldwide/unknown
eligibility without assuming that ``remote=True`` implies global eligibility.
"""

from __future__ import annotations

import html
import re
from dataclasses import dataclass

from app.plugins.base_board import EligibilityStatus

_TAG_RE = re.compile(r"<[^>]+>")
_SPACE_RE = re.compile(r"[ \t\r\f\v]+")
_NEWLINE_RE = re.compile(r"\n{3,}")

_WORLDWIDE_TOKENS = ("worldwide", "anywhere", "global", "remote - anywhere")
_LATAM_TOKENS = (
    "colombia",
    "bogota",
    "bogotá",
    "medellin",
    "medellín",
    "cali",
    "latam",
    "latin america",
    "south america",
    "americas",
    "hispanic",
)
_RESTRICTED_OTHER_REGION_TOKENS = (
    "usa",
    "u.s.",
    "us only",
    "united states",
    "canada only",
    "uk only",
    "united kingdom",
    "europe only",
    "eu only",
    "emea",
    "apac",
    "australia",
    "germany",
    "france",
    "spain",
    "india",
)


@dataclass(frozen=True)
class QueryVariant:
    keyword: str
    location: str | None = None

    def label(self) -> str:
        if self.location:
            return f"{self.keyword} @ {self.location}"
        return self.keyword


def build_query_variants(
    keywords: list[str],
    locations: list[str],
    *,
    max_variants: int = 6,
) -> list[QueryVariant]:
    """Expand role aliases and locations into a bounded, deduplicated list."""
    clean_keywords = _dedupe_preserving_order([k.strip() for k in keywords if k and k.strip()])
    clean_locations = _dedupe_preserving_order([loc.strip() for loc in locations if loc and loc.strip()])

    if not clean_keywords:
        if clean_locations:
            return [QueryVariant(keyword="", location=loc) for loc in clean_locations[:max_variants]]
        return [QueryVariant(keyword="", location=None)]

    variants: list[QueryVariant] = []
    if not clean_locations:
        for kw in clean_keywords[:max_variants]:
            variants.append(QueryVariant(keyword=kw, location=None))
        return variants

    # Interleave across locations so secondary locations are always represented
    for kw in clean_keywords:
        for loc in clean_locations:
            variants.append(QueryVariant(keyword=kw, location=loc))
            if len(variants) >= max_variants:
                return variants
    return variants


def strip_html_to_text(raw: str) -> str:
    """Convert HTML job descriptions to clean, readable plain text."""
    if not raw:
        return ""
    with_breaks = re.sub(r"</?(?:p|div|br|li|h[1-6]|tr)[^>]*>", "\n", raw, flags=re.IGNORECASE)
    no_tags = _TAG_RE.sub(" ", with_breaks)
    unescaped = html.unescape(no_tags)
    lines = [_SPACE_RE.sub(" ", line).strip() for line in unescaped.splitlines()]
    joined = "\n".join(line for line in lines if line)
    return _NEWLINE_RE.sub("\n\n", joined).strip()


def matches_keywords(text: str, keywords: list[str]) -> bool:
    """Return True if *keywords* is empty or any keyword alias matches *text*."""
    clean = [k.strip().lower() for k in keywords if k and k.strip()]
    if not clean:
        return True
    haystack = text.lower()
    for alias in clean:
        if alias in haystack:
            return True
        # Match multi-word alias if every meaningful token is present
        tokens = [t for t in re.split(r"[\s/,+-]+", alias) if len(t) >= 2]
        if len(tokens) > 1 and all(tok in haystack for tok in tokens):
            return True
    return False


def classify_location_eligibility(
    required_location: str | None,
    *,
    target_locations: list[str],
) -> tuple[EligibilityStatus, str | None]:
    """Classify candidate geographic eligibility honestly (eligible/ineligible/unknown).

    Remote alone does NOT imply Colombia/LATAM eligibility. Missing or generic
    location strings remain ``unknown`` for human review.
    """
    raw = (required_location or "").strip()
    if not raw or raw.lower() in {"remote", "anywhere?"}:
        return "unknown", "Geographic eligibility is unspecified — verify listing manually"

    lowered = raw.lower()

    if any(tok in lowered for tok in _WORLDWIDE_TOKENS):
        return "eligible", f"Worldwide remote ({raw}) — verify contractor/tax terms"

    clean_targets = [loc.strip().lower() for loc in target_locations if loc and loc.strip() and loc.strip().lower() != "remote"]
    wants_latam_or_colombia = not clean_targets or any(
        any(tok in target for tok in _LATAM_TOKENS) for target in clean_targets
    )

    # Direct match against any explicitly configured target location
    for target in clean_targets:
        if target in lowered:
            return "eligible", f"Matches configured location '{raw}'"

    if wants_latam_or_colombia and any(tok in lowered for tok in _LATAM_TOKENS):
        return "eligible", f"LATAM/Colombia eligible ({raw})"

    # If the listing specifies another region/country that excludes our targets
    if any(tok in lowered for tok in _RESTRICTED_OTHER_REGION_TOKENS):
        return "ineligible", f"Location restricted to '{raw}'"

    return "unknown", f"Geographic eligibility unclear ('{raw}') — verify listing manually"


def _dedupe_preserving_order(items: list[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for item in items:
        key = item.lower()
        if key not in seen:
            seen.add(key)
            out.append(item)
    return out
