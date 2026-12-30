"""Pure encode/decode helpers: protobuf blobs, the ``\\x1f`` field separator,
Anki's tag string, checksums (rslib ``field_checksum``), ``cards.data`` JSON.

Nothing here touches the database; ``CodecMixin`` is the bottom of the store's
mixin stack and depends on no other mixin.
"""

from __future__ import annotations

import json
import re
from collections.abc import Sequence
from hashlib import sha1
from html.entities import name2codepoint
from typing import Any, cast

from anki_cli.core.due import decode_due, decode_left
from anki_cli.db.timing import SchedTiming
from anki_cli.models.output import JSONValue
from anki_cli.proto.anki.deck_config import DeckConfigConfig
from anki_cli.proto.anki.decks import DeckCommon, DeckKindContainer
from anki_cli.proto.anki.notetypes import (
    NotetypeConfig,
    NotetypeFieldConfig,
    NotetypeTemplateConfig,
)

# ASCII-only case-folding table so length and character offsets stay 1:1 with
# the original string (``str.lower()`` can expand characters such as ``İ``).
_ASCII_LOWER = str.maketrans(
    "ABCDEFGHIJKLMNOPQRSTUVWXYZ",
    "abcdefghijklmnopqrstuvwxyz",
)

# Media tag names whose ``src``/``data`` attribute contributes its filename to
# the checksum text (rslib ``HTML_MEDIA_TAGS``).
_MEDIA_TAG_NAMES = ("img", "audio", "video", "object", "source")
_MEDIA_ATTR_NAMES = ("src", "data")


def _is_word_char(ch: str) -> bool:
    return ch == "_" or ch.isalnum()


def _replace_media_tags_linear(text: str) -> str:
    """Linear-time replacement for rslib ``HTML_MEDIA_TAGS``.

    Replaces ``<img|audio|video|object|source ... src|data=...>`` with the
    attribute value surrounded by spaces. Output matches the rslib regex on
    valid HTML; like the previous regex, unbalanced quotes inside a media tag
    are an accepted divergence in exchange for guaranteed O(n) scanning (note
    that an unbalanced quote in one media tag can pair with quotes in later
    tags, since quoted attributes are allowed to span ``>``).
    """
    last_gt = text.rfind(">")
    if last_gt == -1:
        return text

    low = text.translate(_ASCII_LOWER)
    n = len(text)
    out: list[str] = []
    i = 0
    no_quote_before_gt = {'"': False, "'": False}

    while i < n:
        lt = text.find("<", i, last_gt)
        if lt == -1:
            out.append(text[i:])
            break

        tag_len = 0
        for name in _MEDIA_TAG_NAMES:
            if low.startswith(name, lt + 1):
                after = lt + 1 + len(name)
                if after < n and not _is_word_char(text[after]):
                    tag_len = len(name)
                    break

        if tag_len == 0:
            out.append(text[i : lt + 1])
            i = lt + 1
            continue

        # Scan the tag body forward once: disjointly advance across unquoted
        # chars and quoted strings, looking for ``\b(?:src|data)\b=`` followed
        # by a non-empty value and closing ``>``.
        pos = lt + 1 + tag_len
        matched_end = -1
        matched_val = ""
        # Start at least one character after the tag name (matching ``+?``).
        first_char_consumed = False

        while pos <= last_gt:
            ch = text[pos]
            if ch == ">":
                pos += 1
                break
            if ch == '"' or ch == "'":
                close_q = text.find(ch, pos + 1)
                if close_q == -1:
                    # Last occurrence of this quote in the entire string; emit
                    # through it so no subsequent iteration rescans to EOF.
                    pos += 1
                    break
                pos = close_q + 1
                first_char_consumed = True
                continue

            if first_char_consumed and not _is_word_char(text[pos - 1]):
                attr_len = 0
                for attr in _MEDIA_ATTR_NAMES:
                    end_attr = pos + len(attr)
                    if low.startswith(attr, pos) and end_attr < n and text[end_attr] == "=":
                        attr_len = len(attr)
                        break

                if attr_len:
                    val_start = pos + attr_len + 1
                    if val_start < n:
                        vch = text[val_start]
                        if vch == '"' or vch == "'":
                            close_q = (
                                -1
                                if no_quote_before_gt[vch]
                                else text.find(vch, val_start + 1, last_gt)
                            )
                            if close_q == -1:
                                no_quote_before_gt[vch] = True
                            elif close_q > val_start + 1:
                                gt = text.find(">", close_q + 1)
                                matched_val = text[val_start + 1 : close_q]
                                matched_end = gt + 1
                                break
                        # Fall through on empty/unclosed quotes to match the
                        # unquoted regex branch.
                        if vch not in (" ", ">"):
                            if val_start + 1 > last_gt:
                                pos = n
                                break
                            gt = text.find(">", val_start + 1)
                            sp = text.find(" ", val_start + 1, gt)
                            end_val = sp if sp != -1 else gt
                            matched_val = text[val_start:end_val]
                            matched_end = gt + 1
                            break

            pos += 1
            first_char_consumed = True
        else:
            # Ran past last_gt (e.g. a quoted attribute spanned past it): no
            # closing '>' remains anywhere in the tail.
            pos = n

        if matched_end != -1:
            out.append(text[i:lt])
            out.append(f" {matched_val} ")
            i = matched_end
        else:
            out.append(text[i:pos])
            i = pos

    return "".join(out)


