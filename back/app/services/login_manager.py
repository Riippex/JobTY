"""Observable headed-login handoff manager isolated per ``(profile_name, board)``.

Fixes the legacy blocking 5-minute ``POST /agent/login/{board}`` flow:
  - Exposes visible viewer metadata (noVNC URL when running in Docker with
    ``DISPLAY=:99`` / ``NOVNC_URL``, or ``local_window`` on native desktop).
  - Tracks live login progress states (``launching -> waiting_for_login ->
    verifying -> authenticated | expired | challenge | error``) pollable via
    ``GET /agent/login/{board}?profile=<name>``.
  - Performs authenticated account checks rather than relying on URL heuristics
    or file modification age.
"""

from __future__ import annotations

import asyncio
import logging
import os
from datetime import UTC, datetime
from typing import Any

from app.services.session_manager import AuthState, SessionManager

logger = logging.getLogger(__name__)

VALID_LOGIN_BOARDS: frozenset[str] = frozenset({"indeed", "computrabajo"})

# Active in-memory login handoff state keyed by (profile_name, board)
_active_logins: dict[tuple[str, str], dict[str, Any]] = {}
_login_tasks: dict[tuple[str, str], asyncio.Task[None]] = {}


def reset_login_manager() -> None:
    """Cancel tracked login tasks and clear in-memory handoff state (for tests)."""
    for task in list(_login_tasks.values()):
        if not task.done():
            task.cancel()
    _login_tasks.clear()
    _active_logins.clear()


def resolve_viewer_info() -> tuple[str | None, str]:
    """Return ``(viewer_url, viewer_mode)`` for headed browser login handoff."""
    explicit_url = (os.getenv("NOVNC_URL") or "").strip()
    if explicit_url:
        return explicit_url, "novnc"
    display = (os.getenv("DISPLAY") or "").strip()
    if display:
        return "http://localhost:6080/vnc.html", "novnc"
    return None, "local_window"


def get_board_login_status(board: str, profile_name: str | None = None) -> dict[str, Any]:
    """Combine durable profile-scoped session status with any active login progress."""
    sm = SessionManager(board, profile_name=profile_name)
    base = sm.get_status()
    viewer_url, viewer_mode = resolve_viewer_info()

    key = (profile_name or "", board)
    active = _active_logins.get(key)
    task = _login_tasks.get(key)
    in_progress = bool(task is not None and not task.done())

    if active is not None and in_progress:
        return {
            **base,
            "connected": False,
            "auth_state": active["auth_state"],
            "message": active.get("message"),
            "in_progress": True,
            "viewer_url": viewer_url,
            "viewer_mode": viewer_mode,
        }

    return {
        **base,
        "in_progress": False,
        "viewer_url": viewer_url,
        "viewer_mode": viewer_mode,
    }


def _set_progress(
    key: tuple[str, str],
    auth_state: AuthState,
    message: str,
) -> None:
    _active_logins[key] = {
        "auth_state": auth_state,
        "message": message,
        "updated_at": datetime.now(UTC).isoformat(),
    }


def _build_board_for_login(board: str, profile_name: str | None) -> Any:
    if board == "computrabajo":
        from app.plugins.computrabajo import ComputrabajoBoard  # noqa: PLC0415

        return ComputrabajoBoard(profile_name=profile_name)
    if board == "indeed":
        from app.plugins.indeed import IndeedBoard  # noqa: PLC0415

        return IndeedBoard()
    raise ValueError(f"Unsupported board: {board}")


async def start_board_login(
    board: str,
    profile_name: str | None = None,
    *,
    wait: bool = False,
    timeout_seconds: float = 300.0,
) -> dict[str, Any]:
    """Launch observable headed login for ``(profile_name, board)``.

    By default returns immediately with ``in_progress=True`` and ``viewer_url``
    so the UI can show progress and open noVNC without blocking an HTTP request
    for 5 minutes. Set ``wait=True`` to await completion (useful in tests/CLI).
    """
    key = (profile_name or "", board)
    existing = _login_tasks.get(key)
    if existing is not None and not existing.done():
        return get_board_login_status(board, profile_name)

    viewer_url, viewer_mode = resolve_viewer_info()
    _set_progress(
        key,
        "launching",
        (
            f"Launching browser window — open {viewer_url} to sign in"
            if viewer_url
            else "Launching local browser window for manual sign-in"
        ),
    )

    async def _runner() -> None:
        sm = SessionManager(board, profile_name=profile_name)
        try:
            plugin = _build_board_for_login(board, profile_name)
            _set_progress(
                key,
                "waiting_for_login",
                (
                    f"Waiting for you to finish signing in ({viewer_url})"
                    if viewer_url
                    else "Waiting for you to finish signing in inside the browser window"
                ),
            )
            if board == "computrabajo":
                await asyncio.wait_for(
                    plugin.manual_login(
                        on_progress=lambda st, msg: _set_progress(key, st, msg)
                    ),
                    timeout=timeout_seconds,
                )
            else:
                await asyncio.wait_for(plugin.manual_login(), timeout=timeout_seconds)
                sm.mark_authenticated(message="Manual login completed")
        except TimeoutError:
            msg = "Login window timed out before authentication was verified"
            sm.mark_expired(msg)
            _set_progress(key, "expired", msg)
        except Exception as exc:
            msg = str(exc)
            if "captcha" in msg.lower() or "challenge" in msg.lower():
                sm.mark_challenge(msg)
                _set_progress(key, "challenge", msg)
            else:
                sm.mark_error(msg)
                _set_progress(key, "error", msg)
        finally:
            _login_tasks.pop(key, None)

    task = asyncio.create_task(_runner())
    _login_tasks[key] = task

    if wait:
        await task
    return get_board_login_status(board, profile_name)


async def verify_board_session(
    board: str,
    profile_name: str | None = None,
) -> dict[str, Any]:
    """Actively verify an existing session's authentication state independent of file age."""
    sm = SessionManager(board, profile_name=profile_name)
    if not sm.has_storage_state():
        sm.write_metadata(auth_state="unconnected", message="No saved session file for this profile")
        return get_board_login_status(board, profile_name)

    if board == "computrabajo":
        plugin = _build_board_for_login(board, profile_name)
        await plugin.verify_session()
        return get_board_login_status(board, profile_name)

    return get_board_login_status(board, profile_name)


def logout_board_session(board: str, profile_name: str | None = None) -> dict[str, Any]:
    """Invalidate ONLY ``(profile_name, board)`` session without affecting other profiles."""
    key = (profile_name or "", board)
    task = _login_tasks.pop(key, None)
    if task is not None and not task.done():
        task.cancel()
    _active_logins.pop(key, None)
    SessionManager(board, profile_name=profile_name).invalidate()
    return get_board_login_status(board, profile_name)
