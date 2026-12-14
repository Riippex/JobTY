"""Pure HTML parsing, form classification, and confirmation verification for Computrabajo.

Kept free of Playwright runtime dependencies so both live Playwright pages,
read-only HTTP discovery, and offline sanitized HTML fixtures execute the
exact same parsing and verification logic.
"""

from __future__ import annotations

import html as html_lib
import json
import re
import unicodedata
from dataclasses import dataclass, field
from html.parser import HTMLParser
from typing import Any, Literal
from urllib.parse import urljoin, urlsplit, urlunsplit

from app.plugins.base_board import JobListing, SourceHealthStatus
from app.services.discovery_planner import build_query_variants

_COUNTRY_TO_SUBDOMAIN: dict[str, str] = {
    "co": "co",
    "com.co": "co",
    "mx": "mx",
    "com.mx": "mx",
    "ar": "ar",
    "com.ar": "ar",
    "pe": "pe",
    "com.pe": "pe",
    "cl": "cl",
    "ec": "ec",
    "com.ec": "ec",
    "uy": "uy",
    "com.uy": "uy",
    "cr": "cr",
    "pa": "pa",
    "sv": "sv",
    "gt": "gt",
    "hn": "hn",
    "ni": "ni",
    "do": "do",
    "ve": "ve",
    "bo": "bo",
    "py": "py",
}

_CAPTCHA_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"recaptcha", re.I),
    re.compile(r"hcaptcha", re.I),
    re.compile(r"cf-turnstile|challenges\.cloudflare\.com", re.I),
    re.compile(r'id=["\']captcha["\']', re.I),
    re.compile(r"g-recaptcha", re.I),
    re.compile(r"verificaci[oó]n de seguridad", re.I),
)

_LOGIN_URL_MARKERS: tuple[str, ...] = (
    "/login",
    "/acceso",
    "/signin",
    "/candidato/login",
    "/ingresar",
)

_LOGIN_HTML_MARKERS: tuple[re.Pattern[str], ...] = (
    re.compile(r'id=["\']login-form["\']', re.I),
    re.compile(r'action=["\'][^"\']*(?:/login|/acceso|/ingresar)[^"\']*["\']', re.I),
    re.compile(r"inicia sesi[oó]n\s+para\s+postularte", re.I),
    re.compile(r"inicia sesi[oó]n\s+en\s+tu\s+cuenta", re.I),
)

_AUTHENTICATED_MARKERS: tuple[re.Pattern[str], ...] = (
    re.compile(r'data-testid=["\']candidate-menu["\']', re.I),
    re.compile(r'href=["\'][^"\']*/candidato/(?:mi-cuenta|mis-postulaciones|mi-cv)[^"\']*["\']', re.I),
    re.compile(r"cerrar sesi[oó]n", re.I),
    re.compile(r"mis postulaciones", re.I),
)

_EMPTY_RESULT_MARKERS: tuple[re.Pattern[str], ...] = (
    re.compile(r"parece que no hay ofertas", re.I),
    re.compile(r"no se encontraron ofertas", re.I),
    re.compile(r"no hay ofertas para el empleo", re.I),
    re.compile(r"\b0\s+ofertas\s+de\s+empleo\b", re.I),
    re.compile(r'class=["\'][^"\']*empty_results[^"\']*["\']', re.I),
)

_EMPLOYMENT_TYPE_MAP: dict[str, str] = {
    "FULL_TIME": "full-time",
    "PART_TIME": "part-time",
    "CONTRACTOR": "contract",
    "TEMPORARY": "temporary",
    "INTERN": "internship",
    "FREELANCE": "freelance",
}

_UNIT_TEXT_MAP: dict[str, str] = {
    "YEAR": "year",
    "ANNUAL": "year",
    "MONTH": "month",
    "MONTHLY": "month",
    "HOUR": "hour",
    "HOURLY": "hour",
    "WEEK": "week",
    "DAY": "day",
}

ApplyClassification = Literal[
    "supported",
    "already_applied",
    "manual_external_ats",
    "manual_unsupported_questions",
    "manual_vacancy_mismatch",
    "manual_no_form",
    "blocked_captcha",
    "blocked_auth_required",
]

SessionCheckState = Literal["authenticated", "expired", "challenge", "anonymous"]


@dataclass
class SearchPageParseResult:
    status: SourceHealthStatus
    urls: list[str] = field(default_factory=list)
    message: str | None = None


@dataclass
class FieldToFill:
    tag: str
    field_type: str
    name: str
    field_id: str
    label: str
    value: str


@dataclass
class ApplyPageClassification:
    kind: ApplyClassification
    message: str
    missing_fields: list[str] = field(default_factory=list)
    fields_to_fill: list[FieldToFill] = field(default_factory=list)
    form_selector: str | None = None
    submit_selector: str | None = None
    evidence: dict[str, Any] = field(default_factory=dict)


def resolve_computrabajo_base_url(country: str | None = None) -> str:
    """Resolve country code (legacy ``com.co`` or ``co``) to ``https://{cc}.computrabajo.com``."""
    raw = (country or "com.co").strip().lower()
    if raw.startswith("http://") or raw.startswith("https://"):
        parts = urlsplit(raw)
        host = (parts.hostname or "").lower()
        if host.startswith("www.computrabajo."):
            suffix = host.removeprefix("www.computrabajo.")
            cc = _COUNTRY_TO_SUBDOMAIN.get(suffix, "co")
            return f"https://{cc}.computrabajo.com"
        return f"{parts.scheme}://{host}" if host else "https://co.computrabajo.com"

    cleaned = raw.removeprefix("www.").removeprefix("computrabajo.")
    cc = _COUNTRY_TO_SUBDOMAIN.get(cleaned, "co")
    return f"https://{cc}.computrabajo.com"


def _slugify(value: str) -> str:
    normalized = unicodedata.normalize("NFKD", value).encode("ascii", "ignore").decode("ascii")
    slug = re.sub(r"[^a-z0-9]+", "-", normalized.lower()).strip("-")
    return slug


_NON_CITY_LOCATIONS: frozenset[str] = frozenset(
    {"remote", "remoto", "teletrabajo", "colombia", "latam", "worldwide"}
)


