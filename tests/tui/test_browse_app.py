from __future__ import annotations

import io
import re
from typing import Any

import pytest

pytest.importorskip("textual")

from rich.console import Console

import anki_cli.tui._utils as utils_mod
import anki_cli.tui.browse_app as browse_mod

pytestmark = pytest.mark.tui


def _render(renderable: Any, width: int = 100) -> str:
    """Plain text of a Rich renderable, as the detail modal would lay it out."""
    console = Console(width=width, record=True, color_system=None, file=io.StringIO())
    console.print(renderable)
    return console.export_text()


def test_strip_html_basic_br_becomes_space() -> None:
    out = browse_mod._strip_html_basic("hello<br>world<br/>end")
    assert out == "hello world end"


def test_strip_html_basic_removes_tags_and_unescapes() -> None:
    out = browse_mod._strip_html_basic("<p>A &amp; B</p>")
    assert out == "A & B"


def test_strip_html_basic_empty_string() -> None:
    assert browse_mod._strip_html_basic("") == ""


def test_truncate_short_string_unchanged() -> None:
    assert browse_mod._truncate("short", 80) == "short"


def test_truncate_long_string_adds_ellipsis() -> None:
    long = "x" * 100
    result = browse_mod._truncate(long, 80)
    assert len(result) == 80
    assert result.endswith("\u2026")


def test_queue_labels_mapping() -> None:
    assert browse_mod.QUEUE_LABELS[0] == "New"
    assert browse_mod.QUEUE_LABELS[1] == "Learn"
    assert browse_mod.QUEUE_LABELS[2] == "Review"
    assert browse_mod.QUEUE_LABELS[-1] == "Suspended"
    assert browse_mod.QUEUE_LABELS[-2] == "Buried"


def test_format_card_detail_includes_all_info() -> None:
    card = {
        "cardId": 42,
        "note": 100,
        "deckName": "Test",
        "notetype_name": "Basic",
        "ord": 0,
        "type": 1,
        "queue": 0,
        "due_info": {"kind": "new_position", "raw": 7},
        "interval": 0,
        "factor": 2500,
        "reps": 0,
        "lapses": 0,
        "flags": 0,
        "fields": ["<b>Q</b>", "A"],
        "field_names": ["Front", "Back"],
        "tags": ["tag1", "tag2"],
    }
    text = _render(browse_mod._format_card_detail(card))
    assert re.search(r"Deck\s+Test", text)
    assert re.search(r"Notetype\s+Basic", text)
    assert re.search(r"Queue\s+New", text)
    assert re.search(r"Due\s+new card #7", text)
    assert re.search(r"Ease\s+250%", text)
    # Fields are shown by name, markup stripped.
    assert re.search(r"Front\s+Q\b", text)
    assert re.search(r"Back\s+A\b", text)
    assert re.search(r"Tags\s+tag1, tag2", text)
    assert "card 42" in text and "note 100" in text
    # Internals and raw dicts are not dumped on the user.
    for noise in ("Ord", "{'kind'", "Flags"):
        assert noise not in text


def test_format_card_detail_no_tags_or_fields() -> None:
    card: dict[str, Any] = {"cardId": 1, "queue": 2}
    text = _render(browse_mod._format_card_detail(card))
    assert "card 1" in text
    assert "Tags" not in text
    assert "FIELDS" not in text


def test_format_card_detail_wraps_long_fields_under_the_value_column() -> None:
    card = {"cardId": 1, "queue": 2, "fields": ["word " * 30], "field_names": ["Front"]}
    lines = _render(browse_mod._format_card_detail(card), width=50).splitlines()
    field_lines = [ln for ln in lines if "word" in ln]
    assert len(field_lines) > 1
    # Continuation lines hang under the value, not back at the label column.
    first_col = field_lines[0].index("word")
    assert all(ln.index("word") == first_col for ln in field_lines)


