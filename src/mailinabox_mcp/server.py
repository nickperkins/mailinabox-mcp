"""MCP server exposing a Mail-in-a-Box account: email, calendars, tasks and contacts."""

from __future__ import annotations

import base64
import functools
import hmac
import logging
import os
from collections.abc import Callable
from email.message import EmailMessage
from typing import Any, TypeVar

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import (
    BlobResourceContents,
    EmbeddedResource,
    ImageContent,
    TextContent,
    ToolAnnotations,
)
from pydantic import BaseModel, Field

from .calendars import CalendarClient
from .config import Config
from .contacts import ContactsClient
from .dav import DAVClient, DAVError
from .mail import MailClient, MailError

log = logging.getLogger("mailinabox_mcp")

INSTRUCTIONS = """\
Access to one Mail-in-a-Box account: email (IMAP/SMTP), calendars and tasks (CalDAV) and contacts (CardDAV).

Email messages are identified by (folder, uid); get them from search_emails. Calendar events, tasks and
contacts are identified by their `href`, returned by the list/search tools. Dates are ISO 8601;
times without an offset are interpreted in the server's configured timezone.
Before sending email or deleting anything, confirm with the user unless they have clearly asked for it.
"""

READ = ToolAnnotations(read_only_hint=True, open_world_hint=False)
WRITE = ToolAnnotations(read_only_hint=False, destructive_hint=False, idempotent_hint=False, open_world_hint=False)
DESTRUCTIVE = ToolAnnotations(read_only_hint=False, destructive_hint=True, open_world_hint=False)
SEND = ToolAnnotations(read_only_hint=False, destructive_hint=False, idempotent_hint=False, open_world_hint=True)

F = TypeVar("F", bound=Callable[..., Any])


def _errors(fn: F) -> F:
    """Turn expected failures into ToolErrors so their message reaches the client."""

    @functools.wraps(fn)
    def wrapper(*args: Any, **kwargs: Any) -> Any:
        try:
            return fn(*args, **kwargs)
        except (MailError, DAVError, ValueError) as e:
            raise ToolError(str(e)) from e

    return wrapper  # type: ignore[return-value]


# --------------------------------------------------------------------------- #
# Input models
# --------------------------------------------------------------------------- #
class OutgoingAttachment(BaseModel):
    filename: str
    content_base64: str = Field(description="File content, base64-encoded")
    content_type: str = Field("application/octet-stream", description="MIME type, e.g. application/pdf")


class ContactEmail(BaseModel):
    email: str
    type: list[str] = Field(default_factory=list, description="e.g. ['work'] or ['home']")


class ContactPhone(BaseModel):
    number: str
    type: list[str] = Field(default_factory=list, description="e.g. ['cell'], ['work'], ['home']")


class ContactAddress(BaseModel):
    type: str = Field("", description="e.g. 'home' or 'work'")
    street: str = ""
    city: str = ""
    region: str = ""
    postcode: str = ""
    country: str = ""


def _contact_fields(**kw: Any) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for k, v in kw.items():
        if v is None:
            continue
        if isinstance(v, list):
            v = [x.model_dump() if isinstance(x, BaseModel) else x for x in v]
        out[k] = v
    return out


