"""Message format: the writer and the strict parser."""

import random

import pytest

import collab
from collab import CollabError, Malformed, Message, format_message, parse_message

SHA = "ab" * 32
GOOD_HEADER = b"from: cto\nto: astra\nkind: request\ntime: 2026-12-10T01:02:03Z\n"


def good(body=b"Review design v3\nBody text.\n", header=GOOD_HEADER):
    return header + b"\n" + body


def reason(data):
    result = parse_message(data)
    assert isinstance(result, Malformed), result
    return result.reason


def test_round_trip_keeps_every_field():
    message = Message(
        sender="cto",
        to="astra",
        kind="reply",
        time="2026-12-10T01:02:03Z",
        body="Héllo\nsecond line\n",
        reply_to=7,
        attach=[(SHA, "design-v3.md"), ("cd" * 32, "notes.txt")],
    )
    data = format_message(message)
    assert data.startswith(b"from: cto\nto: astra\nkind: reply\nreply-to: 7\n")
    assert parse_message(data) == message


def test_good_message_parses():
    result = parse_message(good())
    assert isinstance(result, Message)
    assert result.sender == "cto" and result.kind == "request"
    assert result.body == "Review design v3\nBody text.\n"


def test_empty_body_is_allowed():
    assert parse_message(good(b"")).body == ""


def test_writer_refuses_what_the_parser_would_refuse():
    bad = Message("cto", "astra\nkind: inform", "request", "2026-12-10T01:02:03Z", "x")
    with pytest.raises(CollabError):
        format_message(bad)


@pytest.mark.parametrize(
    "header, expected",
    [
        (GOOD_HEADER + b"from: cto\n", "repeated"),
        (GOOD_HEADER + b"subject: hi\n", "unknown"),
        (GOOD_HEADER + b"reply-to: 7\n", "reply-to"),
        (b"from: cto\nto: astra\nkind: reply\ntime: 2026-12-10T01:02:03Z\n", "reply-to"),
        (b"from: cto\nto: astra\nkind: wave\ntime: 2026-12-10T01:02:03Z\n", "kind"),
        (b"from: Cto\nto: astra\nkind: inform\ntime: 2026-12-10T01:02:03Z\n", "from"),
        (b"from: cto\nkind: inform\ntime: 2026-12-10T01:02:03Z\n", "missing"),
        (b"from: cto\nto: astra\nkind: inform\ntime: 2026-12-10 01:02:03\n", "time"),
        (b"from: cto\nto: astra\nkind: inform\ntime: 2026-13-10T01:02:03Z\n", "time"),
        (GOOD_HEADER + b"attach: " + SHA.encode() + b" .hidden\n", "attach"),
        (GOOD_HEADER + b"attach: " + SHA.upper().encode() + b" a.md\n", "attach"),
        (GOOD_HEADER + b"attach: " + SHA.encode() + b" a/b\n", "attach"),
        (GOOD_HEADER + (b"attach: " + SHA.encode() + b" a.md\n") * 21, "attach"),
        (GOOD_HEADER + b"from:cto\n", "key: value"),
        (GOOD_HEADER + b"to: astra\t\n", "key: value"),
        (GOOD_HEADER.replace(b"astra", b"astr\xc3\xa1"), "ASCII"),
        (GOOD_HEADER + b"x" * 5000 + b"\n", "4096"),
    ],
)
def test_bad_headers_are_malformed(header, expected):
    assert expected in reason(good(header=header))


def reply_header(value):
    return (
        b"from: cto\nto: astra\nkind: reply\nreply-to: "
        + value
        + b"\ntime: 2026-12-10T01:02:03Z\n"
    )


@pytest.mark.parametrize(
    "value",
    [
        (chr(0x661) + chr(0x662)).encode(),  # Arabic-Indic digits
        b"+12",
        b"1_2",
        b"0",
        b"07",
        b"1234567890",
        b" 12",
    ],
)
def test_bad_reply_to_is_malformed(value):
    assert isinstance(parse_message(good(header=reply_header(value))), Malformed)


def test_good_reply_to_parses():
    assert parse_message(good(header=reply_header(b"123456789"))).reply_to == 123456789


def test_one_megabyte_header_line_is_malformed():
    data = b"from: " + b"a" * (1024 * 1024) + b"\n" + GOOD_HEADER[10:] + b"\nbody"
    assert "4096" in reason(data)


def test_nul_in_header_is_malformed():
    assert "NUL" in reason(good(header=GOOD_HEADER.replace(b"astra", b"ast\0ra")))


def test_nul_in_body_is_malformed():
    assert "NUL" in reason(good(b"hello\0world"))


def test_carriage_return_in_header_is_malformed():
    assert "carriage return" in reason(good(header=GOOD_HEADER.replace(b"\n", b"\r\n")))


def test_carriage_return_in_body_is_allowed():
    assert parse_message(good(b"line\r\n")).body == "line\r\n"


def test_invalid_utf8_body_is_malformed():
    assert "UTF-8" in reason(good(b"caf\xe9"))


def test_missing_blank_line_is_malformed():
    assert "blank line" in reason(GOOD_HEADER + b"body without a blank line\n")
    assert "blank line" in reason(GOOD_HEADER)


def test_body_over_the_limit_is_malformed():
    assert parse_message(good(b"x" * collab.BODY_LIMIT)).body == "x" * collab.BODY_LIMIT
    assert "8000" in reason(good(b"x" * (collab.BODY_LIMIT + 1)))


def test_parser_never_raises_on_random_bytes():
    rng = random.Random(1234)
    pieces = [GOOD_HEADER, b"\n", b"\r", b"\0", b"from: ", b"reply-to: 1\n", b"\xff", b"x"]
    for _ in range(3000):
        data = b"".join(rng.choice(pieces) for _ in range(rng.randint(0, 12)))
        if rng.random() < 0.3:
            data = bytes(rng.getrandbits(8) for _ in range(rng.randint(0, 64)))
        result = parse_message(data)
        assert isinstance(result, (Message, Malformed))