def test_format_card_detail_shows_the_flag_by_name_only_when_set() -> None:
    assert "Flag" not in _render(browse_mod._format_card_detail({"cardId": 1, "flags": 0}))
    assert re.search(
        r"Flag\s+Red", _render(browse_mod._format_card_detail({"cardId": 1, "flags": 1}))
    )
    # Only the low three bits are the colour; the rest are other Anki markers.
    assert re.search(
        r"Flag\s+Blue", _render(browse_mod._format_card_detail({"cardId": 1, "flags": 8 | 4}))
    )
    assert "Flag" not in _render(browse_mod._format_card_detail({"cardId": 1, "flags": 8}))


@pytest.mark.parametrize(
    ("days", "expected"),
    [
        (0, "today"),
        (1, "tomorrow"),
        (-1, "yesterday"),
        (5, "in 5 days"),
        (-354, "354 days overdue"),
    ],
)
def test_format_due_long_review_days(days: int, expected: str) -> None:
    card = {
        "queue": 2,
        "due_info": {"kind": "review_day_index", "days_from_today": days, "epoch_secs": 1761345000},
    }
    out = browse_mod._format_due_long(card)
    assert out.endswith(expected)
    assert re.match(r"\d{4}-\d{2}-\d{2} · ", out)


def test_format_due_long_special_queues() -> None:
    assert browse_mod._format_due_long({"queue": -1}) == "suspended"
    assert browse_mod._format_due_long({"queue": -2}) == "buried"
    assert browse_mod._format_due_long({"queue": 2, "due_info": None}) == "-"


def test_browse_app_constructor() -> None:
    app = browse_mod.BrowseApp(backend=object(), query="deck:Test")
    assert app._query == "deck:Test"
    assert app._cards == []


def test_browse_app_constructor_default_query() -> None:
    app = browse_mod.BrowseApp(backend=object())
    assert app._query == ""


def test_extract_field_values_ankiconnect_mapping_by_order() -> None:
    card: dict[str, Any] = {
        "fields": {
            "Back": {"value": "A", "order": 1},
            "Front": {"value": "<b>Q</b>", "order": 0},
        }
    }

    assert browse_mod._extract_field_values(card) == ["<b>Q</b>", "A"]
    assert browse_mod._extract_front_back(card) == ("Q", "A")


def test_format_browser_row_uses_canonical_keys_and_accepts_mapping_fields() -> None:
    """Both backends emit ``notetype_name`` and a ``fields`` list (#30); the raw
    AnkiConnect ``fields`` mapping is still accepted for hand-built cards."""
    card: dict[str, Any] = {
        "deckName": "Default",
        "notetype_name": "Basic",
        "fields": {
            "Front": {"value": "<b>Hello</b> world", "order": 0},
            "Back": {"value": "Back side", "order": 1},
        },
        "queue": 2,
        "interval": 8,
        "due_info": "",
    }

    row = browse_mod._format_browser_row(card)
    # Column order is _BROWSE_COLUMNS: Question, Deck, Due, Ivl, Type (#79).
    assert row[0].plain == "Hello world"
    assert row[1].plain == "Default"
    assert row[3].plain == "8d"
    assert row[4].plain == "Basic"


def test_format_browser_row_shows_deck_leaf_and_fits_question_width() -> None:
    card: dict[str, Any] = {
        "deckName": "Languages::Japanese::Core 2k",
        "notetype_name": "Cloze",
        "fields": ["x" * 100, "back"],
        "queue": 0,
        "interval": 0,
        "due_info": {"kind": "new_position"},
    }
    row = browse_mod._format_browser_row(card, question_width=20)
    assert len(row[0].plain) == 20 and row[0].plain.endswith("\u2026")
    assert row[1].plain == "Core 2k"
    assert row[4].plain == "Cloze"


def test_question_width_absorbs_remaining_table_width() -> None:
    fixed = sum(browse_mod._FIXED_COLUMN_WIDTHS.values())
    padding = browse_mod._CELL_PADDING * len(browse_mod._BROWSE_COLUMNS)
    assert browse_mod._question_width(120) == 120 - fixed - padding - 1
    # Never below the floor, even when the table is absurdly narrow.
    assert browse_mod._question_width(10) == browse_mod._MIN_QUESTION_WIDTH


