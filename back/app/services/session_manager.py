"""Profile- and board-isolated browser session persistence with explicit auth state.

Key M3 guarantees:
  - Sessions are isolated per ``(profile_name, board)`` so profiles NEVER share
    logged-in board accounts.
  - Authentication validity is tracked via explicit live verification state
    (``authenticated | expired | challenge | unconnected | ...``) rather than
    trusting file modification age alone.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

if TYPE_CHECKING:
    from playwright.async_api import BrowserContext

logger = logging.getLogger(__name__)

# Advisory TTL — secondary to explicit live authentication checks
_TTL_SECONDS = 6 * 3600  # 6 hours

SESSIONS_DIR = Path("data/sessions")

AuthState = Literal[
    "unconnected",
    "launching",
    "waiting_for_login",
    "verifying",
    "authenticated",
    "expired",
    "challenge",
    "error",
]


def _safe_board_segment(value: str) -> str:
    cleaned = re.sub(r"[^a-z0-9._-]+", "_", value.strip().lower())
    return cleaned or "default"


def _profile_session_dir_name(profile_name: str) -> str:
    """Collision-free, case-insensitive-FS-safe directory name for *profile_name*.

    Includes a SHA-256 suffix of the exact profile string so distinct profiles
    like ``"alice smith"`` vs ``"alice_smith"`` or ``"Alice"`` vs ``"alice"``
    (on Windows/macOS case-insensitive filesystems) NEVER share a session file.
    """
    prefix = re.sub(r"[^a-z0-9]+", "_", profile_name.lower()).strip("_")[:24] or "profile"
    digest = hashlib.sha256(profile_name.encode("utf-8")).hexdigest()[:16]
    return f"{prefix}_{digest}"


def _parse_iso_timestamp(raw: Any) -> float | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    try:
        dt = datetime.fromisoformat(raw.strip())
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=UTC)
        return dt.timestamp()
    except ValueError:
        return None


class SessionManager:
    """Manages one ``(profile_name, board)`` Playwright storage state + auth metadata."""

    def __init__(self, board: str, profile_name: str | None = None) -> None:
        self.board = _safe_board_segment(board)
        self.profile_name = profile_name

        if self.profile_name is not None:
            base_dir = SESSIONS_DIR / _profile_session_dir_name(self.profile_name)
        else:
            base_dir = SESSIONS_DIR

        self._path = base_dir / f"{self.board}_session.json"
        self._meta_path = base_dir / f"{self.board}_session.meta.json"

    # ------------------------------------------------------------------
    # Metadata helpers
    # ------------------------------------------------------------------

    def read_metadata(self) -> dict[str, Any]:
        if not self._meta_path.exists():
            return {}
        try:
            data = json.loads(self._meta_path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except Exception:
            return {}

    def write_metadata(
        self,
        *,
        auth_state: AuthState,
        verified_at: str | None = None,
        account_label: str | None = None,
        message: str | None = None,
        extra: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        self._meta_path.parent.mkdir(parents=True, exist_ok=True)
        existing = self.read_metadata()
        payload: dict[str, Any] = {
            **existing,
            "board": self.board,
            "profile": self.profile_name,
            "auth_state": auth_state,
            "updated_at": datetime.now(UTC).isoformat(),
        }
        if verified_at is not None:
            payload["verified_at"] = verified_at
        if account_label is not None:
            payload["account_label"] = account_label
        if message is not None:
            payload["message"] = message
        if extra:
            payload.update(extra)
        self._meta_path.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
        return payload

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def has_storage_state(self) -> bool:
        return self._path.is_file() and self._path.stat().st_size > 0

    def _effective_verified_ts(self, meta: dict[str, Any] | None = None) -> float | None:
        data = meta if meta is not None else self.read_metadata()
        verified_ts = _parse_iso_timestamp(data.get("verified_at"))
        if verified_ts is not None:
            return verified_ts
        if self.has_storage_state():
            return self._path.stat().st_mtime
        return None

    def is_within_ttl(self) -> bool:
        """Check advisory TTL against last live verification time (not raw file age alone)."""
        if not self.has_storage_state():
            return False
        meta = self.read_metadata()
        ref_ts = self._effective_verified_ts(meta)
        if ref_ts is None:
            return False
        return (time.time() - ref_ts) < _TTL_SECONDS

    def exists_and_fresh(self) -> bool:
        """Return True ONLY when storage state exists AND explicit auth state is verified/usable.

        Never treats an explicitly ``expired``, ``challenge``, or ``error`` session as
        connected even if the file is seconds old; conversely, a freshly live-verified
        session stays valid even if the underlying cookie file was written earlier.
        """
        if not self.has_storage_state():
            return False
        meta = self.read_metadata()
        auth_state = meta.get("auth_state")
        if auth_state in ("expired", "challenge", "error", "unconnected"):
            return False
        if auth_state == "authenticated":
            return self.is_within_ttl()
        # Legacy session file with no metadata yet: only usable if within TTL
        if not self.is_within_ttl():
            logger.debug("Session for %s is stale — discarding", self._path)
            return False
        return True

    def get_status(self) -> dict[str, Any]:
        """Return explicit session/auth status driven by live verification, not file age alone."""
        meta = self.read_metadata()
        has_file = self.has_storage_state()
        stored_state = str(meta.get("auth_state") or "")
        within_ttl = self.is_within_ttl()

        auth_state: AuthState
        if not has_file:
            if stored_state in ("challenge", "error", "expired"):
                auth_state = stored_state  # type: ignore[assignment]
            else:
                auth_state = "unconnected"
        elif stored_state == "expired":
            auth_state = "expired"
        elif stored_state == "challenge":
            auth_state = "challenge"
        elif stored_state == "error":
            auth_state = "error"
        elif stored_state == "authenticated":
            auth_state = "authenticated" if within_ttl else "expired"
        else:
            # File exists without an authenticated check yet — never claim verified auth from age alone
            auth_state = "expired" if not within_ttl else "unconnected"

        connected = auth_state == "authenticated" and has_file
        exp = self.expires_at() if connected else None
        return {
            "board": self.board,
            "profile": self.profile_name,
            "connected": connected,
            "auth_state": auth_state,
            "has_session_file": has_file,
            "verified_at": meta.get("verified_at"),
            "account_label": meta.get("account_label"),
            "message": meta.get("message"),
            "expires_at": datetime.fromtimestamp(exp, tz=UTC).isoformat() if exp else None,
        }

    def mark_authenticated(
        self,
        *,
        account_label: str | None = None,
        message: str = "Authenticated session verified",
    ) -> dict[str, Any]:
        now_iso = datetime.now(UTC).isoformat()
        return self.write_metadata(
            auth_state="authenticated",
            verified_at=now_iso,
            account_label=account_label,
            message=message,
        )

    def mark_expired(self, message: str = "Session expired — please sign in again") -> dict[str, Any]:
        return self.write_metadata(auth_state="expired", message=message)

    def mark_challenge(self, message: str = "CAPTCHA or security challenge requires user action") -> dict[str, Any]:
        return self.write_metadata(auth_state="challenge", message=message)

    def mark_error(self, message: str) -> dict[str, Any]:
        return self.write_metadata(auth_state="error", message=message)

    async def save(
        self,
        context: BrowserContext,
        *,
        verified: bool = True,
        account_label: str | None = None,
        message: str | None = None,
    ) -> None:
        """Persist Playwright cookies/localStorage to disk along with explicit auth state."""
        self._path.parent.mkdir(parents=True, exist_ok=True)
        await context.storage_state(path=str(self._path))
        if verified:
            self.mark_authenticated(
                account_label=account_label,
                message=message or "Authenticated account verified after login",
            )
        logger.info("Session saved to %s (profile=%s verified=%s)", self._path, self.profile_name, verified)

    def storage_state_path(self) -> str:
        """Return the path string to pass to browser.new_context(storage_state=...)."""
        return str(self._path)

    def expires_at(self) -> float | None:
        """Return the advisory Unix timestamp when this session TTL lapses, or None."""
        if not self.has_storage_state():
            return None
        ref_ts = self._effective_verified_ts()
        return (ref_ts + _TTL_SECONDS) if ref_ts is not None else None

    def invalidate(self) -> None:
        """Delete the saved session file and metadata for this ``(profile, board)`` only."""
        if self._path.exists():
            self._path.unlink()
            logger.info("Session invalidated: %s", self._path)
        if self._meta_path.exists():
            self._meta_path.unlink()
