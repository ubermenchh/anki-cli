"""Is it safe to write to the collection right now?

Two independent probes, both shared by ``detect_backend`` (which picks a
backend up front) and the direct store's write guard (which re-checks
immediately before every write, since Anki may have started in between):

* :func:`anki_process_running` - is Anki Desktop running on this machine?
* :func:`sqlite_write_locked` - does the collection file hold a write lock?

This module deliberately imports nothing from ``anki_cli.backends`` so the
``db`` package never depends upward on it (#31).
"""

from __future__ import annotations

import os
import sqlite3
import subprocess
import sys
from pathlib import Path

_PYTHON_NAMES = ("python", "pypy")
_DESKTOP_NAMES = {"anki", "anki-bin", "anki.exe"}
_FLATPAK_APP_ID = "net.ankiweb.anki"


def _is_python_executable(name: str) -> bool:
    return any(name == prefix or name.startswith(prefix) for prefix in _PYTHON_NAMES)


def _script_contains_marker(path_str: str, marker: bytes) -> bool | None:
    """Inspect a script's leading bytes when readable; ``None`` if unavailable."""
    try:
        path = Path(path_str)
        if not path.is_file():
            return None
        with path.open("rb") as fh:
            return marker in fh.read(512)
    except OSError:
        return None


def _is_anki_cli_argv(argv: list[str]) -> bool:
    """True when ``argv`` belongs to a Python ``anki-cli`` invocation."""
    if not argv:
        return False

    lower_argv = [part.lower() for part in argv]
    if any(tok == "anki_cli" or tok.startswith("anki_cli.") for tok in lower_argv):
        return True

    argv0_name = Path(lower_argv[0]).name
    if _is_python_executable(argv0_name):
        for raw_arg, low_arg in zip(argv[1:], lower_argv[1:], strict=False):
            if low_arg.startswith("-"):
                continue
            if Path(low_arg).name == "anki":
                # Distro-packaged Anki Desktop can be a Python script importing aqt.
                has_aqt = _script_contains_marker(raw_arg, b"aqt")
                has_cli = _script_contains_marker(raw_arg, b"anki_cli")
                return not (has_aqt and not has_cli)
            break

    return argv0_name == "anki" and _script_contains_marker(argv[0], b"anki_cli") is True


def anki_process_running() -> bool:
    if sys.platform == "win32":
        return anki_process_running_windows()
    if sys.platform == "darwin":
        return anki_process_running_macos()
    return anki_process_running_linux()


def anki_process_running_linux() -> bool:
    proc_root = Path("/proc")
    if not proc_root.exists():
        return False

    current_pid = str(os.getpid())

    for entry in proc_root.iterdir():
        if not entry.name.isdigit() or entry.name == current_pid:
            continue

        comm = entry / "comm"
        cmdline = entry / "cmdline"

        try:
            argv: list[str] = []
            if cmdline.exists():
                raw = cmdline.read_bytes().split(b"\x00")
                argv = [part.decode("utf-8", errors="ignore").strip() for part in raw if part]

            if argv and _is_anki_cli_argv(argv):
                continue

            if comm.exists():
                name = comm.read_text(encoding="utf-8", errors="ignore").strip().lower()
                if name in _DESKTOP_NAMES:
                    return True

            if argv:
                argv0_name = Path(argv[0]).name.lower()
                if argv0_name in _DESKTOP_NAMES:
                    return True

                if argv0_name == "flatpak" and any(
                    tok.lower() == _FLATPAK_APP_ID for tok in argv[1:]
                ):
                    return True

        except OSError:
            continue

    return False


def anki_process_running_macos() -> bool:
    try:
        result = subprocess.run(
            ["pgrep", "-if", r"Anki\.app/Contents/MacOS/"],
            capture_output=True,
            text=True,
            errors="replace",
            timeout=2,
        )
    except (FileNotFoundError, subprocess.TimeoutExpired, OSError):
        # Fail closed: an inconclusive probe must not report the collection safe.
        return True

    if result.returncode == 1:
        return False
    if result.returncode != 0:
        return True

    stdout = getattr(result, "stdout", "") or ""
    pids = [tok for tok in stdout.split() if tok.isdigit()]
    if not pids:
        return True

    current_pid = str(os.getpid())
    return any(pid != current_pid for pid in pids)


def anki_process_running_windows() -> bool:
    try:
        result = subprocess.run(
            ["tasklist", "/FI", "IMAGENAME eq anki.exe", "/NH"],
            capture_output=True,
            text=True,
            errors="replace",
            timeout=3,
        )
    except (FileNotFoundError, subprocess.TimeoutExpired, OSError):
        # Fail closed: an inconclusive probe must not report the collection safe.
        return True

    if result.returncode != 0:
        return True

    output = (result.stdout or "").lower()
    return "anki.exe" in output


def sqlite_write_locked(db_path: Path) -> bool:
    if not db_path.exists():
        return False

    conn: sqlite3.Connection | None = None
    try:
        # ``as_uri`` percent-encodes the path: a raw ``?``/``#``/``%`` in
        # ``db_path`` would corrupt the URI and make the probe fail with
        # "unable to open", which must not be read as "not locked".
        conn = sqlite3.connect(db_path.resolve().as_uri() + "?mode=rw", uri=True, timeout=0.05)
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("ROLLBACK")
        return False
    except sqlite3.OperationalError as exc:
        if "locked" in str(exc).lower() or "busy" in str(exc).lower():
            return True
        # Fail closed: an unexpected probe error means the lock state is
        # unknown, not that the collection is safe to write.
        raise
    finally:
        if conn is not None:
            conn.close()
