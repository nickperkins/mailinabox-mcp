"""Address books and contacts over CardDAV."""

from __future__ import annotations

import logging
import uuid
from typing import Any

import vobject

from .dav import DAVClient, DAVError, _q, collection_name, find_collection

log = logging.getLogger(__name__)

VCF = "text/vcard"


def _types(line: Any) -> list[str]:
    t = line.params.get("TYPE", [])
    out: list[str] = []
    for x in t:
        out += [s.strip().lower() for s in str(x).split(",") if s.strip()]
    return [x for x in out if x not in ("internet", "pref", "voice")]


def _lines(card: Any, name: str) -> list[Any]:
    return list(card.contents.get(name.lower(), []))


def _parse_card(data: str, href: str) -> Any:
    try:
        return vobject.readOne(data)
    except (vobject.base.VObjectError, StopIteration, ValueError) as e:
        raise DAVError(f"{href} is not a readable vCard: {e}") from e


class ContactsClient:
    def __init__(self, dav: DAVClient):
        self.dav = dav

    # ------------------------------------------------------------ address books
    def list_address_books(self) -> list[dict[str, Any]]:
        home = self.dav.home("addressbook")
        books: list[dict[str, Any]] = []
        for r in self.dav.propfind(home, ["d:resourcetype", "d:displayname", "card:addressbook-description"], depth=1):
            if not r.has_resourcetype(_q("card:addressbook")):
                continue
            href = r.href if r.href.endswith("/") else r.href + "/"
            bid = href.rstrip("/").rsplit("/", 1)[-1]
            books.append(
                {
                    "id": bid,
                    "name": r.text(_q("d:displayname")) or bid,
                    "href": href,
                    "description": r.text(_q("card:addressbook-description")),
                }
            )
        # Nextcloud's default address book is "contacts"; system books ("z-server-generated--system") last.
        books.sort(key=lambda b: (b["id"] != "contacts", b["id"].startswith("z-"), b["name"].lower()))
        return books

    def _book(self, ref: str | None) -> dict[str, Any]:
        books = self.list_address_books()
        if not ref:
            books = [b for b in books if not b["id"].startswith("z-")] or books
        return find_collection(books, ref, "address book")

    def _all_cards(self, book: dict[str, Any]) -> list[tuple[str, str | None, Any]]:
        listing = self.dav.propfind(book["href"], ["d:getetag", "d:resourcetype", "d:getcontenttype"], depth=1)
        hrefs = [
            r.href
            for r in listing
            if r.href.rstrip("/") != book["href"].rstrip("/") and not r.has_resourcetype(_q("d:collection"))
        ]
        out = []
        for r in self.dav.multiget(book["href"], hrefs, "card:address-data"):
            data = r.text(_q("card:address-data"))
            if not data:
                continue
            try:
                out.append((r.href, r.text(_q("d:getetag")), _parse_card(data, r.href)))
            except DAVError as e:  # skip unparsable cards rather than failing the whole listing
                log.warning("Skipping unparsable vCard: %s", e)
                continue
        return out

    # ----------------------------------------------------------------- reading
    @staticmethod
    def _contact_dict(card: Any, href: str, book: str, detail: bool) -> dict[str, Any]:
        fn = card.fn.value if hasattr(card, "fn") else ""
        d: dict[str, Any] = {
            "href": href,
            "address_book": book,
            "name": fn,
            "emails": [{"email": e.value, "type": _types(e)} for e in _lines(card, "email")],
            "phones": [{"number": t.value, "type": _types(t)} for t in _lines(card, "tel")],
        }
        if hasattr(card, "org"):
            v = card.org.value
            d["organization"] = " / ".join(x for x in (v if isinstance(v, list) else [v]) if x)
        if hasattr(card, "title"):
            d["title"] = card.title.value
        if not detail:
            return d
        if hasattr(card, "n"):
            n = card.n.value
            d["given_name"], d["family_name"] = n.given, n.family
        if hasattr(card, "nickname"):
            d["nickname"] = card.nickname.value
        d["addresses"] = []
        for a in _lines(card, "adr"):
            v = a.value
            d["addresses"].append(
                {
                    "type": _types(a),
                    "street": v.street if isinstance(v.street, str) else " ".join(v.street),
                    "city": v.city,
                    "region": v.region,
                    "postcode": v.code,
                    "country": v.country,
                }
            )
        if hasattr(card, "bday"):
            d["birthday"] = card.bday.value
        d["urls"] = [u.value for u in _lines(card, "url")]
        if hasattr(card, "note"):
            d["note"] = card.note.value
        if hasattr(card, "uid"):
            d["uid"] = card.uid.value
        return {k: v for k, v in d.items() if v not in (None, "", [])} | {"href": href}

    def search(
        self, query: str | None = None, address_book: str | None = None, limit: int = 50
    ) -> list[dict[str, Any]]:
        books = self.list_address_books()
        if address_book:
            books = [find_collection(books, address_book, "address book")]
        q = (query or "").strip().lower()
        q_digits = "".join(ch for ch in q if ch.isdigit())
        out = []
        for b in books:
            for href, _etag, card in self._all_cards(b):
                d = self._contact_dict(card, href, b["name"], detail=False)
                if q:
                    hay = " ".join(
                        [d["name"], d.get("organization", ""), d.get("title", "")]
                        + [e["email"] for e in d["emails"]]
                        + ([card.nickname.value] if hasattr(card, "nickname") else [])
                    ).lower()
                    phones = ["".join(ch for ch in p["number"] if ch.isdigit()) for p in d["phones"]]
                    if q not in hay and not (len(q_digits) >= 3 and any(q_digits in p for p in phones)):
                        continue
                out.append(d)
        out.sort(key=lambda d: d["name"].lower())
        return out[:limit]

    def get(self, href: str) -> dict[str, Any]:
        data, etag = self.dav.get(href)
        book = collection_name(self.list_address_books(), href)
        d = self._contact_dict(_parse_card(data, href), href, book, detail=True)
        d["etag"] = etag
        return d

    # ----------------------------------------------------------------- writing
    @staticmethod
    def _apply(card: Any, f: dict[str, Any]) -> None:
        def replace(name: str, values: list[tuple[str, list[str]]]) -> None:
            for line in _lines(card, name):
                card.remove(line)
            for value, types in values:
                line = card.add(name)
                line.value = value
                if types:
                    line.type_param = [t.upper() for t in types] if len(types) > 1 else types[0].upper()

        if f.get("given_name") is not None or f.get("family_name") is not None:
            old = card.n.value if hasattr(card, "n") else vobject.vcard.Name()
            given = f["given_name"] if f.get("given_name") is not None else old.given
            family = f["family_name"] if f.get("family_name") is not None else old.family
            if hasattr(card, "n"):
                card.remove(card.n)
            card.add("n").value = vobject.vcard.Name(family=family or "", given=given or "")
        if f.get("name") is not None:
            if hasattr(card, "fn"):
                card.remove(card.fn)
            card.add("fn").value = f["name"]
        if not hasattr(card, "fn") or not card.fn.value:
            n = card.n.value if hasattr(card, "n") else None
            first_email = f["emails"][0]["email"] if f.get("emails") else ""
            full = " ".join(x for x in ((n.given, n.family) if n else ()) if x) or first_email
            if hasattr(card, "fn"):
                card.remove(card.fn)
            card.add("fn").value = full or "Unnamed"
        if not hasattr(card, "n"):
            parts = card.fn.value.rsplit(" ", 1)
            card.add("n").value = vobject.vcard.Name(family=parts[1] if len(parts) > 1 else "", given=parts[0])

        if f.get("emails") is not None:
            replace("email", [(e["email"], e.get("type") or []) for e in f["emails"]])
        if f.get("phones") is not None:
            replace("tel", [(p["number"], p.get("type") or []) for p in f["phones"]])
        if f.get("organization") is not None:
            for line in _lines(card, "org"):
                card.remove(line)
            if f["organization"]:
                card.add("org").value = [f["organization"]]
        for key, prop in (("title", "title"), ("note", "note"), ("birthday", "bday"), ("nickname", "nickname")):
            if f.get(key) is not None:
                for line in _lines(card, prop):
                    card.remove(line)
                if f[key]:
                    card.add(prop).value = f[key]
        if f.get("addresses") is not None:
            for line in _lines(card, "adr"):
                card.remove(line)
            for a in f["addresses"]:
                line = card.add("adr")
                line.value = vobject.vcard.Address(
                    street=a.get("street", ""),
                    city=a.get("city", ""),
                    region=a.get("region", ""),
                    code=a.get("postcode", ""),
                    country=a.get("country", ""),
                )
                if a.get("type"):
                    line.type_param = a["type"].upper()

    def create(self, fields: dict[str, Any], address_book: str | None = None) -> dict[str, Any]:
        if not any(fields.get(k) for k in ("name", "given_name", "family_name", "emails", "organization")):
            raise DAVError("Give at least a name, email or organization for the new contact")
        b = self._book(address_book)
        uid = str(uuid.uuid4())
        card = vobject.vCard()
        card.add("version").value = "3.0"
        card.add("uid").value = uid
        card.add("prodid").value = "-//mailinabox-mcp//EN"
        self._apply(card, fields)
        href = f"{b['href']}{uid}.vcf"
        self.dav.put(href, card.serialize(), VCF, create=True)
        return self.get(href)

    def update(self, href: str, fields: dict[str, Any]) -> dict[str, Any]:
        data, etag = self.dav.get(href)
        card = _parse_card(data, href)
        self._apply(card, fields)
        for line in _lines(card, "rev"):
            card.remove(line)
        self.dav.put(href, card.serialize(), VCF, etag=etag)
        return self.get(href)

    def delete(self, href: str) -> None:
        self.dav.delete(href)