def _extract_city_locations(locations: list[str]) -> list[str]:
    seen: set[str] = set()
    cities: list[str] = []
    for loc in locations:
        slug = _slugify(loc)
        if slug and slug not in _NON_CITY_LOCATIONS and slug not in seen:
            seen.add(slug)
            cities.append(loc.strip())
    return cities


def build_search_url(
    base_url: str,
    keywords: list[str],
    locations: list[str],
    remote_only: bool,
) -> str:
    """Build a current Computrabajo search URL (``https://{cc}.computrabajo.com/trabajo-de-...``)."""
    base = base_url.rstrip("/")
    primary_kw = next((_slugify(k) for k in keywords if _slugify(k)), "")
    non_remote_locs = [_slugify(loc) for loc in _extract_city_locations(locations)]

    if primary_kw:
        path = f"/trabajo-de-{primary_kw}"
        if remote_only:
            path += "-teletrabajo"
        elif non_remote_locs:
            path += f"-en-{non_remote_locs[0]}"
        return f"{base}{path}"

    if remote_only:
        return f"{base}/empleos-de-teletrabajo"
    if non_remote_locs:
        return f"{base}/empleos-en-{non_remote_locs[0]}"
    return f"{base}/empleos"


def build_search_urls(
    base_url: str,
    keywords: list[str],
    locations: list[str],
    remote_only: bool,
    *,
    max_queries: int = 12,
) -> list[str]:
    """Build separate, deduplicated targeted Computrabajo search URLs per variant.

    Never concatenates multiple titles into one URL and never falls back to a
    broad general ``/empleos`` search when no usable keyword/role variant exists.
    """
    usable_keywords = [k.strip() for k in keywords if k and _slugify(k)]
    if not usable_keywords:
        return []

    effective_locations = [] if remote_only else _extract_city_locations(locations)
    variants = build_query_variants(
        usable_keywords,
        effective_locations,
        max_variants=max(max_queries * 2, len(usable_keywords)),
        allow_empty_keyword=False,
    )

    urls: list[str] = []
    seen_urls: set[str] = set()
    for variant in variants:
        if not _slugify(variant.keyword):
            continue
        loc_arg = [variant.location] if variant.location else []
        url = build_search_url(base_url, [variant.keyword], loc_arg, remote_only)
        if url not in seen_urls:
            seen_urls.add(url)
            urls.append(url)
            if len(urls) >= max_queries:
                break
    return urls


def strip_list_tracking_fragment(url: str) -> str:
    """Remove Computrabajo list-position ``#lc=...`` fragments while keeping stable vacancy paths."""
    parts = urlsplit(url.strip())
    frag = parts.fragment
    if frag and frag.lower().startswith("lc="):
        frag = ""
    return urlunsplit((parts.scheme, parts.netloc, parts.path, parts.query, frag))


def detect_captcha(html: str) -> bool:
    return any(pat.search(html) for pat in _CAPTCHA_PATTERNS)


def detect_session_state(html: str, current_url: str = "") -> SessionCheckState:
    """Classify authentication state from actual page DOM/URL, independent of file age."""
    if detect_captcha(html):
        return "challenge"

    url_lower = (current_url or "").lower()
    if any(marker in url_lower for marker in _LOGIN_URL_MARKERS):
        return "expired"

    if any(pat.search(html) for pat in _LOGIN_HTML_MARKERS):
        return "expired"

    if any(pat.search(html) for pat in _AUTHENTICATED_MARKERS):
        return "authenticated"

    return "anonymous"


def extract_result_urls(html: str, base_url: str) -> SearchPageParseResult:
    """Collect stable vacancy URLs from a search page BEFORE navigating to details.

    Explicitly distinguishes ``ok``, ``empty``, ``blocked``, ``auth_required``,
    and ``selector_changed`` so broken markup never looks like zero results.
    """
    if detect_captcha(html):
        return SearchPageParseResult(
            status="blocked",
            message="CAPTCHA or anti-bot challenge detected on Computrabajo search page",
        )

    if any(pat.search(html) for pat in _LOGIN_HTML_MARKERS):
        return SearchPageParseResult(
            status="auth_required",
            message="Computrabajo search page redirected to login wall",
        )

    urls: list[str] = []
    seen: set[str] = set()

    # Extract hrefs from offer cards / offer links without keeping any DOM handles
    for match in re.finditer(
        r'<a[^>]*href=["\']([^"\']*/ofertas-de-trabajo/[^"\']+)["\'][^>]*>',
        html,
        re.I,
    ):
        raw_href = html_lib.unescape(match.group(1)).strip()
        if not raw_href:
            continue
        abs_url = strip_list_tracking_fragment(urljoin(base_url.rstrip("/") + "/", raw_href))
        if abs_url not in seen:
            seen.add(abs_url)
            urls.append(abs_url)

    if urls:
        return SearchPageParseResult(status="ok", urls=urls)

    if any(pat.search(html) for pat in _EMPTY_RESULT_MARKERS):
        return SearchPageParseResult(
            status="empty",
            urls=[],
            message="Computrabajo reported zero matching offers",
        )

    return SearchPageParseResult(
        status="selector_changed",
        urls=[],
        message="Computrabajo search page had neither offer links nor an empty-results marker",
    )


def _strip_tags(raw: str) -> str:
    text = re.sub(r"<script[^>]*>.*?</script>", " ", raw, flags=re.I | re.S)
    text = re.sub(r"<style[^>]*>.*?</style>", " ", text, flags=re.I | re.S)
    text = re.sub(r"<[^>]+>", " ", text)
    return re.sub(r"\s+", " ", html_lib.unescape(text)).strip()


def _extract_job_posting_jsonld(html: str) -> dict[str, Any] | None:
    for match in re.finditer(
        r'<script[^>]*type=["\']application/ld\+json["\'][^>]*>(.*?)</script>',
        html,
        re.I | re.S,
    ):
        raw_json = match.group(1).strip()
        if not raw_json:
            continue
        try:
            payload = json.loads(raw_json)
        except Exception:
            continue
        candidates: list[Any] = []
        if isinstance(payload, dict):
            if isinstance(payload.get("@graph"), list):
                candidates.extend(payload["@graph"])
            candidates.append(payload)
        elif isinstance(payload, list):
            candidates.extend(payload)
        for item in candidates:
            if isinstance(item, dict) and item.get("@type") == "JobPosting":
                return item
    return None


