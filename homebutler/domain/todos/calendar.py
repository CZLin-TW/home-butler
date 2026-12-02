"""Two-way sync between a member's to-dos and their 「待辦」 Google calendar (docs/assistant-upgrade-plan.md §4).

Every minute, per linked member, the whole calendar window (a week back to four months ahead, recurring
events as instances) is read and compared with the links:

- A linked pair: whichever side changed since the last sync wins (both changed: the later change wins);
  title, date and time only. A to-do done in HB gets ✅ in front of the event's title and the link ends; an
  event someone put ✅ on in Google completes the to-do. Deleted on either side: deleted on the other.
  A to-do that lost its date or went to someone else leaves this calendar.
- A new event becomes a private to-do (source "google"); of a recurring series only the earliest instance not
  done yet is brought in, and the next one only once that is done — as HB's own recurring to-dos work.
- A new open to-do of this member with a date (made in HB) becomes an event.

Events titled with ✅ are never brought in. HB's own settings on a to-do (light reminder, areas, who,
private/public) are never touched by the calendar. A Google error skips that item until the next run; a
sign-in Google refuses stops this member (accounts.py tells them).
"""
from __future__ import annotations

import logging
from datetime import date, datetime, time, timedelta, tzinfo

from sqlalchemy import select

from homebutler.domain.todos import service as todos
from homebutler.integrations.google_calendar import GoogleAuthError, GoogleError
from homebutler.store.models import CalendarLink, Member, Todo, utcnow

log = logging.getLogger("homebutler.calendar")

DONE = "✅"
BACK, AHEAD = timedelta(days=7), timedelta(days=120)
LENGTH = timedelta(minutes=30)            # how long an event HB makes for a to-do with a time


def event_values(event: dict, zone: tzinfo) -> tuple[str, date | None, time | None]:
    title = str(event.get("summary") or "").strip()
    start = event.get("start") or {}
    if start.get("date"):
        return title, date.fromisoformat(start["date"]), None
    if start.get("dateTime"):
        moment = datetime.fromisoformat(start["dateTime"]).astimezone(zone)
        return title, moment.date(), moment.time().replace(second=0, microsecond=0)
    return title, None, None


def event_body(title: str, day: date, at: time | None, zone: tzinfo, zone_name: str, old: dict | None = None) -> dict:
    if at is None:
        return {"summary": title, "start": {"date": day.isoformat(), "dateTime": None},
                "end": {"date": (day + timedelta(days=1)).isoformat(), "dateTime": None}}
    length = LENGTH
    if old and (old.get("start") or {}).get("dateTime") and (old.get("end") or {}).get("dateTime"):
        length = datetime.fromisoformat(old["end"]["dateTime"]) - datetime.fromisoformat(old["start"]["dateTime"])
    start = datetime.combine(day, at, zone)
    return {"summary": title, "start": {"dateTime": start.isoformat(), "timeZone": zone_name, "date": None},
            "end": {"dateTime": (start + length).isoformat(), "timeZone": zone_name, "date": None}}


def _new(body: dict) -> dict:
    """A new event leaves out what a change sends as null (null clears the other kind of start on a change)."""
    return {k: ({kk: vv for kk, vv in v.items() if vv is not None} if isinstance(v, dict) else v) for k, v in body.items()}


def _updated(event: dict) -> datetime:
    try:
        return datetime.fromisoformat(event["updated"])
    except (KeyError, ValueError):
        return datetime.min.replace(tzinfo=utcnow().tzinfo)


def _todo_values(todo: Todo) -> tuple[str, date | None, time | None]:
    return todo.title, todo.due_date, todo.due_time


