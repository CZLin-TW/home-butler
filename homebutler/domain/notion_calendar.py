"""The member's 「Notion（唯讀）」 Google calendar: a one-way copy of their own Notion items (their Notion
filter without its 「!」 exclusions, so their leave is in it too), with the time spans Notion has, so any
calendar app shows only theirs instead of the whole company database.

Every five minutes, per member with both a Notion database and a linked Google account: the items from 30
days back are compared with the copy and it is made to match (added, changed, removed). Each event's id is
the Notion page's id, so no table is needed; its description links back to the page. Changes made in
Google are put back on the next run: Notion is where these items are edited.
"""
from __future__ import annotations

import logging
from datetime import date, datetime, time, timedelta, tzinfo

from homebutler.domain import members
from homebutler.integrations.google_calendar import GoogleAuthError, GoogleError
from homebutler.store.models import utcnow

log = logging.getLogger("homebutler.notion_calendar")

KEY, NAME = "notion_calendar_id", "Notion（唯讀）"
BACK, AHEAD = timedelta(days=30), timedelta(days=400)
LENGTH = timedelta(minutes=30)          # an item with a time but no end


def event_id(page_id: str) -> str:
    """Notion's page id without dashes: hex digits, which Google accepts as an event id as they are."""
    return page_id.replace("-", "").lower()


def body(item: dict, zone_name: str) -> dict:
    start, end = item["start"], item.get("end")
    if "T" not in start:
        last = date.fromisoformat(end[:10]) if end else date.fromisoformat(start)
        when = {"start": {"date": start}, "end": {"date": (last + timedelta(days=1)).isoformat()}}
    else:
        begins = datetime.fromisoformat(start)
        ends = datetime.fromisoformat(end) if end and "T" in end else begins + LENGTH
        when = {"start": {"dateTime": begins.isoformat(), "timeZone": zone_name},
                "end": {"dateTime": ends.isoformat(), "timeZone": zone_name}}
    return {"id": event_id(item["page_id"]), "summary": item["title"], "description": item.get("url") or "", **when}


def _change(made: dict) -> dict:
    """A change: the other kind of start/end is sent as null, so switching between all-day and timed clears it."""
    def side(value):
        return {"date": None, **value} if "dateTime" in value else {"dateTime": None, "timeZone": None, **value}
    return {k: (side(v) if k in ("start", "end") else v) for k, v in made.items() if k != "id"}


def _same(event: dict, wanted: dict) -> bool:
    def moment(side):
        if side.get("date"):
            return side["date"]
        return datetime.fromisoformat(side["dateTime"]) if side.get("dateTime") else None
    return (event.get("summary") or "") == wanted["summary"] and (event.get("description") or "") == wanted["description"] \
        and moment(event.get("start") or {}) == moment(wanted["start"]) and moment(event.get("end") or {}) == moment(wanted["end"])


class NotionCalendar:
    def __init__(self, store, accounts, notion, zone: tzinfo, zone_name: str, clock=utcnow):
        self.store, self.accounts, self.notion, self.zone, self.zone_name, self.clock = store, accounts, notion, zone, zone_name, clock

    def run(self) -> dict:
        linked = dict(self.accounts.linked())
        with self.store.transaction() as s:
            people = [(m.id, m.notion_database_id, m.notion_filter) for m in members.active(s)
                      if m.notion_database_id and m.id in linked]
        totals = {}
        for member_id, database, filters in people:
            try:
                found = self.copy(member_id, database, filters)
            except GoogleAuthError:
                continue                                      # accounts.py marked it and told the member
            except GoogleError as error:
                if error.status == 404:
                    self.accounts.forget_calendar(member_id, KEY)
                log.warning("Notion calendar copy skipped this time (%s)", error)
                continue
            for key, value in found.items():
                if value:
                    totals[key] = totals.get(key, 0) + value
        if totals:
            log.info("Notion calendar copy: %s", totals)
        return totals

    def copy(self, member_id: int, database: str, filters: str) -> dict:
        today = self.clock().astimezone(self.zone).date()
        items = self.notion.calendar_items(database, filters, today - BACK)
        if items is None:
            return {}                                         # Notion did not answer: leave the copy as it is
        calendar_id = self.accounts.own_calendar(member_id, KEY, NAME)
        cal = self.accounts.calendar(member_id)
        window_end = today + AHEAD
        wanted = {}
        for item in items:
            if date.fromisoformat(item["start"][:10]) < window_end:
                made = body(item, self.zone_name)
                wanted[made["id"]] = made
        start = datetime.combine(today - BACK, time(0), self.zone).isoformat()
        there = {e["id"]: e for e in cal.events(calendar_id, start, datetime.combine(window_end, time(0), self.zone).isoformat())}
        counts = {"added": 0, "changed": 0, "removed": 0}
        for key, made in wanted.items():
            try:
                if key not in there:
                    try:
                        cal.insert(calendar_id, made)
                    except GoogleError as error:
                        if error.status != 409:               # 409: it was deleted before; bring it back
                            raise
                        cal.patch(calendar_id, key, {**_change(made), "status": "confirmed"})
                    counts["added"] += 1
                elif not _same(there[key], made):
                    cal.patch(calendar_id, key, _change(made))
                    counts["changed"] += 1
            except GoogleAuthError:
                raise
            except GoogleError as error:
                log.warning("a Notion item was not copied this time (%s)", error)
        for key in there.keys() - wanted.keys():
            try:
                cal.delete(calendar_id, key)
                counts["removed"] += 1
            except GoogleAuthError:
                raise
            except GoogleError as error:
                log.warning("an old Notion item was not removed this time (%s)", error)
        return counts
