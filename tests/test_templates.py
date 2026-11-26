"""Rendering a blueprint template is bounded by size, never by a clock (spec 6.2): each rendered file stops at
10 MB, counted as it's produced, and a sandboxed ``*``, ``+`` or ``**`` whose result would pass its limit fails
before it computes, and Python's integer digit limit is 4,300 while it renders, whatever the interpreter's own
setting."""

import sys
from collections.abc import Iterator, Mapping

import pytest

from fastro.templates import PYTHON_DIGITS, TemplateError, render

MB10 = 10**7
STRING = "a.txt.j2 doesn't render: '{op}' would give a string over 10 MB, the most fastro builds in a template (6.2)."
ITEMS = (
    "a.txt.j2 doesn't render: '{op}' would give a list or tuple of more than 10,000,000 items, the most fastro builds "
    "in a template (6.2)."
)
NUMBER = (
    "a.txt.j2 doesn't render: it has an integer of more than 4,300 digits, the most fastro reads or writes in a template (6.2)."
)
DIGITS = "a.txt.j2 doesn't render: '{op}' would give an integer of more than 4,300 digits, the most fastro writes out (6.2)."


@pytest.fixture
def digits() -> Iterator[None]:
    before = sys.get_int_max_str_digits()
    yield
    sys.set_int_max_str_digits(before)


def _render(text: str, values: Mapping[str, object] | None = None) -> str:
    return render("a.txt.j2", text.encode(), values or {})


def _refused(text: str, values: Mapping[str, object] | None = None) -> str:
    with pytest.raises(TemplateError) as caught:
        _render(text, values)
    return str(caught.value)


def test_a_file_of_exactly_10_mb_renders_and_one_byte_more_doesn_t() -> None:
    assert len(_render("{{ x }}", {"x": "a" * MB10}).encode()) == MB10

    assert _refused("{{ x }}{{ y }}", {"x": "a" * MB10, "y": "b"}) == (
        "a.txt.j2 doesn't render: its output is over 10 MB, the most fastro writes from one template (6.2)."
    )


def test_the_file_limit_counts_utf_8_bytes_not_characters() -> None:
    assert "is over 10 MB" in _refused("{% for _ in range(n) %}{{ x }}{% endfor %}", {"n": 6, "x": "é" * 10**6})


def test_output_holding_a_character_utf_8_can_t_encode_fails_to_render() -> None:
    assert _refused('{{ "\\ud800" }}') == (
        "a.txt.j2 doesn't render: its output holds a character UTF-8 can't encode, so it can't be written."
    )


@pytest.mark.parametrize(
    ("text", "message"),
    [
        ("{{ ('a' * 10000001) | length }}", STRING),
        ("{{ (10000001 * 'a') | length }}", STRING),
        ("{{ ('é' * 5000001) | length }}", STRING),
        ("{{ (true * x) | length }}", STRING),
        ("{{ ('a' * 10**8) | length }}", STRING),
        ("{{ ([1] * 10000001) | length }}", ITEMS),
        ("{{ ((1,) * 10000001) | length }}", ITEMS),
    ],
)
def test_a_repeated_string_list_or_tuple_past_its_limit_fails_before_it_s_built(text: str, message: str) -> None:
    assert _refused(text, {"x": "a" * MB10 + "b"}) == message.format(op="*")


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("{{ ('a' * 10000000) | length }}", MB10),
        ("{{ ([1] * 10000000) | length }}", MB10),
        ("{{ ('a' * -5) | length }}", 0),
        ("{{ (x * 0) | length }}", 0),
    ],
)
def test_a_repeated_value_at_its_limit_renders(text: str, expected: int) -> None:
    assert int(_render(text, {"x": "a" * 20})) == expected


@pytest.mark.parametrize(
    ("text", "message"),
    [
        ("{{ (x + y) | length }}", STRING),
        ("{{ ((x | safe) + y) | length }}", STRING),
        ("{{ (y + (x | safe)) | length }}", STRING),
        ("{{ (xs + ys) | length }}", ITEMS),
        ("{{ (ts + us) | length }}", ITEMS),
    ],
)
def test_joined_strings_lists_or_tuples_past_their_limit_fail_before_they_re_built(text: str, message: str) -> None:
    values = {"x": "a" * MB10, "y": "b", "xs": [1] * MB10, "ys": [2], "ts": (1,) * MB10, "us": (2,)}

    assert _refused(text, values) == message.format(op="+")