def _parse_salary_from_jsonld(jp: dict[str, Any]) -> tuple[str | None, int | None, int | None, str | None, str | None]:
    base_salary = jp.get("baseSalary")
    if not isinstance(base_salary, dict):
        return None, None, None, None, None

    currency = str(base_salary.get("currency") or jp.get("salaryCurrency") or "").strip().upper() or None
    val_obj = base_salary.get("value")
    s_min: int | None = None
    s_max: int | None = None
    period: str | None = None

    if isinstance(val_obj, dict):
        raw_unit = str(val_obj.get("unitText") or "").strip().upper()
        period = _UNIT_TEXT_MAP.get(raw_unit)
        if val_obj.get("minValue") is not None:
            try:
                parsed_min = int(float(val_obj["minValue"]))
                if parsed_min > 0:
                    s_min = parsed_min
            except (TypeError, ValueError):
                pass
        if val_obj.get("maxValue") is not None:
            try:
                parsed_max = int(float(val_obj["maxValue"]))
                if parsed_max > 0:
                    s_max = parsed_max
            except (TypeError, ValueError):
                pass
        if val_obj.get("value") is not None:
            try:
                single = int(float(val_obj["value"]))
                if single > 0:
                    if s_min is None:
                        s_min = single
                    if s_max is None:
                        s_max = single
            except (TypeError, ValueError):
                pass
    elif isinstance(val_obj, (int, float)) and val_obj > 0:
        s_min = int(val_obj)
        s_max = int(val_obj)

    if s_min is None and s_max is None:
        return None, None, None, currency, period

    if s_min is not None and s_max is not None and s_min != s_max:
        text = f"{s_min:,} - {s_max:,}"
    else:
        amount = s_min if s_min is not None else s_max
        text = f"{amount:,}" if amount is not None else ""
    if currency:
        text = f"{text} {currency}".strip()
    if period:
        text = f"{text}/{period}".strip()
    return text or None, s_min, s_max, currency, period


def parse_detail_html(html: str, url: str) -> JobListing | None:
    """Extract a complete ``JobListing`` from a Computrabajo detail page (JSON-LD + DOM fallback)."""
    clean_url = strip_list_tracking_fragment(url)
    jp = _extract_job_posting_jsonld(html)

    title = ""
    company = ""
    location = ""
    description = ""
    salary_text: str | None = None
    salary_min: int | None = None
    salary_max: int | None = None
    salary_currency: str | None = None
    salary_period: str | None = None
    remote: bool | None = None
    job_type: str | None = None
    published_at: str | None = None
    source_job_id: str | None = None
    direct_apply = False

    if jp is not None:
        title = _strip_tags(str(jp.get("title") or ""))
        org = jp.get("hiringOrganization")
        if isinstance(org, dict):
            company = _strip_tags(str(org.get("name") or ""))
        description = _strip_tags(str(jp.get("description") or ""))
        loc = jp.get("jobLocation")
        if isinstance(loc, list) and loc:
            loc = loc[0]
        if isinstance(loc, dict):
            addr = loc.get("address")
            if isinstance(addr, dict):
                loc_parts = [
                    str(addr.get(k) or "").strip()
                    for k in ("addressRegion", "addressLocality", "addressCountry")
                    if str(addr.get(k) or "").strip()
                ]
                # Deduplicate while preserving order
                location = ", ".join(dict.fromkeys(loc_parts))
        salary_text, salary_min, salary_max, salary_currency, salary_period = _parse_salary_from_jsonld(jp)
        emp_type = str(jp.get("employmentType") or "").strip().upper()
        job_type = _EMPLOYMENT_TYPE_MAP.get(emp_type)
        if str(jp.get("jobLocationType") or "").strip().upper() == "TELECOMMUTE":
            remote = True
        published_at = str(jp.get("datePosted") or "").strip() or None
        ident = jp.get("identifier")
        if isinstance(ident, dict) and ident.get("value"):
            source_job_id = str(ident["value"])
        elif isinstance(ident, str) and ident.strip():
            source_job_id = ident.strip()
        direct_apply = bool(jp.get("directApply"))

    # DOM fallbacks if JSON-LD omitted any field
    if not title:
        m = re.search(r"<h1[^>]*>(.*?)</h1>", html, re.I | re.S)
        if m:
            title = _strip_tags(m.group(1))
    if not company:
        m = re.search(r'<p[^>]*class=["\'][^"\']*fs16[^"\']*fc_base[^"\']*["\'][^>]*>(.*?)</p>', html, re.I | re.S)
        if m:
            company = _strip_tags(m.group(1))
    if not location:
        m = re.search(r'data-testid=["\']job-location["\'][^>]*>(.*?)</', html, re.I | re.S)
        if m:
            location = _strip_tags(m.group(1))
    if not description:
        m = re.search(r'id=["\']description_offer["\'][^>]*>(.*?)</div>', html, re.I | re.S)
        if m:
            description = _strip_tags(m.group(1))

    if remote is None:
        blob = f"{title} {location} {description}".lower()
        if any(tok in blob for tok in ("teletrabajo", "100% remoto", "remoto", "remote")):
            remote = True
        elif "presencial" in blob:
            remote = False

    if not title:
        return None

    return JobListing(
        url=clean_url,
        title=title,
        company=company or "Unknown company",
        location=location or "Colombia",
        description=description,
        salary=salary_text,
        easy_apply=direct_apply,
        source="computrabajo",
        source_job_id=source_job_id,
        remote=remote,
        job_type=job_type,
        published_at=published_at,
        attribution="Computrabajo",
        extra={
            "salary_min": salary_min,
            "salary_max": salary_max,
            "salary_currency": salary_currency,
            "salary_period": salary_period,
            "direct_apply": direct_apply,
        },
    )


