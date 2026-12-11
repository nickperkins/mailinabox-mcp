from __future__ import annotations

import datetime as dt

import pytest

from mailinabox_mcp.calendars import parse_when
from mailinabox_mcp.dav import DAVError, find_collection
from mailinabox_mcp.mail import decode_folder, encode_folder, html_to_text


@pytest.mark.parametrize(
    ("name", "encoded"),
    [
        ("INBOX", "INBOX"),
        ("Tom & Jerry", "Tom &- Jerry"),
        ("Entwürfe", "Entw&APw-rfe"),
        ("台北", "&U,BTFw-"),
    ],
)
def test_folder_utf7(name: str, encoded: str) -> None:
    assert encode_folder(name) == encoded
    assert decode_folder(encoded) == name


def test_html_to_text() -> None:
    t = html_to_text(
        "<html><head><style>p{}</style></head><body><p>Hi <b>there</b></p>"
        "<ul><li>one</li><li>two</li></ul><a href='https://x.y'>link</a></body></html>"
    )
    assert "p{}" not in t
    assert "Hi there" in t
    assert "- one" in t
    assert "link <https://x.y>" in t


def test_parse_when() -> None:
    assert parse_when("2026-03-14", "UTC") == dt.date(2026, 3, 14)
    d = parse_when("2026-03-14T09:30", "Australia/Sydney")
    assert d.utcoffset() == dt.timedelta(hours=11)
    assert parse_when("2026-03-14T09:30Z", "Australia/Sydney").utcoffset() == dt.timedelta(0)
    with pytest.raises(DAVError):
        parse_when("next tuesday", "UTC")
    with pytest.raises(DAVError):
        parse_when("2026-03-14T09:30", "Mars/Olympus")


def test_find_collection() -> None:
    cols = [
        {"id": "personal", "name": "Personal", "href": "/dav/calendars/me/personal/"},
        {"id": "work-1", "name": "Work", "href": "/dav/calendars/me/work-1/"},
    ]
    assert find_collection(cols, None, "calendar")["id"] == "personal"
    assert find_collection(cols, "work", "calendar")["id"] == "work-1"
    assert find_collection(cols, "work-1", "calendar")["id"] == "work-1"
    assert find_collection(cols, "/dav/calendars/me/work-1", "calendar")["id"] == "work-1"
    with pytest.raises(DAVError, match="Available"):
        find_collection(cols, "nope", "calendar")
