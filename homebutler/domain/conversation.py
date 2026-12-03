"""The butler's memory of a LINE conversation: the last few turns per member for the old butler (`recent`),
and for the tool-based one the current stretch of conversation (`current`)."""
from __future__ import annotations

import re
from datetime import datetime, timedelta

from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from homebutler.store.models import ConversationMessage, Member, Todo

TURNS = 6
KEEP = timedelta(days=90)


LOG_LABEL = "【執行紀錄】"
GAP = timedelta(hours=2)            # a pause longer than this ends a stretch of conversation
MOST = 30                           # however long the stretch, at most this many messages
PUSH_WINDOW = timedelta(hours=24)   # the butler's last own message is kept if it is this recent
REMINDER = re.compile(r"提醒的待辦 todo_id=(\d+)")


def recent(session: Session, member: Member, limit: int = TURNS, since: datetime | None = None,
           with_tool_log: bool = False, zone=None) -> list[dict]:
    """with_tool_log: the tool-based butler's record of what ran is added after its reply (the old butler
    never sees it). zone: each message starts with when it was sent (［12/02 23:10］), so 「明天」 in yesterday's
    message is read as today."""
    query = select(ConversationMessage).where(ConversationMessage.member_id == member.id)
    if since is not None:
        query = query.where(ConversationMessage.created_at >= since)
    rows = list(session.scalars(query.order_by(ConversationMessage.created_at.desc(), ConversationMessage.id.desc()).limit(limit)))
    def when(row) -> str:
        return f"［{row.created_at.astimezone(zone).strftime('%m/%d %H:%M')}］" if zone is not None else ""
    return [{"role": r.role, "content": when(r) + r.content + (f"\n\n{LOG_LABEL}{r.tool_log}" if with_tool_log and r.tool_log else "")}
            for r in reversed(rows) if r.content]


def current(session: Session, member: Member, now: datetime, zone) -> list[dict]:
    """What the tool-based butler reads (agreed 2026-12-03): the current stretch of conversation (back to the
    first pause longer than GAP, at most MOST messages), plus the butler's last message of its own (a
    reminder, the evening summary, a broadcast) from the last day even when it is older, since the member
    often answers it later. A reminder whose to-do is done or gone is left out: it has been dealt with.
    Each message starts with when it was sent and carries its record of what ran."""
    rows = list(session.scalars(select(ConversationMessage).where(ConversationMessage.member_id == member.id,
                                                                  ConversationMessage.created_at >= now - PUSH_WINDOW)
                                .order_by(ConversationMessage.created_at, ConversationMessage.id)))
    rows = [r for r in rows if r.content]
    settled = _settled_reminders(session, rows)
    rows = [r for r in rows if r.id not in settled]
    stretch, newer = [], now
    for row in reversed(rows):
        if newer - row.created_at > GAP or len(stretch) >= MOST:
            break
        stretch.append(row)
        newer = row.created_at
    stretch.reverse()
    own = [r for i, r in enumerate(rows) if r.role == "assistant" and not _answers(rows, i)]
    if own and own[-1] not in stretch:
        stretch.insert(0, own[-1])

    def shown(row) -> str:
        log = f"\n\n{LOG_LABEL}{row.tool_log}" if row.tool_log else ""
        return f"［{row.created_at.astimezone(zone).strftime('%m/%d %H:%M')}］{row.content}{log}"
    return [{"role": r.role, "content": shown(r)} for r in stretch]


def _answers(rows, index: int) -> bool:
    """An assistant message right after the member's (within a few minutes) is a reply, not its own."""
    if index == 0:
        return False
    before = rows[index - 1]
    return before.role == "user" and rows[index].created_at - before.created_at <= timedelta(minutes=5)


def _settled_reminders(session: Session, rows) -> set[int]:
    wanted = {}
    for row in rows:
        found = REMINDER.search(row.tool_log or "")
        if found:
            wanted[row.id] = int(found.group(1))
    if not wanted:
        return set()
    still_open = set(session.scalars(select(Todo.id).where(Todo.id.in_(set(wanted.values())), Todo.status == "open",
                                                           Todo.archived_at.is_(None))))
    return {row_id for row_id, todo_id in wanted.items() if todo_id not in still_open}


def save(session: Session, member: Member, role: str, content: str, now: datetime, tool_log: str | None = None) -> None:
    session.add(ConversationMessage(member_id=member.id, role=role, content=content, created_at=now, tool_log=tool_log or None))


def prune(session: Session, now: datetime) -> int:
    return session.execute(delete(ConversationMessage).where(ConversationMessage.created_at < now - KEEP)).rowcount