def _strip_html_tags_linear(text: str) -> str:
    """Linear-time replacement for rslib ``HTML`` tag/comment/style/script removal.

    Match-equivalent to ``(<!--.*?-->)|(<style[^>]*>.*?</style>)|
    (<script[^>]*>.*?</script>)|(<.*?>)`` (case-insensitive, DOTALL) without
    quadratic rescanning on unclosed delimiters.
    """
    low = text.translate(_ASCII_LOWER)
    n = len(text)
    out: list[str] = []
    i = 0
    no_comment_end = False
    no_style_end = False
    no_script_end = False
    no_gt = False

    while i < n:
        lt = text.find("<", i)
        if lt == -1:
            out.append(text[i:])
            break
        out.append(text[i:lt])

        if not no_comment_end and text.startswith("<!--", lt):
            end = text.find("-->", lt + 4)
            if end != -1:
                i = end + 3
                continue
            no_comment_end = True

        if not no_style_end and not no_gt and low.startswith("<style", lt):
            gt = text.find(">", lt + 6)
            if gt == -1:
                no_gt = True
            else:
                end = low.find("</style>", gt + 1)
                if end != -1:
                    i = end + 8
                    continue
                no_style_end = True

        if not no_script_end and not no_gt and low.startswith("<script", lt):
            gt = text.find(">", lt + 7)
            if gt == -1:
                no_gt = True
            else:
                end = low.find("</script>", gt + 1)
                if end != -1:
                    i = end + 9
                    continue
                no_script_end = True

        if not no_gt:
            gt = text.find(">", lt + 1)
            if gt != -1:
                i = gt + 1
                continue
            no_gt = True

        out.append(text[lt:])
        break

    return "".join(out)


# rslib ``decode_entities``: htmlescape::decode_html is all-or-nothing — any
# malformed entity (bare '&', unknown name, bad numeric escape) errs and the
# ORIGINAL text is kept, so Python's lenient ``html.unescape`` cannot be used:
# it decodes what it can and also accepts HTML5 legacy no-semicolon forms
# (``&nbsp``/``&amp``/``&copy``) that htmlescape rejects.
_ENTITY_RE = re.compile(r"&(#[0-9]+|#x[0-9a-fA-F]+|[A-Za-z][A-Za-z0-9]*);")


