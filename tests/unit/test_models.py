from __future__ import annotations

import pytest
from pydantic import ValidationError

from anki_cli.models.config import AppConfig, BackendConfig
from anki_cli.models.output import ErrorInfo, ErrorResponse, Meta, SuccessResponse


def _meta() -> Meta:
    return Meta(command="test", backend="direct", timestamp="2026-02-20T00:00:00Z")


def test_app_config_defaults() -> None:
    cfg = AppConfig()

    assert cfg.collection.path is None
    assert cfg.collection.anki_profile is None
    assert cfg.backend.prefer == "auto"
    assert cfg.backend.ankiconnect_url == "http://localhost:8765"
    assert cfg.display.default_output == "table"
    assert cfg.display.color is True


def test_app_config_is_frozen_and_forbids_extra_fields() -> None:
    cfg = AppConfig()

    with pytest.raises(ValidationError):
        cfg.collection.path = "/tmp/one.db"  # type: ignore[misc]

    with pytest.raises(ValidationError):
        cfg.display.color = False  # type: ignore[misc]

    with pytest.raises(ValidationError):
        AppConfig.model_validate({"backend": {"prefer": "auto", "unknown_key": 1}})

    with pytest.raises(ValidationError):
        AppConfig.model_validate({"unknown_section": {"k": "v"}})


@pytest.mark.parametrize(
    "valid_url",
    [
        "http://localhost:8765",
        "http://127.0.0.1:8765",
        "http://[::1]:8765",
        "https://anki.example.com:8765",
        "  http://localhost:8765  ",
    ],
)
def test_backend_config_accepts_valid_ankiconnect_urls(valid_url: str) -> None:
    cfg = BackendConfig(ankiconnect_url=valid_url)
    assert cfg.ankiconnect_url == valid_url.strip()


@pytest.mark.parametrize(
    "invalid_url",
    [
        "",
        "   ",
        "localhost:8765",
        "127.0.0.1:8765",
        "ftp://localhost:8765",
        "http://",
        "https:///path-only",
        "http://localhost:notaport",
        "http://localhost:99999",
        "http://localhost:0",
        "http://foo bar:8765",
        "http://loc\nalhost:8765",
        "http://localhost:8765/\r\nfoo",
        "http://user:pass@localhost:8765",
        "http://localhost:8765?a=1",
        "http://localhost:8765#frag",
    ],
)
def test_backend_config_rejects_invalid_ankiconnect_urls(invalid_url: str) -> None:
    with pytest.raises(ValidationError, match="ankiconnect_url"):
        BackendConfig(ankiconnect_url=invalid_url)


def test_meta_collection_defaults_to_none() -> None:
    meta = _meta()
    assert meta.collection is None


def test_meta_forbids_extra_fields() -> None:
    with pytest.raises(ValidationError):
        Meta(
            command="x",
            backend="direct",
            timestamp="2026-02-20T00:00:00Z",
            extra_field="nope",  # type: ignore[call-arg]
        )


def test_success_response_accepts_nested_json_value() -> None:
    payload = {
        "id": 1,
        "items": ["a", 2, {"ok": True, "nested": [None, 3.14]}],
        "obj": {"k": "v"},
    }

    resp = SuccessResponse(data=payload, meta=_meta())

    assert resp.ok is True
    assert resp.data == payload
    assert resp.meta.command == "test"


def test_success_response_ok_literal_enforced() -> None:
    with pytest.raises(ValidationError):
        SuccessResponse(ok=False, data={}, meta=_meta())  # type: ignore[arg-type]


def test_success_response_forbids_extra_fields() -> None:
    with pytest.raises(ValidationError):
        SuccessResponse(data={}, meta=_meta(), unexpected=1)  # type: ignore[call-arg]


def test_error_info_defaults_and_instances_are_independent() -> None:
    first = ErrorInfo(code="INVALID_INPUT", message="one")
    second = ErrorInfo(code="ENTITY_NOT_FOUND", message="two")

    first.details["k"] = "v"

    assert second.details == {}
    assert first.details == {"k": "v"}


def test_error_info_rejects_codes_not_in_the_enum() -> None:
    """Every emitted code must be one SKILL.md documents (tests/unit/test_docs_sync.py)."""
    with pytest.raises(ValidationError):
        ErrorInfo(code="E1", message="one")  # type: ignore[arg-type]
    assert ErrorInfo(code="INVALID_INPUT", message="x").model_dump()["code"] == "INVALID_INPUT"


def test_error_info_rejects_non_json_value_in_details() -> None:
    with pytest.raises(ValidationError):
        ErrorInfo(code="E", message="bad", details={"x": object()})  # type: ignore[arg-type]


def test_error_response_ok_literal_enforced() -> None:
    with pytest.raises(ValidationError):
        ErrorResponse(
            ok=True,  # type: ignore[arg-type]
            error=ErrorInfo(code="E", message="boom"),
            meta=_meta(),
        )


def test_error_response_forbids_extra_fields() -> None:
    with pytest.raises(ValidationError):
        ErrorResponse(
            error=ErrorInfo(code="E", message="boom"),
            meta=_meta(),
            unexpected=1,  # type: ignore[call-arg]
        )
