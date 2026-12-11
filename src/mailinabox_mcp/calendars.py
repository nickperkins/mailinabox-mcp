"""Calendars, events and tasks over CalDAV."""

from __future__ import annotations

import datetime as dt
import logging
import uuid
import xml.etree.ElementTree as ET
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import icalendar
import recurring_ical_events

from .dav import NS, DAVClient, DAVError, _q, collection_name, find_collection, xml_bytes

log = logging.getLogger(__name__)

ICS = "text/calendar"


# --------------------------------------------------------------------------- #
# Date handling
# --------------------------------------------------------------------------- #
def _zone(name: str) -> ZoneInfo:
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError) as e:
        raise DAVError(f"Unknown timezone {name!r}; use an IANA name like 'Australia/Sydney'") from e


def parse_when(value: str, tz: str) -> dt.date | dt.datetime:
    """'YYYY-MM-DD' -> date; ISO datetime -> aware datetime (naive ones get `tz`)."""
    v = value.strip()
    if len(v) == 10:
        try:
            return dt.date.fromisoformat(v)
        except ValueError:
            pass
    try:
        d = dt.datetime.fromisoformat(v.replace("Z", "+00:00"))
    except ValueError as e:
        raise DAVError(f"Invalid date/time {value!r}; use ISO 8601, e.g. 2026-03-14 or 2026-03-14T09:30") from e
    return d if d.tzinfo else d.replace(tzinfo=_zone(tz))


def _as_dt(d: dt.date | dt.datetime, tz: str) -> dt.datetime:
    if isinstance(d, dt.datetime):
        return d
    return dt.datetime.combine(d, dt.time(), tzinfo=_zone(tz))


