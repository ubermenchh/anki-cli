from __future__ import annotations

from typing import Final, Literal
from urllib.parse import urlparse

from pydantic import BaseModel, ConfigDict, Field, field_validator

DEFAULT_ANKICONNECT_URL: Final[str] = "http://localhost:8765"
# The Textual theme the TUI registers (tui/colors.py); any built-in theme name works too.
DEFAULT_THEME: Final[str] = "anki-tokyo-night"

# Single source of truth for the allowed values; CLI choices, config
# validation, and detection all derive their sets via ``typing.get_args``.
BackendPreference = Literal["auto", "ankiconnect", "direct"]
OutputFormat = Literal["table", "json", "md", "csv", "plain"]


class CollectionConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    path: str | None = None
    anki_profile: str | None = None


class BackendConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    prefer: BackendPreference = Field(default="auto")
    ankiconnect_url: str = DEFAULT_ANKICONNECT_URL
    allow_non_localhost: bool = False

    @field_validator("ankiconnect_url")
    @classmethod
    def _validate_ankiconnect_url(cls, value: str) -> str:
        stripped = value.strip()
        parsed = urlparse(stripped)
        if parsed.scheme not in {"http", "https"} or not parsed.hostname:
            raise ValueError(
                f"ankiconnect_url must be an http:// or https:// URL with a host (got {value!r})."
            )
        return stripped


class DisplayConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    default_output: OutputFormat = "table"
    color: bool = True
    theme: str = DEFAULT_THEME


class AppConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    collection: CollectionConfig = Field(default_factory=CollectionConfig)
    backend: BackendConfig = Field(default_factory=BackendConfig)
    display: DisplayConfig = Field(default_factory=DisplayConfig)
