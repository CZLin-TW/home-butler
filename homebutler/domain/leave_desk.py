"""Writing the member's own leave into the company calendar through Notion's MCP (docs/assistant-upgrade-plan.md §5).

The butler can only propose; the code decides what is written:
- `propose` makes a preview and keeps it (per member, 10 minutes). It writes nothing. Adding, cancelling, or
  changing the day or time of a leave (the same page, so it keeps who made it).
- `confirm` writes exactly that preview, and only in a later message than the one that made it, so "ask
  first, write after the member says yes" holds whatever the model does.
Adding follows the company's way of writing leave: title 休假, 類型 個人休假, person = the member, Date
without a time for a whole day (or with times for part of a day), the 休假 template when one is set. Right
after writing, the page is read back and its time compared with what was meant (MCP leaves the time zone
unstated); a mismatch is said at once. Cancelling moves the member's leave on that day to Notion's Trash
(it can be restored there). Which leave exists is read from the Notion job's latest read (formula values
are only readable there, not over MCP), plus what HB itself just wrote or cancelled, since that read can be up
to two minutes old. When a read first shows a page HB wrote, it checks that the company's 名稱分析 counts it
as leave and tells the member once if it does not.
"""
from __future__ import annotations

import logging
import re
import threading
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta, tzinfo

from homebutler.domain.todos import leave as leave_rules
from homebutler.domain.todos.service import WEEKDAY, parse_date, parse_time
from homebutler.integrations.notion_mcp import NotionAuthError, NotionMCPError
from homebutler.store.models import utcnow

log = logging.getLogger("homebutler.leave_desk")

TITLE, KIND = "休假", "個人休假"
KEEP = timedelta(minutes=10)


@dataclass
class Proposal:
    action: str                       # add | cancel | change
    text: str                         # what the member was shown
    label: str                        # the leave itself, for the reply after writing
    turn: int                         # the message that made it
    made_at: datetime
    properties: dict = field(default_factory=dict)
    expected: tuple | None = None     # (start, end) as instants, to compare after writing
    page_ids: list = field(default_factory=list)


def _when(day: date, start: time | None, end: time | None, last: date | None) -> str:
    def d(x: date) -> str:
        return f"{x.month}/{x.day}（{WEEKDAY[x.weekday()]}）"
    if start is None:
        return f"{d(day)} 整天" if last is None else f"{d(day)}～{d(last)} 整天"
    return f"{d(day)} {start.strftime('%H:%M')}–{end.strftime('%H:%M')}"