_HIDDEN_TAGS: frozenset[str] = frozenset({"template", "script", "style", "noscript"})
_HIDDEN_CLASSES: frozenset[str] = frozenset(
    {"hide", "hidden", "d-none", "is-hidden", "invisible", "sr-only", "visually-hidden"}
)
_HIDDEN_STYLE_RE = re.compile(
    r"(?:display\s*:\s*none|visibility\s*:\s*hidden|opacity\s*:\s*0(?:\.0+)?(?:\s*;|\s*$))",
    re.I,
)
_EXPLICIT_VISIBLE_STYLE_RE = re.compile(
    r"(?:display\s*:\s*(?:block|flex|inline|inline-block|grid|table)|visibility\s*:\s*visible)",
    re.I,
)
_VOID_TAGS: frozenset[str] = frozenset(
    {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "param", "source", "track", "wbr"}
)
_OFFER_ID_ACTION_RE = re.compile(
    r"/(?:postulacion-confirmada|aplicar|enviar)/([A-Za-z0-9]{6,64})(?:[/?#]|$)",
    re.I,
)
_OFFER_ID_DETAIL_RE = re.compile(
    r"/ofertas-de-trabajo/(?:[^/?#]+-)?([A-Za-z0-9]{6,64})(?:[/?#]|$)",
    re.I,
)
_CSS_RULE_RE = re.compile(r"([^{}]+)\{([^{}]*)\}", re.S)


def extract_offer_id(url: str | None) -> str | None:
    """Extract the stable Computrabajo vacancy ID token from a listing/apply/confirmation URL."""
    if not url:
        return None
    clean = strip_list_tracking_fragment(url)
    path = urlsplit(clean).path.rstrip("/")
    match = _OFFER_ID_ACTION_RE.search(path)
    if match is None:
        # Restrict to the final path segment so intermediate segments never match
        last_seg = path.rsplit("/", 1)[-1]
        if "/ofertas-de-trabajo/" in path.lower() and last_seg:
            match = _OFFER_ID_DETAIL_RE.search(f"/ofertas-de-trabajo/{last_seg}")
    if not match:
        return None
    token = match.group(1).strip()
    if not token or token.lower() in ("aplicar", "enviar", "ofertas", "trabajo", "postulacion", "confirmada"):
        return None
    return token


def _extract_css_hidden_selectors(html: str) -> list[str]:
    """Extract simple CSS selectors hidden by ``<style>`` rules (display:none / visibility:hidden)."""
    hidden_selectors: list[str] = []
    for style_match in re.finditer(r"<style[^>]*>(.*?)</style>", html, re.I | re.S):
        css = re.sub(r"/\*.*?\*/", "", style_match.group(1), flags=re.S)
        for rule_match in _CSS_RULE_RE.finditer(css):
            raw_selectors, declarations = rule_match.group(1), rule_match.group(2)
            if not _HIDDEN_STYLE_RE.search(declarations):
                continue
            for sel in raw_selectors.split(","):
                cleaned = sel.strip()
                if cleaned and not cleaned.startswith("@"):
                    parts = cleaned.split()
                    if parts:
                        hidden_selectors.append(parts[-1].strip().lower())
    return hidden_selectors


def _simple_selector_matches(
    selector: str,
    tag: str,
    attr_map: dict[str, str | None],
) -> bool:
    """Match a simple CSS selector (tag, #id, .class, [attr], [attr=val], or combinations)."""
    sel = selector.strip().lower()
    if not sel or any(ch in sel for ch in (":", ">", "+", "~", "*")):
        return False

    for attr_m in re.finditer(r"\[([a-z0-9_-]+)(?:\s*=\s*['\"]?([^'\"\]]+)['\"]?)?\]", sel):
        attr_name = attr_m.group(1)
        attr_val = attr_m.group(2)
        if attr_name not in attr_map:
            return False
        if attr_val is not None and (attr_map.get(attr_name) or "").strip().lower() != attr_val.strip().lower():
            return False
    without_attrs = re.sub(r"\[[^\]]+\]", "", sel)

    elem_id = (attr_map.get("id") or "").strip().lower()
    for id_m in re.finditer(r"#([a-z0-9_-]+)", without_attrs):
        if elem_id != id_m.group(1):
            return False
    without_ids = re.sub(r"#[a-z0-9_-]+", "", without_attrs)

    elem_classes = {c.strip().lower() for c in (attr_map.get("class") or "").split() if c.strip()}
    for cls_m in re.finditer(r"\.([a-z0-9_-]+)", without_ids):
        if cls_m.group(1) not in elem_classes:
            return False
    tag_part = re.sub(r"\.[a-z0-9_-]+", "", without_ids).strip()

    if tag_part and tag_part != tag:
        return False
    return bool(tag_part or "#" in sel or "." in sel or "[" in sel)


def _attrs_mark_hidden(
    tag: str,
    attr_map: dict[str, str | None],
    css_hidden_selectors: list[str] | None = None,
) -> bool:
    if tag in _HIDDEN_TAGS:
        return True
    if "hidden" in attr_map:
        return True
    if (attr_map.get("aria-hidden") or "").strip().lower() == "true":
        return True
    style = attr_map.get("style") or ""
    if style and _HIDDEN_STYLE_RE.search(style):
        return True
    classes = {c.strip().lower() for c in (attr_map.get("class") or "").split() if c.strip()}
    if classes & _HIDDEN_CLASSES:
        return True
    if css_hidden_selectors and not (style and _EXPLICIT_VISIBLE_STYLE_RE.search(style)):
        for sel in css_hidden_selectors:
            if _simple_selector_matches(sel, tag, attr_map):
                return True
    return False


