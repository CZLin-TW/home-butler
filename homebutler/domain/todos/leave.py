"""Private plans in working hours that the company calendar has no leave for (docs/assistant-upgrade-plan.md §5).

Read from the company Notion calendar the member's to-dos already come from (the read-only integration sees
formula values, MCP does not): their leave is an item whose 名稱分析 contains 休假事件 and that matches the
"who" part of their Notion filter (the filter without its 「!」 exclusions); a public holiday is an item whose
類型 is 國定假日. Leave without a time is the whole day (that is how the company writes it).

A to-do counts when it falls in working hours (weekdays 09:00–18:00, not a public holiday) in the next week:
one with a time (half an hour when it has no end), or one over several days without a time. A one-day to-do
without a time is a task, not a plan, and never counts. It is pointed out unless leave covers all of its
working-hours part, or the member said it needs none (`leave_ok`).
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, tzinfo

from homebutler.domain.todos.service import WEEKDAY, show_span
from homebutler.integrations.notion import matches, parse_filters

WORK_START, WORK_END = time(9), time(18)
AHEAD = timedelta(days=7)
NO_END = timedelta(minutes=30)
LEAVE_MARK, LEAVE_FIELD = "休假事件", "名稱分析"
HOLIDAY_FIELD, HOLIDAY = "類型", "國定假日"


@dataclass(frozen=True)
class Gap:
    todo_id: int
    day: date
    text: str


def _span(start: str, end: str | None, zone: tzinfo) -> tuple[datetime, datetime] | None:
    try:
        if "T" not in start:
            first = date.fromisoformat(start[:10])
            last = date.fromisoformat(end[:10]) if end else first
            return datetime.combine(first, time(0), zone), datetime.combine(last + timedelta(days=1), time(0), zone)
        begins = datetime.fromisoformat(start).astimezone(zone)
        ends = datetime.fromisoformat(end).astimezone(zone) if end and "T" in end else datetime.combine(begins.date(), WORK_END, zone)
        return begins, max(ends, begins)
    except ValueError:
        return None


def company_days(items: list[dict], filters: str, zone: tzinfo) -> tuple[list[tuple[datetime, datetime]], set[date]]:
    """(the member's leave as time spans, public holidays) from the Notion items."""
    mine = [(k, v) for k, v in parse_filters(filters) if not v.startswith("!")]
    leave, holidays = [], set()
    for item in items:
        span = item.get("Date") if isinstance(item.get("Date"), dict) else None
        if not span or not span.get("start"):
            continue
        found = _span(span["start"], span.get("end"), zone)
        if found is None:
            continue
        if str(item.get(HOLIDAY_FIELD) or "") == HOLIDAY:
            day = found[0].date()
            while datetime.combine(day, time(0), zone) < found[1]:
                holidays.add(day)
                day += timedelta(days=1)
        elif LEAVE_MARK in str(item.get(LEAVE_FIELD) or "") and matches(item, mine):
            leave.append(found)
    return leave, holidays


def _todo_span(todo, zone) -> tuple[datetime, datetime] | None:
    if todo.due_date is None:
        return None
    if todo.due_time is None:
        if todo.end_date is None:
            return None                                       # a one-day task, not a plan
        return (datetime.combine(todo.due_date, time(0), zone),
                datetime.combine(todo.end_date + timedelta(days=1), time(0), zone))
    begins = datetime.combine(todo.due_date, todo.due_time, zone)
    ends = datetime.combine(todo.end_date or todo.due_date, todo.end_time, zone) if todo.end_time else begins + NO_END
    return begins, ends


def _covered(part: tuple[datetime, datetime], leave: list[tuple[datetime, datetime]]) -> bool:
    start, end = part
    for begins, ends in sorted(leave):
        if begins <= start < ends:
            start = ends
            if start >= end:
                return True
    return start >= end


def gaps(todos, leave, holidays: set[date], today: date, zone: tzinfo) -> list[Gap]:
    """The member's to-dos in working hours with no leave over them, earliest first, each once."""
    found = []
    until = today + AHEAD
    for todo in todos:
        if todo.leave_ok or todo.source == "notion":
            continue
        span = _todo_span(todo, zone)
        if span is None:
            continue
        day = max(span[0].date(), today)
        while day <= min(span[1].date(), until):
            if day.weekday() < 5 and day not in holidays:
                window = (datetime.combine(day, WORK_START, zone), datetime.combine(day, WORK_END, zone))
                part = (max(span[0], window[0]), min(span[1], window[1]))
                if part[0] < part[1] and not _covered(part, leave):
                    when = f"{day.month}/{day.day}（{WEEKDAY[day.weekday()]}）{(' ' + show_span(todo)) if show_span(todo) else ''}"
                    found.append(Gap(todo.id, day, f"・{when} {todo.title}"))
                    break
            day += timedelta(days=1)
    return sorted(found, key=lambda g: g.day)


def section(found: list[Gap]) -> str:
    if not found:
        return ""
    return ("📅 這些私人行程在上班時間，公司行事曆還沒有你的休假：\n" + "\n".join(g.text for g in found)
            + "\n不需要請假的，跟我說「○○不用請假」，之後就不再提醒。")
