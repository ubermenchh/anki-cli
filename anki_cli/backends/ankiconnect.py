from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import Any, cast
from urllib.parse import urlparse

import httpx

from anki_cli.backends.normalize import (
    normalize_card,
    normalize_deck,
    normalize_note,
    normalize_notetype,
    ordered_fields,
)
from anki_cli.backends.protocol import AnkiBackend, BackendUnsupportedError, JSONValue

_LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1"}


class AnkiConnectError(RuntimeError):
    """Base error for AnkiConnect backend."""


class AnkiConnectUnavailableError(AnkiConnectError):
    """Raised when the local AnkiConnect service cannot be reached."""


class AnkiConnectProtocolError(AnkiConnectError):
    """Raised when AnkiConnect returns malformed payloads."""


class AnkiConnectAPIError(AnkiConnectError):
    """Raised when AnkiConnect returns an explicit API error."""

    def __init__(self, action: str, message: str) -> None:
        super().__init__(f"AnkiConnect action '{action}' failed: {message}")
        self.action = action
        self.api_message = message


# Actions whose replay cannot change the outcome: pure reads, and writes that
# set state rather than add to it. A request that fails with a dropped
# connection may or may not have been executed by Anki, so only these are
# retried (#32). Deliberately absent: addNote(s) (duplicates), guiAnswerCard
# (would rate the *next* card), model*Add (second add errors), deleteDecks.
_RETRY_SAFE_ACTIONS: frozenset[str] = frozenset(
    {
        # reads
        "version",
        "deckNames",
        "deckNamesAndIds",
        "getDecks",
        "getDeckConfig",
        "modelNames",
        "modelNamesAndIds",
        "modelFieldNames",
        "modelTemplates",
        "modelStyling",
        "findNotes",
        "notesInfo",
        "findCards",
        "cardsInfo",
        "getTags",
        "guiCurrentCard",
        "getReviewsOfCards",
        # idempotent writes
        "createDeck",
        "changeDeck",
        "suspend",
        "unsuspend",
        "setSpecificValueOfCard",
        "updateNoteFields",
        "updateModelTemplates",
        "updateModelStyling",
        "saveDeckConfig",
        "addTags",
        "removeTags",
        "forgetCards",
        "setDueDate",
    }
)


def _retry_safe(payload: Mapping[str, Any]) -> bool:
    action = payload.get("action")
    if action == "multi":
        params = payload.get("params") or {}
        actions = params.get("actions") if isinstance(params, Mapping) else None
        return isinstance(actions, list) and all(
            isinstance(sub, Mapping) and sub.get("action") in _RETRY_SAFE_ACTIONS for sub in actions
        )
    return action in _RETRY_SAFE_ACTIONS


_DECK_CONFIG_FIELDS: dict[str, tuple[str | None, str]] = {
    "new_per_day": ("new", "perDay"),
    "reviews_per_day": ("rev", "perDay"),
    "desired_retention": (None, "desiredRetention"),
    "maximum_review_interval": ("rev", "maxIvl"),
    "learn_steps": ("new", "delays"),
    "relearn_steps": ("lapse", "delays"),
}


def _normalize_deck_config(config: Mapping[str, JSONValue]) -> dict[str, JSONValue]:
    out: dict[str, JSONValue] = {}
    for key, (section, field) in _DECK_CONFIG_FIELDS.items():
        source: Mapping[str, JSONValue] = config
        if section is not None:
            nested = config.get(section, {})
            if not isinstance(nested, dict):
                raise AnkiConnectProtocolError(f"getDeckConfig.{section} must be an object.")
            source = nested
        value = source.get(field)
        if value is None:
            value = [] if key in ("learn_steps", "relearn_steps") else 0
        try:
            if key in ("learn_steps", "relearn_steps"):
                if not isinstance(value, list):
                    raise ValueError
                out[key] = [float(cast(Any, step)) for step in value]
            elif key == "desired_retention":
                out[key] = float(cast(Any, value))
            else:
                out[key] = int(cast(Any, value))
        except (TypeError, ValueError) as exc:
            raise AnkiConnectProtocolError(f"getDeckConfig contains invalid {key}.") from exc
    return out


def _tag_query(tag: str) -> str:
    escaped = tag.replace("\\", "\\\\")
    for char in ('"', "*", "_"):
        escaped = escaped.replace(char, "\\" + char)
    return f'tag:"{escaped}" -tag:"{escaped}::*"'