def test_joined_values_at_their_limit_render() -> None:
    assert _render("{{ (x + y) | length }}", {"x": "a" * (MB10 - 1), "y": "b"}) == str(MB10)


def test_a_list_joined_to_a_tuple_isn_t_measured_and_fails_as_python_says() -> None:
    message = _refused("{{ xs + ts }}", {"xs": [1] * MB10, "ts": (1,)})

    assert "10 MB" not in message and "can only concatenate list" in message


@pytest.mark.parametrize(
    "text",
    [
        "{{ 10 ** 4300 }}",
        "{{ 2 ** 14285 }}",
        "{{ 3 ** 14000 }}",
        "{{ (-3) ** 9013 }}",
        "{{ 10 ** 100000000 }}",
        "{{ 99 ** 99999999 }}",
    ],
)
def test_a_power_past_4300_digits_fails_before_it_computes(text: str) -> None:
    assert _refused(text) == DIGITS.format(op="**")


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("{{ (9 ** 4506) | string | length }}", 4300),
        ("{{ (2 ** 14284) | string | length }}", 4300),
        ("{{ (3 ** 9012) | string | length }}", 4300),
        ("{{ ((-10) ** 4299) | string | length }}", 4301),
        ("{{ (1 ** 100000000) | string | length }}", 1),
        ("{{ (0 ** 100000000) | string | length }}", 1),
        ("{{ ((-1) ** 100000001) | string | length }}", 2),
        ("{{ (2 ** -5) | string | length }}", 7),
    ],
)
def test_a_power_of_4300_digits_or_fewer_renders(text: str, expected: int) -> None:
    assert int(_render(text)) == expected


def test_a_product_past_4300_digits_fails_before_it_computes() -> None:
    values = {"a": 10**2150, "b": 10**2150, "big": 10**4299}

    for text in ("{{ a * b }}", "{{ -a * b }}", "{{ a * -b }}", "{{ big * 10 }}"):
        assert _refused(text, values) == DIGITS.format(op="*")


def test_a_product_of_4300_digits_or_fewer_renders() -> None:
    values = {"a": 10**2150 - 1, "b": 10**2150 + 1, "big": 10**4299, "zero": 0}

    assert _render("{{ (a * b) | string | length }}", values) == "4300"
    assert _render("{{ (a * -b) | string | length }}", values) == "4301"
    assert _render("{{ (big * 9) | string | length }}", values) == "4300"
    assert _render("{{ zero * big }}", values) == "0"
    assert _render("{{ zero * huge }}{{ huge * zero }}", {**values, "huge": 10**5000}) == "00"


def test_the_largest_integer_of_4300_digits_to_the_power_1_renders() -> None:
    assert _render("{{ (n ** 1) | string | length }}", {"n": 10**4300 - 1}) == "4300"


def test_a_power_whose_bits_land_on_the_bound_is_still_refused() -> None:
    assert _refused("{{ b ** 5 }}", {"b": 2**2857 - 1}) == DIGITS.format(op="**")


def test_a_lone_surrogate_counts_as_the_three_bytes_python_would_pass_it_as() -> None:
    assert _refused("{{ (x * n) | length }}", {"x": "\ud800", "n": 3333334}) == STRING.format(op="*")


@pytest.mark.usefixtures("digits")
def test_an_interpreter_set_below_4300_digits_still_renders_4300_and_keeps_its_setting() -> None:
    sys.set_int_max_str_digits(1000)

    assert _render("{{ (9 ** 4506) | string | length }}") == "4300"
    assert sys.get_int_max_str_digits() == 1000


@pytest.mark.usefixtures("digits")
def test_an_interpreter_with_no_digit_limit_still_stops_at_4300_and_keeps_its_setting() -> None:
    sys.set_int_max_str_digits(0)

    assert _refused("{{ n }}", {"n": 10**4300}) == NUMBER
    assert sys.get_int_max_str_digits() == 0


@pytest.mark.usefixtures("digits")
def test_an_integer_literal_past_4300_digits_is_refused_whatever_the_interpreter_s_setting() -> None:
    sys.set_int_max_str_digits(0)

    assert _refused("{{ " + "9" * 4301 + " }}") == NUMBER
    assert sys.get_int_max_str_digits() == 0


