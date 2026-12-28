"""Deck lookups shared by the card, note and scheduling paths: name -> id,
the subtree ``did IN (...)`` filter, and a deck's options preset.
"""

from __future__ import annotations

import sqlite3
from typing import NamedTuple

import betterproto

from anki_cli.db.connection import SQL_IN_CHUNK, ConnectionMixin
from anki_cli.db.deck_names import DECK_SEP_NATIVE, deck_human_to_native, deck_native_to_human
from anki_cli.models.output import JSONValue
from anki_cli.proto.anki.deck_config import DeckConfigConfig

_SUBTREE_WHERE = "name = ? OR (name > ? AND name < ?)"


class DeckSubtree(NamedTuple):
    """A deck and its descendants, as ``_deck_subtree`` found them."""

    name: str
    """The parent's name as stored, i.e. native ``\\x1f`` separators (the caller
    may have passed another case or ``::``)."""
    rows: list[sqlite3.Row]
    """``id, name, kind`` per deck, parents first (by name length, then name)."""


class DeckLookupMixin(ConnectionMixin):
    """Deck lookups shared by the card and note paths."""

    @staticmethod
    def _native_deck_name(conn: sqlite3.Connection, name: str) -> str:
        """The stored spelling of a typed deck name (``::`` -> ``\\x1f``).

        A component ending in ``:`` makes the human form ambiguous
        (``Ch 1:\\x1fVerbs`` reads ``Ch 1:::Verbs``, which a blind replace maps to
        ``Ch 1\\x1f:Verbs``), so a name with ``:::`` is matched against how each
        stored name reads back, and the plain conversion is only the fallback.
        """
        native = deck_human_to_native(name)
        if ":::" not in name:
            return native
        wanted = name.casefold()
        for row in conn.execute("SELECT name FROM decks"):
            stored = str(row[0])
            if deck_native_to_human(stored).casefold() == wanted:
                return stored
        return native

    def _deck_row(
        self, conn: sqlite3.Connection, name: str, columns: str = "id"
    ) -> sqlite3.Row | None:
        """One ``decks`` row by its typed name (any spelling of the separator)."""
        return conn.execute(
            f"SELECT {columns} FROM decks WHERE name = ?",
            (self._native_deck_name(conn, name.strip()),),
        ).fetchone()

    def _resolve_deck_id(self, conn: sqlite3.Connection, deck_name: str) -> int:
        row = self._deck_row(conn, deck_name)
        if row is None:
            raise LookupError(f"Deck not found: {deck_name}")
        return int(row["id"])

    def _subtree_bounds(self, conn: sqlite3.Connection, name: str) -> tuple[str, str, str] | None:
        """Canonical name and child range for ``_SUBTREE_WHERE``, or ``None`` if
        the parent doesn't exist. Reads and writes use the same bounds.

        The parent is matched the way Anki does: ``decks.name`` is ``COLLATE
        unicase``, so plain ``=`` folds case (including non-ASCII); an explicit
        ``COLLATE NOCASE`` would downgrade that to ASCII. Descendants use
        rslib's ``child_decks`` trick: ``name > 'P\\x1f' AND name < 'P\\x20'`` (the
        character after ``\\x1f``) selects exactly the names that start with
        ``P\\x1f`` under the column's collation. No ``LIKE``, so ``_`` and ``%`` in
        a deck name are literal and ``A_B`` never claims ``AXB\\x1fchild``; and the
        prefix is compared unicase, so a child written as ``lang::De`` still
        belongs to ``Lang`` (#73). ``name`` may use the human ``::`` form; it is
        converted to the stored ``\\x1f`` first (#75).
        """
        wanted = self._native_deck_name(conn, name.strip())
        if not wanted:
            return None
        parent = conn.execute("SELECT name FROM decks WHERE name = ?", (wanted,)).fetchone()
        if parent is None:
            return None
        canonical = str(parent["name"])
        return canonical, canonical + DECK_SEP_NATIVE, canonical + chr(ord(DECK_SEP_NATIVE) + 1)

    def _deck_subtree(self, conn: sqlite3.Connection, name: str) -> DeckSubtree | None:
        bounds = self._subtree_bounds(conn, name)
        if bounds is None:
            return None
        rows = conn.execute(
            f"SELECT id, name, kind FROM decks WHERE {_SUBTREE_WHERE} ORDER BY LENGTH(name), name",
            bounds,
        ).fetchall()
        return DeckSubtree(name=bounds[0], rows=rows)

    def _deck_filter(
        self,
        conn: sqlite3.Connection,
        deck: str | None,
    ) -> tuple[str, tuple[int, ...] | tuple[str, ...]]:
        """``AND did IN (...)`` for the deck and its children, like Anki's deck
        list and ``deck:`` search: ``--deck Japanese`` covers ``Japanese::Core``."""
        if deck is None:
            return "", ()

        bounds = self._subtree_bounds(conn, deck)
        if bounds is None:
            return " AND 1 = 0", ()

        rows = conn.execute(
            f"SELECT id FROM decks WHERE {_SUBTREE_WHERE} LIMIT ?",
            (*bounds, SQL_IN_CHUNK + 1),
        ).fetchall()
        if not rows:
            return " AND 1 = 0", ()
        if len(rows) == 1:
            # Let ix_cards_sched supply the due order for a leaf deck.
            return " AND did = ?", (int(rows[0]["id"]),)
        if len(rows) <= SQL_IN_CHUNK:
            ids = tuple(int(row["id"]) for row in rows)
            marks = ", ".join("?" for _ in ids)
            return f" AND did IN ({marks})", ids

        # Keep one global ORDER BY / LIMIT without binding an ID per child.
        return f" AND did IN (SELECT id FROM decks WHERE {_SUBTREE_WHERE})", bounds

    def _filtered_deck_reschedules(self, conn: sqlite3.Connection, did: int) -> bool | None:
        """``None`` if ``did`` is not a filtered deck, else its ``reschedule`` flag."""
        row = conn.execute("SELECT kind FROM decks WHERE id = ?", (did,)).fetchone()
        if row is None:
            return None
        kind = self._decode_deck_kind(bytes(row["kind"] or b""), did=did)
        kind_name, kind_msg = betterproto.which_one_of(kind, "kind")
        if kind_name != "filtered" or kind_msg is None:
            return None
        return bool(kind_msg.reschedule)

    def _read_deck_config_map(
        self,
        conn: sqlite3.Connection,
    ) -> dict[int, dict[str, JSONValue]]:
        rows = conn.execute(
            """
            SELECT id, name, config
            FROM deck_config
            ORDER BY id
            """
        ).fetchall()

        out: dict[int, dict[str, JSONValue]] = {}
        for row in rows:
            dcid = int(row["id"])
            cfg = self._decode_deck_config(bytes(row["config"] or b""), dcid=dcid)
            out[dcid] = {
                "id": dcid,
                "name": str(row["name"]),
                "new_per_day": int(cfg.new_per_day),
                "reviews_per_day": int(cfg.reviews_per_day),
                "desired_retention": float(cfg.desired_retention),
            }
        return out

    def _deck_config_for_deck(
        self, conn: sqlite3.Connection, deck_id: int
    ) -> tuple[DeckConfigConfig, float | None, bool]:
        """The deck's options preset, its retention override, and whether a config row exists."""
        deck_row = conn.execute("SELECT kind FROM decks WHERE id = ?", (deck_id,)).fetchone()
        config_id = 1
        deck_retention: float | None = None
        if deck_row is not None:
            kind = self._decode_deck_kind(bytes(deck_row["kind"] or b""), did=deck_id)
            kind_name, kind_msg = betterproto.which_one_of(kind, "kind")
            if kind_name == "normal" and kind_msg is not None:
                config_id = int(kind_msg.config_id or 1)
                deck_retention = (
                    float(kind_msg.desired_retention)
                    if kind_msg.desired_retention is not None
                    else None
                )

        cfg_row = conn.execute(
            "SELECT config FROM deck_config WHERE id = ?",
            (config_id,),
        ).fetchone()
        cfg = (
            self._decode_deck_config(bytes(cfg_row["config"] or b""), dcid=config_id)
            if cfg_row is not None
            else DeckConfigConfig()
        )
        return cfg, deck_retention, cfg_row is not None