class LeaveDesk:
    def __init__(self, link, data_source: str, template: str, zone: tzinfo, notion_read: dict, clock=utcnow):
        self.link, self.data_source, self.template, self.zone = link, data_source, template, zone
        self.notion_read, self.clock = notion_read, clock
        self.pending: dict[int, Proposal] = {}
        self.lock = threading.Lock()
        self.written: dict[int, dict[str, tuple]] = {}     # member → page id → (start, end), until a read shows it
        self.cancelled: dict[int, set] = {}                # member → page ids moved to Trash, until a read drops them
        self.say = None                                    # (member id, text) → LINE, for the check after a read

    # ── what is there ──────────────────────────────────────────────────────

    def my_leave(self, member_id: int, today: date) -> list[tuple[str, datetime, datetime]]:
        """(page id, start, end) of the member's leave from today on: as last read from Notion, with what HB
        just wrote added and what it just cancelled left out."""
        read = self.notion_read.get(member_id)
        items, filters = read if read is not None else ([], "")
        mine = [(k, v) for k, v in leave_rules.parse_filters(filters) if not v.startswith("!")]
        gone = {p.replace("-", "") for p in self.cancelled.get(member_id, set())}
        found = [(page, start, end) for page, (start, end) in self.written.get(member_id, {}).items() if end.date() >= today]
        for item in items:
            span = item.get("Date") if isinstance(item.get("Date"), dict) else None
            if not span or leave_rules.LEAVE_MARK not in str(item.get(leave_rules.LEAVE_FIELD) or ""):
                continue
            if not leave_rules.matches(item, mine):
                continue
            times = leave_rules._span(span.get("start") or "", span.get("end"), self.zone)
            page = item["_page_id"].replace("-", "")
            if times and times[1].date() >= today and page not in gone and all(page != f[0].replace("-", "") for f in found):
                found.append((item["_page_id"], times[0], times[1]))
        return sorted(found, key=lambda f: f[1])

    def after_read(self, member_id: int, items: list[dict]) -> None:
        """Called by the Notion job with each fresh read: what HB wrote is now in it (and is it counted as
        leave?), what it cancelled is now gone."""
        seen = {item.get("_page_id", "").replace("-", ""): item for item in items}
        for page, span in list(self.written.get(member_id, {}).items()):
            item = seen.get(page.replace("-", ""))
            if item is None:
                continue
            dates = item.get("Date") if isinstance(item.get("Date"), dict) else {}
            if leave_rules._span(dates.get("start") or "", dates.get("end"), self.zone) != span:
                continue                                    # this read is older than HB's change; wait for the next
            del self.written[member_id][page]
            if leave_rules.LEAVE_MARK not in str(item.get(leave_rules.LEAVE_FIELD) or "") and self.say:
                self.say(member_id, "⚠️ 剛寫進公司行事曆的休假，公司的「名稱分析」沒有把它算成休假，"
                                    "每晚的提醒會認不出來。請到 Notion 看一下那筆，或告訴管理員。")
        self.cancelled[member_id] = {p for p in self.cancelled.get(member_id, set()) if p.replace("-", "") in seen}

    def listing(self, member_id: int, today: date) -> str:
        found = self.my_leave(member_id, today)
        if not found:
            return "公司行事曆上目前沒有你接下來的休假（以最近一次讀到的為準，最多晚 2 分鐘）"
        lines = []
        for _, start, end in found:
            whole = start.time() == time(0) and end.time() == time(0)
            last = (end - timedelta(days=1)).date() if whole else None
            lines.append("・" + _when(start.date(), None if whole else start.time(), None if whole else end.time(),
                                     last if last and last != start.date() else None))
        return "你接下來的休假：\n" + "\n".join(lines)

    # ── proposing and confirming ───────────────────────────────────────────

    def _dates(self, day: date, start, end, last):
        """The Date fields for a leave, the instants to check after writing, and how it reads; or the reason
        it does not fit (a string)."""
        if (start is None) != (end is None):
            return "❌ 半天的休假要有開始和結束時間；整天的不用填時間"
        if start is not None and (last is not None or end <= start):
            return "❌ 有時間的休假只能在同一天，而且結束要在開始之後"
        if last is not None and last <= day:
            return "❌ 結束日期要在開始日期之後"
        if start is None:
            fields = {"date:Date:start": day.isoformat(), "date:Date:end": last.isoformat() if last else None, "date:Date:is_datetime": 0}
            return fields, None, _when(day, None, None, last)
        begins, ends = datetime.combine(day, start, self.zone), datetime.combine(day, end, self.zone)
        fields = {"date:Date:start": begins.isoformat(), "date:Date:end": ends.isoformat(), "date:Date:is_datetime": 1}
        return fields, (begins, ends), _when(day, start, end, None)

    def _on(self, member_id: int, day: date) -> list[tuple[str, datetime, datetime]]:
        return [f for f in self.my_leave(member_id, day) if f[1].date() <= day < (f[2] - timedelta(microseconds=1)).date() + timedelta(days=1)]

    def _shown(self, leave: tuple[str, datetime, datetime]) -> str:
        _, begins, ends = leave
        whole = begins.time() == time(0) and ends.time() == time(0)
        last = (ends - timedelta(days=1)).date() if whole else None
        return _when(begins.date(), None if whole else begins.time(), None if whole else ends.time(),
                     last if last and last != begins.date() else None)

    def propose(self, member_id: int, turn: int, action: str, day, start=None, end=None, last=None, new_day=None) -> str:
        """action: add, cancel, or change (`day` is the leave's day now; `new_day`, or the same day, with the new
        times or last day)."""
        if self.link.status(member_id) != "linked":
            return "❌ 還沒連結 Notion，請先說「連結 Notion」"
        try:
            day, start, end, last, new_day = parse_date(day), parse_time(start), parse_time(end), parse_date(last), parse_date(new_day)
        except ValueError as error:
            return f"❌ {error}"
        if day is None:
            return "❌ 請告訴我哪一天"
        day_text = _when(day, None, None, None).replace(" 整天", "")
        if action in ("cancel", "change"):
            found = self._on(member_id, day)
            if not found:
                return f"❌ 公司行事曆上 {day_text} 沒有你的休假"
        if action == "cancel":
            text = f"要取消 {day_text} 的休假（共 {len(found)} 筆，會移到 Notion 的垃圾桶，可以還原）嗎？回「好」我就取消。"
            with self.lock:
                self.pending[member_id] = Proposal("cancel", text, "", turn, self.clock(), page_ids=[f[0] for f in found])
            return "📝 " + text
        if action == "change" and len(found) > 1:
            return (f"❌ {day_text} 有 {len(found)} 筆休假（{'、'.join(self._shown(f) for f in found)}），"
                    "目前只能改只有一筆的日子；可以先取消再重新請")
        dates = self._dates(new_day or day, start, end, last)
        if isinstance(dates, str):
            return dates
        fields, expected, when_text = dates
        label = f"休假 {when_text}"
        if action == "change":
            text = f"要把公司行事曆上的休假 {self._shown(found[0])} 改成 {when_text} 嗎？回「好」我就改。"
            with self.lock:
                self.pending[member_id] = Proposal("change", text, label, turn, self.clock(), properties=fields, expected=expected,
                                                   page_ids=[found[0][0]])
            return "📝 " + text
        properties = {"Event": TITLE, "類型": KIND, "person": [f"user://{self.link.user_id(member_id)}"],
                      **{k: v for k, v in fields.items() if v is not None}}
        text = f"要在公司行事曆加上：{label}（人員：你）嗎？回「好」我就寫進去。"
        with self.lock:
            self.pending[member_id] = Proposal("add", text, label, turn, self.clock(), properties=properties, expected=expected)
        return "📝 " + text

    def confirm(self, member_id: int, turn: int) -> str:
        with self.lock:
            found = self.pending.get(member_id)
            if found is None or self.clock() - found.made_at > KEEP:
                self.pending.pop(member_id, None)
                return "❌ 沒有等待確認的休假（或已超過 10 分鐘），請再說一次要請哪天"
            if found.turn == turn:
                return "❌ 要等你看過預覽、在下一則訊息說「好」才會寫入"
            del self.pending[member_id]
        try:
            if found.action == "cancel":
                self.link.tool(member_id, "notion-delete-pages", {"page_ids": found.page_ids, "user_confirmed": True})
                self.cancelled.setdefault(member_id, set()).update(found.page_ids)
                for page in found.page_ids:
                    self.written.get(member_id, {}).pop(page, None)
                return "✅ 已取消那天的休假（在 Notion 的垃圾桶，可以還原）"
            if found.action == "change":
                page_id = found.page_ids[0]
                self.link.tool(member_id, "notion-update-page", {"page_id": page_id, "command": "update_properties",
                                                                 "properties": found.properties, "allow_async": False})
                self.written.setdefault(member_id, {})[page_id] = self._span_of(found.properties)
                return f"✅ 已改成：{found.label}{self._check(member_id, page_id, found.expected)}"
            page = {"properties": found.properties}
            if self.template:
                page["template_id"] = self.template
            made = self.link.tool(member_id, "notion-create-pages", {"parent": {"type": "data_source_id", "data_source_id": self.data_source},
                                                                     "pages": [page], "allow_async": False})
        except NotionAuthError:
            return "❌ Notion 的連結失效了，請說「連結 Notion」重新連結後再試"
        except NotionMCPError as error:
            log.warning("leave not written (%s)", error)
            return "❌ Notion 沒有接受這筆休假，什麼都沒寫入，請稍後再試"
        pages = made.get("pages") or []
        if not pages:
            return "⚠️ Notion 回覆的內容看不出有沒有寫入，請到公司行事曆確認一下"
        page_id = pages[0].get("id", "")
        if page_id:
            self.written.setdefault(member_id, {})[page_id] = self._span_of(found.properties)
        note = self._check(member_id, page_id, found.expected)
        return f"✅ 已寫進公司行事曆：{found.label}{note}"

    def _span_of(self, properties: dict) -> tuple[datetime, datetime]:
        found = leave_rules._span(properties["date:Date:start"], properties.get("date:Date:end"), self.zone)
        return found

    def _check(self, member_id: int, page_id: str, expected) -> str:
        """Read the new page back and compare its time with what was meant."""
        if expected is None or not page_id:
            return ""
        try:
            fetched = self.link.tool(member_id, "notion-fetch", {"id": page_id})
        except NotionMCPError:
            return "（寫入後讀不回來確認時間，請看一下公司行事曆）"
        text = fetched if isinstance(fetched, str) else str(fetched)
        values = dict(re.findall(r'"date:Date:(start|end)"\s*:\s*"([^"]+)"', text))
        try:
            got = (datetime.fromisoformat(values["start"]), datetime.fromisoformat(values["end"]))
        except (KeyError, ValueError):
            return "（讀不到寫入後的時間，請看一下公司行事曆確認）"
        if got != expected:
            shown = f"{got[0].astimezone(self.zone).strftime('%m/%d %H:%M')}–{got[1].astimezone(self.zone).strftime('%H:%M')}"
            return f"\n⚠️ 但讀回來的時間是 {shown}，跟你要的不一樣，請到公司行事曆修正"
        return ""