def _decode_entities_strict(text: str) -> str:
    """Decode entities with htmlescape semantics: all-or-nothing.

    Faithfulness notes, verified against htmlescape's ``decode.rs``:

    - ``&#x`` is lowercase-only upstream (``&#X41;`` → MalformedNumEscape).
    - Numeric escapes resolving to UTF-16 surrogates (``&#xD800;``) err via
      ``char::from_u32`` → InvalidCharacter; Python's ``chr`` would accept them
      and then crash the UTF-8 encode downstream.
    - Named entities use the HTML4 table (``name2codepoint``), which matches
      htmlescape's ``NAMED_ENTITIES`` exactly (252 names, same codepoints);
      HTML5-only names like ``&check;`` err → UnknownEntity.
    """
    if "&" not in text:
        return text
    # A '&' not part of a well-formed entity errs → keep the text as-is.
    if "&" in _ENTITY_RE.sub("", text):
        return text

    def _one(match: re.Match[str]) -> str:
        body = match.group(1)
        if body[0] == "#":
            cp = int(body[2:], 16) if body[1] == "x" else int(body[1:])
            if 0xD800 <= cp <= 0xDFFF:
                raise ValueError("surrogate code point")
            return chr(cp)
        return chr(name2codepoint[body])

    try:
        return _ENTITY_RE.sub(_one, text).replace("\xa0", " ")
    except (KeyError, ValueError, OverflowError):
        return text


def strip_html_preserving_media_filenames(text: str) -> str:
    """Port of rslib ``strip_html_preserving_media_filenames``.

    Media tags (``img``/``audio``/``video``/``object``/``source``) are replaced
    by their ``src``/``data`` filename surrounded by spaces, remaining markup is
    removed, and entities are decoded. ``<b>Q</b>`` therefore checksums
    identically to ``Q``.
    """
    # Mirrors rslib's borrowed-Cow fast path: no markup → nothing to strip.
    stripped = text
    if "<" in stripped:
        stripped = _replace_media_tags_linear(stripped)
        stripped = _strip_html_tags_linear(stripped)
    if "&" in stripped:
        stripped = _decode_entities_strict(stripped)
    return stripped


