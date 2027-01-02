from __future__ import annotations

import copy
from collections.abc import Iterator
from typing import Any

import pytest

from anki_cli.backends.ankiconnect import (
    AnkiConnectAPIError,
    AnkiConnectBackend,
    AnkiConnectProtocolError,
)


@pytest.fixture
def backend() -> Iterator[AnkiConnectBackend]:
    instance = AnkiConnectBackend(verify_version=False)
    try:
        yield instance
    finally:
        instance.close()


def preset() -> dict[str, Any]:
    return {
        "id": 1,
        "name": "Default",
        "new": {"perDay": 20, "delays": [1, 10], "order": 1},
        "rev": {"perDay": 200, "maxIvl": 36500},
        "lapse": {"delays": [10]},
        "desiredRetention": 0.9,
    }


def canonical() -> dict[str, Any]:
    return {
        "new_per_day": 20,
        "reviews_per_day": 200,
        "desired_retention": 0.9,
        "maximum_review_interval": 36500,
        "learn_steps": [1.0, 10.0],
        "relearn_steps": [10.0],
    }


class Server:
    def __init__(self) -> None:
        self.config = preset()
        self.saved: Any = True
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.notes: dict[int, list[str]] = {1: ["lang"], 2: ["lang::jp"], 3: ["other"]}
        self.current: Any = {"cardId": 1}

    def __call__(self, action: str, **params: Any) -> Any:
        if action == "multi":
            return [
                {"result": self(sub["action"], **sub.get("params", {})), "error": None}
                for sub in params["actions"]
            ]
        self.calls.append((action, copy.deepcopy(params)))
        if action == "getDeckConfig":
            return copy.deepcopy(self.config)
        if action == "saveDeckConfig":
            self.config = copy.deepcopy(params["config"])
            return self.saved
        if action == "getTags":
            return ["lang"]
        if action == "findNotes":
            query = params["query"]
            return [1] if '-tag:"lang::*"' in query else [1, 2]
        if action == "notesInfo":
            return [
                {"noteId": i, "tags": self.notes[i], "fields": {}, "cards": []}
                for i in params["notes"]
            ]
        if action in ("addTags", "removeTags"):
            return None
        if action == "guiCurrentCard":
            return self.current
        raise AssertionError((action, params))


@pytest.fixture
def server(backend: AnkiConnectBackend, monkeypatch: pytest.MonkeyPatch) -> Server:
    instance = Server()
    monkeypatch.setattr(backend, "_invoke", instance)
    return instance


def test_deck_config_maps_nested_preset(backend: AnkiConnectBackend, server: Server) -> None:
    assert backend.get_deck_config("Default")["config"] == canonical()
    updates: dict[str, Any] = {
        "new_per_day": 50,
        "reviews_per_day": 100,
        "desired_retention": 0.8,
        "maximum_review_interval": 1000,
        "learn_steps": [1.0, 5.0],
        "relearn_steps": [20.0],
    }
    out = backend.set_deck_config("Default", updates)
    assert out == {"deck": "Default", "updated": True, "config": updates}
    assert server.config["new"] == {"perDay": 50, "delays": [1.0, 5.0], "order": 1}
    assert server.config["rev"] == {"perDay": 100, "maxIvl": 1000}
    assert server.config["lapse"] == {"delays": [20.0]}
    assert server.config["desiredRetention"] == 0.8
    assert "new_per_day" not in server.config


def test_deck_config_rejects_unknown_keys(backend: AnkiConnectBackend, server: Server) -> None:
    with pytest.raises(ValueError, match="Unsupported deck config key"):
        backend.set_deck_config("Default", {"unknown": 1})
    assert not any(a == "saveDeckConfig" for a, _ in server.calls)


def test_deck_config_reports_failed_save(backend: AnkiConnectBackend, server: Server) -> None:
    server.saved = False
    with pytest.raises(AnkiConnectAPIError, match="saveDeckConfig"):
        backend.set_deck_config("Default", {"new_per_day": 5})


def test_rename_tag_checks_exact_membership(
    backend: AnkiConnectBackend, server: Server, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(backend, "find_notes", lambda query: [2, 1, 3])
    out = backend.rename_tag("lang", "language")
    assert out == {"from": "lang", "to": "language", "updated": 1, "note_ids": [1]}
    assert [(a, p) for a, p in server.calls if a in ("addTags", "removeTags")] == [
        ("addTags", {"notes": [1], "tags": "language"}),
        ("removeTags", {"notes": [1], "tags": "lang"}),
    ]


def test_rename_tag_noop_and_whitespace(backend: AnkiConnectBackend, server: Server) -> None:
    assert backend.rename_tag("lang", "lang") == {"from": "lang", "to": "lang", "updated": 0}
    with pytest.raises(ValueError):
        backend.rename_tag("lang", "two tags")
    with pytest.raises(ValueError):
        backend.rename_tag("two tags", "lang")
    assert server.calls == []


def test_tag_queries_escape_wildcards(
    backend: AnkiConnectBackend, server: Server, monkeypatch: pytest.MonkeyPatch
) -> None:
    tag = 'a_b*c"d\\e'
    escaped = 'a\\_b\\*c\\"d\\\\e'
    monkeypatch.setattr(backend, "get_tags", lambda: [tag])
    backend.get_tag_counts()
    backend.rename_tag(tag, "new")
    expected = f'tag:"{escaped}" -tag:"{escaped}::*"'
    assert [p["query"] for a, p in server.calls if a == "findNotes"] == [expected, expected]


def test_tag_counts_exclude_subtags(backend: AnkiConnectBackend, server: Server) -> None:
    assert backend.get_tag_counts() == [{"tag": "lang", "count": 1}]


def test_answer_card_null_gui_card(backend: AnkiConnectBackend, server: Server) -> None:
    server.current = None
    with pytest.raises(AnkiConnectAPIError, match="No current GUI card is active"):
        backend.answer_card(1, 3)


@pytest.mark.parametrize("ease", [True, False])
def test_answer_card_rejects_bool(backend: AnkiConnectBackend, server: Server, ease: bool) -> None:
    with pytest.raises((AnkiConnectProtocolError, ValueError)):
        backend.answer_card(1, ease)
    assert server.calls == []