def test_extract_field_values_mapping_without_order_uses_values() -> None:
    card: dict[str, Any] = {
        "fields": {
            "Front": {"value": "Q"},
            "Back": {"value": "A"},
        }
    }

    assert browse_mod._extract_field_values(card) == ["Q", "A"]


def test_extract_field_values_mapping_plain_values() -> None:
    card: dict[str, Any] = {"fields": {"Front": "Q", "Back": "A"}}
    assert browse_mod._extract_field_values(card) == ["Q", "A"]


def test_format_card_detail_renders_mapping_fields() -> None:
    card: dict[str, Any] = {
        "cardId": 42,
        "queue": 2,
        "fields": {
            "Front": {"value": "<b>Q</b>", "order": 0},
            "Back": {"value": "A", "order": 1},
        },
    }

    text = _render(browse_mod._format_card_detail(card))
    assert re.search(r"\[0\]\s+Q\b", text)
    assert re.search(r"\[1\]\s+A\b", text)


def test_format_due_short_handles_day_learn_like_review(monkeypatch: pytest.MonkeyPatch) -> None:
    """Day-learn cards (#19) carry a day index + epoch, not an intraday epoch."""
    now = 1_700_000_000
    monkeypatch.setattr(utils_mod.time, "time", lambda: now)

    def card(kind: str, queue: int, **due_info: int) -> dict:
        return {"queue": queue, "due_info": {"kind": kind, "day_index": 5, **due_info}}

    # Preferred: the backend's relative day count.
    assert browse_mod._format_due_short(card("learn_day_index", 3, days_from_today=1)) == "tomorrow"
    assert (
        browse_mod._format_due_short(card("review_day_index", 2, days_from_today=1)) == "tomorrow"
    )
    assert browse_mod._format_due_short(card("review_day_index", 2, days_from_today=0)) == "today"
    assert browse_mod._format_due_short(card("review_day_index", 2, days_from_today=-3)) == "today"
    assert browse_mod._format_due_short(card("review_day_index", 2, days_from_today=4)) == "4d"

    intraday = {"queue": 1, "due_info": {"kind": "learn_epoch_secs", "epoch_secs": now + 600}}
    assert browse_mod._format_due_short(intraday) == "10m"


class _CaptureStatic:
    def __init__(self, selector: str, sink: dict[str, Any]) -> None:
        self._selector = selector
        self._sink = sink

    def update(self, value: Any) -> None:
        self._sink[self._selector] = value


def _capture_updates(app: browse_mod.BrowseApp) -> dict[str, Any]:
    sink: dict[str, Any] = {}
    app.query_one = lambda sel, *a, **k: _CaptureStatic(sel, sink)  # type: ignore[method-assign]
    return sink


def test_footer_legend_lists_only_actual_bindings() -> None:
    """Footer renders the ``show=True`` bindings, so that set is the legend."""
    shown = {
        b.key_display or b.key: b.description
        for b in (*browse_mod.BrowseApp.BINDINGS, *browse_mod.CardTable.BINDINGS)
        if b.show
    }

    assert shown == {
        "/": "Filter",
        "Enter": "Detail",
        "Space": "Mark",
        "s": "Suspend",
        "f": "Flag",
        "d": "Delete",
        "?": "Help",
        "q": "Quit",
    }
    # Every advertised binding resolves to a real action.
    for binding in browse_mod.BrowseApp.BINDINGS:
        name = binding.action.split("(")[0]
        assert hasattr(browse_mod.BrowseApp, f"action_{name}"), binding.action


def test_browse_has_no_edit_binding_or_stub_action() -> None:
    actions = {b.action for b in browse_mod.BrowseApp.BINDINGS}
    assert "edit_selected" not in actions
    assert not hasattr(browse_mod.BrowseApp, "action_edit_selected")


