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


def build_search_url(
    base_url: str,
    keywords: list[str],
    locations: list[str],
    remote_only: bool,
) -> str:
    """Build a current Computrabajo search URL (``https://{cc}.computrabajo.com/trabajo-de-...``)."""
    base = base_url.rstrip("/")
    primary_kw = next((_slugify(k) for k in keywords if _slugify(k)), "")
    non_remote_locs = [
        _slugify(loc)
        for loc in locations
        if _slugify(loc) and _slugify(loc) not in ("remote", "remoto", "teletrabajo", "colombia", "latam", "worldwide")
    ]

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
    r"(?:display\s*:\s*none|visibility\s*:\s*hidden)",
    re.I,
)
_VOID_TAGS: frozenset[str] = frozenset(
    {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "param", "source", "track", "wbr"}
)


def _attrs_mark_hidden(tag: str, attr_map: dict[str, str | None]) -> bool:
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
    return False


class _VisibleConfirmationInspector(HTMLParser):
    """Extract only visible confirmation signals/text, ignoring templates, scripts, and hidden elements."""

    def __init__(self) -> None:
        super().__init__()
        self._stack: list[tuple[str, bool]] = []
        self.visible_text_chunks: list[str] = []
        self.has_visible_confirmation_testid = False
        self.has_visible_postulated_tag = False
        self._in_postulated_tag = False
        self._postulated_text: list[str] = []

    def _is_hidden(self) -> bool:
        return any(hidden for _, hidden in self._stack)

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        attr_map = {k.lower(): v for k, v in attrs}
        node_hidden = _attrs_mark_hidden(t, attr_map)
        effectively_hidden = self._is_hidden() or node_hidden
        if t not in _VOID_TAGS:
            self._stack.append((t, effectively_hidden))

        if not effectively_hidden:
            testid = (attr_map.get("data-testid") or "").strip().lower()
            if testid == "apply-confirmation":
                self.has_visible_confirmation_testid = True
            classes = {c.strip().lower() for c in (attr_map.get("class") or "").split() if c.strip()}
            if "postulated" in classes or "applied-offer-tag" in attr_map:
                self._in_postulated_tag = True
                self._postulated_text = []

    def handle_data(self, data: str) -> None:
        if self._is_hidden():
            return
        self.visible_text_chunks.append(data)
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


_SUPPORTED_FILL_INPUT_TYPES: frozenset[str] = frozenset(
    {"text", "tel", "email", "number", "url", "search"}
)