# --------------------------------------------------------------------------- #
# Server
# --------------------------------------------------------------------------- #
def build_server(cfg: Config) -> MCPServer:
    mail = MailClient(cfg)
    dav = DAVClient(cfg)
    cal = CalendarClient(dav, cfg.timezone)
    contacts = ContactsClient(dav)

    mcp = MCPServer(
        name="mailinabox",
        title="Mail-in-a-Box",
        instructions=INSTRUCTIONS,
        version="0.1.0",
    )

    def tool(annotations: ToolAnnotations, *, write: bool = False, structured: bool | None = None) -> Callable[[F], F]:
        def deco(fn: F) -> F:
            if write and cfg.read_only:
                return fn  # not registered in read-only mode
            mcp.tool(annotations=annotations, structured_output=structured)(_errors(fn))
            return fn

        return deco

    # ================================================================ EMAIL
    @tool(READ)
    def list_folders() -> list[dict[str, Any]]:
        """List mail folders with their total and unread message counts."""
        return mail.list_folders()

    @tool(READ)
    def search_emails(
        folder: str = "INBOX",
        text: str | None = None,
        from_address: str | None = None,
        to_address: str | None = None,
        subject: str | None = None,
        since: str | None = None,
        before: str | None = None,
        unread_only: bool = False,
        flagged_only: bool = False,
        limit: int = 20,
        offset: int = 0,
    ) -> dict[str, Any]:
        """Search or list emails in a folder, newest first. With no criteria, lists the latest messages.

        Args:
            folder: Folder name from list_folders (default INBOX).
            text: Match anywhere in headers or body.
            from_address: Match the From header (name or address, substring).
            to_address: Match the To header.
            subject: Match the subject (substring).
            since: Only messages on/after this date (YYYY-MM-DD).
            before: Only messages before this date (YYYY-MM-DD).
            unread_only: Only unread messages.
            flagged_only: Only flagged/starred messages.
            limit: Max results (1-200).
            offset: Skip this many results, for paging.
        """
        return mail.search(
            folder, text, from_address, to_address, subject, since, before, unread_only, flagged_only, limit, offset
        )

    @tool(READ)
    def read_email(
        folder: str, uid: int, mark_as_read: bool = False, max_chars: int = 20000, raw_html: bool = False
    ) -> dict[str, Any]:
        """Read one email: headers, body text and a list of attachments.

        Args:
            folder: Folder containing the message.
            uid: Message UID from search_emails.
            mark_as_read: Also mark the message as read (off by default: reading does not change it).
            max_chars: Truncate the body after this many characters.
            raw_html: Return the HTML body as-is instead of converting it to text.
        """
        if mark_as_read and cfg.read_only:
            raise ToolError("Server is in read-only mode")
        return mail.get_message(folder, uid, mark_as_read, max_chars, raw_html)

    @tool(READ, structured=False)
    def get_attachment(folder: str, uid: int, index: int) -> list[Any]:
        """Download one attachment of an email (index from read_email's attachments list).

        Text files are returned as text, images as images, anything else as an embedded binary resource.
        """
        try:
            meta, data = mail.get_attachment(folder, uid, index)
        except MailError as e:
            raise ToolError(str(e)) from e
        limit = int(os.environ.get("MIAB_MAX_ATTACHMENT_BYTES", str(10 * 1024 * 1024)))
        if len(data) > limit:
            raise ToolError(
                f"Attachment is {len(data)} bytes, above the {limit}-byte limit (MIAB_MAX_ATTACHMENT_BYTES)"
            )
        ctype = meta["content_type"]
        header = TextContent(type="text", text=f"{meta['filename'] or 'attachment'} ({ctype}, {len(data)} bytes)")
        if ctype.startswith("text/") or ctype in ("application/json", "application/xml", "text/calendar"):
            return [header, TextContent(type="text", text=data.decode(meta["charset"] or "utf-8", errors="replace"))]
        b64 = base64.b64encode(data).decode()
        if ctype.startswith("image/"):
            return [header, ImageContent(type="image", data=b64, mime_type=ctype)]
        uri = f"imap://{cfg.username}@{cfg.imap_host}/{folder};UID={uid};SECTION={index}"
        return [
            header,
            EmbeddedResource(type="resource", resource=BlobResourceContents(uri=uri, mime_type=ctype, blob=b64)),
        ]

    @tool(WRITE, write=True)
    def mark_emails(folder: str, uids: list[int], read: bool | None = None, flagged: bool | None = None) -> str:
        """Mark emails as read/unread and/or flagged/unflagged.

        Args:
            folder: Folder containing the messages.
            uids: Message UIDs.
            read: true = mark read, false = mark unread, omit = leave.
            flagged: true = flag (star), false = unflag, omit = leave.
        """
        if read is None and flagged is None:
            raise ToolError("Nothing to change: pass read and/or flagged")
        mail.set_flags(folder, uids, read, flagged)
        return f"Updated {len(uids)} message(s)"

    @tool(WRITE, write=True)
    def move_emails(folder: str, uids: list[int], destination: str) -> str:
        """Move emails to another folder (e.g. Archive, Spam, or a custom folder)."""
        mail.move(folder, uids, destination)
        return f"Moved {len(uids)} message(s) from {folder} to {destination}"

    @tool(DESTRUCTIVE, write=True)
    def delete_emails(folder: str, uids: list[int], permanent: bool = False) -> str:
        """Delete emails. By default they are moved to Trash; permanent=true (or deleting from Trash) erases them."""
        result = mail.delete(folder, uids, permanent)
        return f"{len(uids)} message(s) {result}"

    @tool(WRITE, write=True)
    def create_folder(name: str) -> str:
        """Create a mail folder. Use '.' to nest on Mail-in-a-Box, e.g. 'Projects.Acme'."""
        mail.create_folder(name)
        return f"Created folder {name}"

    def _compose(
        to: list[str] | None,
        subject: str,
        body: str,
        cc: list[str] | None,
        bcc: list[str] | None,
        html_body: str | None,
        reply_to_folder: str | None,
        reply_to_uid: int | None,
        reply_all: bool,
        attachments: list[OutgoingAttachment] | None,
    ) -> tuple[EmailMessage, list[str]]:
        return mail.build_message(
            to or [],
            subject,
            body,
            cc,
            bcc,
            html_body,
            reply_to_folder,
            reply_to_uid,
            reply_all,
            [a.model_dump() for a in attachments or []],
        )

    if cfg.allow_send:

        @tool(SEND, write=True)
        def send_email(
            body: str,
            to: list[str] | None = None,
            subject: str = "",
            cc: list[str] | None = None,
            bcc: list[str] | None = None,
            html_body: str | None = None,
            reply_to_folder: str | None = None,
            reply_to_uid: int | None = None,
            reply_all: bool = False,
            attachments: list[OutgoingAttachment] | None = None,
        ) -> dict[str, Any]:
            """Send an email from this account and save a copy to Sent. Confirm with the user before sending.

            To reply, pass reply_to_folder + reply_to_uid: threading headers are set, and `to` and `subject`
            default to the sender and "Re: <subject>". reply_all adds the original To/Cc recipients.

            Args:
                body: Plain-text body.
                to: Recipient addresses ("Name <a@b.c>" or "a@b.c").
                subject: Subject line.
                cc: Cc recipients.
                bcc: Bcc recipients.
                html_body: Optional HTML alternative to the plain-text body.
                reply_to_folder: Folder of the message being replied to.
                reply_to_uid: UID of the message being replied to.
                reply_all: Reply to all original recipients.
                attachments: Files to attach.
            """
            msg, bcc_list = _compose(
                to, subject, body, cc, bcc, html_body, reply_to_folder, reply_to_uid, reply_all, attachments
            )
            return mail.send(msg, bcc_list)

    @tool(WRITE, write=True)
    def save_draft(
        body: str,
        to: list[str] | None = None,
        subject: str = "",
        cc: list[str] | None = None,
        bcc: list[str] | None = None,
        html_body: str | None = None,
        reply_to_folder: str | None = None,
        reply_to_uid: int | None = None,
        reply_all: bool = False,
        attachments: list[OutgoingAttachment] | None = None,
    ) -> str:
        """Save an email to the Drafts folder without sending it, for the user to review and send.

        Takes the same arguments as send_email (including replying to a message).
        """
        msg, bcc_list = _compose(
            to, subject, body, cc, bcc, html_body, reply_to_folder, reply_to_uid, reply_all, attachments
        )
        if bcc_list:
            msg["Bcc"] = ", ".join(bcc_list)
        drafts = os.environ.get("MIAB_DRAFTS_FOLDER", "Drafts")
        mail.append(drafts, msg, "(\\Draft \\Seen)")
        return f"Draft saved to {drafts}"

    # ============================================================= CALENDAR
    @tool(READ)
    def list_calendars() -> list[dict[str, Any]]:
        """List calendars (and which support events / tasks). The first one is the default."""
        return cal.list_calendars()

    @tool(READ)
    def list_events(
        start: str, end: str, calendar: str | None = None, query: str | None = None, limit: int = 200
    ) -> list[dict[str, Any]]:
        """List events between two dates across all calendars (or one), with recurring events expanded.

        Args:
            start: Start of range, e.g. 2026-03-01 or 2026-03-01T09:00.
            end: End of range; a plain date includes that whole day.
            calendar: Calendar name or id (default: all calendars).
            query: Only events whose title, location or description contains this text.
            limit: Max events returned.
        """
        return cal.list_events(start, end, calendar, query, limit)

    @tool(READ)
    def get_event(href: str) -> dict[str, Any]:
        """Get full details of an event (description, attendees, recurrence rule, reminders) by href."""
        return cal.get_event(href)

    @tool(WRITE, write=True)
    def create_event(
        summary: str,
        start: str,
        end: str | None = None,
        calendar: str | None = None,
        location: str | None = None,
        description: str | None = None,
        recurrence_rule: str | None = None,
        reminder_minutes: list[int] | None = None,
        attendees: list[str] | None = None,
        timezone: str | None = None,
    ) -> dict[str, Any]:
        """Create a calendar event.

        Args:
            summary: Event title.
            start: Date (YYYY-MM-DD) for an all-day event, or date-time (YYYY-MM-DDTHH:MM).
            end: Same form as start. Defaults to 1 hour (or 1 day for all-day). For all-day events the
                end date is inclusive (2026-03-14 to 2026-03-15 is a two-day event).
            calendar: Calendar name or id (default: the default calendar).
            location: Location text.
            description: Notes.
            recurrence_rule: iCalendar RRULE, e.g. "FREQ=WEEKLY;BYDAY=MO;COUNT=10".
            reminder_minutes: Reminders, in minutes before the start, e.g. [15, 1440].
            attendees: Email addresses to invite. Nextcloud may email them an invitation.
            timezone: IANA timezone for times without an offset (default: server timezone).
        """
        return cal.create_event(
            summary, start, end, calendar, location, description, recurrence_rule, reminder_minutes, attendees, timezone
        )

    @tool(WRITE, write=True)
    def update_event(
        href: str,
        summary: str | None = None,
        start: str | None = None,
        end: str | None = None,
        location: str | None = None,
        description: str | None = None,
        recurrence_rule: str | None = None,
        reminder_minutes: list[int] | None = None,
        timezone: str | None = None,
    ) -> dict[str, Any]:
        """Change an event. Only the fields given are changed; pass "" to clear location, description or
        recurrence_rule, and [] to remove reminders. Moving only `start` keeps the duration.
        For a recurring event this changes the whole series.
        """
        return cal.update_event(
            href, summary, start, end, location, description, recurrence_rule, reminder_minutes, timezone
        )

    @tool(DESTRUCTIVE, write=True)
    def delete_event(href: str) -> str:
        """Delete an event (all occurrences, if recurring)."""
        cal.delete(href)
        return "Event deleted"

    # ---------------------------------------------------------------- tasks
    @tool(READ)
    def list_tasks(calendar: str | None = None, include_completed: bool = False) -> list[dict[str, Any]]:
        """List tasks (to-dos), open ones first, ordered by due date."""
        return cal.list_tasks(calendar, include_completed)

    @tool(WRITE, write=True)
    def create_task(
        summary: str,
        due: str | None = None,
        description: str | None = None,
        priority: int | None = None,
        calendar: str | None = None,
    ) -> dict[str, Any]:
        """Create a task. priority: 1 (highest) to 9 (lowest)."""
        return cal.create_task(summary, calendar, due, description, priority)

    @tool(WRITE, write=True)
    def update_task(
        href: str,
        completed: bool | None = None,
        summary: str | None = None,
        due: str | None = None,
        description: str | None = None,
        priority: int | None = None,
    ) -> dict[str, Any]:
        """Update a task or mark it completed/not completed. Pass due="" to clear the due date."""
        return cal.update_task(href, completed, summary, due, description, priority)

    @tool(DESTRUCTIVE, write=True)
    def delete_task(href: str) -> str:
        """Delete a task."""
        cal.delete(href)
        return "Task deleted"

    # ============================================================= CONTACTS
    @tool(READ)
    def list_address_books() -> list[dict[str, Any]]:
        """List address books. The first one is the default."""
        return contacts.list_address_books()

    @tool(READ)
    def search_contacts(
        query: str | None = None, address_book: str | None = None, limit: int = 50
    ) -> list[dict[str, Any]]:
        """Find contacts by name, email, organisation, nickname or phone number. Omit query to list all."""
        return contacts.search(query, address_book, limit)

    @tool(READ)
    def get_contact(href: str) -> dict[str, Any]:
        """Get every detail of a contact (addresses, birthday, notes, ...) by href."""
        return contacts.get(href)

    @tool(WRITE, write=True)
    def create_contact(
        name: str | None = None,
        given_name: str | None = None,
        family_name: str | None = None,
        emails: list[ContactEmail] | None = None,
        phones: list[ContactPhone] | None = None,
        organization: str | None = None,
        title: str | None = None,
        addresses: list[ContactAddress] | None = None,
        birthday: str | None = None,
        nickname: str | None = None,
        note: str | None = None,
        address_book: str | None = None,
    ) -> dict[str, Any]:
        """Create a contact. `name` is the display name; it is derived from given/family name if omitted.
        birthday is YYYY-MM-DD."""
        return contacts.create(
            _contact_fields(
                name=name,
                given_name=given_name,
                family_name=family_name,
                emails=emails,
                phones=phones,
                organization=organization,
                title=title,
                addresses=addresses,
                birthday=birthday,
                nickname=nickname,
                note=note,
            ),
            address_book,
        )

    @tool(WRITE, write=True)
    def update_contact(
        href: str,
        name: str | None = None,
        given_name: str | None = None,
        family_name: str | None = None,
        emails: list[ContactEmail] | None = None,
        phones: list[ContactPhone] | None = None,
        organization: str | None = None,
        title: str | None = None,
        addresses: list[ContactAddress] | None = None,
        birthday: str | None = None,
        nickname: str | None = None,
        note: str | None = None,
    ) -> dict[str, Any]:
        """Update a contact. Only fields given are changed. Lists (emails, phones, addresses) replace the
        existing list entirely, so include existing entries you want to keep. Pass "" to clear a text field."""
        return contacts.update(
            href,
            _contact_fields(
                name=name,
                given_name=given_name,
                family_name=family_name,
                emails=emails,
                phones=phones,
                organization=organization,
                title=title,
                addresses=addresses,
                birthday=birthday,
                nickname=nickname,
                note=note,
            ),
        )

    @tool(DESTRUCTIVE, write=True)
    def delete_contact(href: str) -> str:
        """Delete a contact."""
        contacts.delete(href)
        return "Contact deleted"

    return mcp


