from __future__ import annotations

import click

from anki_cli.cli.command import CommandContext, anki_command
from anki_cli.cli.errors import is_missing_optional_dependency

TUI_HINT = {"hint": "Run: uv sync --extra tui"}
_TUI_OPTIONAL_DEPS = frozenset({"textual"})


@anki_command("browse")
@click.option("--query", default="", help="Anki search query")
def browse_cmd(cmd: CommandContext, query: str) -> None:
    """Browse cards interactively (TUI). For JSON, use ``cards``."""
    try:
        from anki_cli.tui.browse_app import BrowseApp
    except ImportError as exc:
        if not is_missing_optional_dependency(exc, _TUI_OPTIONAL_DEPS):
            raise
        raise cmd.fail(
            "TUI_NOT_AVAILABLE",
            f"Textual is not installed/available: {exc}",
            exit_code=2,
            details=TUI_HINT,
        ) from exc

    cmd.run_tui(BrowseApp(backend=cmd.backend, query=query, **cmd.tui_options()))
    return None
