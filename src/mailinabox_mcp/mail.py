"""Email access over IMAP (read/organise) and SMTP (send)."""

from __future__ import annotations

import base64
import contextlib
import datetime as dt
import email
import email.policy
import email.utils
import html
import imaplib
import re
import smtplib
import ssl
from collections.abc import Iterator
from email.message import EmailMessage, Message
from html.parser import HTMLParser
from typing import Any, ClassVar

from .config import Config


class MailError(Exception):
    pass


# --------------------------------------------------------------------------- #
# IMAP modified UTF-7 (RFC 3501 §5.1.3) for folder names
# --------------------------------------------------------------------------- #
def encode_folder(name: str) -> str:
    out: list[str] = []
    buf: list[str] = []

    def flush() -> None:
        if buf:
            b = "".join(buf).encode("utf-16-be")
            out.append("&" + base64.b64encode(b).decode().rstrip("=").replace("/", ",") + "-")
            buf.clear()

    for ch in name:
        if 0x20 <= ord(ch) <= 0x7E:
            flush()
            out.append("&-" if ch == "&" else ch)
        else:
            buf.append(ch)
    flush()
    return "".join(out)


def decode_folder(name: str) -> str:
    def repl(m: re.Match[str]) -> str:
        s = m.group(1)
        if s == "":
            return "&"
        s = s.replace(",", "/")
        s += "=" * (-len(s) % 4)
        return base64.b64decode(s).decode("utf-16-be")

    return re.sub(r"&([^-]*)-", repl, name)


def _quote(s: str) -> str:
    return '"' + s.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _mbox(name: str) -> str:
    return _quote(encode_folder(name))


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #
class _HTMLText(HTMLParser):
    """Very small HTML -> text converter, good enough for reading mail."""

    BLOCK: ClassVar[frozenset[str]] = frozenset(
        {"p", "div", "br", "tr", "li", "h1", "h2", "h3", "h4", "h5", "h6", "table", "blockquote", "hr"}
    )

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self._skip = 0
        self._href: str | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in ("script", "style", "head"):
            self._skip += 1
        elif tag in self.BLOCK:
            self.parts.append("\n")
        elif tag == "a":
            self._href = dict(attrs).get("href")
        if tag == "li":
            self.parts.append("- ")

    def handle_endtag(self, tag: str) -> None:
        if tag in ("script", "style", "head"):
            self._skip = max(0, self._skip - 1)
        elif tag in self.BLOCK:
            self.parts.append("\n")
        elif tag == "a" and self._href and self._href.startswith("http"):
            self.parts.append(f" <{self._href}>")
            self._href = None

    def handle_data(self, data: str) -> None:
        if not self._skip:
            self.parts.append(data)

    def text(self) -> str:
        t = "".join(self.parts)
        t = re.sub(r"[ \t\r\f\v]+", " ", t)
        t = re.sub(r" *\n *", "\n", t)
        return re.sub(r"\n{3,}", "\n\n", t).strip()


def html_to_text(s: str) -> str:
    p = _HTMLText()
    try:
        p.feed(s)
        p.close()
        return p.text()
    except Exception:
        return html.unescape(re.sub(r"<[^>]+>", " ", s))


def _payload_bytes(part: Message) -> bytes:
    """Decoded body of a non-multipart part (b"" if there is none)."""
    data = part.get_payload(decode=True)
    return data if isinstance(data, bytes) else b""


def _imap_date(d: str) -> str:
    try:
        return dt.date.fromisoformat(d).strftime("%d-%b-%Y")
    except ValueError as e:
        raise MailError(f"Invalid date {d!r}; use YYYY-MM-DD") from e


def _addr_list(value: str | None) -> list[str]:
    if not value:
        return []
    return [email.utils.formataddr((n, a)) if n else a for n, a in email.utils.getaddresses([value]) if a]


def _decode_header(value: Any) -> str:
    if value is None:
        return ""
    return str(value)


def _parse_flags(meta: bytes) -> list[str]:
    m = re.search(rb"FLAGS \(([^)]*)\)", meta)
    return m.group(1).decode().split() if m else []


def _parse_uid(meta: bytes) -> int | None:
    m = re.search(rb"UID (\d+)", meta)
    return int(m.group(1)) if m else None


def _parse_size(meta: bytes) -> int | None:
    m = re.search(rb"RFC822\.SIZE (\d+)", meta)
    return int(m.group(1)) if m else None