class _VisibleConfirmationInspector(HTMLParser):
    """Extract only visible confirmation signals, text, and confirmation-scoped vacancy IDs."""

    def __init__(self, css_hidden_selectors: list[str] | None = None) -> None:
        super().__init__()
        self._css_hidden = css_hidden_selectors or []
        self._stack: list[tuple[str, bool, bool]] = []  # (tag, is_hidden, is_confirmation_scope)
        self.visible_text_chunks: list[str] = []
        self.confirmation_text_chunks: list[str] = []
        self.has_visible_confirmation_testid = False
        self.has_visible_postulated_tag = False
        self.confirmation_offer_ids: set[str] = set()
        self._in_postulated_tag = False
        self._postulated_text: list[str] = []

    def _is_hidden(self) -> bool:
        return any(hidden for _, hidden, _ in self._stack)

    def _in_confirmation_scope(self) -> bool:
        return any(in_conf for _, _, in_conf in self._stack)

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        attr_map = {k.lower(): v for k, v in attrs}
        node_hidden = _attrs_mark_hidden(t, attr_map, self._css_hidden)
        effectively_hidden = self._is_hidden() or node_hidden

        testid = (attr_map.get("data-testid") or "").strip().lower()
        classes = {c.strip().lower() for c in (attr_map.get("class") or "").split() if c.strip()}
        starts_conf_scope = (
            not effectively_hidden
            and (
                testid == "apply-confirmation"
                or "apply-confirmation" in classes
                or "postulated" in classes
                or "applied-offer-tag" in attr_map
            )
        )
        in_conf = (not effectively_hidden) and (self._in_confirmation_scope() or starts_conf_scope)

        if t not in _VOID_TAGS:
            self._stack.append((t, effectively_hidden, in_conf))

        if not effectively_hidden:
            if testid == "apply-confirmation":
                self.has_visible_confirmation_testid = True
            if "postulated" in classes or "applied-offer-tag" in attr_map:
                self._in_postulated_tag = True
                self._postulated_text = []
            # Only collect vacancy IDs bound directly to the confirmation element/subtree
            # (NEVER from unrelated sidebar recommendation cards)
            if in_conf:
                for id_attr in ("data-offer-id", "data-job-id", "data-vacancy-id", "data-id"):
                    val = (attr_map.get(id_attr) or "").strip()
                    if val:
                        self.confirmation_offer_ids.add(val)
                href = (attr_map.get("href") or "").strip()
                if href:
                    href_oid = extract_offer_id(href)
                    if href_oid:
                        self.confirmation_offer_ids.add(href_oid)

    def handle_data(self, data: str) -> None:
        if self._is_hidden():
            return
        self.visible_text_chunks.append(data)
        if self._in_confirmation_scope():
            self.confirmation_text_chunks.append(data)
        if self._in_postulated_tag:
            self._postulated_text.append(data)

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if self._in_postulated_tag and t in ("span", "div", "p", "a"):
            joined = re.sub(r"\s+", " ", "".join(self._postulated_text)).strip().lower()
            if "postulado" in joined:
                self.has_visible_postulated_tag = True
            self._in_postulated_tag = False
            self._postulated_text = []
        for idx in range(len(self._stack) - 1, -1, -1):
            if self._stack[idx][0] == t:
                del self._stack[idx:]
                break

    @property
    def visible_text(self) -> str:
        return re.sub(r"\s+", " ", "".join(self.visible_text_chunks)).strip()

    @property
    def confirmation_text(self) -> str:
        return re.sub(r"\s+", " ", "".join(self.confirmation_text_chunks)).strip()


_SUPPORTED_FILL_INPUT_TYPES: frozenset[str] = frozenset(
    {"text", "tel", "email", "number", "url", "search"}
)

_NON_APPLY_FORM_HINTS: tuple[str, ...] = (
    "search",
    "buscar",
    "buscador",
    "login",
    "acceso",
    "signin",
    "newsletter",
    "alert",
    "aviso",
    "filter",
    "filtro",
)
_APPLY_FORM_HINTS: tuple[str, ...] = (
    "apply",
    "aplicar",
    "postul",
    "enviar",
    "candidat",
    "cv",
    "resume",
)


