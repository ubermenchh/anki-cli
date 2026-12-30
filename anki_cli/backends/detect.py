from __future__ import annotations

import os
import sqlite3
from dataclasses import dataclass
from pathlib import Path
from typing import Final, Literal, get_args
from urllib.parse import urlparse

import httpx

from anki_cli.db.lock import anki_process_running as _anki_process_running
from anki_cli.db.lock import sqlite_write_locked as _sqlite_write_locked
from anki_cli.models.config import (
    DEFAULT_ANKICONNECT_URL,
    BackendPreference,
)

BackendName = Literal["ankiconnect", "direct"]
DEFAULT_ANKICONNECT_TIMEOUT_S: Final[float] = 0.35
_LOCAL_HOSTS: Final[set[str]] = {"localhost", "127.0.0.1", "::1"}


class DetectionError(RuntimeError):
    def __init__(self, message: str, *, exit_code: int) -> None:
        super().__init__(message)
        self.exit_code = exit_code


@dataclass(frozen=True, slots=True)
class DetectionResult:
    backend: BackendName
    collection_path: Path | None
    reason: str
    profile: str | None = None
    """Profile directory that owns ``collection_path`` when one was
    discovered (never set for an explicit ``--col``/``collection.path``)."""
    ankiconnect_version: int | None = None
    """What AnkiConnect's ``version`` action returned during the probe, so the
    backend factory need not ask again (#32)."""


def detect_backend(
    *,
    forced_backend: str = "auto",
    col_override: Path | None = None,
    ankiconnect_url: str = DEFAULT_ANKICONNECT_URL,
    anki_profile: str | None = None,
    allow_non_localhost: bool = False,
) -> DetectionResult:
    forced = forced_backend.strip().lower()

    if forced not in get_args(BackendPreference):
        raise DetectionError(
            f"Unsupported backend '{forced_backend}'. Expected auto|ankiconnect|direct.",
            exit_code=2,
        )

    profile = anki_profile.strip() if anki_profile else ""

    if forced == "ankiconnect":
        version = _ankiconnect_version(ankiconnect_url, allow_non_localhost)
        if version is None:
            raise DetectionError(
                f"AnkiConnect backend forced, but it is not reachable at {ankiconnect_url}.",
                exit_code=7,
            )
        # The collection lookup is informational here — the backend answers
        # without it, so a profile miss or a stale --col must not fail.
        info = _pick_collection(_discover_collections(col_override), profile)
        return DetectionResult(
            "ankiconnect",
            info,
            "forced",
            profile=info.parent.name if info is not None and col_override is None else None,
            ankiconnect_version=version,
        )

    if forced == "direct":
        path = _require_direct_collection(
            col_override,
            profile,
            empty_message="Direct backend forced, but no Anki collection DB was found.",
        )
        if _probe_write_lock(path) or _anki_process_running():
            raise DetectionError(
                "Anki Desktop appears to be running while AnkiConnect is unavailable. "
                "Close Anki Desktop or use --backend ankiconnect.",
                exit_code=7,
            )
        return DetectionResult(
            "direct",
            path,
            "forced",
            profile=path.parent.name if col_override is None else None,
        )

    version = _ankiconnect_version(ankiconnect_url, allow_non_localhost)
    if version is not None:
        info = _pick_collection(_discover_collections(col_override), profile)
        return DetectionResult(
            "ankiconnect",
            info,
            "ankiconnect reachable",
            profile=info.parent.name if info is not None and col_override is None else None,
            ankiconnect_version=version,
        )

    direct_path = _require_direct_collection(
        col_override,
        profile,
        empty_message="No AnkiConnect and no collection found.",
    )
    # Lock probe first: it is a local SQLite open (microseconds) and is the
    # authoritative signal; the process scan shells out to pgrep/tasklist.
    if _probe_write_lock(direct_path) or _anki_process_running():
        raise DetectionError(
            "Anki is running but AnkiConnect is unavailable. "
            "Install AnkiConnect or close Anki Desktop.",
            exit_code=7,
        )
    return DetectionResult(
        "direct",
        direct_path,
        "ankiconnect unavailable, direct collection found",
        profile=direct_path.parent.name if col_override is None else None,
    )


def _ankiconnect_version(url: str, allow_non_localhost: bool = False) -> int | None:
    """AnkiConnect's API version if it answers at ``url``, else ``None``.

    Returning the version lets the backend skip its own ``version`` round trip
    when detection already made one (#32).
    """
    host = urlparse(url).hostname or ""
    if not allow_non_localhost and host not in _LOCAL_HOSTS:
        # Don't leak a probe to a host the config hasn't allowed; data ops
        # would refuse it anyway via AnkiConnectBackend._validate_url.
        return None

    payload = {"action": "version", "version": 6}
    try:
        with httpx.Client(timeout=DEFAULT_ANKICONNECT_TIMEOUT_S) as client:
            response = client.post(url, json=payload)
            response.raise_for_status()
            data = response.json()
    except (httpx.HTTPError, ValueError):
        return None
    if not isinstance(data, dict) or data.get("error") is not None or "result" not in data:
        return None
    result = data["result"]
    # A reachable server whose version is not an int still counts as
    # reachable; the backend's check_version reports the protocol problem.
    return result if isinstance(result, int) and not isinstance(result, bool) else -1