# --------------------------------------------------------------------------- #
# HTTP transport with bearer-token auth
# --------------------------------------------------------------------------- #
class BearerAuth:
    """ASGI middleware requiring `Authorization: Bearer <token>`; /health is open."""

    def __init__(self, app: Any, token: str):
        self.app = app
        self.token = token.encode()

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        if scope["type"] == "http" and scope.get("path") != "/health":
            auth = dict(scope.get("headers") or []).get(b"authorization", b"")
            scheme, _, supplied = auth.partition(b" ")
            if scheme.lower() != b"bearer" or not hmac.compare_digest(supplied.strip(), self.token):
                await send(
                    {
                        "type": "http.response.start",
                        "status": 401,
                        "headers": [
                            (b"content-type", b"application/json"),
                            (b"www-authenticate", b'Bearer realm="mailinabox-mcp"'),
                        ],
                    }
                )
                await send({"type": "http.response.body", "body": b'{"error":"unauthorized"}'})
                return
        await self.app(scope, receive, send)


def build_http_app(cfg: Config, mcp: MCPServer) -> Any:
    from starlette.requests import Request
    from starlette.responses import JSONResponse

    @mcp.custom_route("/health", methods=["GET"])  # type: ignore[untyped-decorator]  # SDK decorator is untyped
    async def health(_: Request) -> JSONResponse:
        return JSONResponse({"status": "ok"})

    hosts = cfg.allowed_hosts or ["127.0.0.1:*", "localhost:*", "[::1]:*", "127.0.0.1", "localhost", cfg.host]
    security = TransportSecuritySettings(
        enable_dns_rebinding_protection="*" not in hosts,
        allowed_hosts=hosts,
        allowed_origins=[
            f"https://{h}" for h in hosts if "*" not in h and not h.startswith(("127.", "localhost", "["))
        ],
    )
    app = mcp.streamable_http_app(
        streamable_http_path=cfg.http_path,
        json_response=cfg.json_response,  # plain JSON replies survive buffering reverse proxies (nginx)
        transport_security=security,
        host=cfg.http_host,
        max_request_body_size=32 * 1024 * 1024,
    )
    return BearerAuth(app, cfg.auth_token) if cfg.auth_token else app


