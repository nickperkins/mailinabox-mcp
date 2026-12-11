"""End-to-end test through the MCP protocol (stdio) against live IMAP/SMTP/CalDAV/CardDAV servers.

Skipped unless MIAB_INTEGRATION=1. Uses the normal MIAB_* variables. It sends mail to the account
itself and creates (then deletes) its own events, tasks and contacts, plus a folder named
"MCP-Test.Tëst<tag>". Point it at a test account, not one you care about.

tests/integration/setup.sh starts suitable throwaway servers; see AGENTS.md.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import datetime as dt
import json
import os
import sys
import time
import uuid
from collections.abc import AsyncIterator
from typing import Any

import pytest
from mcp import Client
from mcp.client.stdio import StdioServerParameters

from mailinabox_mcp.config import Config
from mailinabox_mcp.mail import MailClient, _mbox, _quote

pytestmark = pytest.mark.skipif(os.environ.get("MIAB_INTEGRATION") != "1", reason="set MIAB_INTEGRATION=1")


class Session:
    def __init__(self, client: Client):
        self.c = client

    async def call(self, name: str, args: dict[str, Any] | None = None, expect_error: bool = False) -> Any:
        r = await self.c.call_tool(name, args or {})
        texts = [getattr(x, "text", None) for x in r.content]
        if expect_error:
            assert r.is_error, f"{name} should have failed: {texts}"
            return texts[0]
        assert not r.is_error, f"{name}({args}) failed: {texts}"
        if r.structured_content is not None:
            sc = r.structured_content
            return sc["result"] if set(sc) == {"result"} else sc
        return r.content

    async def wait_for(self, folder: str, subject: str, timeout: float = 20) -> dict[str, Any]:
        deadline = time.monotonic() + timeout
        while True:
            res = await self.call("search_emails", {"folder": folder, "subject": subject})
            if res["messages"]:
                return res["messages"][0]
            if time.monotonic() > deadline:
                raise AssertionError(f"message {subject!r} never arrived in {folder}")
            await asyncio.sleep(1)


def _params(**env: str) -> StdioServerParameters:
    return StdioServerParameters(
        command=sys.executable,
        args=["-m", "mailinabox_mcp.server"],
        env={**os.environ, "MCP_TRANSPORT": "stdio", **env},
    )


def _test_folder(tag: str) -> str:
    return f"MCP-Test.Tëst{tag}"


def _purge_mail(tag: str) -> None:
    """Delete every message whose subject carries `tag`, and the test folder."""
    mail = MailClient(Config.from_env())
    folder = _test_folder(tag)
    with mail.imap() as conn:
        for name in ("INBOX", "Sent", "Drafts", "Trash", folder):
            if conn.select(_mbox(name))[0] != "OK":
                continue
            typ, data = conn.uid("SEARCH", "SUBJECT", _quote(tag))
            uids = data[0].split() if typ == "OK" and data and data[0] else []
            if uids:
                conn.uid("STORE", b",".join(uids).decode(), "+FLAGS", "(\\Deleted)")
                conn.expunge()
        conn.select("INBOX")
        conn.unsubscribe(_mbox(folder))
        conn.delete(_mbox(folder))


@contextlib.asynccontextmanager
async def _purge(client: Client, tag: str, created: list[tuple[str, str]]) -> AsyncIterator[None]:
    """Whatever the test did, leave nothing behind: DAV items by href, mail by subject tag, the test folder."""
    try:
        yield
    finally:
        for tool, href in created:
            with contextlib.suppress(Exception):  # best effort: the test usually deleted it already
                await client.call_tool(tool, {"href": href})
        await asyncio.to_thread(_purge_mail, tag)


def test_end_to_end() -> None:
    asyncio.run(_run())


async def _run() -> None:
    me = os.environ["MIAB_USER"]
    tag = uuid.uuid4().hex[:8]
    created: list[tuple[str, str]] = []  # (delete tool, href) of every DAV item the test makes
    async with Client(_params()) as client, _purge(client, tag, created):
        s = Session(client)
        tools = {t.name for t in (await client.list_tools()).tools}
        assert {"send_email", "list_events", "search_contacts"} <= tools

        # ------------------------------------------------------------ email
        folders = {f["name"] for f in await s.call("list_folders")}
        assert {"INBOX", "Sent", "Trash", "Drafts"} <= folders

        att = base64.b64encode(b"hello attachment\n").decode()
        sent = await s.call(
            "send_email",
            {
                "to": [me],
                "subject": f"Test {tag}",
                "body": "Plain body line",
                "html_body": "<p>Hello <b>html</b> <a href='https://example.com'>link</a></p>",
                "attachments": [
                    {"filename": "note.txt", "content_base64": att, "content_type": "text/plain"},
                    {"filename": "blob.bin", "content_base64": base64.b64encode(b"\x00\x01\x02").decode()},
                ],
            },
        )
        assert sent["saved_to"] == "Sent"
        assert sent["save_error"] is None
        assert sent["recipients"] == [me]
        msg = await s.wait_for("INBOX", f"Test {tag}")
        assert msg["unread"]
        full = await s.call("read_email", {"folder": "INBOX", "uid": msg["uid"]})
        assert "Plain body line" in full["body"]
        assert full["attachments"][0]["filename"] == "note.txt"
        html = await s.call("read_email", {"folder": "INBOX", "uid": msg["uid"], "raw_html": True})
        assert "<b>html</b>" in html["body"]
        content = await s.call("get_attachment", {"folder": "INBOX", "uid": msg["uid"], "index": 0})
        assert content[1].text == "hello attachment\n"
        binary = await s.call("get_attachment", {"folder": "INBOX", "uid": msg["uid"], "index": 1})
        assert base64.b64decode(binary[1].resource.blob) == b"\x00\x01\x02"
        async with Client(_params(MIAB_MAX_ATTACHMENT_BYTES="5")) as small:
            too_big = await Session(small).call(
                "get_attachment", {"folder": "INBOX", "uid": msg["uid"], "index": 0}, expect_error=True
            )
        assert "limit" in too_big
        # read_email must not have marked it read
        assert (await s.wait_for("INBOX", f"Test {tag}"))["unread"]
        sent_copy = await s.wait_for("Sent", f"Test {tag}")
        assert not sent_copy["unread"]

        # Non-ASCII subject + search
        await s.call("send_email", {"to": [me], "subject": f"Café {tag} ünïcode", "body": "Grüße"})
        uni = await s.wait_for("INBOX", f"Café {tag}")
        assert "ünïcode" in uni["subject"]

        # Reply threading
        await s.call("send_email", {"reply_to_folder": "INBOX", "reply_to_uid": msg["uid"], "body": "A reply"})
        reply = await s.wait_for("INBOX", f"Re: Test {tag}")
        reply_full = await s.call("read_email", {"folder": "INBOX", "uid": reply["uid"]})
        assert reply_full["to"] == me

        # Reply all: the other original recipient is copied, the account itself is not
        other = f"other{tag}@example.org"
        await s.call("send_email", {"to": [me, other], "subject": f"Group {tag}", "body": "Hi all"})
        group = await s.wait_for("INBOX", f"Group {tag}")
        await s.call(
            "send_email",
            {"reply_to_folder": "INBOX", "reply_to_uid": group["uid"], "reply_all": True, "body": "Reply all"},
        )
        group_reply = await s.wait_for("INBOX", f"Re: Group {tag}")
        group_full = await s.call("read_email", {"folder": "INBOX", "uid": group_reply["uid"]})
        assert other in group_full["cc"]
        assert me not in group_full["cc"]

        # Flags
        await s.call("mark_emails", {"folder": "INBOX", "uids": [msg["uid"]], "read": True, "flagged": True})
        flagged = await s.call("search_emails", {"folder": "INBOX", "subject": tag, "flagged_only": True})
        assert [m["uid"] for m in flagged["messages"]] == [msg["uid"]]
        unread = await s.call("search_emails", {"folder": "INBOX", "subject": tag, "unread_only": True})
        assert msg["uid"] not in [m["uid"] for m in unread["messages"]]

        # Search filters and paging
        base = {"folder": "INBOX", "subject": tag}
        by_text = await s.call("search_emails", {**base, "text": "Plain body line"})
        assert [m["uid"] for m in by_text["messages"]] == [msg["uid"]]
        by_sender = await s.call("search_emails", {**base, "from_address": me})
        assert msg["uid"] in [m["uid"] for m in by_sender["messages"]]
        assert (await s.call("search_emails", {**base, "to_address": other}))["total"] >= 1
        assert (await s.call("search_emails", {**base, "since": "2000-01-01"}))["total"] >= 3
        assert (await s.call("search_emails", {**base, "before": "2000-01-01"}))["total"] == 0
        first = await s.call("search_emails", {**base, "limit": 1})
        second = await s.call("search_emails", {**base, "limit": 1, "offset": 1})
        assert first["total"] == second["total"] >= 3
        assert first["messages"][0]["uid"] != second["messages"][0]["uid"]

        # Text that would start a second IMAP command is refused, not executed
        injected = await s.call("search_emails", {"text": f"x\r\na1 DELETE INBOX\r\n{tag}"}, expect_error=True)
        assert "line breaks" in injected
        assert "INBOX" in {f["name"] for f in await s.call("list_folders")}

        # Folder with non-ASCII name, move, delete to Trash, then permanently
        folder = _test_folder(tag)
        await s.call("create_folder", {"name": folder})
        assert folder in {f["name"] for f in await s.call("list_folders")}
        await s.call("move_emails", {"folder": "INBOX", "uids": [msg["uid"]], "destination": folder})
        moved = await s.wait_for(folder, f"Test {tag}")
        await s.call("delete_emails", {"folder": folder, "uids": [moved["uid"]]})
        trashed = await s.wait_for("Trash", f"Test {tag}")
        await s.call("delete_emails", {"folder": "Trash", "uids": [trashed["uid"]]})
        assert (await s.call("search_emails", {"folder": "Trash", "subject": f"Test {tag}"}))["total"] == 0

        await s.call("save_draft", {"to": [me], "subject": f"Draft {tag}", "body": "draft", "bcc": ["x@example.org"]})
        await s.wait_for("Drafts", f"Draft {tag}")

        err = await s.call("search_emails", {"folder": "No-Such-Folder"}, expect_error=True)
        assert "not found" in err

        # --------------------------------------------------------- calendar
        cals = await s.call("list_calendars")
        assert cals
        assert "VEVENT" in cals[0]["components"]
        day = (dt.date.today() + dt.timedelta(days=7)).isoformat()
        ev = await s.call(
            "create_event",
            {
                "summary": f"Meeting {tag}",
                "start": f"{day}T10:00",
                "end": f"{day}T11:30",
                "location": "Room 1",
                "description": "Agenda",
                "reminder_minutes": [15],
            },
        )
        created.append(("delete_event", ev["href"]))
        assert ev["start"].startswith(f"{day}T10:00")
        assert ev["reminders"]
        allday = await s.call("create_event", {"summary": f"Holiday {tag}", "start": day, "end": day})
        created.append(("delete_event", allday["href"]))
        assert allday["all_day"]
        assert allday["end"] == (dt.date.fromisoformat(day) + dt.timedelta(days=1)).isoformat()
        weekly = await s.call(
            "create_event",
            {"summary": f"Weekly {tag}", "start": f"{day}T08:00", "recurrence_rule": "FREQ=WEEKLY;COUNT=3"},
        )
        created.append(("delete_event", weekly["href"]))
        end_range = (dt.date.fromisoformat(day) + dt.timedelta(days=30)).isoformat()
        events = await s.call("list_events", {"start": day, "end": end_range, "query": tag})
        names = [e["summary"] for e in events]
        assert names.count(f"Weekly {tag}") == 3, names
        assert f"Meeting {tag}" in names
        assert f"Holiday {tag}" in names
        assert events == sorted(events, key=lambda e: e["start"][:10])
        assert {e["calendar"] for e in events} == {ev["calendar"]}  # same name from list_events and get_event

        moved_ev = await s.call("update_event", {"href": ev["href"], "start": f"{day}T14:00", "location": ""})
        assert moved_ev["start"].startswith(f"{day}T14:00")
        assert moved_ev["end"].startswith(f"{day}T15:30")
        assert moved_ev.get("location") is None
        for e in (ev, allday, weekly):
            await s.call("delete_event", {"href": e["href"]})
        assert not await s.call("list_events", {"start": day, "end": end_range, "query": tag})

        # Tasks
        task = await s.call("create_task", {"summary": f"Task {tag}", "due": day, "priority": 1})
        created.append(("delete_task", task["href"]))
        assert any(t["summary"] == f"Task {tag}" for t in await s.call("list_tasks"))
        done = await s.call("update_task", {"href": task["href"], "completed": True})
        assert done["completed"]
        assert done["calendar"] == task["calendar"]
        assert not any(t["summary"] == f"Task {tag}" for t in await s.call("list_tasks"))
        assert any(t["summary"] == f"Task {tag}" for t in await s.call("list_tasks", {"include_completed": True}))
        await s.call("delete_task", {"href": task["href"]})

        # --------------------------------------------------------- contacts
        books = await s.call("list_address_books")
        assert books
        c = await s.call(
            "create_contact",
            {
                "given_name": "Ada",
                "family_name": f"Lovelace{tag}",
                "emails": [{"email": f"ada{tag}@example.org", "type": ["work"]}],
                "phones": [{"number": "+61 2 9999 1234", "type": ["cell"]}],
                "organization": "Analytical Engines",
                "birthday": "1815-12-10",
                "addresses": [{"type": "home", "street": "1 Main St", "city": "London", "country": "UK"}],
            },
        )
        created.append(("delete_contact", c["href"]))
        assert c["address_book"] == books[0]["name"]
        assert c["name"] == f"Ada Lovelace{tag}"
        assert c["emails"][0]["type"] == ["work"]
        for q in (f"lovelace{tag}", f"ada{tag}@", "9999 1234"):
            found = await s.call("search_contacts", {"query": q})
            assert [x["href"] for x in found] == [c["href"]], (q, found)
        upd = await s.call(
            "update_contact", {"href": c["href"], "title": "Countess", "phones": [{"number": "+44 20 7946 0000"}]}
        )
        assert upd["title"] == "Countess"
        assert [p["number"] for p in upd["phones"]] == ["+44 20 7946 0000"]
        assert upd["addresses"][0]["city"] == "London"
        await s.call("delete_contact", {"href": c["href"]})
        assert not await s.call("search_contacts", {"query": f"lovelace{tag}"})

    print(json.dumps({"ok": True, "tag": tag}))
