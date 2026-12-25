"""Which kinds of household data changed, as a number per kind ("todos", "food", ...) that goes up with every
committed change, whoever made it (LINE, the Dashboard, a sync, a background job).

Watched at the database session, so no code path can forget to report a change: objects added, changed or
deleted, and ORM bulk updates and deletes. The numbers live in this process only (a single process, see
AGENTS.md); they start from the time the process started, so after a restart every reader sees a new
number and reads once more.

Two kinds of readers:
- the Dashboard asks for the numbers (/v2/revisions) and refetches a page when its kind changed;
- code in this process listens (`listen`) to act right away, for example to sync a member's to-dos to
  Google Calendar a second after they changed instead of at the next scheduled run.
"""
from __future__ import annotations

import logging
import threading
import time

from sqlalchemy import event, inspect

log = logging.getLogger("homebutler.revisions")

TOPICS = {
    "todos": "todos", "todo_templates": "todos",
    "food_items": "food",
    "schedules": "schedules", "auto_off_cycles": "schedules",
    "devices": "devices", "device_entities": "devices", "device_settings": "devices", "rooms": "devices", "areas": "devices",
    "light_areas": "lighting",
}
KINDS = sorted(set(TOPICS.values()))


class Revisions:
    def __init__(self, clock=time.time):
        self.base = int(clock())
        self.counts = {kind: 0 for kind in KINDS}
        self.lock = threading.Lock()
        self.listeners = []

    def snapshot(self) -> dict:
        with self.lock:
            return {kind: self.base + n for kind, n in self.counts.items()}

    def listen(self, callback) -> None:
        """callback(kinds: set[str], members: set[int]): after a commit; members are the people whose to-dos
        changed (assignee before and after). Runs in the committing thread; it must be quick and not raise."""
        self.listeners.append(callback)

    def changed(self, kinds: set, members: set) -> None:
        if not kinds:
            return
        with self.lock:
            for kind in kinds:
                self.counts[kind] = self.counts.get(kind, 0) + 1
        for callback in self.listeners:
            try:
                callback(set(kinds), set(members))
            except Exception:
                log.exception("a change listener failed")

    def attach(self, sessions) -> None:
        """Watch every session this sessionmaker makes."""
        event.listen(sessions, "after_flush", self._collect)
        event.listen(sessions, "do_orm_execute", self._collect_bulk)
        event.listen(sessions, "after_commit", self._report)
        event.listen(sessions, "after_rollback", self._forget)

    @staticmethod
    def _pending(session) -> tuple[set, set]:
        return session.info.setdefault("changed_kinds", set()), session.info.setdefault("changed_members", set())

    def _collect(self, session, _context) -> None:
        kinds, members = self._pending(session)
        for item in list(session.new) + list(session.dirty) + list(session.deleted):
            kind = TOPICS.get(getattr(item, "__tablename__", ""))
            if kind is None or (item in session.dirty and not session.is_modified(item)):
                continue
            kinds.add(kind)
            if kind == "todos" and hasattr(item, "assignee_id"):
                history = inspect(item).attrs.assignee_id.history
                members.update(m for m in (*history.added, *history.unchanged, *history.deleted) if m is not None)

    def _collect_bulk(self, state) -> None:
        if (state.is_update or state.is_delete) and state.bind_mapper is not None:
            kind = TOPICS.get(state.bind_mapper.local_table.name)
            if kind:
                self._pending(state.session)[0].add(kind)

    def _report(self, session) -> None:
        kinds, members = session.info.pop("changed_kinds", set()), session.info.pop("changed_members", set())
        self.changed(kinds, members)

    @staticmethod
    def _forget(session) -> None:
        session.info.pop("changed_kinds", None)
        session.info.pop("changed_members", None)