@pytest.mark.parametrize(
    "text",
    [
        "{{ n }}",
        "{{ n | string }}",
        "{{ s | int }}",
        "{{ s | int(7) }}",
        "{{ (' ' ~ s ~ ' ') | int }}",
        "{{ ('-' ~ s) | int }}",
        "{{ u | int }}",
        "{{ z | int(base=0) }}",
        "{{ w | int(base=0) }}",
        "{{ p | int }}",
        "{{ c | int }}",
        "{{ q | int }}",
        "{{ ('\u3000' ~ s ~ '\u3000') | int }}",
        "{{ s | int(base=36) }}",
    ],
)
def test_an_integer_past_4300_digits_read_or_written_fails_with_fastro_s_own_message(text: str) -> None:
    values = {
        "n": 10**4300,
        "s": "9" * 4301,
        "u": "9_" * 4300 + "9",
        "z": "0" * 4301,
        "w": "1" + "0" * 4299 + "05",
        "p": " " * 5000 + "9" * 4301,
        "c": "9" * 4300 + "_" + "9" * 10,
        "q": "9" * 4301 + " " * 5000,
    }

    assert _refused(text, values) == NUMBER


@pytest.mark.parametrize(
    ("value", "base", "expected"),
    [
        ("9" * 5000 + "x", 10, "0"),
        ("9" * 5000 + "__9", 10, "0"),
        ("9_" * 5000, 10, "0"),
        ("_9" * 5000, 10, "0"),
        ("9" * 5000 + " 9", 10, "0"),
        ("9" * 4300 + "+9", 10, "0"),
        ("0" * 5000 + "1", 0, "1"),
        ("\u0660" * 5000 + "\u0661", 0, "1"),
        ("-" + "0" * 5000 + "1", 0, "-1"),
        ("9" * 5000 + "\x1c", 10, "0"),
        ("\x1f" + "9" * 5000, 10, "0"),
    ],
    ids=[
        "letter",
        "double-underscore",
        "trailing-underscore",
        "leading-underscore",
        "space",
        "sign",
        "base-0-zeros",
        "base-0-arabic-indic-zeros",
        "base-0-signed-zeros",
        "trailing-separator",
        "leading-separator",
    ],
)
def test_the_int_filter_gives_what_jinja_s_gives_for_a_long_string_that_isn_t_an_integer(
    value: str, base: int, expected: str
) -> None:
    assert _render("{{ s | int(base=b) }}", {"s": value, "b": base}) == expected


def test_a_long_integer_in_a_base_that_s_a_power_of_two_is_read_and_fails_only_when_written() -> None:
    assert _render("{{ s | int(base=16) > 1 }}", {"s": "f" * 5000}) == "True"
    assert _refused("{{ s | int(base=16) }}", {"s": "f" * 5000}) == NUMBER


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("{{ (s | int) | string | length }}", "4300"),
        ("{{ 'x' | int }}", "0"),
        ("{{ 'x' | int(7) }}", "7"),
        ("{{ '42.9' | int }}", "42"),
        ("{{ '0x1f' | int(base=16) }}", "31"),
        ("{{ none | int }}", "0"),
        ("{{ 3.7 | int }}", "3"),
        ("{{ '5' | int(base='x') }}", "5"),
    ],
)
def test_the_int_filter_still_converts_or_gives_its_default_below_the_limit(text: str, expected: str) -> None:
    assert _render(text, {"s": "9" * 4300}) == expected


def test_any_other_value_error_keeps_python_s_words() -> None:
    assert _refused("{{ 'ab'.split('') }}") == "a.txt.j2 doesn't render: empty separator"


@pytest.mark.parametrize(
    "said",
    [
        "Exceeds the limit (4300 digits) for integer string conversion: value has 4301 digits",
        "Exceeds the limit (4300) for integer string conversion: value has 4301 digits",
    ],
    ids=["digits", "early-3.11"],
)
def test_python_s_digit_limit_is_known_by_either_wording_it_has_had(said: str) -> None:
    assert PYTHON_DIGITS.match(said)


@pytest.mark.parametrize(
    ("data", "said"),
    [
        (b"\xff", "isn't UTF-8 text"),
        (b"{{ nope }}", "doesn't render"),
        (b"{{ '\\udce9' }}", "doesn't render: its output holds"),
        (b"{% for i in range(11) %}{{ 'a' * 1000000 }}{% endfor %}", "doesn't render: its output is over"),
    ],
    ids=["not-utf-8", "undefined", "unencodable", "over-10-mb"],
)
def test_a_template_at_a_path_that_isn_t_utf_8_is_named_with_escapes(data: bytes, said: str) -> None:
    with pytest.raises(TemplateError) as caught:
        render("overlay/d\udce9.txt.j2", data, {})

    assert str(caught.value).startswith(f"overlay/d\\xe9.txt.j2 {said}")