def _check(typ: str, data: Any, what: str) -> Any:
    if typ != "OK":
        detail = b" ".join(d for d in data if isinstance(d, bytes)).decode(errors="replace") if data else ""
        raise MailError(f"{what} failed: {detail}")
    return data


_LIST_RE = re.compile(rb'\((?P<flags>[^)]*)\) (?P<delim>"[^"]*"|NIL) (?P<name>.+)')


# --------------------------------------------------------------------------- #
# Client
# --------------------------------------------------------------------------- #
class MailClient:
    def __init__(self, cfg: Config):
        self.cfg = cfg

    def _ssl(self) -> ssl.SSLContext:
        ctx = ssl.create_default_context()
        if not self.cfg.verify_tls:
            ctx.check_hostname = False
            ctx.verify_mode = ssl.CERT_NONE
        return ctx

    @contextlib.contextmanager
    def imap(self) -> Iterator[imaplib.IMAP4]:
        c = self.cfg
        try:
            if c.imap_port == 143:
                conn: imaplib.IMAP4 = imaplib.IMAP4(c.imap_host, c.imap_port, timeout=c.timeout)
                conn.starttls(ssl_context=self._ssl())
            else:
                conn = imaplib.IMAP4_SSL(c.imap_host, c.imap_port, ssl_context=self._ssl(), timeout=c.timeout)
            conn.login(c.username, c.password)
            # Pre-login capabilities omit extensions such as MOVE; refresh them.
            typ, dat = conn.capability()
            if typ == "OK" and dat and dat[-1]:
                conn.capabilities = tuple(dat[-1].decode().upper().split())
        except imaplib.IMAP4.error as e:
            raise MailError(f"IMAP login failed: {e}") from e
        except OSError as e:
            raise MailError(f"Cannot connect to IMAP server {c.imap_host}:{c.imap_port}: {e}") from e
        try:
            yield conn
        finally:
            with contextlib.suppress(Exception):
                conn.logout()

    def _select(self, conn: imaplib.IMAP4, folder: str, readonly: bool = True) -> int:
        typ, data = conn.select(_mbox(folder), readonly=readonly)
        if typ != "OK":
            raise MailError(f"Folder {folder!r} not found (use list_folders to see available folders)")
        return int(data[0] or 0)

    # ---------------------------------------------------------------- folders
    def list_folders(self) -> list[dict[str, Any]]:
        with self.imap() as conn:
            typ, data = conn.list()
            _check(typ, data, "LIST")
            folders: list[dict[str, Any]] = []
            for line in data:
                if isinstance(line, tuple):  # literal folder name
                    meta, name_b = line
                    m = _LIST_RE.match(meta.rstrip(b" {0123456789}"))
                    raw_name = name_b.decode()
                    flags = m.group("flags").decode().split() if m else []
                else:
                    m = _LIST_RE.match(line or b"")
                    if not m:
                        continue
                    flags = m.group("flags").decode().split()
                    raw_name = m.group("name").decode().strip()
                    if raw_name.startswith('"'):
                        raw_name = raw_name[1:-1].replace('\\"', '"').replace("\\\\", "\\")
                if "\\Noselect" in flags or "\\NonExistent" in flags:
                    continue
                folders.append({"name": decode_folder(raw_name), "flags": flags})
            for f in folders:
                typ, sdata = conn.status(_mbox(f["name"]), "(MESSAGES UNSEEN)")
                if typ == "OK" and sdata and sdata[0]:
                    s = sdata[0].decode() if isinstance(sdata[0], bytes) else str(sdata[0])
                    for key in ("MESSAGES", "UNSEEN"):
                        mm = re.search(rf"{key} (\d+)", s)
                        if mm:
                            f[key.lower()] = int(mm.group(1))
            return folders

    def create_folder(self, name: str) -> None:
        with self.imap() as conn:
            _check(*conn.create(_mbox(name)), f"Create folder {name!r}")
            conn.subscribe(_mbox(name))

    # ----------------------------------------------------------------- search
    def search(
        self,
        folder: str = "INBOX",
        text: str | None = None,
        from_: str | None = None,
        to: str | None = None,
        subject: str | None = None,
        since: str | None = None,
        before: str | None = None,
        unread_only: bool = False,
        flagged_only: bool = False,
        limit: int = 20,
        offset: int = 0,
    ) -> dict[str, Any]:
        ascii_terms: list[str] = []
        utf8_term: tuple[str, str] | None = None
        for key, val in (("TEXT", text), ("FROM", from_), ("TO", to), ("SUBJECT", subject)):
            if not val:
                continue
            if val.isascii():
                ascii_terms += [key, _quote(val)]
            elif utf8_term is None:
                utf8_term = (key, val)
            else:
                raise MailError("Only one non-ASCII search term is supported per search")
        if since:
            ascii_terms += ["SINCE", _imap_date(since)]
        if before:
            ascii_terms += ["BEFORE", _imap_date(before)]
        if unread_only:
            ascii_terms.append("UNSEEN")
        if flagged_only:
            ascii_terms.append("FLAGGED")

        limit = max(1, min(limit, 200))
        with self.imap() as conn:
            self._select(conn, folder)
            if utf8_term:
                # imaplib appends the literal at the end of the command, so the
                # non-ASCII term goes last.
                # typeshed declares `literal` as str, but imaplib sends bytes literals as-is.
                conn.literal = utf8_term[1].encode()  # type: ignore[assignment]
                typ, data = conn.uid("SEARCH", "CHARSET", "UTF-8", *ascii_terms, utf8_term[0])
            else:
                typ, data = conn.uid("SEARCH", *(ascii_terms or ["ALL"]))
            _check(typ, data, "SEARCH")
            uids = [int(x) for x in (data[0] or b"").split()]
            uids.sort(reverse=True)  # newest first
            total = len(uids)
            page = uids[offset : offset + limit]
            messages = self._summaries(conn, page)
        return {"folder": folder, "total": total, "offset": offset, "messages": messages}

    def _summaries(self, conn: imaplib.IMAP4, uids: list[int]) -> list[dict[str, Any]]:
        if not uids:
            return []
        typ, data = conn.uid(
            "FETCH",
            ",".join(map(str, uids)),
            "(UID FLAGS RFC822.SIZE BODY.PEEK[HEADER.FIELDS (FROM TO CC SUBJECT DATE MESSAGE-ID)])",
        )
        _check(typ, data, "FETCH")
        out: dict[int, dict[str, Any]] = {}
        for item in data:
            if not isinstance(item, tuple):
                continue
            meta, hdr = item
            uid = _parse_uid(meta)
            if uid is None:
                continue
            msg = email.message_from_bytes(hdr, policy=email.policy.default)
            flags = _parse_flags(meta)
            out[uid] = {
                "uid": uid,
                "date": _decode_header(msg["Date"]),
                "from": _decode_header(msg["From"]),
                "to": _decode_header(msg["To"]),
                "subject": _decode_header(msg["Subject"]),
                "unread": "\\Seen" not in flags,
                "flagged": "\\Flagged" in flags,
                "size": _parse_size(meta),
            }
        return [out[u] for u in uids if u in out]

    # ------------------------------------------------------------------- read
    def _fetch_raw(self, conn: imaplib.IMAP4, uid: int) -> tuple[bytes, list[str]]:
        typ, data = conn.uid("FETCH", str(uid), "(UID FLAGS BODY.PEEK[])")
        _check(typ, data, "FETCH")
        for item in data:
            if isinstance(item, tuple):
                return item[1], _parse_flags(item[0])
        raise MailError(f"Message UID {uid} not found")

    def get_message(
        self, folder: str, uid: int, mark_read: bool = False, max_chars: int = 20000, prefer_html: bool = False
    ) -> dict[str, Any]:
        with self.imap() as conn:
            self._select(conn, folder, readonly=not mark_read)
            raw, flags = self._fetch_raw(conn, uid)
            if mark_read:
                conn.uid("STORE", str(uid), "+FLAGS", "(\\Seen)")
        msg = email.message_from_bytes(raw, policy=email.policy.default)
        body, body_format = self._body_text(msg, prefer_html)
        truncated = len(body) > max_chars
        attachments = [
            {
                "index": i,
                "filename": p.get_filename() or "",
                "content_type": p.get_content_type(),
                "size": len(_payload_bytes(p)),
            }
            for i, p in enumerate(self._attachments(msg))
        ]
        return {
            "folder": folder,
            "uid": uid,
            "message_id": _decode_header(msg["Message-ID"]),
            "date": _decode_header(msg["Date"]),
            "from": _decode_header(msg["From"]),
            "reply_to": _decode_header(msg["Reply-To"]),
            "to": _decode_header(msg["To"]),
            "cc": _decode_header(msg["Cc"]),
            "subject": _decode_header(msg["Subject"]),
            "flags": flags,
            "body_format": body_format,
            "body": body[:max_chars] + ("\n\n[... truncated ...]" if truncated else ""),
            "attachments": attachments,
        }

    @staticmethod
    def _body_text(msg: EmailMessage, prefer_html: bool) -> tuple[str, str]:
        order = ("html", "plain") if prefer_html else ("plain", "html")
        part = msg.get_body(preferencelist=order)
        if part is None:
            return "", "none"
        try:
            content = part.get_content()
        except Exception:
            content = _payload_bytes(part).decode(part.get_content_charset() or "utf-8", errors="replace")
        if part.get_content_subtype() == "html":
            return (content, "html") if prefer_html else (html_to_text(content), "text (converted from html)")
        return content, "text"

    @staticmethod
    def _attachments(msg: EmailMessage) -> list[EmailMessage]:
        return [p for p in msg.walk() if not p.is_multipart() and (p.get_filename() or p.is_attachment())]

    def get_attachment(self, folder: str, uid: int, index: int) -> tuple[dict[str, Any], bytes]:
        with self.imap() as conn:
            self._select(conn, folder)
            raw, _ = self._fetch_raw(conn, uid)
        msg = email.message_from_bytes(raw, policy=email.policy.default)
        atts = self._attachments(msg)
        if not 0 <= index < len(atts):
            raise MailError(f"Message has {len(atts)} attachment(s); index {index} is out of range")
        p = atts[index]
        data = _payload_bytes(p)
        return {
            "filename": p.get_filename() or "",
            "content_type": p.get_content_type(),
            "charset": p.get_content_charset(),
            "size": len(data),
        }, data

    # --------------------------------------------------------------- organise
    def set_flags(self, folder: str, uids: list[int], read: bool | None = None, flagged: bool | None = None) -> None:
        if not uids:
            raise MailError("No UIDs given")
        with self.imap() as conn:
            self._select(conn, folder, readonly=False)
            uidset = ",".join(map(str, uids))
            for flag, val in (("\\Seen", read), ("\\Flagged", flagged)):
                if val is None:
                    continue
                _check(*conn.uid("STORE", uidset, "+FLAGS" if val else "-FLAGS", f"({flag})"), "STORE")

    def move(self, folder: str, uids: list[int], destination: str) -> None:
        if not uids:
            raise MailError("No UIDs given")
        with self.imap() as conn:
            self._select(conn, folder, readonly=False)
            self._move(conn, ",".join(map(str, uids)), destination)

    @staticmethod
    def _move(conn: imaplib.IMAP4, uidset: str, destination: str) -> None:
        caps = getattr(conn, "capabilities", ())
        if "MOVE" in caps:
            _check(*conn.uid("MOVE", uidset, _mbox(destination)), f"Move to {destination!r}")
        else:
            _check(*conn.uid("COPY", uidset, _mbox(destination)), f"Copy to {destination!r}")
            _check(*conn.uid("STORE", uidset, "+FLAGS", "(\\Deleted)"), "STORE")
            if "UIDPLUS" in caps:
                conn.uid("EXPUNGE", uidset)
            else:
                conn.expunge()

    def delete(self, folder: str, uids: list[int], permanent: bool = False) -> str:
        if not uids:
            raise MailError("No UIDs given")
        uidset = ",".join(map(str, uids))
        with self.imap() as conn:
            self._select(conn, folder, readonly=False)
            if permanent or folder == self.cfg.trash_folder:
                _check(*conn.uid("STORE", uidset, "+FLAGS", "(\\Deleted)"), "STORE")
                if "UIDPLUS" in getattr(conn, "capabilities", ()):
                    conn.uid("EXPUNGE", uidset)
                else:
                    conn.expunge()
                return "permanently deleted"
            self._move(conn, uidset, self.cfg.trash_folder)
            return f"moved to {self.cfg.trash_folder}"

    # ------------------------------------------------------------------- send
    def _from(self) -> str:
        return (
            email.utils.formataddr((self.cfg.from_name, self.cfg.username)) if self.cfg.from_name else self.cfg.username
        )

    def build_message(
        self,
        to: list[str],
        subject: str,
        body: str,
        cc: list[str] | None = None,
        bcc: list[str] | None = None,
        html_body: str | None = None,
        reply_to_folder: str | None = None,
        reply_to_uid: int | None = None,
        reply_all: bool = False,
        attachments: list[dict[str, str]] | None = None,
    ) -> tuple[EmailMessage, list[str]]:
        """Build a message; returns it with the Bcc list (kept out of the headers)."""
        to, cc, bcc = list(to or []), list(cc or []), list(bcc or [])
        msg = EmailMessage()
        if reply_to_uid is not None:
            with self.imap() as conn:
                self._select(conn, reply_to_folder or "INBOX")
                raw, _ = self._fetch_raw(conn, reply_to_uid)
            orig = email.message_from_bytes(raw, policy=email.policy.default)
            orig_id = str(orig["Message-ID"] or "").strip()
            if orig_id:
                msg["In-Reply-To"] = orig_id
                refs = str(orig["References"] or "").split()
                msg["References"] = " ".join([*refs, orig_id])
            if not subject:
                s = str(orig["Subject"] or "")
                subject = s if s.lower().startswith("re:") else f"Re: {s}"
            if not to:
                to = _addr_list(str(orig["Reply-To"] or orig["From"] or ""))
            if reply_all:
                me = self.cfg.username.lower()
                seen = {email.utils.parseaddr(a)[1].lower() for a in to + cc} | {me}
                for a in _addr_list(str(orig["To"] or "")) + _addr_list(str(orig["Cc"] or "")):
                    addr = email.utils.parseaddr(a)[1].lower()
                    if addr not in seen:
                        cc.append(a)
                        seen.add(addr)
        if not to and not cc and not bcc:
            raise MailError("At least one recipient is required")
        msg["From"] = self._from()
        if to:
            msg["To"] = ", ".join(to)
        if cc:
            msg["Cc"] = ", ".join(cc)
        msg["Subject"] = subject
        msg["Date"] = email.utils.formatdate(localtime=True)
        msg["Message-ID"] = email.utils.make_msgid(domain=self.cfg.username.rpartition("@")[2] or None)
        msg.set_content(body)
        if html_body:
            msg.add_alternative(html_body, subtype="html")
        for att in attachments or []:
            try:
                data = base64.b64decode(att["content_base64"], validate=True)
            except Exception as e:
                raise MailError(f"Attachment {att.get('filename')!r}: content_base64 is not valid base64") from e
            maintype, _, subtype = (att.get("content_type") or "application/octet-stream").partition("/")
            msg.add_attachment(
                data, maintype=maintype, subtype=subtype or "octet-stream", filename=att.get("filename") or "attachment"
            )
        return msg, bcc

    def send(self, msg: EmailMessage, bcc: list[str], save_copy: bool = True) -> dict[str, Any]:
        c = self.cfg
        recipients = [
            a for _, a in email.utils.getaddresses([str(msg.get("To", "")), str(msg.get("Cc", "")), *bcc]) if a
        ]
        try:
            if c.smtp_security == "ssl":
                smtp: smtplib.SMTP = smtplib.SMTP_SSL(c.smtp_host, c.smtp_port, context=self._ssl(), timeout=c.timeout)
            else:
                smtp = smtplib.SMTP(c.smtp_host, c.smtp_port, timeout=c.timeout)
                smtp.starttls(context=self._ssl())
            with smtp:
                smtp.login(c.username, c.password)
                refused = smtp.send_message(msg, from_addr=c.username, to_addrs=recipients)
        except smtplib.SMTPException as e:
            raise MailError(f"SMTP send failed: {e}") from e
        except OSError as e:
            raise MailError(f"Cannot connect to SMTP server {c.smtp_host}:{c.smtp_port}: {e}") from e

        saved = None
        if save_copy:
            try:
                self.append(c.sent_folder, msg, flags="(\\Seen)")
                saved = c.sent_folder
            except MailError as e:
                saved = f"not saved: {e}"
        return {
            "message_id": str(msg["Message-ID"]),
            "recipients": recipients,
            "refused": {k: str(v) for k, v in refused.items()},
            "saved_to": saved,
        }

    def append(self, folder: str, msg: EmailMessage, flags: str) -> None:
        with self.imap() as conn:
            data = msg.as_bytes(policy=email.policy.SMTP)
            _check(
                *conn.append(_mbox(folder), flags, imaplib.Time2Internaldate(dt.datetime.now().astimezone()), data),
                f"Save to {folder!r}",
            )
