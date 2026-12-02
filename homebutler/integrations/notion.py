"""Notion, read only: a member's upcoming tasks from their database.

Returns None when the query did not succeed (no token, an API error, a timeout) and a list when it did,
even an empty one; the two must never be confused, because "Notion has nothing" archives local rows and
"could not ask Notion" must change nothing.
"""
from __future__ import annotations

import logging
from datetime import date, datetime

import httpx

from homebutler.domain.todos.notion import Event
from homebutler.domain.todos.service import check_end

log = logging.getLogger("homebutler.notion")
VERSION = "2022-06-28"
BASE = "https://api.notion.com/v1"


def _value(prop: dict):
    kind = prop.get("type", "")
    if kind == "title":
        parts = prop.get("title", [])
        return parts[0]["text"]["content"] if parts else ""
    if kind == "rich_text":
        parts = prop.get("rich_text", [])
        return parts[0]["text"]["content"] if parts else ""
    if kind == "date":
        found = prop.get("date")
        return {"start": found.get("start", ""), "end": found.get("end")} if found else None
    if kind == "people":
        return ", ".join(p.get("name", "") for p in prop.get("people", []))
    if kind in ("status", "select"):
        found = prop.get(kind)
        return found.get("name", "") if found else ""
    if kind == "formula":
        formula = prop.get("formula", {})
        if formula.get("type") == "date":
            found = formula.get("date")
            return {"start": found.get("start", ""), "end": found.get("end")} if found else ""
        return formula.get(formula.get("type", ""), "")
    if kind == "created_by":
        return prop.get("created_by", {}).get("name", "")
    return ""


def parse_filters(text: str) -> list[tuple[str, str]]:
    """"Status:Incoming,person:CZ,類型:!私事" → [(key, value)]; a value starting with ! excludes."""
    out = []
    for part in str(text or "").split(","):
        if ":" in part:
            key, value = part.split(":", 1)
            out.append((key.strip(), value.strip()))
    return out


def matches(item: dict, filters: list[tuple[str, str]]) -> bool:
    for key, value in filters:
        found = item.get(key) or ""
        if not isinstance(found, str):
            continue
        if value.startswith("!"):
            if value[1:].lower() in found.lower():
                return False
        elif value.lower() not in found.lower():
            return False
    return True


def _day(text: str | None) -> date | None:
    if not text:
        return None
    try:
        return datetime.fromisoformat(text).date() if "T" in text else date.fromisoformat(text)
    except ValueError:
        return None


def _end(text: str | None) -> tuple[date | None, time | None]:
    if not text:
        return None, None
    if "T" in text:
        try:
            moment = datetime.fromisoformat(text)
        except ValueError:
            return None, None
        return moment.date(), moment.time().replace(second=0, microsecond=0)
    return _day(text), None


def to_event(item: dict) -> Event | None:
    span = item.get("Date") if isinstance(item.get("Date"), dict) else {}
    start = span.get("start")
    if not item.get("Event") or not start or not item.get("_page_id"):
        return None
    if "T" in start:
        try:
            moment = datetime.fromisoformat(start)
        except ValueError:
            return None
        day, at = moment.date(), moment.time().replace(second=0, microsecond=0)
    else:
        day, at = _day(start), None
        if day is None:
            return None
    try:
        end_day, end_at = check_end(day, at, *_end(span.get("end")))
    except ValueError:
        end_day, end_at = None, None                  # an end that does not fit is left out, the to-do still comes
    return Event(item["_page_id"], item["Event"], day, at, end_day, end_at)


class Notion:
    def __init__(self, token: str, client: httpx.Client | None = None):
        self.token = token
        self.client = client or httpx.Client(timeout=15)

    def items(self, database_id: str, since: date) -> list[dict] | None:
        """Every page dated on or after `since`, as {property: value} plus _page_id and _url; None when the
        query did not succeed."""
        if not self.token or not database_id:
            return None
        headers = {"Authorization": "Bearer " + self.token, "Notion-Version": VERSION}
        pages, cursor = [], None
        try:
            while True:
                body = {"page_size": 100, "filter": {"property": "Date", "date": {"on_or_after": since.isoformat()}}}
                if cursor:
                    body["start_cursor"] = cursor
                reply = self.client.post(f"{BASE}/databases/{database_id}/query", headers=headers, json=body)
                data = reply.json()
                if reply.status_code != 200 or "results" not in data:
                    log.warning("Notion query failed (%s)", reply.status_code)
                    return None
                pages += data["results"]
                if not data.get("has_more"):
                    break
                cursor = data.get("next_cursor")
        except (httpx.HTTPError, ValueError):
            log.warning("Notion query failed (network)")
            return None
        found = []
        for page in pages:
            item = {key: _value(prop) for key, prop in page.get("properties", {}).items()}
            item["_page_id"], item["_url"] = str(page.get("id") or ""), str(page.get("url") or "")
            found.append(item)
        return found

    def upcoming(self, database_id: str, filters: str, today: date) -> list[Event] | None:
        items = self.items(database_id, today)
        return None if items is None else upcoming_events(items, filters, today)

    def calendar_items(self, database_id: str, filters: str, since: date) -> list[dict] | None:
        items = self.items(database_id, since)
        return None if items is None else calendar_entries(items, filters, since)


def _last_day(item: dict) -> date | None:
    span = item.get("Date") if isinstance(item.get("Date"), dict) else {}
    return _day(span.get("end")) or _day(span.get("start"))


def upcoming_events(items: list[dict], filters: str, today: date) -> list[Event]:
    """The member's to-dos: items matching their filter that are not over yet."""
    wanted = parse_filters(filters)
    events = []
    for item in items:
        last = _last_day(item)
        if not matches(item, wanted) or last is None or last < today:
            continue
        event = to_event(item)
        if event is not None:
            events.append(event)
    return sorted(events, key=lambda e: (e.due_date, e.due_time or datetime.min.time()))


def calendar_entries(items: list[dict], filters: str, since: date) -> list[dict]:
    """For the member's 「Notion（唯讀）」 calendar: the same filter without its exclusions (「!」), so
    what the to-dos leave out on purpose (their leave) is shown too. {"page_id", "title", "start", "end",
    "url"}, start/end as Notion gives them (a date, or a date and time with its offset)."""
    wanted = [(key, value) for key, value in parse_filters(filters) if not value.startswith("!")]
    found = []
    for item in items:
        last = _last_day(item)
        if not matches(item, wanted) or not item.get("Event") or not item["_page_id"] or last is None or last < since:
            continue
        span = item["Date"]
        found.append({"page_id": item["_page_id"], "title": item["Event"], "start": span["start"], "end": span.get("end"),
                      "url": item["_url"]})
    return found