class CalendarSync:
    def __init__(self, store, accounts, zone: tzinfo, zone_name: str, clock=utcnow):
        self.store, self.accounts, self.zone, self.zone_name, self.clock = store, accounts, zone, zone_name, clock

    def run(self) -> dict:
        totals = {}
        for member_id, calendar_id in self.accounts.linked():
            try:
                found = self.sync(member_id, calendar_id)
            except GoogleAuthError:
                continue                                   # accounts.py marked it and told the member
            except GoogleError as error:
                log.warning("calendar sync skipped this time (%s)", error)
                continue
            for key, value in found.items():
                if value:
                    totals[key] = totals.get(key, 0) + value
        if any(totals.values()):
            log.info("calendar sync: %s", totals)
        return totals

    def sync(self, member_id: int, calendar_id: str) -> dict:
        cal = self.accounts.calendar(member_id)
        today = self.clock().astimezone(self.zone).date()
        start = datetime.combine(today - BACK, time(0), self.zone).isoformat()
        end = datetime.combine(today + AHEAD, time(0), self.zone).isoformat()
        events = cal.events(calendar_id, start, end)
        by_id = {e["id"]: e for e in events}
        counts = {"to_google": 0, "from_google": 0, "done": 0, "deleted": 0}
        with self.store.transaction() as s:
            pairs = list(s.execute(select(CalendarLink.id, CalendarLink.event_id).where(CalendarLink.member_id == member_id)))
        link_ids, were_linked = [p[0] for p in pairs], {p[1] for p in pairs}
        for link_id in link_ids:
            try:
                self._pair(cal, calendar_id, member_id, link_id, by_id, counts)
            except GoogleAuthError:
                raise
            except GoogleError as error:
                log.warning("a calendar item was skipped this time (%s)", error)
        self._bring_in(calendar_id, member_id, events, were_linked, counts)
        self._send_out(cal, calendar_id, member_id, counts)
        return counts

    # ── linked pairs ────────────────────────────────────────────────────────

    def _pair(self, cal, calendar_id, member_id, link_id, by_id, counts) -> None:
        with self.store.transaction() as s:
            link = s.get(CalendarLink, link_id)
            todo, event_id = link.todo, link.event_id
            synced = (link.synced_title, link.synced_date, link.synced_time)
            mine = todo is not None and todo.assignee_id == member_id
            done = mine and todo.status == "done"
            gone = not mine or todo.due_date is None or (todo.archived_at is not None and todo.status != "done")
            ours, changed_at = (_todo_values(todo), todo.updated_at) if todo is not None else (None, None)
        event = by_id.get(event_id) or cal.event(calendar_id, event_id)
        if event is None:                                  # deleted in Google: deleted in HB
            with self.store.transaction() as s:
                link = s.get(CalendarLink, link_id)
                if link.todo is not None and link.todo.archived_at is None:
                    link.todo.archived_at = self.clock()
                    counts["deleted"] += 1
                s.delete(link)
            return
        theirs = event_values(event, self.zone)
        if gone:                                           # deleted, undated or someone else's in HB: off this calendar
            cal.delete(calendar_id, event_id)
            counts["deleted"] += 1
            self._unlink(link_id)
            return
        if done:
            if not theirs[0].startswith(DONE):
                cal.patch(calendar_id, event_id, {"summary": f"{DONE} {theirs[0]}"})
            counts["done"] += 1
            self._unlink(link_id)
            return
        if theirs[0].startswith(DONE):                     # completed in Google
            with self.store.transaction() as s:
                link = s.get(CalendarLink, link_id)
                link.todo.status, link.todo.completed_at = "done", self.clock()
                link.todo.archived_at = link.todo.completed_at
                s.delete(link)
            counts["done"] += 1
            return
        ours_changed, theirs_changed = ours != synced, theirs != synced
        if not ours_changed and not theirs_changed:
            return
        if ours_changed and (not theirs_changed or changed_at >= _updated(event)):
            if ours[1] is None:
                return
            cal.patch(calendar_id, event_id, event_body(ours[0], ours[1], ours[2], self.zone, self.zone_name, event))
            final = ours
            counts["to_google"] += 1
        else:
            final = theirs
            counts["from_google"] += 1
        with self.store.transaction() as s:
            link = s.get(CalendarLink, link_id)
            if final is theirs and theirs[1] is not None:
                link.todo.title, link.todo.due_date, link.todo.due_time = theirs
                if theirs[2] is None:
                    link.todo.light_reminder = False
            link.synced_title, link.synced_date, link.synced_time = final

    def _unlink(self, link_id: int) -> None:
        with self.store.transaction() as s:
            link = s.get(CalendarLink, link_id)
            if link is not None:
                s.delete(link)

    # ── new on one side ─────────────────────────────────────────────────────

    def _bring_in(self, calendar_id, member_id, events, were_linked, counts) -> None:
        """`were_linked`: events linked when this run began. The list was read before the pairs were handled, so
        an event just marked done or deleted there still looks new here; it must not come back as a to-do."""
        with self.store.transaction() as s:
            linked = were_linked | set(s.scalars(select(CalendarLink.event_id).where(CalendarLink.member_id == member_id)))
            busy_series = set(s.scalars(select(CalendarLink.series_id).where(CalendarLink.member_id == member_id,
                                                                            CalendarLink.series_id.is_not(None))))
        candidates = []
        for event in events:
            title, day, at = event_values(event, self.zone)
            if not title or title.startswith(DONE) or day is None or event["id"] in linked:
                continue
            candidates.append((day, at or time(0), event, (title, day, at)))
        candidates.sort(key=lambda c: (c[0], c[1]))
        for _, _, event, values in candidates:
            series = event.get("recurringEventId")
            if series:
                if series in busy_series:
                    continue                                # this series already has its open to-do
                busy_series.add(series)
            with self.store.transaction() as s:
                member = s.get(Member, member_id)
                outcome = todos.add(s, member, title=values[0], due_date=values[1].isoformat(),
                                    due_time=values[2].strftime("%H:%M") if values[2] else None, visibility="私人")
                if outcome.todo is None:
                    continue
                outcome.todo.source = "google"
                s.flush()
                s.add(CalendarLink(member_id=member_id, todo_id=outcome.todo.id, event_id=event["id"], series_id=series,
                                   synced_title=values[0], synced_date=values[1], synced_time=values[2]))
            counts["from_google"] += 1

    def _send_out(self, cal, calendar_id, member_id, counts) -> None:
        with self.store.transaction() as s:
            linked = select(CalendarLink.todo_id).where(CalendarLink.member_id == member_id)
            waiting = [(t.id, _todo_values(t)) for t in s.scalars(
                select(Todo).where(Todo.assignee_id == member_id, Todo.source == "local", Todo.status == "open",
                                   Todo.archived_at.is_(None), Todo.due_date.is_not(None), Todo.id.not_in(linked)))]
        for todo_id, (title, day, at) in waiting:
            try:
                event = cal.insert(calendar_id, _new(event_body(title, day, at, self.zone, self.zone_name)))
            except GoogleAuthError:
                raise
            except GoogleError as error:
                log.warning("a to-do could not be put in the calendar this time (%s)", error)
                continue
            with self.store.transaction() as s:
                s.add(CalendarLink(member_id=member_id, todo_id=todo_id, event_id=event["id"],
                                   synced_title=title, synced_date=day, synced_time=at))
            counts["to_google"] += 1
