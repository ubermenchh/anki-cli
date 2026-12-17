from __future__ import annotations

from anki_cli.cli.command import CommandContext, anki_command
from anki_cli.cli.errors import is_missing_optional_dependency

_REPL_OPTIONAL_DEPS = frozenset({"prompt_toolkit", "markdownify"})


@anki_command("shell")
def shell_cmd(cmd: CommandContext) -> None:
    """Launch interactive shell (REPL)."""
    try:
        from anki_cli.tui.repl import run_repl
    except ImportError as exc:  # same TUI_NOT_AVAILABLE path as browse/review:start
        if not is_missing_optional_dependency(exc, _REPL_OPTIONAL_DEPS):
            raise
        raise cmd.fail(
            "TUI_NOT_AVAILABLE",
            f"Interactive shell dependencies are not installed: {exc}",
            exit_code=2,
            details={"hint": "Run: uv sync --extra tui"},
        ) from exc

    run_repl(cmd.obj)
    return None