class _FormFieldInspector(HTMLParser):
    """Inspect every visible ``<form>`` separately so fields/buttons stay bound to the apply form."""

    def __init__(self, css_hidden_selectors: list[str] | None = None) -> None:
        super().__init__()
        self._css_hidden = css_hidden_selectors or []
        self._stack: list[tuple[str, bool]] = []
        self.forms: list[dict[str, Any]] = []
        self._current_form: dict[str, Any] | None = None
        self._current_label_for: str | None = None
        self._current_label_chunks: list[str] = []
        self._current_button: dict[str, str] | None = None
        self._button_text_chunks: list[str] = []
        self._current_select: dict[str, Any] | None = None
        self._current_option_value: str | None = None
        self._current_option_chunks: list[str] = []

    def _is_hidden(self) -> bool:
        return any(hidden for _, hidden in self._stack)

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        attr_map = {k.lower(): (v or "") for k, v in attrs}
        raw_attr_map = {k.lower(): v for k, v in attrs}
        effectively_hidden = self._is_hidden() or _attrs_mark_hidden(t, raw_attr_map, self._css_hidden)
        if t not in _VOID_TAGS:
            self._stack.append((t, effectively_hidden))
        if effectively_hidden:
            return

        if t == "form":
            form_offer_ids: set[str] = set()
            for id_attr in ("data-offer-id", "data-job-id", "data-vacancy-id"):
                val = attr_map.get(id_attr, "").strip()
                if val:
                    form_offer_ids.add(val)
            act_oid = extract_offer_id(attr_map.get("action", "").strip())
            if act_oid:
                form_offer_ids.add(act_oid)
            form_entry: dict[str, Any] = {
                "index": len(self.forms),
                "id": attr_map.get("id", "").strip(),
                "name": attr_map.get("name", "").strip(),
                "action": attr_map.get("action", "").strip(),
                "method": attr_map.get("method", "get").strip().lower(),
                "classes": attr_map.get("class", "").strip(),
                "testid": attr_map.get("data-testid", "").strip(),
                "has_file_input": False,
                "offer_ids": form_offer_ids,
                "fields": [],
                "labels": {},
                "submit_buttons": [],
            }
            self.forms.append(form_entry)
            self._current_form = form_entry
            return

        if self._current_form is None:
            return

        if t == "label":
            self._current_label_for = attr_map.get("for") or None
            self._current_label_chunks = []
        elif t == "button":
            btype = attr_map.get("type", "submit").strip().lower() or "submit"
            self._current_button = {
                "tag": "button",
                "type": btype,
                "name": attr_map.get("name", "").strip(),
                "id": attr_map.get("id", "").strip(),
                "testid": attr_map.get("data-testid", "").strip(),
                "text": "",
            }
            self._button_text_chunks = []
        elif t == "input":
            itype = attr_map.get("type", "text").lower()
            if itype == "hidden":
                hname = attr_map.get("name", "").strip().lower()
                hval = attr_map.get("value", "").strip()
                if hval and any(tok in hname for tok in ("offer", "oferta", "job", "vacan")):
                    self._current_form["offer_ids"].add(hval)
            elif itype == "file":
                self._current_form["has_file_input"] = True
            elif itype == "submit":
                self._current_form["submit_buttons"].append(
                    {
                        "tag": "input",
                        "type": "submit",
                        "name": attr_map.get("name", "").strip(),
                        "id": attr_map.get("id", "").strip(),
                        "testid": attr_map.get("data-testid", "").strip(),
                        "text": attr_map.get("value", "").strip(),
                    }
                )
            elif itype not in ("button", "reset", "image"):
                required = (
                    "required" in raw_attr_map
                    or attr_map.get("aria-required", "").lower() == "true"
                )
                self._current_form["fields"].append(
                    {
                        "tag": "input",
                        "type": itype,
                        "name": attr_map.get("name", ""),
                        "id": attr_map.get("id", ""),
                        "placeholder": attr_map.get("placeholder", ""),
                        "required": required,
                        "options": [],
                    }
                )
        elif t == "textarea":
            required = (
                "required" in raw_attr_map
                or attr_map.get("aria-required", "").lower() == "true"
            )
            self._current_form["fields"].append(
                {
                    "tag": "textarea",
                    "type": "textarea",
                    "name": attr_map.get("name", ""),
                    "id": attr_map.get("id", ""),
                    "placeholder": attr_map.get("placeholder", ""),
                    "required": required,
                    "options": [],
                }
            )
        elif t == "select":
            required = (
                "required" in raw_attr_map
                or attr_map.get("aria-required", "").lower() == "true"
            )
            sel_entry: dict[str, Any] = {
                "tag": "select",
                "type": "select",
                "name": attr_map.get("name", ""),
                "id": attr_map.get("id", ""),
                "placeholder": attr_map.get("placeholder", ""),
                "required": required,
                "options": [],
            }
            self._current_form["fields"].append(sel_entry)
            self._current_select = sel_entry
        elif t == "option" and self._current_select is not None:
            self._current_option_value = attr_map.get("value", "")
            self._current_option_chunks = []

    def handle_data(self, data: str) -> None:
        if self._is_hidden() or self._current_form is None:
            return
        if self._current_label_for is not None:
            self._current_label_chunks.append(data)
        if self._current_button is not None:
            self._button_text_chunks.append(data)
        if self._current_option_value is not None:
            self._current_option_chunks.append(data)

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if self._current_form is not None:
            if t == "label" and self._current_label_for is not None:
                label_text = re.sub(r"\s+", " ", "".join(self._current_label_chunks)).strip()
                if label_text:
                    self._current_form["labels"][self._current_label_for] = label_text
                self._current_label_for = None
                self._current_label_chunks = []
            elif t == "button" and self._current_button is not None:
                btn_text = re.sub(r"\s+", " ", "".join(self._button_text_chunks)).strip()
                self._current_button["text"] = btn_text
                btype = self._current_button["type"]
                if btype == "submit" or any(
                    tok in btn_text.lower() for tok in ("enviar", "postular", "aplicar", "confirmar")
                ):
                    self._current_form["submit_buttons"].append(self._current_button)
                self._current_button = None
                self._button_text_chunks = []
            elif t == "option" and self._current_select is not None and self._current_option_value is not None:
                opt_text = re.sub(r"\s+", " ", "".join(self._current_option_chunks)).strip()
                self._current_select["options"].append((self._current_option_value, opt_text))
                self._current_option_value = None
                self._current_option_chunks = []
            elif t == "select":
                self._current_select = None
            elif t == "form":
                self._current_form = None

        for idx in range(len(self._stack) - 1, -1, -1):
            if self._stack[idx][0] == t:
                del self._stack[idx:]
                break


def _build_form_selector(form: dict[str, Any]) -> str:
    fid = form.get("id") or ""
    if fid:
        return f"form#{fid}"
    testid = form.get("testid") or ""
    if testid:
        escaped = testid.replace("'", "\\'")
        return f"form[data-testid='{escaped}']"
    fname = form.get("name") or ""
    if fname:
        escaped = fname.replace("'", "\\'")
        return f"form[name='{escaped}']"
    action = form.get("action") or ""
    if action:
        escaped = action.replace("'", "\\'")
        return f"form[action='{escaped}']"
    return f"form:nth-of-type({int(form.get('index', 0)) + 1})"


def _build_submit_selector(button: dict[str, str]) -> str:
    tag = button.get("tag") or "button"
    bid = button.get("id") or ""
    if bid:
        return f"{tag}#{bid}"
    testid = button.get("testid") or ""
    if testid:
        escaped = testid.replace("'", "\\'")
        return f"{tag}[data-testid='{escaped}']"
    bname = button.get("name") or ""
    if bname:
        escaped = bname.replace("'", "\\'")
        return f"{tag}[name='{escaped}']"
    return "button[type='submit'], input[type='submit']"


def _select_application_form(forms: list[dict[str, Any]]) -> tuple[dict[str, Any], dict[str, str]] | None:
    """Select the genuine application ``<form>`` and its submit button, ignoring header/search forms."""
    best: tuple[int, dict[str, Any], dict[str, str]] | None = None

    for form in forms:
        submit_buttons: list[dict[str, str]] = list(form.get("submit_buttons") or [])
        if not submit_buttons:
            continue

        meta_blob = " ".join(
            [
                str(form.get("id") or ""),
                str(form.get("name") or ""),
                str(form.get("action") or ""),
                str(form.get("classes") or ""),
                str(form.get("testid") or ""),
            ]
        ).lower()
        btn_texts = " ".join(str(b.get("text") or "").lower() for b in submit_buttons)

        is_non_apply = any(hint in meta_blob for hint in _NON_APPLY_FORM_HINTS) or (
            any(tok in btn_texts for tok in ("buscar", "search", "ingresar", "iniciar sesión"))
            and not any(tok in btn_texts for tok in ("enviar", "postular", "aplicar", "confirmar"))
        )
        if is_non_apply:
            continue

        score = 0
        if any(hint in meta_blob for hint in _APPLY_FORM_HINTS):
            score += 5
        if form.get("has_file_input"):
            score += 4
        if form.get("method") == "post":
            score += 3
        if any(tok in btn_texts for tok in ("enviar", "postular", "aplicar", "confirmar")):
            score += 4

        if score < 3:
            continue

        chosen_btn = next(
            (
                b
                for b in submit_buttons
                if any(tok in str(b.get("text") or "").lower() for tok in ("enviar", "postular", "aplicar", "confirmar"))
            ),
            submit_buttons[0],
        )
        if best is None or score > best[0]:
            best = (score, form, chosen_btn)

    if best is None:
        return None
    return best[1], best[2]


