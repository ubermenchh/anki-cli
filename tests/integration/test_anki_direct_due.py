from __future__ import annotations

from pathlib import Path

import pytest

import anki_cli.db.cards as cards_mod
from anki_cli.db.store import AnkiDirectStore
from tests.conftest import new_collection

_FIXED_NOW_SEC = 1_700_000_000.0  # day 19675 from epoch (crt = 0)
_TYPE_FOR_QUEUE = {0: 0, 1: 1, 2: 2, 3: 1}


@pytest.fixture(autouse=True)
def _pin_clock(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cards_mod.time, "time", lambda: _FIXED_NOW_SEC)


def _make_store(
    tmp_path: Path,
    *,
    decks: list[tuple[int, str]],
    cards: list[tuple[int, int, int, int]],
) -> AnkiDirectStore:
    """``cards`` rows are ``(id, did, queue, due)``; ``type`` follows ``queue`` the
    way Anki sets it for an unsuspended card (suspended/buried -> new)."""
    col = new_collection(tmp_path / "collection.anki2", seed=False)
    for did, name in decks:
        col.insert_deck(id=did, name=name)
    col.insert_notetype(id=10, name="Basic", fields=["Front", "Back"])
    col.insert_note(id=1000, fields=["Q", "A"])
    for cid, did, queue, due in cards:
        col.insert_card(
            id=cid, nid=1000, did=did, queue=queue, due=due, type=_TYPE_FOR_QUEUE.get(queue, 0)
        )
    return col.store(writable=False)


def test_get_due_counts_all_decks_counts_only_due_cards(tmp_path: Path) -> None:
    store = _make_store(
        tmp_path,
        decks=[(1, "DeckA"), (2, "DeckB")],
        cards=[
            (1, 1, 0, 999),  # new (always counted)
            (2, 1, 1, 0),  # intraday learn due (epoch)
            (3, 1, 1, 10**12),  # intraday learn not due
            (4, 1, 3, 0),  # day-learn due (day index 0)
            (7, 1, 3, 10**6),  # day-learn not due (day index far ahead) -- #19
            (5, 2, 2, 0),  # review due
            (6, 2, 2, 10**9),  # review not due
        ],
    )

    assert store.get_due_counts() == {
        "new": 1,
        "learn": 2,
        "review": 1,
        "total": 4,
    }


def test_get_due_counts_deck_filter_includes_children_like_anki(tmp_path: Path) -> None:
    """``--deck DeckA`` covers ``DeckA::Child`` (Anki's deck list / ``deck:`` search),
    but not ``DeckAB`` — the child separator is ``::``, not a name prefix."""
    store = _make_store(
        tmp_path,
        decks=[(1, "DeckA"), (2, "DeckA::Child"), (3, "DeckB"), (4, "DeckAB")],
        cards=[
            (1, 1, 0, 0),  # DeckA new
            (2, 1, 1, 0),  # DeckA learn due
            (3, 2, 2, 0),  # DeckA::Child review due -> counted under DeckA
            (4, 3, 0, 0),  # DeckB new
            (5, 4, 0, 0),  # DeckAB new -> not DeckA
        ],
    )

    assert store.get_due_counts(deck="DeckA") == {
        "new": 1,
        "learn": 1,
        "review": 1,
        "total": 3,
    }
    # The child on its own is still addressable.
    assert store.get_due_counts(deck="DeckA::Child")["total"] == 1
    # Deck names are unique case-insensitively in Anki.
    assert store.get_due_counts(deck="decka")["total"] == 3

    assert store.get_due_counts(deck="MissingDeck") == {
        "new": 0,
        "learn": 0,
        "review": 0,
        "total": 0,
    }


def test_leaf_filter_uses_one_id_and_missing_deck_matches_no_card(tmp_path: Path) -> None:
    store = _make_store(tmp_path, decks=[(-1, "Other"), (2, "Leaf")], cards=[(1, -1, 0, 1)])
    with store._connect() as conn:
        # A single did lets ix_cards_sched supply due order without a temporary sort.
        assert store._deck_filter(conn, "Leaf") == (" AND did = ?", (2,))
    assert store.get_due_counts(deck="Missing")["total"] == 0


