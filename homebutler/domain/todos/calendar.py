"""Two-way sync between a member's to-dos and their 「待辦」 Google calendar (docs/assistant-upgrade-plan.md §4).

Right after a member's to-dos change in HB (`nudge`, from store/revisions.py), right after Google says their
calendar changed (also `nudge`, api/oauth.py), and as a regular check (every minute; every 10 minutes for a
member whose calendar Google is watching, since notices can be lost), per linked member, the whole calendar window (a week back to four months ahead, recurring
events as instances) is read and compared with the links:

- A linked pair: whichever side changed since the last sync wins (both changed: the later change wins);
  title, start and end only. An event exactly half an hour long is how HB shows a to-do with no end, so it
  does not give the to-do an end. A to-do done in HB gets ✅ in front of the event's title and the link ends; an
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
import threading
from datetime import date, datetime, time, timedelta, tzinfo

from sqlalchemy import select

from homebutler.domain.todos import service as todos
from homebutler.domain.todos.service import check_end
from homebutler.integrations.google_calendar import GoogleAuthError, GoogleError
from homebutler.store.models import CalendarLink, Member, Todo, utcnow

log = logging.getLogger("homebutler.calendar")

DONE = "✅"
BACK, AHEAD = timedelta(days=7), timedelta(days=120)
LENGTH = timedelta(minutes=30)            # how long an event HB makes for a to-do with a time


def event_values(event: dict, zone: tzinfo) -> tuple:
    """(title, date, time, end date, end time) as a to-do holds them (service.check_end): an end the same day
    has no date; an all-day event over several days ends on its last day."""
    title = str(event.get("summary") or "").strip()
    start, end = event.get("start") or {}, event.get("end") or {}
    if start.get("date"):
        day = date.fromisoformat(start["date"])
        last = date.fromisoformat(end["date"]) - timedelta(days=1) if end.get("date") else day
        return title, day, None, (last if last > day else None), None
    if start.get("dateTime"):
        moment = datetime.fromisoformat(start["dateTime"]).astimezone(zone)
        day, at = moment.date(), moment.time().replace(second=0, microsecond=0)
        if not end.get("dateTime"):
            return title, day, at, None, None
        finish = datetime.fromisoformat(end["dateTime"]).astimezone(zone)
        try:
            end_day, end_at = check_end(day, at, finish.date(), finish.time().replace(second=0, microsecond=0))
        except ValueError:
            end_day, end_at = None, None
        return title, day, at, end_day, end_at
    return title, None, None, None, None


def event_body(title: str, day: date, at: time | None, end_day: date | None, end_at: time | None, zone: tzinfo,
               zone_name: str) -> dict:
    if at is None:
        return {"summary": title, "start": {"date": day.isoformat(), "dateTime": None},
                "end": {"date": ((end_day or day) + timedelta(days=1)).isoformat(), "dateTime": None}}
    start = datetime.combine(day, at, zone)
    finish = datetime.combine(end_day or day, end_at, zone) if end_at is not None else start + LENGTH   # no end: half an hour
    return {"summary": title, "start": {"dateTime": start.isoformat(), "timeZone": zone_name, "date": None},
            "end": {"dateTime": finish.isoformat(), "timeZone": zone_name, "date": None}}


def _no_end_if_default(theirs: tuple) -> tuple:
    """An event exactly half an hour long stands for a to-do with no end (that is how HB makes them), so it
    does not give the to-do one."""
    title, day, at, end_day, end_at = theirs
    if at is not None and end_at is not None:
        start = datetime.combine(day, at)
        if datetime.combine(end_day or day, end_at) - start == LENGTH:
            return title, day, at, None, None
    return theirs


def _new(body: dict) -> dict:
    """A new event leaves out what a change sends as null (null clears the other kind of start on a change)."""
    return {k: ({kk: vv for kk, vv in v.items() if vv is not None} if isinstance(v, dict) else v) for k, v in body.items()}


def _updated(event: dict) -> datetime:
    try:
        return datetime.fromisoformat(event["updated"])
    except (KeyError, ValueError):
        return datetime.min.replace(tzinfo=utcnow().tzinfo)


def _todo_values(todo: Todo) -> tuple:
    return todo.title, todo.due_date, todo.due_time, todo.end_date, todo.end_time


class CalendarSync:
    """`run` is the regular pass over every linked member; `nudge` asks for a member right away (their to-dos
    just changed in HB), done a moment later in a background thread so several changes go together. One sync
    at a time: the regular pass and a nudge never overlap. A sync's own changes to to-dos do not nudge."""
    DELAY = 2.0
    WATCHED_CHECK = timedelta(minutes=10)   # a member Google tells us about: the regular pass only every 10 minutes

    def __init__(self, store, accounts, zone: tzinfo, zone_name: str, clock=utcnow, wait=threading.Event().wait):
        self.store, self.accounts, self.zone, self.zone_name, self.clock = store, accounts, zone, zone_name, clock
        self.lock = threading.Lock()
        self.inside = threading.local()
        self.waiting, self.wake = set(), threading.Event()
        self.waiting_lock, self.worker, self.wait = threading.Lock(), None, wait
        self.last_synced = {}                                  # member id → when they were last synced

    def nudge(self, members) -> None:
        if getattr(self.inside, "syncing", False) or not members:
            return
        with self.waiting_lock:
            self.waiting.update(members)
            if self.worker is None or not self.worker.is_alive():
                self.worker = threading.Thread(target=self._work, name="calendar-nudge", daemon=True)
                self.worker.start()
            self.wake.set()

    def _work(self) -> None:
        while True:
            self.wake.wait()
            self.wait(self.DELAY)                              # let a burst of changes arrive together
            with self.waiting_lock:
                wanted, self.waiting = self.waiting, set()
                self.wake.clear()
            if wanted:
                self.run(only=wanted)

    def run(self, only: set | None = None) -> dict:
        with self.lock:
            self.inside.syncing = True
            try:
                return self._run(only)
            finally:
                self.inside.syncing = False

    def _run(self, only) -> dict:
        totals = {}
        now = self.clock()
        for member_id, calendar_id in self.accounts.linked():
            if only is not None and member_id not in only:
                continue
            if only is None and self._watched(member_id) and now - self.last_synced.get(member_id, now - self.WATCHED_CHECK) < self.WATCHED_CHECK:
                continue                                       # Google tells us when it changes; this pass is only a check
            self.last_synced[member_id] = now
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

    def _watched(self, member_id: int) -> bool:
        is_watched = getattr(self.accounts, "is_watched", None)
        return bool(is_watched and is_watched(member_id))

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
        self._reopened(cal, calendar_id, member_id, counts)
        self._bring_in(calendar_id, member_id, events, were_linked, counts)
        self._send_out(cal, calendar_id, member_id, counts)
        return counts

    # ── linked pairs ────────────────────────────────────────────────────────

    def _pair(self, cal, calendar_id, member_id, link_id, by_id, counts) -> None:
        with self.store.transaction() as s:
            link = s.get(CalendarLink, link_id)
            todo, event_id = link.todo, link.event_id
            synced = (link.synced_title, link.synced_date, link.synced_time, link.synced_end_date, link.synced_end_time)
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
        if synced[3:] == (None, None):
            theirs = _no_end_if_default(theirs)
        if gone:                                           # deleted, undated or someone else's in HB: off this calendar
            cal.delete(calendar_id, event_id)
            counts["deleted"] += 1
            self._unlink(link_id)
            return
        if done:
            if not theirs[0].startswith(DONE):
                cal.patch(calendar_id, event_id, {"summary": f"{DONE} {theirs[0]}"})
            counts["done"] += 1
            self._unlink(link_id, keep_event=True)
            return
        if theirs[0].startswith(DONE):                     # completed in Google
            with self.store.transaction() as s:
                link = s.get(CalendarLink, link_id)
                link.todo.status, link.todo.completed_at = "done", self.clock()
                link.todo.archived_at = link.todo.completed_at
                link.todo.done_event_id = link.event_id
                s.delete(link)
            counts["done"] += 1
            return
        ours_changed, theirs_changed = ours != synced, theirs != synced
        if not ours_changed and not theirs_changed:
            return
        if ours_changed and (not theirs_changed or changed_at >= _updated(event)):
            if ours[1] is None:
                return
            cal.patch(calendar_id, event_id, event_body(*ours, self.zone, self.zone_name))
            final = ours
            counts["to_google"] += 1
        else:
            final = theirs
            counts["from_google"] += 1
        with self.store.transaction() as s:
            link = s.get(CalendarLink, link_id)
            if final is theirs and theirs[1] is not None:
                todo = link.todo
                todo.title, todo.due_date, todo.due_time, todo.end_date, todo.end_time = theirs
                if theirs[2] is None:
                    todo.light_reminder = False
            link.synced_title, link.synced_date, link.synced_time, link.synced_end_date, link.synced_end_time = final

    def _unlink(self, link_id: int, keep_event: bool = False) -> None:
        """keep_event: the to-do is done; it remembers its (now ✅) event in case it is reopened."""
        with self.store.transaction() as s:
            link = s.get(CalendarLink, link_id)
            if link is not None:
                if keep_event and link.todo is not None:
                    link.todo.done_event_id = link.event_id
                s.delete(link)

    def _reopened(self, cal, calendar_id, member_id, counts) -> None:
        """A to-do reopened in HB gets its old event back (✅ removed, as the to-do is now) instead of a second
        one; if that event is gone, it goes out as a new one like any to-do made in HB."""
        with self.store.transaction() as s:
            linked = select(CalendarLink.todo_id).where(CalendarLink.member_id == member_id)
            waiting = [(t.id, t.done_event_id, _todo_values(t)) for t in s.scalars(
                select(Todo).where(Todo.assignee_id == member_id, Todo.status == "open", Todo.archived_at.is_(None),
                                   Todo.done_event_id.is_not(None), Todo.id.not_in(linked)))]
        for todo_id, event_id, values in waiting:
            event = cal.event(calendar_id, event_id) if values[1] is not None else None
            with self.store.transaction() as s:
                todo = s.get(Todo, todo_id)
                todo.done_event_id = None
                if event is None:
                    todo.source = "local"                      # sent out again as a new event
                    continue
            cal.patch(calendar_id, event_id, event_body(*values, self.zone, self.zone_name))
            with self.store.transaction() as s:
                s.add(CalendarLink(member_id=member_id, todo_id=todo_id, event_id=event_id, series_id=event.get("recurringEventId"),
                                   synced_title=values[0], synced_date=values[1], synced_time=values[2],
                                   synced_end_date=values[3], synced_end_time=values[4]))
            counts["to_google"] += 1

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
            values = event_values(event, self.zone)
            title, day, at = values[:3]
            if not title or title.startswith(DONE) or day is None or event["id"] in linked:
                continue
            candidates.append((day, at or time(0), event, values))
        candidates.sort(key=lambda c: (c[0], c[1]))
        for _, _, event, values in candidates:
            series = event.get("recurringEventId")
            if series:
                if series in busy_series:
                    continue                                # this series already has its open to-do
                busy_series.add(series)
            with self.store.transaction() as s:
                member = s.get(Member, member_id)
                outcome = todos.add(s, member, title=values[0], due_date=values[1], due_time=values[2], end_date=values[3],
                                    end_time=values[4], visibility="私人")
                if outcome.todo is None:
                    continue
                outcome.todo.source = "google"
                s.flush()
                s.add(CalendarLink(member_id=member_id, todo_id=outcome.todo.id, event_id=event["id"], series_id=series,
                                   synced_title=values[0], synced_date=values[1], synced_time=values[2],
                                   synced_end_date=values[3], synced_end_time=values[4]))
            counts["from_google"] += 1

    def _send_out(self, cal, calendar_id, member_id, counts) -> None:
        with self.store.transaction() as s:
            linked = select(CalendarLink.todo_id).where(CalendarLink.member_id == member_id)
            waiting = [(t.id, _todo_values(t)) for t in s.scalars(
                select(Todo).where(Todo.assignee_id == member_id, Todo.source == "local", Todo.status == "open",
                                   Todo.archived_at.is_(None), Todo.due_date.is_not(None), Todo.id.not_in(linked)))]
        for todo_id, values in waiting:
            try:
                event = cal.insert(calendar_id, _new(event_body(*values, self.zone, self.zone_name)))
            except GoogleAuthError:
                raise
            except GoogleError as error:
                log.warning("a to-do could not be put in the calendar this time (%s)", error)
                continue
            with self.store.transaction() as s:
                s.add(CalendarLink(member_id=member_id, todo_id=todo_id, event_id=event["id"], synced_title=values[0],
                                   synced_date=values[1], synced_time=values[2], synced_end_date=values[3], synced_end_time=values[4]))
            counts["to_google"] += 1