def _field_label(form: dict[str, Any], field_info: dict[str, Any]) -> str:
    labels: dict[str, str] = form.get("labels") or {}
    fid = str(field_info.get("id", ""))
    if fid and fid in labels:
        return labels[fid]
    return str(
        field_info.get("name")
        or field_info.get("placeholder")
        or fid
        or field_info["tag"]
    )


def _lookup_field_answer(
    fld: dict[str, Any],
    answers_ci: dict[str, str],
    profile_ci: dict[str, str],
) -> str | None:
    name_l = str(fld.get("name") or "").strip().lower()
    id_l = str(fld.get("id") or "").strip().lower()
    ftype = str(fld.get("type") or "").strip().lower()

    for key in (name_l, id_l):
        if key and key in answers_ci:
            return answers_ci[key]
    if ftype == "tel":
        for tel_key in ("phone", "telefono", "tel"):
            if tel_key in answers_ci:
                return answers_ci[tel_key]
            if tel_key in profile_ci:
                return profile_ci[tel_key]
    for key in (name_l, id_l):
        if key and key in profile_ci:
            return profile_ci[key]
    return None


def classify_apply_page(
    html: str,
    current_url: str,
    *,
    answers: dict[str, Any] | None = None,
    profile_data: dict[str, Any] | None = None,
    expected_url: str | None = None,
    expected_offer_id: str | None = None,
    expected_title: str | None = None,
    expected_company: str | None = None,
) -> ApplyPageClassification:
    """Classify the page reached after clicking Apply on Computrabajo.

    Guarantees that CAPTCHA, session expiry, external ATS redirects, and
    unsupported required screening questions NEVER get blindly submitted, and
    binds all ``fields_to_fill`` and the submit button strictly to the
    application ``<form>`` (never a header search form).
    """
    if detect_captcha(html):
        return ApplyPageClassification(
            kind="blocked_captcha",
            message="CAPTCHA or anti-bot challenge blocked application flow",
            evidence={"url": current_url, "blocked_reason": "captcha"},
        )

    session_state = detect_session_state(html, current_url)
    if session_state == "expired":
        return ApplyPageClassification(
            kind="blocked_auth_required",
            message="Computrabajo session expired or login is required before applying",
            evidence={"url": current_url, "auth_required": True, "session_state": "expired"},
        )

    host = (urlsplit(current_url).hostname or "").lower()
    if host and "computrabajo" not in host:
        return ApplyPageClassification(
            kind="manual_external_ats",
            message=f"Listing redirects to external ATS ({host}) — complete manually",
            evidence={"url": current_url, "external_host": host},
        )

    verified_already, signal = verify_submission_confirmation(
        html,
        current_url,
        expected_url=expected_url,
        expected_offer_id=expected_offer_id,
        expected_title=expected_title,
        expected_company=expected_company,
    )
    if verified_already:
        return ApplyPageClassification(
            kind="already_applied",
            message="Computrabajo shows verified application confirmation",
            evidence={"url": current_url, "confirmation_signal": signal},
        )

    css_hidden = _extract_css_hidden_selectors(html)
    inspector = _FormFieldInspector(css_hidden)
    inspector.feed(html)
    selected = _select_application_form(inspector.forms)
    if selected is None:
        return ApplyPageClassification(
            kind="manual_no_form",
            message="No supported on-site quick-apply submit form detected — complete manually",
            evidence={"url": current_url, "forms_found": len(inspector.forms)},
        )

    apply_form, submit_button = selected
    form_selector = _build_form_selector(apply_form)
    submit_selector = _build_submit_selector(submit_button)

    # Require POSITIVE target vacancy identity binding BEFORE filling or submitting the form
    target_id = (expected_offer_id or extract_offer_id(expected_url) or "").strip().lower()
    exp_path = (
        urlsplit(strip_list_tracking_fragment(expected_url)).path.rstrip("/").lower()
        if expected_url
        else ""
    )
    cur_path = (
        urlsplit(strip_list_tracking_fragment(current_url)).path.rstrip("/").lower()
        if current_url
        else ""
    )
    same_vacancy_path = bool(exp_path and cur_path and exp_path == cur_path)

    if target_id:
        observed_form_ids: set[str] = {
            oid.strip().lower()
            for oid in (apply_form.get("offer_ids") or set())
            if str(oid).strip()
        }
        url_offer_id = (extract_offer_id(current_url) or "").strip().lower()
        if url_offer_id:
            observed_form_ids.add(url_offer_id)

        if any(oid != target_id for oid in observed_form_ids):
            return ApplyPageClassification(
                kind="manual_vacancy_mismatch",
                message=(
                    f"Apply form belongs to a different vacancy ({', '.join(sorted(observed_form_ids))}) "
                    f"than target '{target_id}' — submission aborted"
                ),
                form_selector=form_selector,
                submit_selector=submit_selector,
                evidence={
                    "url": current_url,
                    "expected_offer_id": target_id,
                    "observed_offer_ids": sorted(observed_form_ids),
                },
            )
        if target_id not in observed_form_ids and not same_vacancy_path:
            return ApplyPageClassification(
                kind="manual_vacancy_mismatch",
                message=(
                    f"Apply form has no verifiable vacancy ID linking it to target '{target_id}' "
                    "— submission aborted"
                ),
                form_selector=form_selector,
                submit_selector=submit_selector,
                evidence={
                    "url": current_url,
                    "expected_offer_id": target_id,
                    "observed_offer_ids": sorted(observed_form_ids),
                },
            )
    elif expected_url and not same_vacancy_path:
        action_path = (
            urlsplit(strip_list_tracking_fragment(str(apply_form.get("action") or ""))).path.rstrip("/").lower()
        )
        if not action_path or action_path != exp_path:
            return ApplyPageClassification(
                kind="manual_vacancy_mismatch",
                message="Apply form URL/action cannot be positively bound to target vacancy — submission aborted",
                form_selector=form_selector,
                submit_selector=submit_selector,
                evidence={"url": current_url, "expected_url": expected_url},
            )

    answers_ci = {
        str(k).strip().lower(): str(v).strip()
        for k, v in (answers or {}).items()
        if v is not None and str(v).strip()
    }
    profile_ci = {
        str(k).strip().lower(): str(v).strip()
        for k, v in (profile_data or {}).items()
        if isinstance(v, (str, int, float)) and str(v).strip()
    }

    missing: list[str] = []
    fields_to_fill: list[FieldToFill] = []
    form_fields: list[dict[str, Any]] = list(apply_form.get("fields") or [])

    for fld in form_fields:
        tag = str(fld["tag"])
        ftype = str(fld["type"])
        required = bool(fld["required"])
        label = _field_label(apply_form, fld)
        val = _lookup_field_answer(fld, answers_ci, profile_ci)

        if val is None:
            if required:
                missing.append(label)
            continue

        if tag == "input" and ftype not in _SUPPORTED_FILL_INPUT_TYPES:
            if required:
                missing.append(f"{label} (unsupported input type '{ftype}')")
            continue

        resolved_val = val
        if tag == "select":
            options: list[tuple[str, str]] = list(fld.get("options") or [])
            non_empty_opts = [(ov, ot) for ov, ot in options if ov.strip() or ot.strip()]
            if non_empty_opts:
                matched_opt = next(
                    (
                        ov
                        for ov, ot in non_empty_opts
                        if ov.strip().lower() == val.lower() or ot.strip().lower() == val.lower()
                    ),
                    None,
                )
                if matched_opt is None:
                    if required:
                        missing.append(f"{label} (answer '{val}' does not match available options)")
                    continue
                resolved_val = matched_opt

        fields_to_fill.append(
            FieldToFill(
                tag=tag,
                field_type=ftype,
                name=str(fld.get("name") or ""),
                field_id=str(fld.get("id") or ""),
                label=label,
                value=resolved_val,
            )
        )

    if missing:
        return ApplyPageClassification(
            kind="manual_unsupported_questions",
            message=(
                "Application form has required screening questions not covered by approved answers: "
                + "; ".join(missing)
            ),
            missing_fields=missing,
            form_selector=form_selector,
            submit_selector=submit_selector,
            evidence={"url": current_url, "missing_required_fields": missing},
        )

    required_count = sum(1 for f in form_fields if f.get("required"))
    return ApplyPageClassification(
        kind="supported",
        message="Supported Computrabajo on-site quick-apply form verified",
        fields_to_fill=fields_to_fill,
        form_selector=form_selector,
        submit_selector=submit_selector,
        evidence={
            "url": current_url,
            "form_selector": form_selector,
            "submit_selector": submit_selector,
            "has_file_input": bool(apply_form.get("has_file_input")),
            "required_fields_count": required_count,
            "fields_to_fill_count": len(fields_to_fill),
        },
    )


