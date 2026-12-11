"""Minimal WebDAV / CalDAV / CardDAV client shared by the calendar and contacts modules.

Mail-in-a-Box serves CalDAV and CardDAV through Nextcloud at
https://<box>/cloud/remote.php/dav/. Discovery follows RFC 6764/4791/6352
(current-user-principal -> *-home-set) and falls back to Nextcloud's paths.
"""

from __future__ import annotations

import contextlib
import logging
import posixpath
import threading
import xml.etree.ElementTree as ET
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Any, cast
from urllib.parse import quote, unquote, urlsplit

import defusedxml.ElementTree as SafeET
import httpx
from defusedxml import DefusedXmlException

from .config import Config

log = logging.getLogger(__name__)

NS = {
    "d": "DAV:",
    "c": "urn:ietf:params:xml:ns:caldav",
    "card": "urn:ietf:params:xml:ns:carddav",
    "cs": "http://calendarserver.org/ns/",
    "ical": "http://apple.com/ns/ical/",
}
for _p, _u in NS.items():
    ET.register_namespace(_p, _u)


class DAVError(Exception):
    pass


@dataclass
class DAVResponse:
    href: str
    props: dict[str, ET.Element] = field(default_factory=dict)
    status: int = 200

    def text(self, tag: str) -> str | None:
        el = self.props.get(tag)
        return el.text if el is not None and el.text is not None else None

    def has_resourcetype(self, tag: str) -> bool:
        rt = self.props.get("{DAV:}resourcetype")
        return rt is not None and rt.find(tag) is not None


def _q(tag: str) -> str:
    prefix, _, local = tag.partition(":")
    return f"{{{NS[prefix]}}}{local}"


def xml_bytes(root: ET.Element) -> bytes:
    """Serialise an element tree as a UTF-8 XML document."""
    return cast(bytes, ET.tostring(root, xml_declaration=True, encoding="utf-8"))


def _propfind_body(props: Iterable[str]) -> bytes:
    root = ET.Element(_q("d:propfind"))
    prop = ET.SubElement(root, _q("d:prop"))
    for p in props:
        ET.SubElement(prop, _q(p))
    return xml_bytes(root)