def test_format_due_short_epoch_fallback_rounds_up_to_the_due_day(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#21: epoch_secs is the *start* of the due scheduling day. A rollover 21 h
    away is tomorrow, and flooring (epoch - now) // 86400 wrongly said today."""
    now = 1_700_000_000
    monkeypatch.setattr(utils_mod.time, "time", lambda: now)

    def review(epoch: int) -> dict:
        return {
            "queue": 2,
            "due_info": {"kind": "review_day_index", "day_index": 5, "epoch_secs": epoch},
        }

    assert browse_mod._format_due_short(review(now + 21 * 3600)) == "tomorrow"
    assert browse_mod._format_due_short(review(now + 86_400)) == "tomorrow"
    assert browse_mod._format_due_short(review(now + 86_400 + 60)) == "2d"
    assert browse_mod._format_due_short(review(now - 3600)) == "today"  # started already
    assert browse_mod._format_due_short(review(now - 5 * 86_400)) == "today"  # overdue


def test_cloze_question_hides_the_answer_and_shows_hints() -> None:
    assert browse_mod._cloze_question("{{c1::Photosynthesis}} makes sugar") == "[...] makes sugar"
    assert browse_mod._cloze_question("{{c2::Paris::capital}}") == "[capital]"
    assert browse_mod._cloze_question("{{c1::a}} and {{c2::b}}") == "[...] and [...]"
    assert browse_mod._cloze_question("no cloze here") == "no cloze here"


def test_cloze_answer_reveals_every_cloze() -> None:
    assert browse_mod._cloze_answer("{{c1::a}} and {{c2::b::hint}}") == "a and b"


def test_cloze_helpers_are_linear_on_unclosed_delimiters() -> None:
    import time

    # Prefixing a valid cloze forces has_cloze() -> True so _cloze_question and
    # _cloze_answer both run over the unclosed tail.
    tail = "{{c1::" * 4_000
    payload = "{{c1::ok}} " + tail
    t0 = time.perf_counter()
    front, back = browse_mod._extract_front_back({"fields": [payload, ""]})
    assert time.perf_counter() - t0 < 0.5
    assert front == "[...] " + tail
    assert back == "ok " + tail

    # >4,300-digit cloze indices must not crash browse rendering.
    huge = "{{c" + "1" * 4_301 + "::answer}}"
    assert browse_mod._extract_front_back({"fields": [huge, ""]}) == (huge, "")


def test_front_back_for_cloze_notes_uses_the_cloze_view() -> None:
    card = {"fields": ["<b>{{c1::Mitochondria}}</b> make ATP", "Extra detail"]}
    front, back = browse_mod._extract_front_back(card)
    assert front == "[...] make ATP"
    assert back == "Mitochondria make ATP\n\nExtra detail"
    # A normal note is untouched.
    assert browse_mod._extract_front_back({"fields": ["Q", "A"]}) == ("Q", "A")


def test_browser_row_shows_cloze_as_brackets_and_marks_flagged_cards() -> None:
    row = browse_mod._format_browser_row({"fields": ["{{c1::Paris}} is a city"], "flags": 0})
    assert row[0].plain == "[...] is a city"

    flagged = browse_mod._format_browser_row({"fields": ["Q"], "flags": 1}, question_width=20)
    assert flagged[0].plain == "\u2691 Q"


def test_browser_row_marks_ticked_cards_before_the_flag() -> None:
    card = {"fields": ["Q"], "flags": 2}
    both = browse_mod._format_browser_row(card, question_width=20, marked=True)
    assert both[0].plain == "\u2713 \u2691 Q"
    only_mark = browse_mod._format_browser_row({"fields": ["Q"]}, question_width=20, marked=True)
    assert only_mark[0].plain == "\u2713 Q"
    # The prefix comes out of the column's width, so the cell never overflows it.
    long = browse_mod._format_browser_row(
        {"fields": ["x" * 50], "flags": 1}, question_width=20, marked=True
    )
    assert len(long[0].plain) == 20