def test_get_due_counts_deck_filter_escapes_like_metacharacters(tmp_path: Path) -> None:
    store = _make_store(
        tmp_path,
        decks=[(1, "100%"), (2, "100%::Sub"), (3, "100X::Sub"), (4, "100_"), (5, "100Y::Sub")],
        cards=[(i, i, 0, 0) for i in range(1, 6)],
    )

    # Unescaped ``%`` would also pull 100X::Sub and 100Y::Sub; unescaped ``_``
    # would pull 100Y::Sub.
    assert store.get_due_counts(deck="100%")["new"] == 2
    assert store.get_due_counts(deck="100_")["new"] == 1


def test_get_next_due_card_prefers_learning_before_review_and_new(tmp_path: Path) -> None:
    store = _make_store(
        tmp_path,
        decks=[(1, "DeckA")],
        cards=[
            (10, 1, 2, 0),  # review due
            (11, 1, 0, 0),  # new
            (12, 1, 1, 100),  # learn due (should win by priority)
        ],
    )

    assert store.get_next_due_card() == {"card_id": 12, "kind": "learn_due"}


def test_get_next_due_card_learning_uses_due_then_id_order(tmp_path: Path) -> None:
    # crt = 0, so a day-learn (queue 3) due of N means epoch N * 86400.
    store = _make_store(
        tmp_path,
        decks=[(1, "DeckA")],
        cards=[
            (50, 1, 1, 86_400 * 2),  # intraday learn, epoch = day 2
            (40, 1, 1, 86_400 * 2),  # same instant, lower id -> should win
            (30, 1, 3, 3),  # day-learn due day 3 (later than day 2)
            (60, 1, 1, 86_400 * 4),  # intraday learn, day 4
        ],
    )

    assert store.get_next_due_card() == {"card_id": 40, "kind": "learn_due"}


def test_get_next_due_card_orders_day_learn_by_absolute_time(tmp_path: Path) -> None:
    """Regression for #19: a day-learn due is a day index, not an epoch."""
    store = _make_store(
        tmp_path,
        decks=[(1, "DeckA")],
        cards=[
            (50, 1, 1, 86_400 * 5),  # intraday learn due on day 5
            (40, 1, 3, 1),  # day-learn due on day 1 -> earlier, wins
        ],
    )

    assert store.get_next_due_card() == {"card_id": 40, "kind": "learn_due"}


def test_get_next_due_card_skips_day_learn_not_yet_due(tmp_path: Path) -> None:
    """A day-learn card 30 days out must not be treated as an epoch from 1970."""
    store = _make_store(
        tmp_path,
        decks=[(1, "DeckA")],
        cards=[
            (40, 1, 3, 10**6),  # day index far in the future
            (10, 1, 2, 0),  # review due today
        ],
    )

    assert store.get_next_due_card() == {"card_id": 10, "kind": "review_due"}


def test_get_next_due_card_falls_back_review_then_new(tmp_path: Path) -> None:
    store_review = _make_store(
        tmp_path / "review_case",
        decks=[(1, "DeckA")],
        cards=[
            (20, 1, 1, 10**12),  # learn not due
            (21, 1, 2, 0),  # review due
            (22, 1, 0, 0),  # new
        ],
    )
    assert store_review.get_next_due_card() == {"card_id": 21, "kind": "review_due"}

    store_new = _make_store(
        tmp_path / "new_case",
        decks=[(1, "DeckA")],
        cards=[
            (30, 1, 1, 10**12),  # learn not due
            (31, 1, 2, 10**9),  # review not due
            (32, 1, 0, 5),  # new
        ],
    )
    assert store_new.get_next_due_card() == {"card_id": 32, "kind": "new"}


def test_get_next_due_card_returns_none_when_no_candidates(tmp_path: Path) -> None:
    store = _make_store(
        tmp_path,
        decks=[(1, "DeckA")],
        cards=[
            (40, 1, 1, 10**12),  # learn not due
            (41, 1, 2, 10**9),  # review not due
        ],
    )

    assert store.get_next_due_card() == {"card_id": None, "kind": "none"}
    assert store.get_next_due_card(deck="MissingDeck") == {"card_id": None, "kind": "none"}


def test_get_next_due_card_respects_deck_filter(tmp_path: Path) -> None:
    store = _make_store(
        tmp_path,
        decks=[(1, "DeckA"), (2, "DeckB")],
        cards=[
            (100, 1, 1, 0),  # DeckA learn due
            (200, 2, 1, 0),  # DeckB learn due
        ],
    )

    assert store.get_next_due_card(deck="DeckB") == {"card_id": 200, "kind": "learn_due"}