def _ankiconnect_reachable(url: str, allow_non_localhost: bool = False) -> bool:
    return _ankiconnect_version(url, allow_non_localhost) is not None


_SQLITE_MAGIC = b"SQLite format 3\x00"


def _is_usable_collection_file(db_path: Path, filename: str) -> bool:
    """Return True if ``db_path`` exists and is not a non-SQLite ``.anki21b`` export."""
    try:
        if not db_path.is_file():
            return False
        if filename == "collection.anki21b":
            size = db_path.stat().st_size
            if size > 0:
                with db_path.open("rb") as fh:
                    if fh.read(len(_SQLITE_MAGIC)) != _SQLITE_MAGIC:
                        return False
    except OSError:
        return False
    return True


def _discover_collections(col_override: Path | None) -> list[Path]:
    """Candidate collection DBs: the explicit override, else every
    ``<root>/<profile>/collection.anki2|.anki21b`` under the Anki data roots.
    Pure discovery — no decisions, no raises."""
    if col_override is not None:
        resolved = col_override.expanduser().resolve()
        return [resolved] if resolved.exists() else []

    candidates: list[Path] = []
    for root in _anki_data_roots():
        if not root.exists():
            continue
        try:
            entries = sorted(root.iterdir())
        except OSError:
            continue
        for profile_dir in entries:
            try:
                is_dir = profile_dir.is_dir()
            except OSError:
                continue
            if not is_dir:
                continue
            for filename in ("collection.anki2", "collection.anki21b"):
                db_path = profile_dir / filename
                if _is_usable_collection_file(db_path, filename):
                    candidates.append(db_path)
    return candidates


def _pick_collection(candidates: list[Path], anki_profile: str | None) -> Path | None:
    """Best-effort pick for display only: the configured profile's
    collection, else the first candidate; ``None`` when nothing matches.
    Never raises."""
    if anki_profile:
        return next((p for p in candidates if p.parent.name == anki_profile), None)
    return candidates[0] if candidates else None


def _require_direct_collection(
    col_override: Path | None,
    anki_profile: str | None,
    *,
    empty_message: str = "No Anki collection DB was found.",
) -> Path:
    """Resolve the collection the direct backend will open, or raise exit 3
    naming what actually went wrong."""
    if col_override is not None:
        resolved = col_override.expanduser().resolve()
        if not resolved.exists():
            raise DetectionError(
                f"Collection override {resolved} does not exist.",
                exit_code=3,
            )
        return resolved

    profile = anki_profile.strip() if anki_profile else ""
    candidates = _discover_collections(None)
    picked = _pick_collection(candidates, profile or None)
    if picked is not None:
        return picked

    if profile and candidates:
        available = ", ".join(sorted({p.parent.name for p in candidates}))
        raise DetectionError(
            f"Anki profile '{profile}' not found. Available: {available}.",
            exit_code=3,
        )
    raise DetectionError(empty_message, exit_code=3)


def _anki_data_roots() -> list[Path]:
    import sys

    home = Path.home()
    roots: list[Path] = []

    if sys.platform == "darwin":
        roots.append(home / "Library" / "Application Support" / "Anki2")

    elif sys.platform == "win32":
        appdata = os.environ.get("APPDATA")
        if appdata:
            roots.append(Path(appdata) / "Anki2")
        else:
            roots.append(home / "AppData" / "Roaming" / "Anki2")

    else:
        # Linux: native / AppImage
        xdg_data = os.environ.get("XDG_DATA_HOME")
        if xdg_data:
            roots.append(Path(xdg_data) / "Anki2")
        else:
            roots.append(home / ".local" / "share" / "Anki2")

        # Linux: Flatpak
        roots.append(home / ".var" / "app" / "net.ankiweb.Anki" / "data" / "Anki2")

        # Linux: Snap
        roots.append(home / "snap" / "anki" / "current" / ".local" / "share" / "Anki2")

    return roots


def _probe_write_lock(db_path: Path) -> bool:
    """``_sqlite_write_locked`` for ``detect_backend``, failures translated.

    ``detect_backend`` runs for every subcommand and its only documented
    failure type is ``DetectionError``; a probe error (unopenable path,
    non-SQLite file) must surface as BACKEND_UNAVAILABLE, not a raw
    ``sqlite3`` traceback out of the Click group.
    """
    try:
        return _sqlite_write_locked(db_path)
    except sqlite3.Error as exc:
        raise DetectionError(
            f"Cannot probe the collection lock state at {db_path}: {exc}",
            exit_code=7,
        ) from exc
