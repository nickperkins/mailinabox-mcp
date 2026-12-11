"""Guards that don't need a mail server: DAV href confinement, ETag-guarded writes, IMAP quoting, tool exposure."""

from __future__ import annotations

import asyncio
import dataclasses
import os

import httpx
import pytest

from mailinabox_mcp.config import Config
from mailinabox_mcp.dav import DAVClient, DAVError
from mailinabox_mcp.mail import MailError, _quote
from mailinabox_mcp.server import build_http_app, build_server

ROOT = "/cloud/remote.php/dav/"


@pytest.fixture
def cfg(monkeypatch: pytest.MonkeyPatch) -> Config:
    for name in [n for n in os.environ if n.startswith(("MIAB_", "MCP_"))]:  # ambient settings must not leak in
        monkeypatch.delenv(name)
    for name, value in {
        "MIAB_HOST": "box.example.com",
        "MIAB_USER": "me@example.com",
        "MIAB_PASSWORD": "x",
        "MIAB_ENV_FILE": "/nonexistent",
    }.items():
        monkeypatch.setenv(name, value)
    return Config.from_env()


def dav_client(cfg: Config, requests: list[httpx.Request], etag: str | None = '"v1"', status: int = 204) -> DAVClient:
    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.method == "GET":
            return httpx.Response(200, text="BEGIN:VCALENDAR", headers={"ETag": etag} if etag else {})
        return httpx.Response(status)

    dav = DAVClient(cfg)
    dav._client.close()
    dav._client = httpx.Client(transport=httpx.MockTransport(handler))
    return dav


# --------------------------------------------------------------------------- DAV hrefs
@pytest.mark.parametrize(
    ("href", "expected"),
    [
        (f"{ROOT}calendars/me/personal/a.ics", f"https://box.example.com{ROOT}calendars/me/personal/a.ics"),
        (f"https://box.example.com{ROOT}calendars/me/", f"https://box.example.com{ROOT}calendars/me/"),
        (f"{ROOT}calendars/me/my cal/a b.ics", f"https://box.example.com{ROOT}calendars/me/my%20cal/a%20b.ics"),
        (ROOT, f"https://box.example.com{ROOT}"),
    ],
)
def test_url_accepts_hrefs_under_the_dav_root(cfg: Config, href: str, expected: str) -> None:
    assert DAVClient(cfg).url(href) == expected


@pytest.mark.parametrize(
    "href",
    [
        "https://evil.example/x.ics",  # would receive the account's credentials
        "http://box.example.com/cloud/remote.php/dav/x.ics",  # wrong scheme: cleartext credentials
        "https://box.example.com:8443/cloud/remote.php/dav/x.ics",
        "/etc/passwd",
        "/cloud/index.php",
        f"{ROOT}../../admin/x",
        f"{ROOT}%2e%2e/%2e%2e/admin/x",
        "calendars/me/x.ics",
    ],
)
def test_url_refuses_hrefs_outside_the_dav_root(cfg: Config, href: str) -> None:
    with pytest.raises(DAVError, match="Refusing"):
        DAVClient(cfg).url(href)


def test_request_to_foreign_host_is_never_sent(cfg: Config) -> None:
    sent: list[httpx.Request] = []
    with pytest.raises(DAVError):
        dav_client(cfg, sent).get("https://evil.example/x.ics")
    assert sent == []


# --------------------------------------------------------------------------- ETag-guarded writes
def test_put_update_sends_if_match(cfg: Config) -> None:
    sent: list[httpx.Request] = []
    dav_client(cfg, sent).put(f"{ROOT}a.ics", "data", "text/calendar", etag='"v1"')
    assert sent[0].headers["If-Match"] == '"v1"'


def test_put_create_sends_if_none_match(cfg: Config) -> None:
    sent: list[httpx.Request] = []
    dav_client(cfg, sent).put(f"{ROOT}a.ics", "data", "text/calendar", create=True)
    assert sent[0].headers["If-None-Match"] == "*"


def test_put_without_etag_is_refused(cfg: Config) -> None:
    sent: list[httpx.Request] = []
    with pytest.raises(DAVError, match="no ETag"):
        dav_client(cfg, sent).put(f"{ROOT}a.ics", "data", "text/calendar")
    assert sent == []


def test_stale_etag_gives_a_retry_message(cfg: Config) -> None:
    with pytest.raises(DAVError, match="changed on the server"):
        dav_client(cfg, [], status=412).put(f"{ROOT}a.ics", "data", "text/calendar", etag='"old"')


def test_delete_is_guarded_by_the_current_etag(cfg: Config) -> None:
    sent: list[httpx.Request] = []
    dav_client(cfg, sent).delete(f"{ROOT}a.ics")
    assert [r.method for r in sent] == ["GET", "DELETE"]
    assert sent[1].headers["If-Match"] == '"v1"'


def test_delete_without_etag_is_refused(cfg: Config) -> None:
    sent: list[httpx.Request] = []
    with pytest.raises(DAVError, match="no ETag"):
        dav_client(cfg, sent, etag=None).delete(f"{ROOT}a.ics")
    assert [r.method for r in sent] == ["GET"]


# --------------------------------------------------------------------------- IMAP quoting
def test_quote_escapes_quotes_and_backslashes() -> None:
    assert _quote('a"b\\c') == '"a\\"b\\\\c"'


@pytest.mark.parametrize("text", ["x\r\na1 DELETE INBOX", "x\ny", "x\ry", "x\x00y"])
def test_quote_refuses_text_that_could_start_a_second_command(text: str) -> None:
    with pytest.raises(MailError, match="line breaks"):
        _quote(text)


# --------------------------------------------------------------------------- tool exposure
def tool_names(cfg: Config) -> set[str]:
    return {t.name for t in asyncio.run(build_server(cfg).list_tools())}


WRITE_TOOLS = {
    "mark_emails",
    "move_emails",
    "delete_emails",
    "create_folder",
    "save_draft",
    "send_email",
    "create_event",
    "update_event",
    "delete_event",
    "create_task",
    "update_task",
    "delete_task",
    "create_contact",
    "update_contact",
    "delete_contact",
}


def test_read_only_mode_registers_no_write_tool(cfg: Config) -> None:
    names = tool_names(dataclasses.replace(cfg, read_only=True, allow_send=False))
    assert names.isdisjoint(WRITE_TOOLS)
    assert {"search_emails", "read_email", "list_events", "search_contacts"} <= names


def test_sending_can_be_disabled_on_its_own(cfg: Config) -> None:
    names = tool_names(dataclasses.replace(cfg, allow_send=False))
    assert "send_email" not in names
    assert {"save_draft", "delete_emails"} <= names


def test_read_email_cannot_change_a_message(cfg: Config) -> None:
    tools = {t.name: t for t in asyncio.run(build_server(cfg).list_tools())}
    assert "mark_as_read" not in tools["read_email"].input_schema["properties"]


# --------------------------------------------------------------------------- startup guards
def test_http_app_refuses_to_build_without_a_token(cfg: Config) -> None:
    with pytest.raises(SystemExit, match="MCP_AUTH_TOKEN"):
        build_http_app(cfg, build_server(cfg))


def test_wildcard_allowed_hosts_is_refused(cfg: Config, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MCP_ALLOWED_HOSTS", "box.example.com,*")
    with pytest.raises(SystemExit, match="DNS-rebinding"):
        Config.from_env()


def test_bad_port_names_the_variable(cfg: Config, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MIAB_IMAP_PORT", "ninety")
    with pytest.raises(SystemExit, match="MIAB_IMAP_PORT"):
        Config.from_env()