class _FormFieldInspector(HTMLParser):
    """Inspect visible form elements, required fields, select options, and submit buttons."""

    def __init__(self) -> None:
        super().__init__()
        self._stack: list[tuple[str, bool]] = []
        self.has_form = False
        self.has_submit_button = False
        self.has_file_input = False
        self._labels: dict[str, str] = {}
        self._current_label_for: str | None = None
        self._current_label_chunks: list[str] = []
        self._in_button = False
        self._button_text_chunks: list[str] = []
        self._current_select: dict[str, Any] | None = None
        self._current_option_value: str | None = None
        self._current_option_chunks: list[str] = []
        self.fields: list[dict[str, Any]] = []

    def _is_hidden(self) -> bool:
        return any(hidden for _, hidden in self._stack)

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        attr_map = {k.lower(): (v or "") for k, v in attrs}
        raw_attr_map = {k.lower(): v for k, v in attrs}
        effectively_hidden = self._is_hidden() or _attrs_mark_hidden(t, raw_attr_map)
        if t not in _VOID_TAGS:
            self._stack.append((t, effectively_hidden))
        if effectively_hidden:
            return

        if t == "form":
            self.has_form = True
        elif t == "label":
            self._current_label_for = attr_map.get("for") or None
            self._current_label_chunks = []
        elif t == "button":
            self._in_button = True
            self._button_text_chunks = []
            if attr_map.get("type", "").lower() == "submit":
                self.has_submit_button = True
        elif t == "input":
            itype = attr_map.get("type", "text").lower()
            if itype == "file":
                self.has_file_input = True
            elif itype == "submit":
                self.has_submit_button = True
            elif itype not in ("hidden", "button", "reset", "image"):
                required = (
                    "required" in raw_attr_map
                    or attr_map.get("aria-required", "").lower() == "true"
                )
                self.fields.append(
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
            self.fields.append(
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
            self.fields.append(sel_entry)
            self._current_select = sel_entry
        elif t == "option" and self._current_select is not None:
            self._current_option_value = attr_map.get("value", "")
            self._current_option_chunks = []

    def handle_data(self, data: str) -> None:
        if self._is_hidden():
            return
        if self._current_label_for is not None:
            self._current_label_chunks.append(data)
        if self._in_button:
            self._button_text_chunks.append(data)
        if self._current_option_value is not None:
            self._current_option_chunks.append(data)

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t == "label" and self._current_label_for is not None:
            label_text = re.sub(r"\s+", " ", "".join(self._current_label_chunks)).strip()
            if label_text:
                self._labels[self._current_label_for] = label_text
            self._current_label_for = None
            self._current_label_chunks = []
        elif t == "button" and self._in_button:
            btn_text = re.sub(r"\s+", " ", "".join(self._button_text_chunks)).strip().lower()
            if any(tok in btn_text for tok in ("enviar", "postular", "aplicar", "confirmar")):
                self.has_submit_button = True
            self._in_button = False
            self._button_text_chunks = []
        elif t == "option" and self._current_select is not None and self._current_option_value is not None:
            opt_text = re.sub(r"\s+", " ", "".join(self._current_option_chunks)).strip()
            self._current_select["options"].append((self._current_option_value, opt_text))
            self._current_option_value = None
            self._current_option_chunks = []
        elif t == "select":
            self._current_select = None

        for idx in range(len(self._stack) - 1, -1, -1):
            if self._stack[idx][0] == t:
                del self._stack[idx:]
                break

    @property
    def required_fields(self) -> list[dict[str, Any]]:
        return [f for f in self.fields if f.get("required")]

    def label_for(self, field_info: dict[str, Any]) -> str:
        fid = str(field_info.get("id", ""))
        if fid and fid in self._labels:
            return self._labels[fid]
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
) -> ApplyPageClassification:
    """Classify the page reached after clicking Apply on Computrabajo.

    Guarantees that CAPTCHA, session expiry, external ATS redirects, and
    unsupported required screening questions NEVER get blindly submitted, and
    returns the exact ``fields_to_fill`` bindings so approved answers are
    actually written into the form before submitting.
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

    verified_already, signal = verify_submission_confirmation(html, current_url)
    if verified_already:
        return ApplyPageClassification(
            kind="already_applied",
            message="Computrabajo shows verified application confirmation",
            evidence={"url": current_url, "confirmation_signal": signal},
        )

    inspector = _FormFieldInspector()
    inspector.feed(html)
    if not inspector.has_form or not inspector.has_submit_button:
        return ApplyPageClassification(
            kind="manual_no_form",
            message="No supported on-site quick-apply submit form detected — complete manually",
            evidence={"url": current_url, "has_form": inspector.has_form, "has_submit": inspector.has_submit_button},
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

    for fld in inspector.fields:
        tag = str(fld["tag"])
        ftype = str(fld["type"])
        required = bool(fld["required"])
        label = inspector.label_for(fld)
        val = _lookup_field_answer(fld, answers_ci, profile_ci)

        if val is None:
            if required:
                missing.append(label)
            continue

        # Validate fillable field type and select options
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
            evidence={"url": current_url, "missing_required_fields": missing},
        )

    return ApplyPageClassification(
        kind="supported",
        message="Supported Computrabajo on-site quick-apply form verified",
        fields_to_fill=fields_to_fill,
        evidence={
            "url": current_url,
            "has_file_input": inspector.has_file_input,
            "required_fields_count": len(inspector.required_fields),
            "fields_to_fill_count": len(fields_to_fill),
        },
    )


_VISIBLE_TEXT_CONFIRMATION_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("postulacion_enviada", re.compile(r"postulaci[oó]n\s+(?:ha\s+sido\s+)?enviada", re.I)),
    ("te_has_postulado", re.compile(r"te\s+has\s+postulado", re.I)),
    ("aplicacion_enviada", re.compile(r"aplicaci[oó]n\s+(?:ha\s+sido\s+)?enviada", re.I)),
    ("ya_estas_postulado", re.compile(r"ya\s+est[aá]s\s+postulado", re.I)),
)


def verify_submission_confirmation(html: str, current_url: str = "") -> tuple[bool, str | None]:
    """Verify explicit VISIBLE post-submit confirmation evidence — NEVER matches hidden templates/scripts."""
    if detect_captcha(html):
        return False, None
    if detect_session_state(html, current_url) == "expired":
        return False, None

    inspector = _VisibleConfirmationInspector()
    inspector.feed(html)

    if inspector.has_visible_confirmation_testid:
        return True, "apply_confirmation_testid"

    visible_text = inspector.visible_text
    for signal_name, pattern in _VISIBLE_TEXT_CONFIRMATION_PATTERNS:
        if pattern.search(visible_text):
            return True, signal_name

    if inspector.has_visible_postulated_tag:
        return True, "visible_postulated_tag"

    url_lower = (current_url or "").lower()
    if any(tok in url_lower for tok in ("postulacion-confirmada", "aplicacion-enviada", "applied=true")):
        return True, "confirmation_url"

    return False, None