class AnkiConnectBackend(AnkiBackend):
    supports_scheduler_introspection = False

    name = "ankiconnect"
    API_VERSION = 6
    """The AnkiConnect API level every request is labelled with and the
    minimum ``version`` the server must report."""

    def __init__(
        self,
        *,
        url: str = "http://localhost:8765",
        timeout_seconds: float = 2.0,
        read_timeout_seconds: float = 30.0,
        api_version: int = API_VERSION,
        verify_version: bool = True,
        allow_non_localhost: bool = False,
        collection_path: Path | None = None,
        client: httpx.Client | None = None,
    ) -> None:
        self.collection_path = collection_path
        self._url = url
        self._api_version = api_version
        self._owns_client = client is None
        # Connect fast, read patiently: a ``findCards`` over a large collection
        # or an ``addNotes`` batch legitimately takes seconds inside Anki, and
        # one 2 s budget for both used to surface as "Timeout contacting
        # AnkiConnect" (#32). The client is reused across requests, so a
        # command that makes many calls pays for one TCP handshake.
        self._client = client or httpx.Client(
            timeout=httpx.Timeout(
                connect=timeout_seconds,
                read=read_timeout_seconds,
                write=read_timeout_seconds,
                pool=timeout_seconds,
            )
        )

        self._validate_url(url=url, allow_non_localhost=allow_non_localhost)

        if verify_version:
            try:
                self.check_version()
            except Exception:
                self.close()
                raise

    def close(self) -> None:
        if self._owns_client:
            self._client.close()

    def __enter__(self) -> AnkiConnectBackend:
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        self.close()

    def check_version(self) -> int:
        result = self._invoke("version")
        if not isinstance(result, int):
            raise AnkiConnectProtocolError(
                f"Expected integer from version action, got {type(result).__name__}."
            )
        if result < self._api_version:
            raise AnkiConnectProtocolError(
                f"AnkiConnect version {result} is too old. Require >= {self._api_version}."
            )
        return result

    def _invoke(self, action: str, **params: JSONValue) -> JSONValue:
        payload: dict[str, Any] = {
            "action": action,
            "version": self._api_version,
            "params": params,
        }
        response = self._post(payload)
        return self._unwrap(action, self._parse_body(response))

    def _post(self, payload: dict[str, Any]) -> httpx.Response:
        try:
            return self._post_once(payload)
        except httpx.RemoteProtocolError as exc:
            # AnkiConnect's server closes idle keep-alive sockets; a request
            # written onto one that just died fails with "server disconnected
            # without sending a response" before Anki ever saw it. One retry on
            # a fresh connection is the fix that ``Connection: close`` used to
            # paper over at the cost of a handshake per request (#32). But the
            # same error also covers "Anki executed it, then died before
            # answering", so only replay what is safe to run twice.
            if not _retry_safe(payload):
                raise AnkiConnectUnavailableError(
                    f"AnkiConnect at {self._url} disconnected unexpectedly: {exc}. "
                    f"Not retrying {payload.get('action')!r}: check in Anki whether it applied."
                ) from exc
            try:
                return self._post_once(payload)
            except httpx.RemoteProtocolError as exc2:
                raise AnkiConnectUnavailableError(
                    f"AnkiConnect at {self._url} disconnected unexpectedly: {exc2}"
                ) from exc2

    def _post_once(self, payload: dict[str, Any]) -> httpx.Response:
        try:
            response = self._client.post(self._url, json=payload)
            response.raise_for_status()
        except httpx.TimeoutException as exc:
            raise AnkiConnectUnavailableError(
                f"Timeout contacting AnkiConnect at {self._url}."
            ) from exc
        except httpx.ConnectError as exc:
            raise AnkiConnectUnavailableError(
                f"Cannot connect to AnkiConnect at {self._url}. Is Anki running with the add-on?"
            ) from exc
        except httpx.RemoteProtocolError:
            raise  # _post retries once
        except httpx.HTTPError as exc:
            raise AnkiConnectUnavailableError(
                f"HTTP error contacting AnkiConnect at {self._url}: {exc}"
            ) from exc
        return response

    @staticmethod
    def _parse_body(response: httpx.Response) -> dict[str, Any]:
        try:
            body = response.json()
        except ValueError as exc:
            raise AnkiConnectProtocolError("AnkiConnect returned non-JSON response.") from exc

        if not isinstance(body, dict):
            raise AnkiConnectProtocolError(
                f"AnkiConnect response must be an object, got {type(body).__name__}."
            )
        if "error" not in body or "result" not in body:
            raise AnkiConnectProtocolError(
                "AnkiConnect response missing required keys: 'error' and 'result'."
            )
        return body

    @staticmethod
    def _unwrap(action: str, body: Mapping[str, Any]) -> JSONValue:
        error = body["error"]
        if error is not None:
            raise AnkiConnectAPIError(action, str(error))
        return body["result"]

    def _multi(self, actions: list[tuple[str, dict[str, JSONValue]]]) -> list[JSONValue]:
        """Run several actions in one HTTP round trip (AnkiConnect ``multi``).

        A failed sub-action raises ``AnkiConnectAPIError`` naming *that*
        action, exactly as a direct ``_invoke`` would. Callers that need every
        outcome (the server runs the whole batch regardless) use
        ``_multi_outcomes``.
        """
        return [
            self._unwrap(action, {"result": result, "error": error})
            for (action, _params), (result, error) in zip(
                actions, self._multi_outcomes(actions), strict=True
            )
        ]

    def _multi_outcomes(
        self, actions: list[tuple[str, dict[str, JSONValue]]]
    ) -> list[tuple[JSONValue, str | None]]:
        """``(result, error)`` per sub-action, in order.

        Each sub-action is labelled with the API version so the server wraps
        its answer in a ``{"result", "error"}`` envelope instead of a bare
        value.
        """
        if not actions:
            return []
        raw = self._invoke(
            "multi",
            actions=[
                {"action": action, "version": self._api_version, "params": params}
                for action, params in actions
            ],
        )
        if not isinstance(raw, list) or len(raw) != len(actions):
            raise AnkiConnectProtocolError(
                f"multi must return one item per action ({len(actions)}), "
                f"got {type(raw).__name__}"
                + (f" of length {len(raw)}" if isinstance(raw, list) else "")
                + "."
            )
        outcomes: list[tuple[JSONValue, str | None]] = []
        for (action, _params), item in zip(actions, raw, strict=True):
            if not isinstance(item, dict) or "error" not in item or "result" not in item:
                raise AnkiConnectProtocolError(
                    f"multi item for {action} must be a result/error object."
                )
            error = item["error"]
            outcomes.append((item["result"], None if error is None else str(error)))
        return outcomes

    # Decks
    def get_decks(self) -> list[dict[str, JSONValue]]:
        result = self._invoke("deckNamesAndIds")
        deck_map = self._as_json_object(result, "deckNamesAndIds")

        decks: list[dict[str, JSONValue]] = []
        for name, deck_id in sorted(deck_map.items(), key=lambda item: str(item[0]).lower()):
            decks.append(
                normalize_deck({"id": self._as_int(deck_id, "deck id"), "name": str(name)})
            )
        return decks

    def get_deck(self, name: str) -> dict[str, JSONValue]:
        normalized = name.strip()
        decks = self.get_decks()
        match = next((item for item in decks if str(item.get("name", "")) == normalized), None)
        if match is None:
            raise LookupError(f"Deck not found: {normalized}")

        deck_id = match.get("id")
        if not isinstance(deck_id, int):
            raise AnkiConnectProtocolError("deck id must be int.")
        return normalize_deck(
            {"id": deck_id, "name": normalized, "due_counts": self.get_due_counts(deck=normalized)}
        )

    def create_deck(self, name: str) -> dict[str, JSONValue]:
        self._invoke("createDeck", deck=name)
        return {"deck": name, "created": True}

    def rename_deck(self, old_name: str, new_name: str) -> dict[str, JSONValue]:
        source = old_name.strip()
        target = new_name.strip()
        if not source or not target:
            raise ValueError("Deck names cannot be empty.")
        if source == target:
            return {
                "from": source,
                "to": target,
                "renamed_decks": 0,
                "unchanged": True,
                "items": [],
            }

        # AnkiConnect has no rename action (v6 API: deckNames, createDeck,
        # changeDeck, deleteDecks, ...), so this emulates one: create the new
        # paths, move each deck's own cards, verify the old subtree is empty,
        # delete it. It is not atomic; the refusals up front are what keep a
        # partial run from merging into an unrelated deck. Anki resolves deck
        # names case-insensitively, so every comparison here folds case.
        key = str.casefold
        if key(source) == key(target):
            raise ValueError(
                f"Changing only the case of a deck name ({source!r} -> {target!r}) is not "
                "supported via AnkiConnect: createDeck would resolve to the existing deck "
                "and deleteDecks would then remove it. Use --backend direct."
            )
        if key(target).startswith(key(source) + "::"):
            # The final deleteDecks(source) would take the freshly created
            # target subtree down with it; Anki's own rename handles this
            # with a temporary name, which cannot be expressed over the API.
            raise ValueError(
                f"Cannot rename {source!r} into its own subtree ({target!r}) via AnkiConnect; "
                "use --backend direct or rename it in Anki."
            )

        decks = [str(item["name"]) for item in self.get_decks()]
        targets = sorted(
            [n for n in decks if key(n) == key(source) or key(n).startswith(key(source) + "::")],
            key=lambda value: value.count("::"),
        )
        if not targets:
            raise LookupError(f"Deck not found: {source}")
        # The stored spelling of the parent: suffixes are sliced from it, not
        # from whatever case the caller typed.
        canonical = next(n for n in targets if key(n) == key(source))
        scoped = set(targets)
        taken = [
            n
            for n in decks
            if (key(n) == key(target) or key(n).startswith(key(target) + "::")) and n not in scoped
        ]
        if taken:
            raise ValueError(f"Target deck path already exists: {target}")

        rename_map: dict[str, str] = {}
        for deck_name in targets:
            suffix = deck_name[len(canonical) :]
            rename_map[deck_name] = f"{target}{suffix}"

        for next_name in rename_map.values():
            self._invoke("createDeck", deck=next_name)

        # ``deck:"X"`` matches X *and* its subdecks; exclude the children so
        # each deck's cards land in its own renamed counterpart.
        moved_cards = 0
        for from_name, to_name in rename_map.items():
            children = self._deck_query_prefix(f"{from_name}::*").rstrip()
            card_ids = self.find_cards(f"{self._deck_query_prefix(from_name)}-{children}")
            if card_ids:
                self._invoke("changeDeck", cards=card_ids, deck=to_name)
                moved_cards += len(card_ids)

        # deleteDecks requires cardsToo=true (Anki >= 2.1.28 cannot delete a
        # deck and keep its cards), so prove the old subtree is empty first:
        # a card added to it since the moves above would otherwise be lost.
        remaining = self.find_cards(self._deck_query_prefix(canonical).rstrip())
        if remaining:
            raise AnkiConnectAPIError(
                "changeDeck",
                f"{len(remaining)} card(s) still in {canonical!r} after moving; the old "
                f"decks were left in place alongside {target!r}. Move them with card:move "
                "and delete the old decks, or finish the rename in Anki.",
            )

        for old_deck in sorted(
            rename_map.keys(),
            key=lambda value: value.count("::"),
            reverse=True,
        ):
            self._invoke("deleteDecks", decks=[old_deck], cardsToo=True)

        return {
            "from": source,
            "to": target,
            "renamed_decks": len(rename_map),
            "moved_cards": moved_cards,
        }

    def delete_deck(self, name: str) -> dict[str, JSONValue]:
        self._invoke("deleteDecks", decks=[name], cardsToo=True)
        return {"deck": name, "deleted": True, "cards_deleted": True}

    def get_deck_config(self, name: str) -> dict[str, JSONValue]:
        normalized = name.strip()
        result = self._invoke("getDeckConfig", deck=normalized)
        config = self._as_json_object(result, "getDeckConfig")
        return {"deck": normalized, "config": _normalize_deck_config(config)}

    def set_deck_config(
        self,
        name: str,
        updates: dict[str, JSONValue],
    ) -> dict[str, JSONValue]:
        normalized = name.strip()
        if not updates:
            return {"deck": normalized, "updated": False, "config": {}}

        for key in updates:
            if key.strip().lower() not in _DECK_CONFIG_FIELDS:
                raise ValueError(f"Unsupported deck config key: {key}")

        raw_config = self._invoke("getDeckConfig", deck=normalized)
        config = self._as_json_object(raw_config, "getDeckConfig")
        for key, value in updates.items():
            section, field = _DECK_CONFIG_FIELDS[key.strip().lower()]
            if section is None:
                config[field] = value
            else:
                nested = config.get(section, {})
                group = dict(self._as_json_object(nested, f"getDeckConfig.{section}"))
                group[field] = value
                config[section] = group
        saved = self._invoke("saveDeckConfig", config=config)
        if saved is not True:
            raise AnkiConnectAPIError("saveDeckConfig", "AnkiConnect did not save the deck config.")
        return {"deck": normalized, "updated": True, "config": _normalize_deck_config(config)}

    # Notetypes
    def _model_ids(self) -> dict[str, int]:
        """``{name: id}``; the direct backend has notetype ids, so we ask for them too."""
        result = self._invoke("modelNamesAndIds")
        model_map = self._as_json_object(result, "modelNamesAndIds")
        return {str(name): self._as_int(mid, "model id") for name, mid in model_map.items()}

    def get_notetypes(self) -> list[dict[str, JSONValue]]:
        ids = self._model_ids()
        names = sorted(ids, key=str.lower)
        # Two round trips regardless of model count (was 1 + 2 per model).
        per_model = self._multi(
            [
                (action, {"modelName": name})
                for name in names
                for action in ("modelFieldNames", "modelTemplates")
            ]
        )
        output: list[dict[str, JSONValue]] = []

        for index, name in enumerate(names):
            fields_raw = per_model[2 * index]
            templates_raw = per_model[2 * index + 1]

            fields = self._as_str_list(fields_raw, "modelFieldNames")
            template_names = (
                sorted([str(k) for k in templates_raw], key=str.lower)
                if isinstance(templates_raw, dict)
                else []
            )

            output.append(
                {
                    "id": ids[name],
                    "name": name,
                    "field_count": len(fields),
                    "template_count": len(template_names),
                    "fields": fields,
                    "templates": template_names,
                }
            )

        return output

    def get_notetype(self, name: str) -> dict[str, JSONValue]:
        fields_raw, templates_raw, styling, model_map_raw = self._multi(
            [
                ("modelFieldNames", {"modelName": name}),
                ("modelTemplates", {"modelName": name}),
                ("modelStyling", {"modelName": name}),
                ("modelNamesAndIds", {}),
            ]
        )
        model_map = self._as_json_object(model_map_raw, "modelNamesAndIds")
        model_id = model_map.get(name)

        result: dict[str, JSONValue] = {
            "name": name,
            "fields": self._as_str_list(fields_raw, "modelFieldNames"),
            "templates": templates_raw if isinstance(templates_raw, dict) else {},
            "id": self._as_int(model_id, "model id") if model_id is not None else None,
        }

        kind = "normal"
        if isinstance(templates_raw, Mapping):
            templates_map = cast(Mapping[str, JSONValue], templates_raw)
            for tmpl in templates_map.values():
                if isinstance(tmpl, Mapping):
                    tmpl_map = cast(Mapping[str, JSONValue], tmpl)
                    front = str(tmpl_map.get("Front") or "")
                    back = str(tmpl_map.get("Back") or "")
                    if "{{cloze:" in front or "{{cloze:" in back:
                        kind = "cloze"
                        break

        result["kind"] = kind
        result["styling"] = styling if isinstance(styling, dict) else {}

        return normalize_notetype(result)

    def create_notetype(
        self,
        name: str,
        fields: list[str],
        templates: list[dict[str, str]],
        *,
        css: str = "",
        kind: str = "normal",
    ) -> dict[str, JSONValue]:
        model_name = name.strip()
        cleaned_fields = [field.strip() for field in fields if field.strip()]
        if not model_name or not cleaned_fields:
            raise ValueError("Notetype name and at least one field are required.")
        if not templates:
            raise ValueError("At least one template is required.")

        template_payload: list[dict[str, str]] = []
        for template in templates:
            tname = str(template.get("name", "")).strip()
            if not tname:
                raise ValueError("Template name cannot be empty.")
            template_payload.append(
                {
                    "Name": tname,
                    "Front": str(template.get("front", "")),
                    "Back": str(template.get("back", "")),
                }
            )

        self._invoke(
            "createModel",
            modelName=model_name,
            inOrderFields=cleaned_fields,
            css=css,
            isCloze=(kind.strip().lower() == "cloze"),
            cardTemplates=template_payload,
        )
        return {
            "name": model_name,
            "created": True,
            "field_count": len(cleaned_fields),
            "template_count": len(template_payload),
            "kind": kind.strip().lower(),
        }

    def add_notetype_field(self, name: str, field_name: str) -> dict[str, JSONValue]:
        model_name = name.strip()
        normalized = field_name.strip()
        if not model_name or not normalized:
            raise ValueError("Notetype and field name are required.")
        self._invoke("modelFieldAdd", modelName=model_name, fieldName=normalized)
        return {"name": model_name, "field": normalized, "added": True}

    def remove_notetype_field(self, name: str, field_name: str) -> dict[str, JSONValue]:
        model_name = name.strip()
        normalized = field_name.strip()
        if not model_name or not normalized:
            raise ValueError("Notetype and field name are required.")
        self._invoke("modelFieldRemove", modelName=model_name, fieldName=normalized)
        return {"name": model_name, "field": normalized, "removed": True}

    def add_notetype_template(
        self,
        name: str,
        template_name: str,
        front: str,
        back: str,
    ) -> dict[str, JSONValue]:
        model_name = name.strip()
        normalized = template_name.strip()
        if not model_name or not normalized:
            raise ValueError("Notetype and template name are required.")
        self._invoke(
            "modelTemplateAdd",
            modelName=model_name,
            template={"Name": normalized, "Front": front, "Back": back},
        )
        return {"name": model_name, "template": normalized, "added": True}

    def edit_notetype_template(
        self,
        name: str,
        template_name: str,
        *,
        front: str | None = None,
        back: str | None = None,
    ) -> dict[str, JSONValue]:
        model_name = name.strip()
        normalized = template_name.strip()
        if not model_name or not normalized:
            raise ValueError("Notetype and template name are required.")
        if front is None and back is None:
            raise ValueError("Provide at least one of front/back.")

        raw_templates = self._invoke("modelTemplates", modelName=model_name)
        templates = self._as_json_object(raw_templates, "modelTemplates")
        existing = templates.get(normalized)
        if not isinstance(existing, Mapping):
            raise LookupError(f"Template not found: {normalized}")

        existing_map = cast(Mapping[str, JSONValue], existing)
        current_front = str(existing_map.get("Front") or "")
        current_back = str(existing_map.get("Back") or "")
        updates = {
            normalized: {
                "Front": front if front is not None else current_front,
                "Back": back if back is not None else current_back,
            }
        }
        self._invoke("updateModelTemplates", model={"name": model_name, "templates": updates})
        return {"name": model_name, "template": normalized, "updated": True}

    def set_notetype_css(self, name: str, css: str) -> dict[str, JSONValue]:
        model_name = name.strip()
        self._invoke("updateModelStyling", model={"name": model_name, "css": css})
        return {"name": model_name, "updated": True, "css": css}

    # Notes
    def add_note(
        self,
        deck: str,
        notetype: str,
        fields: dict[str, str],
        tags: list[str] | None = None,
        allow_duplicate: bool = False,
    ) -> int:
        payload = {
            "deckName": deck,
            "modelName": notetype,
            "fields": fields,
            "tags": self._normalize_tags(tags),
        }
        if allow_duplicate:
            payload["options"] = {"allowDuplicate": True}
        result = self._invoke("addNote", note=payload)
        return self._as_int(result, "addNote result")

    def add_notes(
        self,
        notes: list[dict[str, JSONValue]],
        *,
        allow_duplicate: bool = False,
    ) -> list[int | None]:
        anki_notes: list[dict[str, JSONValue]] = []

        for item in notes:
            deck = str(item.get("deck") or item.get("deckName") or "")
            notetype = str(item.get("notetype") or item.get("modelName") or "")
            fields_raw = item.get("fields")
            tags_raw = item.get("tags")

            if not deck or not notetype:
                raise AnkiConnectProtocolError(
                    "Each bulk note must include deck/deckName and notetype/modelName."
                )
            if not isinstance(fields_raw, dict):
                raise AnkiConnectProtocolError("Each bulk note must include a fields object.")

            fields: dict[str, str] = {str(k): str(v) for k, v in fields_raw.items()}
            tags = self._normalize_tags(self._coerce_tag_input(tags_raw))

            anki_note: dict[str, JSONValue] = {
                "deckName": deck,
                "modelName": notetype,
                "fields": fields,
                "tags": tags,
            }
            if allow_duplicate:
                # addNotes has no top-level option; AnkiConnect reads it per note.
                anki_note["options"] = {"allowDuplicate": True}
            anki_notes.append(anki_note)

        result = self._invoke("addNotes", notes=anki_notes)
        if not isinstance(result, list):
            raise AnkiConnectProtocolError("addNotes must return a list.")

        output: list[int | None] = []
        for value in result:
            if value is None:
                output.append(None)
            else:
                output.append(self._as_int(value, "addNotes item"))

        return output

    def update_note(
        self,
        note_id: int,
        fields: dict[str, str] | None = None,
        tags: list[str] | None = None,
    ) -> dict[str, JSONValue]:
        updated_fields = False
        updated_tags = False

        if fields:
            self._invoke("updateNoteFields", note={"id": note_id, "fields": fields})
            updated_fields = True

        if tags is not None:
            desired_tags = set(self._normalize_tags(tags))
            current_note = self.get_note(note_id)
            current_tags = set(self._extract_tags(current_note.get("tags")))

            to_add = sorted(desired_tags - current_tags)
            to_remove = sorted(current_tags - desired_tags)

            if to_add:
                self._invoke("addTags", notes=[note_id], tags=" ".join(to_add))
            if to_remove:
                self._invoke("removeTags", notes=[note_id], tags=" ".join(to_remove))

            updated_tags = True

        return {
            "note_id": note_id,
            "updated_fields": updated_fields,
            "updated_tags": updated_tags,
        }

    def delete_notes(self, note_ids: list[int]) -> dict[str, JSONValue]:
        ids = self._normalize_ids(note_ids)
        if not ids:
            return {"deleted": 0}

        self._invoke("deleteNotes", notes=ids)
        return {"deleted": len(ids), "note_ids": ids}

    def find_notes(self, query: str) -> list[int]:
        result = self._invoke("findNotes", query=query)
        return self._as_int_list(result, "findNotes")

    def get_note(self, note_id: int) -> dict[str, JSONValue]:
        notes = self.get_notes([note_id])
        if not notes:
            # AnkiConnect answers an unknown id with {} rather than an error, so
            # the request/response lists line up. Report it like the direct
            # backend does instead of normalising an empty row into a note.
            raise LookupError(f"Note not found: {note_id}")
        return notes[0]

    def get_notes(self, note_ids: list[int]) -> list[dict[str, JSONValue]]:
        ids = self._normalize_ids(note_ids)
        if not ids:
            return []
        result = self._invoke("notesInfo", notes=ids)
        # One row per requested id ({} for an unknown one), so a short reply is
        # a malformed one.
        if not isinstance(result, list) or len(result) != len(ids):
            raise AnkiConnectProtocolError("notesInfo returned no rows.")
        rows = (self._as_json_object(row, "notesInfo row") for row in result)
        by_id = {
            self._as_int(row["noteId"], "notesInfo.noteId"): row for row in rows if "noteId" in row
        }
        return [normalize_note(by_id[i]) for i in ids if i in by_id]

    def get_note_fields(self, note_id: int, fields: list[str] | None = None) -> dict[str, str]:
        note = self.get_note(note_id)
        names = note.get("field_names")
        field_values = note.get("fields")
        if isinstance(names, list) and isinstance(field_values, list):
            # Normalised note: parallel name/value lists in notetype order.
            values = {str(n): str(v) for n, v in zip(names, field_values, strict=False)}
        elif isinstance(field_values, Mapping):
            # Raw notesInfo shape (a test double or an older caller).
            raw_names, raw_values = ordered_fields(field_values)
            values = dict(zip(raw_names, raw_values, strict=True))
        else:
            raise AnkiConnectProtocolError("notesInfo.fields must be an object.")

        if fields:
            wanted = {f.strip() for f in fields if f.strip()}
            return {k: v for k, v in values.items() if k in wanted}
        return values

    # Cards
    def find_cards(self, query: str) -> list[int]:
        result = self._invoke("findCards", query=query)
        return self._as_int_list(result, "findCards")

    def get_card(self, card_id: int) -> dict[str, JSONValue]:
        cards = self.get_cards([card_id])
        if not cards:
            raise LookupError(f"Card not found: {card_id}")  # see get_note
        return cards[0]

    def get_cards(self, card_ids: list[int]) -> list[dict[str, JSONValue]]:
        ids = self._normalize_ids(card_ids)
        if not ids:
            return []
        result = self._invoke("cardsInfo", cards=ids)
        if not isinstance(result, list) or len(result) != len(ids):
            raise AnkiConnectProtocolError("cardsInfo returned no rows.")
        rows = (self._as_json_object(row, "cardsInfo row") for row in result)
        by_id = {
            self._as_int(row["cardId"], "cardsInfo.cardId"): row for row in rows if "cardId" in row
        }
        return [normalize_card(by_id[i]) for i in ids if i in by_id]

    def answer_card(self, card_id: int, ease: int) -> dict[str, JSONValue]:
        if isinstance(ease, bool):
            raise ValueError("ease must be 1, 2, 3, or 4.")
        if ease not in {1, 2, 3, 4}:
            raise AnkiConnectProtocolError("ease must be 1, 2, 3, or 4.")

        current = self._invoke("guiCurrentCard")
        current_obj: dict[str, JSONValue] = (
            {} if current is None else self._as_json_object(current, "guiCurrentCard")
        )
        if "cardId" not in current_obj:
            raise AnkiConnectAPIError(
                "guiCurrentCard",
                "No current GUI card is active. AnkiConnect can only answer the card "
                "Anki Desktop is showing: open the deck (guiDeckReview) or use the "
                "direct backend.",
            )

        current_id = self._as_int(current_obj["cardId"], "guiCurrentCard.cardId")
        if current_id != card_id:
            raise AnkiConnectAPIError(
                "guiAnswerCard",
                f"Requested card {card_id} is not active in GUI (current: {current_id}).",
            )

        self._invoke("guiAnswerCard", ease=ease)
        return {"card_id": card_id, "ease": ease, "answered": True}

    def suspend_cards(self, card_ids: list[int]) -> dict[str, JSONValue]:
        ids = self._normalize_ids(card_ids)
        if not ids:
            return {"suspended": 0}
        self._invoke("suspend", cards=ids)
        return {"suspended": len(ids), "card_ids": ids}

    def unsuspend_cards(self, card_ids: list[int]) -> dict[str, JSONValue]:
        ids = self._normalize_ids(card_ids)
        if not ids:
            return {"unsuspended": 0}
        self._invoke("unsuspend", cards=ids)
        return {"unsuspended": len(ids), "card_ids": ids}

    def get_revlog(self, card_id: int, limit: int = 50) -> list[dict[str, JSONValue]]:
        raise NotImplementedError("Revlog read is not supported via AnkiConnect backend.")

    def move_cards(self, card_ids: list[int], deck: str) -> dict[str, JSONValue]:
        ids = self._normalize_ids(card_ids)
        if not ids:
            return {"moved": 0, "card_ids": []}
        self._invoke("changeDeck", cards=ids, deck=deck)
        return {"moved": len(ids), "card_ids": ids, "deck": deck}

    def set_card_flag(self, card_ids: list[int], flag: int) -> dict[str, JSONValue]:
        if flag < 0 or flag > 7:
            raise ValueError("flag must be in range 0..7")
        ids = self._normalize_ids(card_ids)
        if not ids:
            return {"updated": 0, "card_ids": []}
        # AnkiConnect has no flag action; the supported way is to set the card
        # "flags" column, one card per setSpecificValueOfCard, batched into one
        # request.
        outcomes = self._multi_outcomes(
            [
                (
                    "setSpecificValueOfCard",
                    {"card": cid, "keys": ["flags"], "newValues": [flag], "warning_check": True},
                )
                for cid in ids
            ]
        )
        # The server runs the whole batch, so every card has an outcome;
        # report all failures rather than the first (the rest *were* flagged).
        failures: list[dict[str, JSONValue]] = []
        for cid, (result, error) in zip(ids, outcomes, strict=True):
            if error is not None:
                failures.append({"card_id": int(cid), "error": error})
                continue
            if not isinstance(result, list) or not result:
                raise AnkiConnectProtocolError(
                    "setSpecificValueOfCard must return a non-empty list."
                )
            first = result[0]
            if first is True:
                continue
            failures.append({"card_id": int(cid), "result": cast(JSONValue, first)})

        if failures:
            failed_ids = ", ".join(str(f["card_id"]) for f in failures)
            raise AnkiConnectAPIError(
                "setSpecificValueOfCard",
                f"Failed to set flags for {len(failures)} of {len(ids)} card(s): {failed_ids}.",
            )

        return {"updated": len(ids), "card_ids": ids, "flag": flag}

    def bury_cards(self, card_ids: list[int]) -> dict[str, JSONValue]:
        # AnkiConnect exposes suspend/unsuspend but no bury action (v6 API);
        # the ``bury`` / ``unbury`` / ``unburyCards`` calls this used to make
        # were always "unsupported action".
        raise self._unsupported("bury_cards")

    def unbury_cards(
        self, deck: str | None = None, *, card_ids: list[int] | None = None
    ) -> dict[str, JSONValue]:
        raise self._unsupported("unbury_cards")

    def reschedule_cards(self, card_ids: list[int], days: int) -> dict[str, JSONValue]:
        if days < 0:
            raise ValueError("days must be >= 0")
        ids = self._normalize_ids(card_ids)
        if not ids:
            return {"rescheduled": 0, "card_ids": []}
        self._invoke("setDueDate", cards=ids, days=str(days))
        return {"rescheduled": len(ids), "card_ids": ids, "days": days}

    def reset_cards(self, card_ids: list[int]) -> dict[str, JSONValue]:
        ids = self._normalize_ids(card_ids)
        if not ids:
            return {"reset": 0, "card_ids": []}
        self._invoke("forgetCards", cards=ids)
        return {"reset": len(ids), "card_ids": ids}

    # Tags
    def get_tags(self) -> list[str]:
        result = self._invoke("getTags")
        return self._as_str_list(result, "getTags")

    def add_tags(self, note_ids: list[int], tags: list[str]) -> dict[str, JSONValue]:
        ids = self._normalize_ids(note_ids)
        normalized_tags = self._normalize_tags(tags)

        if not ids or not normalized_tags:
            return {"updated": 0}

        self._invoke("addTags", notes=ids, tags=" ".join(normalized_tags))
        return {"updated": len(ids), "note_ids": ids, "tags": normalized_tags}

    def remove_tags(self, note_ids: list[int], tags: list[str]) -> dict[str, JSONValue]:
        ids = self._normalize_ids(note_ids)
        normalized_tags = self._normalize_tags(tags)

        if not ids or not normalized_tags:
            return {"updated": 0}

        self._invoke("removeTags", notes=ids, tags=" ".join(normalized_tags))
        return {"updated": len(ids), "note_ids": ids, "tags": normalized_tags}

    def get_tag_counts(self) -> list[dict[str, JSONValue]]:
        tags = sorted(self.get_tags(), key=str.lower)
        # One findNotes per tag, in a single request (was one request per tag).
        counts = self._multi([("findNotes", {"query": _tag_query(tag)}) for tag in tags])
        return [
            {"tag": tag, "count": len(self._as_int_list(found, "findNotes"))}
            for tag, found in zip(tags, counts, strict=True)
        ]

    def rename_tag(self, old_tag: str, new_tag: str) -> dict[str, JSONValue]:
        source = old_tag.strip()
        target = new_tag.strip()
        if not source or not target:
            raise ValueError("Both tags are required.")
        if any(c.isspace() for c in source + target):
            raise ValueError("Tags cannot contain whitespace.")
        if source == target:
            return {"from": source, "to": target, "updated": 0}
        found = self.find_notes(_tag_query(source))
        ids: list[int] = []
        for note in self.get_notes(found):
            tags = note.get("tags")
            if isinstance(tags, list) and source in tags:
                ids.append(self._as_int(note["id"], "notesInfo.noteId"))
        if not ids:
            return {"from": source, "to": target, "updated": 0}
        self._invoke("addTags", notes=ids, tags=target)
        self._invoke("removeTags", notes=ids, tags=source)
        return {"from": source, "to": target, "updated": len(ids), "note_ids": ids}

    # Review summary
    def get_due_counts(self, deck: str | None = None) -> dict[str, int]:
        prefix = self._deck_query_prefix(deck)
        # Anki's is:due never includes new cards, so "is:due is:new" is always
        # empty; new cards are simply is:new (queue 0 is not gated by time).
        new_raw, learn_raw, review_raw = self._multi(
            [
                ("findCards", {"query": f"{prefix}is:new"}),
                ("findCards", {"query": f"{prefix}is:due is:learn"}),
                ("findCards", {"query": f"{prefix}is:due is:review"}),
            ]
        )
        new_count = len(self._as_int_list(new_raw, "findCards"))
        learn_count = len(self._as_int_list(learn_raw, "findCards"))
        review_count = len(self._as_int_list(review_raw, "findCards"))

        return {
            "new": new_count,
            "learn": learn_count,
            "review": review_count,
            "total": new_count + learn_count + review_count,
        }

    # Scheduler introspection: the direct backend reads/writes scheduler state
    # that AnkiConnect does not expose. Reported via
    # ``supports_scheduler_introspection`` so callers branch on the capability.

    def _unsupported(self, operation: str) -> BackendUnsupportedError:
        return BackendUnsupportedError(operation, self.name, hint="Use --backend direct.")

    def get_next_due_card(self, deck: str | None = None) -> dict[str, JSONValue]:
        raise self._unsupported("get_next_due_card")

    def preview_ratings(self, card_id: int) -> list[dict[str, JSONValue]]:
        raise self._unsupported("preview_ratings")

    def snapshot_card_state(self, card_id: int) -> dict[str, JSONValue]:
        raise self._unsupported("snapshot_card_state")

    def restore_card_state(self, snapshot: Mapping[str, Any]) -> dict[str, JSONValue]:
        raise self._unsupported("restore_card_state")

    # Helpers
    def _validate_url(self, *, url: str, allow_non_localhost: bool) -> None:
        parsed = urlparse(url)
        if parsed.scheme not in {"http", "https"}:
            raise AnkiConnectProtocolError("AnkiConnect URL must use http:// or https://.")
        if not parsed.netloc:
            raise AnkiConnectProtocolError("AnkiConnect URL must include host and port.")

        host = parsed.hostname
        if host is None:
            raise AnkiConnectProtocolError("AnkiConnect URL host is invalid.")
        if not allow_non_localhost and host not in _LOCAL_HOSTS:
            raise AnkiConnectProtocolError(
                "Refusing non-localhost AnkiConnect URL for safety. "
                "Set allow_non_localhost=True to override."
            )

    def _as_int(self, value: JSONValue, field: str) -> int:
        if not isinstance(value, int):
            raise AnkiConnectProtocolError(f"{field} must be int, got {type(value).__name__}.")
        return value

    def _as_json_object(self, value: object, field: str) -> dict[str, JSONValue]:
        if not isinstance(value, Mapping):
            raise AnkiConnectProtocolError(f"{field} must be an object.")
        return {str(k): cast(JSONValue, v) for k, v in value.items()}

    def _as_int_list(self, value: JSONValue, field: str) -> list[int]:
        if not isinstance(value, list):
            raise AnkiConnectProtocolError(f"{field} must be a list.")
        output: list[int] = []
        for item in value:
            if not isinstance(item, int):
                raise AnkiConnectProtocolError(f"{field} items must be int.")
            output.append(item)
        return output

    def _as_str_list(self, value: JSONValue, field: str) -> list[str]:
        if not isinstance(value, list):
            raise AnkiConnectProtocolError(f"{field} must be a list.")
        output: list[str] = []
        for item in value:
            output.append(str(item))
        return output

    def _normalize_ids(self, values: list[int]) -> list[int]:
        seen: set[int] = set()
        output: list[int] = []
        for value in values:
            if not isinstance(value, int):
                raise AnkiConnectProtocolError("IDs must be integers.")
            if value in seen:
                continue
            seen.add(value)
            output.append(value)
        return output

    def _normalize_tags(self, tags: list[str] | None) -> list[str]:
        if not tags:
            return []

        seen: set[str] = set()
        output: list[str] = []
        for tag in tags:
            normalized = tag.strip()
            if not normalized:
                continue
            if normalized in seen:
                continue
            seen.add(normalized)
            output.append(normalized)
        return output

    def _coerce_tag_input(self, raw: JSONValue) -> list[str]:
        if raw is None:
            return []
        if isinstance(raw, list):
            return [str(item) for item in raw]
        if isinstance(raw, str):
            return [item for item in raw.replace(",", " ").split(" ") if item]
        raise AnkiConnectProtocolError("tags must be list[str] or string.")

    def _extract_tags(self, raw: JSONValue) -> list[str]:
        if raw is None:
            return []
        if isinstance(raw, list):
            return [str(item) for item in raw]
        if isinstance(raw, str):
            if not raw.strip():
                return []
            return [item for item in raw.replace(",", " ").split(" ") if item]
        return []

    def _deck_query_prefix(self, deck: str | None) -> str:
        if deck is None:
            return ""
        escaped = deck.replace("\\", "\\\\").replace('"', '\\"')
        return f'deck:"{escaped}" '