class DAVClient:
    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.base = cfg.dav_url
        self._client = httpx.Client(
            auth=(cfg.username, cfg.password),
            verify=cfg.verify_tls,
            timeout=cfg.timeout,
            follow_redirects=True,
            headers={"User-Agent": "mailinabox-mcp"},
        )
        self._lock = threading.Lock()
        self._principal: str | None = None
        self._homes: dict[str, str] = {}

    # ---------------------------------------------------------------- basics
    def url(self, href: str) -> str:
        """Absolute URL for an href (absolute path or same-origin URL) under the DAV base URL.

        hrefs come from the model, and every request carries the account's credentials, so anything that points
        at another host or climbs out of the DAV root is refused.
        """
        base = urlsplit(self.base)
        if href.startswith(("http://", "https://")):
            parts = urlsplit(href)
            if (parts.scheme, parts.netloc) != (base.scheme, base.netloc):
                raise DAVError(f"Refusing {href!r}: it is not on the DAV server {base.netloc}")
            href = parts.path
        path = unquote(href)
        clean = posixpath.normpath(path)
        if path.endswith("/") and clean != "/":
            clean += "/"
        if not f"{clean}/".startswith(base.path):
            raise DAVError(f"Refusing {path!r}: it is outside the DAV root {base.path}")
        return f"{base.scheme}://{base.netloc}{quote(clean, safe='/@:+,;=~')}"

    @staticmethod
    def path(href: str) -> str:
        return unquote(urlsplit(href).path) if href.startswith(("http://", "https://")) else unquote(href)

    def request(
        self,
        method: str,
        href: str,
        *,
        body: bytes | str | None = None,
        headers: dict[str, str] | None = None,
        ok: tuple[int, ...] = (200, 201, 204, 207),
    ) -> httpx.Response:
        try:
            r = self._client.request(method, self.url(href), content=body, headers=headers or {})
        except (httpx.HTTPError, httpx.InvalidURL) as e:
            raise DAVError(f"{method} {self.path(href)}: {e}") from e
        if r.status_code == 401:
            raise DAVError("DAV authentication failed (check MIAB_USER / MIAB_PASSWORD)")
        if r.status_code == 412:
            raise DAVError(
                "The item was changed on the server since it was read (precondition failed); fetch it again and retry"
            )
        if r.status_code not in ok:
            raise DAVError(f"{method} {self.path(href)} returned HTTP {r.status_code}: {r.text[:300]}")
        return r

    def _multistatus(self, r: httpx.Response) -> list[DAVResponse]:
        try:
            # Parse server XML with defusedxml (no entity expansion / external entities).
            root = SafeET.fromstring(r.content)
        except (ET.ParseError, DefusedXmlException) as e:
            raise DAVError(f"Invalid XML from server: {e}") from e
        out = []
        for resp in root.findall("d:response", NS):
            href_el = resp.find("d:href", NS)
            if href_el is None or not href_el.text:
                continue
            item = DAVResponse(href=self.path(href_el.text.strip()))
            st = resp.find("d:status", NS)
            if st is not None and st.text:
                with contextlib.suppress(IndexError, ValueError):
                    item.status = int(st.text.split()[1])
            for ps in resp.findall("d:propstat", NS):
                status = ps.find("d:status", NS)
                if status is not None and status.text and " 200 " not in status.text + " ":
                    continue
                prop = ps.find("d:prop", NS)
                if prop is None:
                    continue
                for child in prop:
                    item.props[child.tag] = child
            out.append(item)
        return out

    def propfind(self, href: str, props: Iterable[str], depth: int = 0) -> list[DAVResponse]:
        r = self.request(
            "PROPFIND",
            href,
            body=_propfind_body(props),
            headers={"Depth": str(depth), "Content-Type": "application/xml; charset=utf-8"},
        )
        return self._multistatus(r)

    def report(self, href: str, body: bytes, depth: int = 1) -> list[DAVResponse]:
        r = self.request(
            "REPORT", href, body=body, headers={"Depth": str(depth), "Content-Type": "application/xml; charset=utf-8"}
        )
        return self._multistatus(r)

    def get(self, href: str) -> tuple[str, str | None]:
        r = self.request("GET", href, ok=(200,))
        return r.text, r.headers.get("ETag")

    def put(
        self, href: str, data: str, content_type: str, *, etag: str | None = None, create: bool = False
    ) -> str | None:
        """Create (`create=True`) or replace (`etag` of the version being replaced) a resource, never blindly."""
        headers = {"Content-Type": f"{content_type}; charset=utf-8"}
        if create:
            headers["If-None-Match"] = "*"
        elif etag:
            headers["If-Match"] = etag
        else:
            raise DAVError(f"Refusing to overwrite {self.path(href)}: the server gave no ETag to guard the update")
        r = self.request("PUT", href, body=data.encode("utf-8"), headers=headers, ok=(200, 201, 204))
        new_etag: str | None = r.headers.get("ETag")
        return new_etag

    def delete(self, href: str) -> None:
        """Delete a resource, but only the version that exists now (If-Match)."""
        _, etag = self.get(href)
        if not etag:
            raise DAVError(f"Refusing to delete {self.path(href)}: the server gave no ETag to guard the delete")
        self.request("DELETE", href, headers={"If-Match": etag}, ok=(200, 204))

    # ------------------------------------------------------------- discovery
    def _first_href(self, resp: list[DAVResponse], tag: str) -> str | None:
        for r in resp:
            el = r.props.get(tag)
            if el is not None:
                h = el.find("d:href", NS)
                if h is not None and h.text:
                    return self.path(h.text.strip())
        return None

    def principal(self) -> str:
        with self._lock:
            if self._principal is None:
                p = None
                with contextlib.suppress(DAVError):
                    p = self._first_href(
                        self.propfind(self.base, ["d:current-user-principal"]), _q("d:current-user-principal")
                    )
                self._principal = p or self.path(f"{self.base}principals/users/{self.cfg.username}/")
            return self._principal

    def home(self, kind: str) -> str:
        """kind: 'calendar' or 'addressbook'."""
        with self._lock:
            if kind in self._homes:
                return self._homes[kind]
        prop = "c:calendar-home-set" if kind == "calendar" else "card:addressbook-home-set"
        h = None
        with contextlib.suppress(DAVError):
            h = self._first_href(self.propfind(self.principal(), [prop]), _q(prop))
        if not h:  # Nextcloud layout
            sub = (
                f"calendars/{self.cfg.username}/" if kind == "calendar" else f"addressbooks/users/{self.cfg.username}/"
            )
            h = self.path(self.base + sub)
        with self._lock:
            self._homes[kind] = h
        return h

    def multiget(self, collection: str, hrefs: list[str], data_prop: str) -> list[DAVResponse]:
        """calendar-multiget / addressbook-multiget in chunks."""
        report_tag = "c:calendar-multiget" if data_prop == "c:calendar-data" else "card:addressbook-multiget"
        out: list[DAVResponse] = []
        for i in range(0, len(hrefs), 100):
            root = ET.Element(_q(report_tag))
            prop = ET.SubElement(root, _q("d:prop"))
            ET.SubElement(prop, _q("d:getetag"))
            ET.SubElement(prop, _q(data_prop))
            for h in hrefs[i : i + 100]:
                ET.SubElement(root, _q("d:href")).text = quote(h, safe="/@:+,;=~")
            out += self.report(collection, xml_bytes(root))
        return out


def find_collection(collections: list[dict[str, Any]], ref: str | None, kind: str) -> dict[str, Any]:
    """Resolve a calendar / address book by display name, id (last path segment) or href."""
    if not collections:
        raise DAVError(f"No {kind}s found for this account")
    if not ref:
        return collections[0]
    r = ref.strip().strip("/").lower()
    for c in collections:
        if r in (c["href"].strip("/").lower(), c["id"].lower(), (c.get("name") or "").lower()):
            return c
    names = ", ".join(f"{c.get('name') or c['id']!r}" for c in collections)
    raise DAVError(f"No {kind} matching {ref!r}. Available: {names}")


def collection_name(collections: list[dict[str, Any]], item_href: str) -> str:
    """Display name of the collection that holds `item_href` (its id if the collection isn't listed)."""
    parent = DAVClient.path(item_href).rstrip("/").rpartition("/")[0] + "/"
    for c in collections:
        if c["href"] == parent:
            return str(c.get("name") or c["id"])
    return parent.rstrip("/").rpartition("/")[2]