class CodecMixin:
    """Stateless conversions shared by every other mixin."""

    def _split_fields(self, value: str) -> list[str]:
        return value.split("\x1f") if value else []

    def _parse_tags(self, value: str) -> list[str]:
        stripped = value.strip()
        if not stripped:
            return []
        return [part for part in stripped.split(" ") if part]

    def _coerce_int_value(self, value: JSONValue) -> int | None:
        if isinstance(value, bool):
            return int(value)
        if isinstance(value, int):
            return value
        if isinstance(value, float):
            return int(value)
        if isinstance(value, str):
            try:
                return int(value)
            except ValueError:
                return None
        return None

    def _coerce_float_value(self, value: JSONValue) -> float | None:
        if isinstance(value, bool):
            return float(int(value))
        if isinstance(value, (int, float)):
            return float(value)
        if isinstance(value, str):
            try:
                return float(value)
            except ValueError:
                return None
        return None

    def _coerce_float_list(self, value: JSONValue) -> list[float]:
        if isinstance(value, str):
            parts = [part.strip() for part in value.split(",") if part.strip()]
            return [float(part) for part in parts]
        if isinstance(value, Sequence) and not isinstance(value, (str, bytes, bytearray)):
            output: list[float] = []
            for item in value:
                parsed = self._coerce_float_value(cast(JSONValue, item))
                if parsed is None:
                    raise ValueError("Step values must be numeric.")
                output.append(parsed)
            return output
        raise ValueError("Step list must be comma-separated string or list of numbers.")

    def _deck_config_to_dict(self, cfg: DeckConfigConfig) -> dict[str, JSONValue]:
        return {
            "new_per_day": int(cfg.new_per_day),
            "reviews_per_day": int(cfg.reviews_per_day),
            "desired_retention": float(cfg.desired_retention),
            "maximum_review_interval": int(cfg.maximum_review_interval),
            "learn_steps": [float(step) for step in cfg.learn_steps],
            "relearn_steps": [float(step) for step in cfg.relearn_steps],
        }

    @staticmethod
    def _field_checksum(first_field: str) -> int:
        # Anki hashes the *text* of the first field, not its markup (rslib
        # ``field_checksum`` over ``strip_html_preserving_media_filenames``), so
        # CLI-written notes checksum identically to Anki-written ones.
        return CodecMixin._checksum_of_stripped(strip_html_preserving_media_filenames(first_field))

    @staticmethod
    def _checksum_of_stripped(stripped_first_field: str) -> int:
        """rslib ``field_checksum``: first 32 bits of the SHA-1 of the stripped text."""
        digest = sha1(stripped_first_field.encode("utf-8")).hexdigest()
        return int(digest[:8], 16)

    @staticmethod
    def _sort_field_value(values: list[str], sort_idx: int) -> str:
        """``notes.sfld`` as Anki writes it (rslib ``Note::prepare_for_update``):
        the sort field with markup stripped, so the browser sorts ``<b>Zebra</b>``
        under Z and Check Database has nothing to rewrite. Falls back to the
        first field when the notetype's sort index is out of range."""
        if not values:
            return ""
        idx = sort_idx if 0 <= sort_idx < len(values) else 0
        return strip_html_preserving_media_filenames(values[idx])

    def _coerce_tags(self, value: JSONValue) -> list[str]:
        if isinstance(value, list):
            return [str(item).strip() for item in value if str(item).strip()]
        if isinstance(value, str):
            return [part for part in value.replace(",", " ").split(" ") if part.strip()]
        return []

    def _format_tags(self, tags: list[str]) -> str:
        normalized = sorted({tag.strip() for tag in tags if tag.strip()}, key=str.lower)
        if not normalized:
            return ""
        return f" {' '.join(normalized)} "

    def _build_guid(self, note_id: int) -> str:
        base = f"{note_id:x}"
        return f"ankicli-{base[-10:]}"

    def _decode_message(self, message: Any, blob: bytes, *, context: str) -> Any:
        try:
            return message.parse(blob)
        except Exception as exc:
            raise ValueError(
                f"Failed to decode protobuf for {context} ({len(blob)} bytes)."
            ) from exc

    def _decode_notetype_config(self, blob: bytes, *, ntid: int) -> NotetypeConfig:
        return self._decode_message(
            NotetypeConfig(),
            blob,
            context=f"notetypes.config ntid={ntid}",
        )

    def _decode_field_config(self, blob: bytes, *, ntid: int, ord_: int) -> NotetypeFieldConfig:
        return self._decode_message(
            NotetypeFieldConfig(),
            blob,
            context=f"fields.config ntid={ntid} ord={ord_}",
        )

    def _decode_template_config(
        self, blob: bytes, *, ntid: int, ord_: int
    ) -> NotetypeTemplateConfig:
        return self._decode_message(
            NotetypeTemplateConfig(),
            blob,
            context=f"templates.config ntid={ntid} ord={ord_}",
        )

    def _decode_deck_common(self, blob: bytes, *, did: int) -> DeckCommon:
        return self._decode_message(
            DeckCommon(),
            blob,
            context=f"decks.common did={did}",
        )

    def _decode_deck_kind(self, blob: bytes, *, did: int) -> DeckKindContainer:
        return self._decode_message(
            DeckKindContainer(),
            blob,
            context=f"decks.kind did={did}",
        )

    def _decode_deck_config(self, blob: bytes, *, dcid: int) -> DeckConfigConfig:
        return self._decode_message(
            DeckConfigConfig(),
            blob,
            context=f"deck_config.config id={dcid}",
        )

    def _decode_due(
        self,
        *,
        card_type: int,
        queue: int,
        due_raw: int,
        timing: SchedTiming | None,
    ) -> dict[str, JSONValue]:
        return decode_due(card_type=card_type, queue=queue, due_raw=due_raw, timing=timing)

    def _decode_left(self, left_raw: int) -> dict[str, int]:
        return decode_left(left_raw)

    def _parse_card_data(self, raw: str) -> JSONValue:
        stripped = raw.strip()
        if not stripped:
            return {}

        try:
            parsed = json.loads(stripped)
        except json.JSONDecodeError:
            return raw

        if isinstance(parsed, (dict, list, str, int, float, bool)) or parsed is None:
            return parsed
        return raw
