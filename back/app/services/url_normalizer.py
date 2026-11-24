"""Canonical URL normalization for vacancy deduplication.

Preserves original URLs separately in the database while stripping only known
tracking parameters so distinct listings (including query IDs like ``jk``,
``vjk``, ``id``, ``jobId``, ``gh_jid`` and fragment-based SPA job IDs like
``#/jobs/123`` or ``#job-456``) are never collapsed.
"""

from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

_TRACKING_EXACT_KEYS: frozenset[str] = frozenset(
    {
        "fbclid",
        "gclid",
        "gbraid",
        "wbraid",
        "dclid",
        "msclkid",
        "mc_cid",
        "mc_eid",
        "ref_src",
        "trk",
        "trkinfo",
        "trackingid",
    }
)


def _is_tracking_param(key: str) -> bool:
    lowered = key.strip().lower()
    return lowered.startswith("utm_") or lowered in _TRACKING_EXACT_KEYS


def _filter_query(raw_query: str) -> str:
    kept_params = [
        (k, v)
        for k, v in parse_qsl(raw_query, keep_blank_values=True, errors="surrogateescape")
        if not _is_tracking_param(k)
    ]
    kept_params.sort(key=lambda item: (item[0].lower(), item[0]))
    return urlencode(kept_params, doseq=True, errors="surrogateescape")


def _normalize_fragment(raw_fragment: str) -> str:
    """Preserve fragment identity while stripping tracking params inside hash routes."""
    fragment = raw_fragment.strip()
    if not fragment:
        return ""
    if "?" in fragment:
        frag_path, frag_query = fragment.split("?", 1)
        cleaned_query = _filter_query(frag_query)
        return f"{frag_path}?{cleaned_query}" if cleaned_query else frag_path
    return fragment


def normalize_job_url(url: str) -> str:
    """Return a canonical identity string for *url* without dropping job IDs."""
    cleaned = url.strip()
    if not cleaned:
        return ""

    try:
        parts = urlsplit(cleaned)
        port = parts.port
    except ValueError:
        # Keep malformed legacy URLs usable as exact identities.
        return cleaned

    if not parts.scheme or not parts.netloc:
        return cleaned

    scheme = parts.scheme.lower()
    hostname = (parts.hostname or "").lower()
    if not hostname:
        return cleaned

    if (scheme == "http" and port == 80) or (scheme == "https" and port == 443):
        port = None
    host = f"[{hostname}]" if parts.netloc.rsplit("@", 1)[-1].startswith("[") else hostname
    netloc = f"{host}:{port}" if port is not None else host

    # Collapse redundant slashes and strip trailing slash except on root path
    raw_path = parts.path or "/"
    while "//" in raw_path:
        raw_path = raw_path.replace("//", "/")
    path = raw_path.rstrip("/") or "/"

    query = _filter_query(parts.query)
    fragment = _normalize_fragment(parts.fragment)

    return urlunsplit((scheme, netloc, path, query, fragment))