def _utc_stamp(d: dt.datetime) -> str:
    return d.astimezone(dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def _fmt(v: Any, tz: str) -> str | None:
    if v is None:
        return None
    if isinstance(v, dt.datetime):
        if v.tzinfo is None:  # floating time
            return v.isoformat()
        return v.astimezone(_zone(tz)).isoformat()
    if isinstance(v, dt.date):
        return v.isoformat()
    return str(v)


def _val(comp: icalendar.cal.Component, key: str) -> Any:
    p = comp.get(key)
    if p is None:
        return None
    return p.dt if hasattr(p, "dt") else p


def _text(comp: icalendar.cal.Component, key: str) -> str | None:
    v = comp.get(key)
    return str(v) if v is not None else None


# --------------------------------------------------------------------------- #
# Client
# --------------------------------------------------------------------------- #
class CalendarClient:
    def __init__(self, dav: DAVClient, tz: str):
        self.dav = dav
        self.tz = tz

    # --------------------------------------------------------------- calendars
    def list_calendars(self) -> list[dict[str, Any]]:
        home = self.dav.home("calendar")
        resp = self.dav.propfind(
            home,
            [
                "d:resourcetype",
                "d:displayname",
                "c:calendar-description",
                "c:supported-calendar-component-set",
                "ical:calendar-color",
                "c:calendar-timezone",
            ],
            depth=1,
        )
        cals: list[dict[str, Any]] = []
        for r in resp:
            if not r.has_resourcetype(_q("c:calendar")):
                continue
            comps_el = r.props.get(_q("c:supported-calendar-component-set"))
            comps = [c.get("name") for c in comps_el.findall("c:comp", NS)] if comps_el is not None else []
            href = r.href if r.href.endswith("/") else r.href + "/"
            cals.append(
                {
                    "id": href.rstrip("/").rsplit("/", 1)[-1],
                    "name": r.text(_q("d:displayname")) or href.rstrip("/").rsplit("/", 1)[-1],
                    "href": href,
                    "description": r.text(_q("c:calendar-description")),
                    "color": r.text(_q("ical:calendar-color")),
                    "components": comps or ["VEVENT", "VTODO"],
                }
            )
        # Nextcloud's default calendar is "personal"; put it first so it's the default.
        cals.sort(key=lambda c: (c["id"] != "personal", c["name"].lower()))
        return cals

    def _calendar(self, ref: str | None, component: str) -> dict[str, Any]:
        cals = self.list_calendars()
        if not ref:
            cals = [c for c in cals if component in c["components"]] or cals
        return find_collection(cals, ref, "calendar")

    def _query(
        self, href: str, component: str, start: dt.datetime | None = None, end: dt.datetime | None = None
    ) -> list[tuple[str, str | None, icalendar.Calendar]]:
        root = ET.Element(_q("c:calendar-query"))
        prop = ET.SubElement(root, _q("d:prop"))
        ET.SubElement(prop, _q("d:getetag"))
        ET.SubElement(prop, _q("c:calendar-data"))
        f = ET.SubElement(root, _q("c:filter"))
        vcal = ET.SubElement(f, _q("c:comp-filter"), name="VCALENDAR")
        comp = ET.SubElement(vcal, _q("c:comp-filter"), name=component)
        if start or end:
            attrs: dict[str, str] = {}
            if start:
                attrs["start"] = _utc_stamp(start)
            if end:
                attrs["end"] = _utc_stamp(end)
            ET.SubElement(comp, _q("c:time-range"), attrs)
        out = []
        for r in self.dav.report(href, xml_bytes(root)):
            data = r.text(_q("c:calendar-data"))
            if not data:
                continue
            try:
                out.append((r.href, r.text(_q("d:getetag")), icalendar.Calendar.from_ical(data)))
            except Exception as e:  # skip unparsable objects rather than failing the whole listing
                log.warning("Skipping unparsable calendar object %s: %s", r.href, e)
                continue
        return out

    def _load(self, href: str) -> tuple[icalendar.Calendar, str | None]:
        data, etag = self.dav.get(href)
        return icalendar.Calendar.from_ical(data), etag

    @staticmethod
    def _master(cal: icalendar.Calendar, component: str) -> icalendar.cal.Component:
        comps = list(cal.walk(component))
        if not comps:
            raise DAVError(f"No {component} in this calendar object")
        for c in comps:
            if c.get("RECURRENCE-ID") is None:
                return c
        return comps[0]

    # ------------------------------------------------------------------ events
    def _event_dict(self, ev: icalendar.cal.Component, href: str, calendar: str, detail: bool) -> dict[str, Any]:
        start = _val(ev, "DTSTART")
        end = _val(ev, "DTEND")
        if end is None and start is not None:
            dur = _val(ev, "DURATION")
            if isinstance(dur, dt.timedelta):
                end = start + dur
            elif not isinstance(start, dt.datetime):
                end = start + dt.timedelta(days=1)
        d: dict[str, Any] = {
            "href": href,
            "calendar": calendar,
            "uid": _text(ev, "UID"),
            "summary": _text(ev, "SUMMARY") or "(no title)",
            "start": _fmt(start, self.tz),
            "end": _fmt(end, self.tz),
            "all_day": start is not None and not isinstance(start, dt.datetime),
            "location": _text(ev, "LOCATION"),
        }
        rid = _val(ev, "RECURRENCE-ID")
        if ev.get("RRULE") is not None or rid is not None:
            d["recurring"] = True
            if rid is not None:
                d["occurrence"] = _fmt(rid, self.tz)
        status = _text(ev, "STATUS")
        if status:
            d["status"] = status
        if detail:
            d["description"] = _text(ev, "DESCRIPTION")
            if ev.get("RRULE") is not None:
                rule = ev["RRULE"].to_ical()
                d["rrule"] = rule.decode() if isinstance(rule, bytes) else str(rule)
            org = ev.get("ORGANIZER")
            if org is not None:
                d["organizer"] = str(org).removeprefix("mailto:").removeprefix("MAILTO:")
            atts = ev.get("ATTENDEE")
            if atts is not None:
                atts = atts if isinstance(atts, list) else [atts]
                d["attendees"] = [
                    {
                        "email": str(a).split(":", 1)[-1],
                        "name": a.params.get("CN"),
                        "status": a.params.get("PARTSTAT"),
                    }
                    for a in atts
                ]
            alarms = [a for a in ev.subcomponents if a.name == "VALARM"]
            if alarms:
                d["reminders"] = [str(_val(a, "TRIGGER")) for a in alarms]
            if ev.get("URL") is not None:
                d["url"] = str(ev["URL"])
        return d

    def list_events(
        self, start: str, end: str, calendar: str | None = None, query: str | None = None, limit: int = 200
    ) -> list[dict[str, Any]]:
        s = _as_dt(parse_when(start, self.tz), self.tz)
        e = parse_when(end, self.tz)
        if not isinstance(e, dt.datetime):  # an end *date* is inclusive
            e = _as_dt(e + dt.timedelta(days=1), self.tz)
        if e <= s:
            raise DAVError("end must be after start")
        cals = [c for c in self.list_calendars() if "VEVENT" in c["components"]]
        if calendar:
            cals = [find_collection(cals, calendar, "calendar")]
        q = (query or "").lower()
        found: list[tuple[dt.datetime, dict[str, Any]]] = []
        for c in cals:
            for href, _etag, ical in self._query(c["href"], "VEVENT", s, e):
                try:
                    occurrences = recurring_ical_events.of(ical).between(s, e)
                except Exception as ex:  # a malformed recurrence shouldn't hide the event itself
                    log.warning("Could not expand recurrences of %s, listing it unexpanded: %s", href, ex)
                    occurrences = list(ical.walk("VEVENT"))
                for ev in occurrences:
                    if ev.name != "VEVENT":
                        continue
                    d = self._event_dict(ev, href, c["name"], detail=False)
                    haystack = " ".join(str(x or "") for x in (d["summary"], d["location"], _text(ev, "DESCRIPTION")))
                    if q and q not in haystack.lower():
                        continue
                    found.append((self._sort_key(ev, s), d))
        found.sort(key=lambda pair: pair[0])
        return [d for _, d in found[:limit]]

    def _sort_key(self, ev: icalendar.cal.Component, fallback: dt.datetime) -> dt.datetime:
        start = _val(ev, "DTSTART")
        key = _as_dt(start, self.tz) if start else fallback
        return key if key.tzinfo else key.replace(tzinfo=_zone(self.tz))

    def get_event(self, href: str) -> dict[str, Any]:
        cal, etag = self._load(href)
        ev = self._master(cal, "VEVENT")
        d = self._event_dict(ev, href, collection_name(self.list_calendars(), href), detail=True)
        exceptions = [c for c in cal.walk("VEVENT") if c is not ev and c.get("RECURRENCE-ID") is not None]
        if exceptions:
            d["modified_occurrences"] = [self._event_dict(x, href, d["calendar"], detail=False) for x in exceptions]
        d["etag"] = etag
        return d

    @staticmethod
    def _set_times(
        ev: icalendar.cal.Component, start: dt.date | dt.datetime, end: dt.date | dt.datetime | None
    ) -> None:
        for k in ("DTSTART", "DTEND", "DURATION"):
            ev.pop(k, None)
        all_day = not isinstance(start, dt.datetime)
        if end is None:
            end = start + (dt.timedelta(days=1) if all_day else dt.timedelta(hours=1))
        if all_day != (not isinstance(end, dt.datetime)):
            raise DAVError("start and end must both be dates (all-day) or both be date-times")
        if end <= start:
            if all_day and end == start:
                end = start + dt.timedelta(days=1)
            else:
                raise DAVError("end must be after start")
        ev.add("DTSTART", start)
        ev.add("DTEND", end)

    @staticmethod
    def _set_alarms(ev: icalendar.cal.Component, minutes: list[int]) -> None:
        ev.subcomponents = [c for c in ev.subcomponents if c.name != "VALARM"]
        for m in minutes:
            a = icalendar.Alarm()
            a.add("ACTION", "DISPLAY")
            a.add("DESCRIPTION", str(ev.get("SUMMARY", "Reminder")))
            a.add("TRIGGER", dt.timedelta(minutes=-int(m)))
            ev.add_component(a)

    @staticmethod
    def _serialise(cal: icalendar.Calendar) -> str:
        try:
            cal.add_missing_timezones()
        except Exception as e:  # best effort: the event is still valid with floating/UTC times
            log.warning("Could not add VTIMEZONE definitions: %s", e)
        data: bytes = cal.to_ical()
        return data.decode("utf-8")

    def create_event(
        self,
        summary: str,
        start: str,
        end: str | None = None,
        calendar: str | None = None,
        location: str | None = None,
        description: str | None = None,
        rrule: str | None = None,
        reminder_minutes: list[int] | None = None,
        attendees: list[str] | None = None,
        timezone: str | None = None,
    ) -> dict[str, Any]:
        tz = timezone or self.tz
        c = self._calendar(calendar, "VEVENT")
        s = parse_when(start, tz)
        e = parse_when(end, tz) if end else None
        if e is not None and not isinstance(s, dt.datetime) and not isinstance(e, dt.datetime):
            e = e + dt.timedelta(days=1)  # inclusive end date -> exclusive DTEND
        uid = str(uuid.uuid4())
        cal = icalendar.Calendar()
        cal.add("PRODID", "-//mailinabox-mcp//EN")
        cal.add("VERSION", "2.0")
        ev = icalendar.Event()
        ev.add("UID", uid)
        ev.add("DTSTAMP", dt.datetime.now(dt.timezone.utc))
        ev.add("CREATED", dt.datetime.now(dt.timezone.utc))
        ev.add("SUMMARY", summary)
        self._set_times(ev, s, e)
        if location:
            ev.add("LOCATION", location)
        if description:
            ev.add("DESCRIPTION", description)
        if rrule:
            ev.add("RRULE", icalendar.vRecur.from_ical(rrule.removeprefix("RRULE:")))
        if attendees:
            me = self.dav.cfg.username
            ev.add("ORGANIZER", f"mailto:{me}")
            for a in attendees:
                ev.add(
                    "ATTENDEE",
                    f"mailto:{a}",
                    parameters={"PARTSTAT": "NEEDS-ACTION", "RSVP": "TRUE", "ROLE": "REQ-PARTICIPANT"},
                )
        if reminder_minutes:
            self._set_alarms(ev, reminder_minutes)
        cal.add_component(ev)
        href = f"{c['href']}{uid}.ics"
        self.dav.put(href, self._serialise(cal), ICS, create=True)
        return self.get_event(href)

    def update_event(
        self,
        href: str,
        summary: str | None = None,
        start: str | None = None,
        end: str | None = None,
        location: str | None = None,
        description: str | None = None,
        rrule: str | None = None,
        reminder_minutes: list[int] | None = None,
        timezone: str | None = None,
    ) -> dict[str, Any]:
        tz = timezone or self.tz
        cal, etag = self._load(href)
        ev = self._master(cal, "VEVENT")
        if summary is not None:
            ev.pop("SUMMARY", None)
            ev.add("SUMMARY", summary)
        if start is not None or end is not None:
            old_s, old_e = _val(ev, "DTSTART"), _val(ev, "DTEND")
            if old_e is None and isinstance(_val(ev, "DURATION"), dt.timedelta):
                old_e = old_s + _val(ev, "DURATION")
            s = parse_when(start, tz) if start is not None else old_s
            if end is not None:
                e = parse_when(end, tz)
                if not isinstance(s, dt.datetime) and not isinstance(e, dt.datetime):
                    e = e + dt.timedelta(days=1)
            elif old_s is not None and old_e is not None and type(s) is type(old_s):
                e = s + (old_e - old_s)  # keep duration when only start moves
            else:
                e = None
            self._set_times(ev, s, e)
        for key, val in (("LOCATION", location), ("DESCRIPTION", description)):
            if val is not None:
                ev.pop(key, None)
                if val:
                    ev.add(key, val)
        if rrule is not None:
            ev.pop("RRULE", None)
            if rrule:
                ev.add("RRULE", icalendar.vRecur.from_ical(rrule.removeprefix("RRULE:")))
        if reminder_minutes is not None:
            self._set_alarms(ev, reminder_minutes)
        ev.pop("DTSTAMP", None)
        ev.add("DTSTAMP", dt.datetime.now(dt.timezone.utc))
        seq = int(ev.get("SEQUENCE", 0)) + 1
        ev.pop("SEQUENCE", None)
        ev.add("SEQUENCE", seq)
        self.dav.put(href, self._serialise(cal), ICS, etag=etag)
        return self.get_event(href)

    def delete(self, href: str) -> None:
        self.dav.delete(href)

    # ------------------------------------------------------------------- tasks
    def _task_dict(self, td: icalendar.cal.Component, href: str, calendar: str) -> dict[str, Any]:
        status = _text(td, "STATUS") or "NEEDS-ACTION"
        d = {
            "href": href,
            "calendar": calendar,
            "summary": _text(td, "SUMMARY") or "(no title)",
            "status": status,
            "completed": status == "COMPLETED" or td.get("COMPLETED") is not None,
            "due": _fmt(_val(td, "DUE"), self.tz),
            "start": _fmt(_val(td, "DTSTART"), self.tz),
            "priority": int(str(td["PRIORITY"])) if td.get("PRIORITY") is not None else None,
            "description": _text(td, "DESCRIPTION"),
        }
        if td.get("PERCENT-COMPLETE") is not None:
            d["percent_complete"] = int(str(td["PERCENT-COMPLETE"]))
        return {k: v for k, v in d.items() if v is not None}

    def list_tasks(self, calendar: str | None = None, include_completed: bool = False) -> list[dict[str, Any]]:
        cals = [c for c in self.list_calendars() if "VTODO" in c["components"]]
        if calendar:
            cals = [find_collection(cals, calendar, "task list")]
        out = []
        for c in cals:
            for href, _etag, ical in self._query(c["href"], "VTODO"):
                for td in ical.walk("VTODO"):
                    if td.get("RECURRENCE-ID") is not None:
                        continue
                    d = self._task_dict(td, href, c["name"])
                    if d["completed"] and not include_completed:
                        continue
                    out.append(d)
        far = "9999-12-31"
        out.sort(key=lambda d: (d["completed"], (d.get("due") or far)[:10], d.get("priority") or 10))
        return out

    def _make_task_list(self, name: str) -> dict[str, Any]:
        """MKCALENDAR a VTODO-only collection (recent Nextcloud's default calendar holds events only)."""
        slug = "".join(ch if ch.isalnum() else "-" for ch in name.lower()).strip("-") or "tasks"
        root = ET.Element(_q("c:mkcalendar"))
        prop = ET.SubElement(ET.SubElement(root, _q("d:set")), _q("d:prop"))
        ET.SubElement(prop, _q("d:displayname")).text = name
        comps = ET.SubElement(prop, _q("c:supported-calendar-component-set"))
        ET.SubElement(comps, _q("c:comp"), name="VTODO")
        href = f"{self.dav.home('calendar')}{slug}/"
        self.dav.request(
            "MKCALENDAR",
            href,
            body=xml_bytes(root),
            headers={"Content-Type": "application/xml; charset=utf-8"},
            ok=(201,),
        )
        return find_collection(self.list_calendars(), href, "calendar")

    def create_task(
        self,
        summary: str,
        calendar: str | None = None,
        due: str | None = None,
        description: str | None = None,
        priority: int | None = None,
    ) -> dict[str, Any]:
        cals = self.list_calendars()
        lists = [c for c in cals if "VTODO" in c["components"]]
        if calendar:
            c = find_collection(cals, calendar, "calendar")
            if "VTODO" not in c["components"]:
                names = ", ".join(repr(x["name"]) for x in lists) or "none yet"
                raise DAVError(f"Calendar {c['name']!r} does not support tasks. Task lists: {names}")
        else:
            c = lists[0] if lists else self._make_task_list("Tasks")
        uid = str(uuid.uuid4())
        cal = icalendar.Calendar()
        cal.add("PRODID", "-//mailinabox-mcp//EN")
        cal.add("VERSION", "2.0")
        td = icalendar.Todo()
        td.add("UID", uid)
        td.add("DTSTAMP", dt.datetime.now(dt.timezone.utc))
        td.add("CREATED", dt.datetime.now(dt.timezone.utc))
        td.add("SUMMARY", summary)
        td.add("STATUS", "NEEDS-ACTION")
        if due:
            td.add("DUE", parse_when(due, self.tz))
        if description:
            td.add("DESCRIPTION", description)
        if priority is not None:
            td.add("PRIORITY", priority)
        cal.add_component(td)
        href = f"{c['href']}{uid}.ics"
        self.dav.put(href, self._serialise(cal), ICS, create=True)
        return self._task_dict(td, href, c["name"])

    def update_task(
        self,
        href: str,
        completed: bool | None = None,
        summary: str | None = None,
        due: str | None = None,
        description: str | None = None,
        priority: int | None = None,
    ) -> dict[str, Any]:
        cal, etag = self._load(href)
        td = self._master(cal, "VTODO")
        now = dt.datetime.now(dt.timezone.utc)
        if completed is not None:
            for k in ("STATUS", "COMPLETED", "PERCENT-COMPLETE"):
                td.pop(k, None)
            if completed:
                td.add("STATUS", "COMPLETED")
                td.add("COMPLETED", now)
                td.add("PERCENT-COMPLETE", 100)
            else:
                td.add("STATUS", "NEEDS-ACTION")
        if summary is not None:
            td.pop("SUMMARY", None)
            td.add("SUMMARY", summary)
        if due is not None:
            td.pop("DUE", None)
            if due:
                td.add("DUE", parse_when(due, self.tz))
        if description is not None:
            td.pop("DESCRIPTION", None)
            if description:
                td.add("DESCRIPTION", description)
        if priority is not None:
            td.pop("PRIORITY", None)
            td.add("PRIORITY", priority)
        td.pop("DTSTAMP", None)
        td.add("DTSTAMP", now)
        td.pop("LAST-MODIFIED", None)
        td.add("LAST-MODIFIED", now)
        self.dav.put(href, self._serialise(cal), ICS, etag=etag)
        return self._task_dict(td, href, collection_name(self.list_calendars(), href))
