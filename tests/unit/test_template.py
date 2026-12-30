import time

import pytest

from anki_cli.core.template import (
    has_cloze,
    iter_cloze_indices,
    render_template,
    replace_clozes,
)


def test_render_template_replaces_plain_fields() -> None:
    template = "Front: {{Front}}\nBack: {{Back}}"
    fields = {"Front": "Q", "Back": "A"}

    assert render_template(template, fields) == "Front: Q\nBack: A"


def test_render_template_missing_field_becomes_empty_string() -> None:
    assert render_template("X{{Missing}}Y", {}) == "XY"


@pytest.mark.parametrize(
    ("extra", "expected"),
    [
        ("details", "EXTRA=details"),
        ("", "NO_EXTRA"),
        ("   ", "NO_EXTRA"),
    ],
)
def test_render_template_sections(extra: str, expected: str) -> None:
    template = "{{#Extra}}EXTRA={{Extra}}{{/Extra}}{{^Extra}}NO_EXTRA{{/Extra}}"
    fields = {"Extra": extra}

    assert render_template(template, fields) == expected


def test_render_template_nested_sections() -> None:
    template = "{{#Outer}}O{{#Inner}}I{{/Inner}}{{/Outer}}{{^Outer}}X{{/Outer}}"

    assert render_template(template, {"Outer": "1", "Inner": "1"}) == "OI"
    assert render_template(template, {"Outer": "", "Inner": "1"}) == "X"


def test_render_template_frontside_in_back_template() -> None:
    fields = {"Front": "What is 2+2?", "Back": "4"}
    front = render_template("{{Front}}", fields)
    back = render_template("{{FrontSide}}\n{{Back}}", fields, front_side=front)

    assert back == "What is 2+2?\n4"


def test_render_template_cloze_hides_target_reveals_others() -> None:
    fields = {"Text": "{{c1::Paris}} is in {{c2::France}}"}

    question = render_template(
        "{{cloze:Text}}",
        fields,
        cloze_index=1,
        reveal_cloze=False,
    )
    answer = render_template(
        "{{cloze:Text}}",
        fields,
        cloze_index=1,
        reveal_cloze=True,
    )

    assert question == "[...] is in France"
    assert answer == "Paris is in France"


def test_render_template_cloze_hint_hidden_and_revealed() -> None:
    fields = {"Text": "{{c1::Paris::capital}}"}

    question = render_template(
        "{{cloze:Text}}",
        fields,
        cloze_index=1,
        reveal_cloze=False,
    )
    answer = render_template(
        "{{cloze:Text}}",
        fields,
        cloze_index=1,
        reveal_cloze=True,
    )

    assert question == "[capital]"
    assert answer == "Paris (capital)"


def test_render_template_cloze_without_index_hides_all() -> None:
    fields = {"Text": "{{c1::A}} {{c2::B}}"}

    assert render_template("{{cloze:Text}}", fields, reveal_cloze=False) == "[...] [...]"


def test_render_template_same_name_nested_and_unclosed_sections() -> None:
    nested = "{{#a}}1{{#a}}2{{/a}}3{{/a}}"
    assert render_template(nested, {"a": "1"}) == "123"
    assert render_template(nested, {"a": ""}) == ""

    # Unclosed inner section must not block an outer closing tag.
    outer_with_unclosed_inner = "{{#A}}secret{{#B}}text{{/A}}"
    assert render_template(outer_with_unclosed_inner, {"A": "", "B": "1"}) == ""
    assert render_template(outer_with_unclosed_inner, {"A": "1", "B": "1"}) == "secret{{#B}}text"

    assert render_template("{{#a}}open", {"a": "1"}) == "{{#a}}open"
    assert render_template("{{#a}}open", {"a": ""}) == "{{#a}}open"
    assert render_template("{{/a}}stray", {"a": "1"}) == "{{/a}}stray"
    assert render_template("{{# a }}ok{{/ a }}", {"a": "1"}) == "ok"


def test_render_template_sections_are_linear_when_deeply_nested() -> None:
    n = 7_200
    nested = "{{#a}}" * n + "x" + "{{/a}}" * n
    t0 = time.perf_counter()
    assert render_template(nested, {"a": "1"}) == "x"
    assert time.perf_counter() - t0 < 0.5

    # Also verify non-empty bodies at every level do not trigger O(n^2) list copies.
    nested_with_text = "{{#a}}x" * n + "{{/a}}" * n
    t0 = time.perf_counter()
    assert render_template(nested_with_text, {"a": "1"}) == "x" * n
    assert time.perf_counter() - t0 < 0.5

    # Repeated sections over a huge whitespace field must memoize truthiness.
    t0 = time.perf_counter()
    assert render_template("{{#a}}x{{/a}}" * 4_000, {"a": " " * 100_000}) == ""
    assert time.perf_counter() - t0 < 0.5


def test_render_template_cloze_edge_cases_and_linear_scaling() -> None:
    assert (
        render_template("{{cloze:Text}}", {"Text": "{{c1::a::b::c}}"}, reveal_cloze=False)
        == "[b::c]"
    )
    assert render_template("{{cloze:Text}}", {"Text": "{{c1::a::}}"}, reveal_cloze=False) == "[...]"
    assert has_cloze("{{c1::a}}") is True
    assert has_cloze("{{c1::unclosed") is False
    assert has_cloze("}} {{c1::unclosed") is False
    assert replace_clozes("{{c1::a}} {{c2::b::h}}", lambda i, a, h: f"{i}:{a}:{h}") == "1:a: 2:b:h"
    assert list(iter_cloze_indices("{{c1::a}} {{c2::b}} {{c3::unclosed")) == [1, 2]

    # Oversized (>u16 / >4,300-digit) cloze numbers must not crash int().
    huge = "{{c" + "1" * 4_301 + "::answer}}"
    assert has_cloze(huge) is False
    assert list(iter_cloze_indices(f"{huge} {{{{c2::ok}}}}")) == [2]
    assert replace_clozes(huge, lambda _i, a, _h: a) == huge
    assert list(iter_cloze_indices("{{c65535::ok}} {{c65536::skip}}")) == [65535]

    payload = "{{c1::" * 4_000
    t0 = time.perf_counter()
    assert render_template("{{cloze:Text}}", {"Text": payload}, cloze_index=1) == payload
    assert has_cloze(payload) is False
    assert list(iter_cloze_indices(payload)) == []
    assert time.perf_counter() - t0 < 0.5
