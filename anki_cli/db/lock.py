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

import contextlib
import os
import re
import sqlite3
import stat
import subprocess
import sys
from pathlib import Path

_PYTHON_NAMES = ("python", "pypy")
_DESKTOP_NAMES = {"anki", "anki-bin", "anki.exe"}
_FLATPAK_APP_ID = "net.ankiweb.anki"


def _is_python_executable(name: str) -> bool:
    return any(name == prefix or name.startswith(prefix) for prefix in _PYTHON_NAMES)


def _read_script_header(path_str: str, size: int = 512) -> bytes | None:
    """Read the leading bytes of an absolute, same-UID regular file once.

    Opens with ``O_NONBLOCK`` so a FIFO planted at that path cannot hang the
    probe, and checks the opened descriptor itself (``fstat``) so the path
    cannot be swapped between check and read. ``None`` when unavailable.
    """
    if not os.path.isabs(path_str):
        return None
    flags = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_CLOEXEC", 0)
    fd: int | None = None
    try:
        fd = os.open(path_str, flags)
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid():
            return None
        return os.read(fd, size)
    except OSError:
        return None
    finally:
        if fd is not None:
            with contextlib.suppress(OSError):
                os.close(fd)


def _is_anki_cli_script(header: bytes | None) -> bool:
    return header is not None and b"anki_cli" in header and b"aqt" not in header


def _is_anki_cli_argv(argv: list[str], *, allow_script_probe: bool = True) -> bool:
    """True only when ``argv`` is positively identified as an ``anki-cli`` invocation.

    Anything unreadable or ambiguous returns False so the caller keeps treating
    the process as a possible Anki Desktop instance (fail closed).
    """
    if not argv:
        return False

    lower_argv = [part.lower() for part in argv]
    argv0_name = Path(lower_argv[0]).name

    if _is_python_executable(argv0_name):
        i = 1
        while i < len(argv):
            low = lower_argv[i]
            if low == "-m" and i + 1 < len(lower_argv):
                mod = lower_argv[i + 1]
                return mod == "anki_cli" or mod.startswith("anki_cli.")
            if low.startswith("-m") and len(low) > 2:
                mod = low[2:]
                return mod == "anki_cli" or mod.startswith("anki_cli.")
            if low == "-c":
                return False
            if low in {"-w", "-x"}:
                i += 2
                continue
            if low.startswith("-"):
                i += 1
                continue
            if Path(low).name == "anki" and allow_script_probe:
                return _is_anki_cli_script(_read_script_header(argv[i]))
            return False
        return False

    if argv0_name == "anki" and allow_script_probe:
        return _is_anki_cli_script(_read_script_header(argv[0]))
    return False


def anki_process_running() -> bool:
    if sys.platform == "win32":
        return anki_process_running_windows()
    if sys.platform == "darwin":
        return anki_process_running_macos()
    return anki_process_running_linux()


def anki_process_running_linux() -> bool:
    proc_root = Path("/proc")
    current_pid = str(os.getpid())

    try:
        entries = list(proc_root.iterdir())
    except OSError:
        # Fail closed: an unreadable or missing /proc must not report the collection safe.
        return True

    for entry in entries:
        if not entry.name.isdigit() or entry.name == current_pid:
            continue

        comm = entry / "comm"
        cmdline = entry / "cmdline"

        try:
            argv: list[str] = []
            if cmdline.exists():
                raw = cmdline.read_bytes().split(b"\x00")
                argv = [part.decode("utf-8", errors="ignore").strip() for part in raw if part]

            if argv:
                try:
                    same_uid = entry.stat().st_uid == os.getuid()
                except OSError:
                    same_uid = False
                if _is_anki_cli_argv(argv, allow_script_probe=same_uid):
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
            ["ps", "-axo", "pid=,comm=,args="],
            capture_output=True,
            text=True,
            errors="replace",
            timeout=2,
        )
    except (FileNotFoundError, subprocess.TimeoutExpired, OSError):
        # Fail closed: an inconclusive probe must not report the collection safe.
        return True

    if result.returncode != 0:
        return True

    stdout = getattr(result, "stdout", "") or ""
    lines = [line for line in stdout.splitlines() if line.strip()]
    if not lines:
        return True

    current_pid = os.getpid()
    for line in lines:
        parts = line.split(None, 1)
        if len(parts) < 2 or not parts[0].isdigit():
            continue
        pid = int(parts[0])
        if pid == current_pid:
            continue
        rest = parts[1].strip()
        tokens = rest.split()
        if not tokens:
            continue
        comm = tokens[0]
        # ``args`` repeats the executable; fall back to ``comm`` when it does not.
        argv = tokens[1:] if len(tokens) > 1 and tokens[1] == comm else tokens
        if _is_anki_cli_argv(argv, allow_script_probe=True) or _is_anki_cli_argv(
            tokens, allow_script_probe=True
        ):
            continue
        if _looks_like_anki_desktop_macos(comm, rest):
            return True

    return False


_MACOS_BUNDLE_RE = re.compile(r"Anki[^/]*\.app/Contents/MacOS/", re.IGNORECASE)


def _looks_like_anki_desktop_macos(comm: str, text: str) -> bool:
    """Match Anki Desktop on macOS: app bundles (including renamed or versioned
    ones such as ``Anki-24.11.app``), ``AnkiProgramFiles`` launchers, and
    processes whose executable is named ``anki`` (native, Python or aqt)."""
    if Path(comm).name.lower() in _DESKTOP_NAMES:
        return True
    if _MACOS_BUNDLE_RE.search(text):
        return True
    lowered = text.lower()
    if "ankiprogramfiles" in lowered:
        return True
    # Python/aqt launches: ``python3 -m aqt`` or a script under an ``aqt`` package dir.
    toks = lowered.split()
    if any(tok == "aqt" or tok.startswith("aqt.") for tok in toks):
        return True
    if any("/aqt/" in tok for tok in toks):
        return True
    return any(Path(tok).name.lower() in _DESKTOP_NAMES for tok in text.split())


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
