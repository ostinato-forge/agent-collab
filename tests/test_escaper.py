"""The one escaper for everything the tool prints from a file."""

import pytest

import collab

# Each class holds at least two code points that must always be escaped.
ESCAPED = {
    "C0 control": ["\x01", "\x1b"],
    "DEL and C1 control": ["\x7f", "\x9b"],
    "format": ["​", "‮", "­"],
    "line and paragraph separator": [" ", " "],
    "variation selector": ["︀", "️", "\U000e0100", "\U000e01ef"],
    "tag": ["\U000e0001", "\U000e0041", "\U000e007f"],
    "Hangul filler": ["ᅟ", "ᅠ", "ㅤ", "ﾠ"],
    "braille blank": ["⠀", "⠀⠀"],
    "space other than U+0020": [" ", " ", "　"],
    "private use": ["", "", "\U000f0000"],
    "unassigned": ["͸", "͹", "￿"],
    "enclosing mark": ["⃝", "⃣"],
}

CASES = [(name, char) for name, chars in ESCAPED.items() for char in chars]


def code(char):
    return "".join("\\u{%04X}" % ord(c) for c in char)


@pytest.mark.parametrize("name, char", CASES, ids=[f"{n} {code(c)}" for n, c in CASES])
def test_hidden_and_control_characters_are_escaped(name, char):
    assert collab.show_text("a" + char + "b") == "a" + code(char) + "b"
    assert collab.show_text("a" + char + "b", one_line=True) == "a" + code(char) + "b"


PASSED = [
    "plain ASCII: ~!@#$%^&*()_+{}|:\"<>?`-=[];',./",
    "café naïve",
    "café with a combining accent",
    "αβγ Ελληνικά",
    "漢字 かな 한국어",
    "\U0001f600\U0001f389❤",
    "a backslash \\ and \\n and \\u0041 stay",
    "multi\nline\twith tab",
]


@pytest.mark.parametrize("text", PASSED)
def test_ordinary_text_passes_unchanged(text):
    assert collab.show_text(text) == text


def test_newline_and_tab_are_escaped_on_one_line():
    assert collab.show_text("a\nb\tc", one_line=True) == "a\\u{000A}b\\u{0009}c"


def test_a_literal_escape_code_is_never_ambiguous():
    shown = collab.show_text("look: \\u{001B} and \x1b")
    assert shown == "look: \\u{005C}u{001B} and \\u{001B}"
    assert collab.show_text("\\u{") == "\\u{005C}u{"
    assert collab.show_text("\\u") == "\\u"


def test_a_line_that_starts_like_a_frame_line_is_escaped():
    text = "[collab 0000000000000000 end] message 1\nok [collab x\n[collab y\n [collab z"
    assert collab.show_text(text) == (
        "\\u{005B}collab 0000000000000000 end] message 1\nok [collab x\n\\u{005B}collab y\n [collab z"
    )
    assert collab.show_line("[collab x\n[collab y") == "\\u{005B}collab x\\u{000A}\\u{005B}collab y"
    assert collab.show_text("[colla") == "[colla" and collab.show_text("[note]") == "[note]"


def test_only_one_escaper_is_left():
    for name in ("printable", "escape_text", "has_control_characters"):
        assert not hasattr(collab, name), name


def test_an_attachment_flag_comes_from_the_same_escaper():
    assert collab.attachment_flag(b"\x89PNG\r\n\x1a\n\x00\x00\xff\xfe") == "binary"
    assert collab.attachment_flag("café 漢字\r\nline\n".encode()) is None
    assert collab.attachment_flag(b"text \x1b[2J\n") == "contains hidden or control characters"
    assert collab.attachment_flag("hidden ️".encode()) == "contains hidden or control characters"
    # A multi-byte character cut at the end of the head is still text.
    assert collab.attachment_flag("xé".encode()[:-1], cut=True) is None
    # Text that only looks like an escape code or a frame line holds no hidden character.
    assert collab.attachment_flag(b'let s = "\\u{1F600}";\n[collab x end]\n') is None
