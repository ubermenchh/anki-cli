"""Bulk writes must fit older SQLite variable limits without splitting the transaction."""

from __future__ import annotations

import sqlite3
import time
from contextlib import closing
from pathlib import Path

import pytest

from anki_cli.db.deck_names import deck_human_to_native
from tests.conftest import Collection, filtered_deck_kind, new_collection, normal_deck_kind

N = 1007
IDS = list(range(1, N + 1))
CARD_IDS = [10_000 + i for i in IDS]


@pytest.fixture(autouse=True)
def _legacy_variable_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    connect = sqlite3.connect

    def limited_connect(*args, **kwargs):
        conn = connect(*args, **kwargs)
        conn.setlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER, 999)
        return conn

    monkeypatch.setattr(sqlite3, "connect", limited_connect)


@pytest.fixture
def bulk(tmp_path: Path) -> Collection:
    col = new_collection(tmp_path / "collection.anki2")
    with closing(col.connect()) as conn, conn:
        conn.executemany(
            "INSERT INTO notes (id, guid, mid, mod, usn, tags, flds, sfld, csum, flags, data) "
            "VALUES (?, ?, 10, 1, 0, ' keep ', 'a'||char(31)||'b', 'a', 0, 0, '')",
            [(i, f"guid-{i}") for i in IDS],
        )
        conn.executemany(
            "INSERT INTO cards (id, nid, did, ord, mod, usn, type, queue, due, ivl, factor, "
            "reps, lapses, left, odue, odid, flags, data) "
            "VALUES (?, ?, 1, 0, 1, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, '{}')",
            zip(CARD_IDS, IDS, strict=True),
        )
    return col


def test_card_writes(bulk: Collection, monkeypatch: pytest.MonkeyPatch) -> None:
    now = 1_000_000
    monkeypatch.setattr(time, "time", lambda: now)
    bulk.insert_deck(id=2, name="Target")
    store = bulk.store()
    ids = [CARD_IDS[-1], *CARD_IDS, 0, -1, CARD_IDS[-1] + 1]
    assert [card["cardId"] for card in store.get_cards(ids)] == [CARD_IDS[-1], *CARD_IDS[:-1]]
    assert store.move_cards(ids, "Target")["moved"] == N
    assert store.set_card_flag(ids, 3)["updated"] == N
    assert store.bury_cards(ids)["buried"] == N
    assert {row["queue"] for row in bulk.rows("cards")} == {-2}
    assert store.unbury_cards(card_ids=ids)["unburied"] == N
    assert {row["queue"] for row in bulk.rows("cards")} == {0}
    assert store.reschedule_cards(ids, 4)["rescheduled"] == N
    assert {row["due"] for row in bulk.rows("cards")} == {now // 86_400 + 4}
    assert store.suspend_cards(ids) == {"updated": N, "suspended": N, "card_ids": CARD_IDS}
    assert {row["queue"] for row in bulk.rows("cards")} == {-1}
    assert store.unsuspend_cards(ids) == {"updated": N, "unsuspended": N, "card_ids": CARD_IDS}
    cards = bulk.rows("cards")
    assert {(row["did"], row["flags"], row["ivl"], row["queue"], row["usn"]) for row in cards} == {
        (2, 3, 4, 2, -1)
    }
    assert all(row["mod"] > 1 for row in cards)
    bulk.assert_synced("cards", CARD_IDS[-1])


def test_late_batch_failure_rolls_back_all_batches(bulk: Collection) -> None:
    bulk.execute(
        f"CREATE TRIGGER fail_last BEFORE UPDATE ON cards WHEN OLD.id = {CARD_IDS[-1]} "
        "BEGIN SELECT RAISE(ABORT, 'last card'); END"
    )
    with pytest.raises(sqlite3.IntegrityError, match="last card"):
        bulk.store().set_card_flag(CARD_IDS, 5)
    assert not bulk.rows("cards", "flags != 0 OR usn = -1")
    bulk.assert_untouched()


def test_note_tags_and_deletion(bulk: Collection) -> None:
    bulk.insert_card(id=20_000, nid=N, ord=1)
    store = bulk.store()
    ids = [N + 1, *IDS, N, 0]
    assert [note["id"] for note in store.get_notes(ids)] == IDS
    assert store.add_tags(ids, ["extra"])["note_ids"] == IDS
    assert {row["tags"] for row in bulk.rows("notes")} == {" extra keep "}
    assert store.remove_tags(ids, ["EXTRA"])["note_ids"] == IDS
    assert {row["tags"] for row in bulk.rows("notes")} == {" keep "}
    assert store.delete_notes(ids) == {
        "requested": N + 1,
        "deleted_notes": N,
        "deleted_cards": N + 1,
        "missing_note_ids": [N + 1],
    }
    assert not bulk.ids("notes") and not bulk.ids("cards")
    assert bulk.graves() == [(i, 1, -1) for i in IDS] + [(i, 0, -1) for i in [*CARD_IDS, 20_000]]


def test_large_deck_subtree(tmp_path: Path) -> None:
    col = new_collection(tmp_path / "collection.anki2")
    col.insert_deck(id=2, name="Group")
    col.insert_filtered_deck(id=3, name="Other")
    with closing(col.connect()) as conn, conn:
        for prefix, start, kind in (
            ("normal", 10, normal_deck_kind()),
            ("filtered", 2000, filtered_deck_kind()),
        ):
            conn.executemany(
                "INSERT INTO decks (id, name, mtime_secs, usn, common, kind) "
                "VALUES (?, ?, 1, 0, ?, ?)",
                [(start + i, deck_human_to_native(f"Group::{prefix}{i}"), b"", kind) for i in IDS],
            )

    # A note spans chunks, another has a sibling outside the subtree.
    col.insert_note(id=1, fields=["a", "b"])
    col.insert_note(id=2, fields=["c", "d"])
    col.insert_card(id=1, nid=1, did=11, queue=-2, due=5)
    col.insert_card(id=2, nid=1, did=10 + N, ord=1, queue=-2, due=1)
    col.insert_card(id=3, nid=2, did=3, odid=10 + N, queue=-2)
    col.insert_card(id=4, nid=2, did=2000 + N, odid=1, ord=1, due=7, odue=9)
    col.insert_card(id=5, nid=2, did=2000 + N, odid=0, ord=2, due=12)
    store = col.store()
    assert store.unbury_cards("Missing") == {"unburied": 0, "deck": "Missing"}
    assert store.unbury_cards("Group")["unburied"] == 2
    assert store.get_due_counts("Group")["new"] == 4
    assert store.get_next_due_card("Group")["card_id"] == 2
    assert store.delete_deck("Group") == {
        "deck": "Group",
        "deleted": True,
        "deleted_decks": 2 * N + 1,
        "deleted_cards": 3,
        "deleted_notes": 1,
        "returned_cards": 2,
    }
    assert col.ids("decks") == [1, 3]
    assert col.ids("notes") == [2]
    assert col.ids("cards") == [4, 5]
    for card_id, due in ((4, 9), (5, 12)):
        card = col.assert_synced("cards", card_id)
        assert (card["did"], card["due"], card["odid"], card["odue"]) == (1, due, 0, 0)
    assert col.graves() == [
        (1, 0, -1),
        (1, 1, -1),
        (2, 0, -1),
        (2, 2, -1),
        (3, 0, -1),
        *((start + i, 2, -1) for start in (10, 2000) for i in IDS),
    ]
