from __future__ import annotations

from typing import Final, Literal
from urllib.parse import urlparse

from pydantic import BaseModel, ConfigDict, Field, field_validator

DEFAULT_ANKICONNECT_URL: Final[str] = "http://localhost:8765"
# The Textual theme the TUI registers (tui/theming.py); any built-in theme name works too.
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
        if not stripped or any(
            ch.isspace() or ord(ch) < 0x20 or ord(ch) == 0x7F for ch in stripped
        ):
            raise ValueError(
                "ankiconnect_url must not contain whitespace or control characters "
                f"(got {value!r})."
            )
        try:
            parsed = urlparse(stripped)
            port = parsed.port
        except ValueError as exc:
            raise ValueError(f"ankiconnect_url is invalid ({exc}): {value!r}.") from exc
        if parsed.scheme not in {"http", "https"} or not parsed.hostname:
            raise ValueError(
                f"ankiconnect_url must be an http:// or https:// URL with a host (got {value!r})."
            )
        if port is not None and not (1 <= port <= 65535):
            raise ValueError(f"ankiconnect_url port must be between 1 and 65535 (got {port}).")
        if parsed.username is not None or parsed.password is not None:
            raise ValueError("ankiconnect_url must not contain embedded credentials.")
        if parsed.query or parsed.fragment:
            raise ValueError("ankiconnect_url must not contain a query string or fragment.")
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