def main() -> None:
    logging.basicConfig(
        level=os.environ.get("LOG_LEVEL", "INFO"), format="%(asctime)s %(levelname)s %(name)s: %(message)s"
    )
    cfg = Config.from_env()
    mcp = build_server(cfg)
    if cfg.transport == "stdio":
        mcp.run("stdio")
        return

    loopback = cfg.http_host in ("127.0.0.1", "localhost", "::1")
    if not cfg.auth_token and not (loopback and os.environ.get("MCP_ALLOW_NO_AUTH", "").lower() in ("1", "true")):
        raise SystemExit(
            "mailinabox-mcp: refusing to serve HTTP without MCP_AUTH_TOKEN. Generate one with "
            "`openssl rand -hex 32`. (For loopback-only testing you may set MCP_ALLOW_NO_AUTH=true.)"
        )
    import uvicorn

    log.info(
        "Serving MCP for %s at http://%s:%s%s (read_only=%s, send=%s)",
        cfg.username,
        cfg.http_host,
        cfg.http_port,
        cfg.http_path,
        cfg.read_only,
        cfg.allow_send,
    )
    uvicorn.run(
        build_http_app(cfg, mcp),
        host=cfg.http_host,
        port=cfg.http_port,
        proxy_headers=True,
        forwarded_allow_ips="127.0.0.1",
        log_level="warning",
    )


if __name__ == "__main__":
    main()