_VISIBLE_TEXT_CONFIRMATION_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("postulacion_enviada", re.compile(r"postulaci[oó]n\s+(?:ha\s+sido\s+)?enviada", re.I)),
    ("te_has_postulado", re.compile(r"te\s+has\s+postulado", re.I)),
    ("aplicacion_enviada", re.compile(r"aplicaci[oó]n\s+(?:ha\s+sido\s+)?enviada", re.I)),
    ("ya_estas_postulado", re.compile(r"ya\s+est[aá]s\s+postulado", re.I)),
)


def verify_submission_confirmation(
    html: str,
    current_url: str = "",
    *,
    expected_url: str | None = None,
    expected_offer_id: str | None = None,
    expected_title: str | None = None,
    expected_company: str | None = None,
) -> tuple[bool, str | None]:
    """Verify explicit VISIBLE post-submit confirmation positively bound to the target vacancy.

    Requires strict vacancy-ID or exact target-URL binding inside the confirmation
    URL or confirmation DOM subtree itself — NEVER matches free-text title/company
    or unrelated recommendation cards elsewhere on the page.
    """
    if detect_captcha(html):
        return False, None
    if detect_session_state(html, current_url) == "expired":
        return False, None

    css_hidden = _extract_css_hidden_selectors(html)
    inspector = _VisibleConfirmationInspector(css_hidden)
    inspector.feed(html)

    signal: str | None = None
    visible_text = inspector.visible_text
    if inspector.has_visible_confirmation_testid:
        signal = "apply_confirmation_testid"
    else:
        for signal_name, pattern in _VISIBLE_TEXT_CONFIRMATION_PATTERNS:
            if pattern.search(visible_text):
                signal = signal_name
                break
        if signal is None and inspector.has_visible_postulated_tag:
            signal = "visible_postulated_tag"
        if signal is None:
            url_lower = (current_url or "").lower()
            if any(tok in url_lower for tok in ("postulacion-confirmada", "aplicacion-enviada", "applied=true")):
                signal = "confirmation_url"

    if signal is None:
        return False, None

    has_target_context = any(
        (expected_url, expected_offer_id, expected_title, expected_company)
    )
    if not has_target_context:
        return True, signal

    target_id = (expected_offer_id or extract_offer_id(expected_url) or "").strip().lower()
    observed_url_id = (extract_offer_id(current_url) or "").strip().lower()
    confirmation_dom_ids = {
        oid.strip().lower() for oid in inspector.confirmation_offer_ids if oid.strip()
    }
    conf_text_lower = inspector.confirmation_text.lower()

    if target_id:
        if observed_url_id and observed_url_id != target_id:
            return False, None
        if confirmation_dom_ids and any(oid != target_id for oid in confirmation_dom_ids):
            return False, None

        if (
            observed_url_id == target_id
            or target_id in confirmation_dom_ids
            or (conf_text_lower and target_id in conf_text_lower)
        ):
            return True, signal

    if expected_url and current_url:
        exp_path = urlsplit(strip_list_tracking_fragment(expected_url)).path.rstrip("/").lower()
        cur_path = urlsplit(strip_list_tracking_fragment(current_url)).path.rstrip("/").lower()
        if exp_path and exp_path == cur_path:
            return True, signal

    return False, None
