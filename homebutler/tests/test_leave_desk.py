import json
import unittest
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from homebutler.domain.leave_desk import LeaveDesk
from homebutler.integrations.notion_mcp import NotionMCPError

ZONE = ZoneInfo("Asia/Taipei")
NOW = datetime(2026, 12, 3, 9, 0, tzinfo=ZONE).astimezone(timezone.utc)
FILTER = "Status:Incoming,person:CZ,名稱分析:!休假事件"


class Link:
    def __init__(self):
        self.calls, self.linked, self.readback = [], True, None

    def status(self, member_id):
        return "linked" if self.linked else "unlinked"

    def user_id(self, member_id):
        return "user-cz"

    def tool(self, member_id, name, arguments):
        self.calls.append((name, arguments))
        if name == "notion-create-pages":
            return {"pages": [{"id": "new-page", "url": "https://www.notion.so/x"}]}
        if name == "notion-fetch":
            props = self.readback or {}
            return {"text": json.dumps(props)}
        if name == "notion-delete-pages":
            return {}
        raise AssertionError(name)


def leave_item(page, start, end=None, person="CZ"):
    return {"_page_id": page, "Event": "休假", "Date": {"start": start, "end": end}, "person": person, "名稱分析": "休假事件",
            "Status": "Incoming", "_url": ""}


class DeskTests(unittest.TestCase):
    def setUp(self):
        self.now = NOW
        self.link, self.read = Link(), {}
        self.desk = LeaveDesk(self.link, "source-1", "template-1", ZONE, self.read, clock=lambda: self.now)

    def test_a_whole_day_is_previewed_then_written_only_in_a_later_message(self):
        preview = self.desk.propose(1, turn=10, action="add", day="2026-12-09")
        self.assertEqual(preview, "📝 要在公司行事曆加上：休假 12/9（三） 整天（人員：你）嗎？回「好」我就寫進去。")
        self.assertEqual(self.link.calls, [])                                   # nothing written yet
        self.assertTrue(self.desk.confirm(1, turn=10).startswith("❌ 要等你看過預覽"))
        self.assertEqual(self.desk.confirm(1, turn=11), "✅ 已寫進公司行事曆：休假 12/9（三） 整天")
        name, arguments = self.link.calls[0]
        self.assertEqual(name, "notion-create-pages")
        self.assertEqual(arguments["parent"], {"type": "data_source_id", "data_source_id": "source-1"})
        page = arguments["pages"][0]
        self.assertEqual(page["template_id"], "template-1")
        self.assertEqual(page["properties"], {"Event": "休假", "類型": "個人休假", "person": ["user://user-cz"],
                                              "date:Date:start": "2026-12-09", "date:Date:is_datetime": 0})
        self.assertTrue(self.desk.confirm(1, turn=12).startswith("❌ 沒有等待確認的休假"))   # written once

    def test_half_a_day_is_written_in_taipei_time_and_read_back(self):
        self.desk.propose(1, 10, "add", "2026-12-09", "14:30", "18:00")
        self.link.readback = {"date:Date:start": "2026-12-09T06:30:00.000Z", "date:Date:end": "2026-12-09T10:00:00.000Z"}
        self.assertEqual(self.desk.confirm(1, 11), "✅ 已寫進公司行事曆：休假 12/9（三） 14:30–18:00")
        properties = self.link.calls[0][1]["pages"][0]["properties"]
        self.assertEqual((properties["date:Date:start"], properties["date:Date:end"], properties["date:Date:is_datetime"]),
                         ("2026-12-09T14:30:00+08:00", "2026-12-09T18:00:00+08:00", 1))

    def test_a_time_that_comes_back_wrong_is_said(self):
        self.desk.propose(1, 10, "add", "2026-12-09", "14:30", "18:00")
        self.link.readback = {"date:Date:start": "2026-12-09T14:30:00.000Z", "date:Date:end": "2026-12-09T18:00:00.000Z"}
        self.assertIn("⚠️ 但讀回來的時間是 12/09 22:30–02:00", self.desk.confirm(1, 11))

    def test_several_days_and_what_is_refused(self):
        self.assertIn("12/24（四）～12/26（六） 整天", self.desk.propose(1, 10, "add", "2026-12-24", last="2026-12-26"))
        self.assertTrue(self.desk.propose(1, 10, "add", "2026-12-09", "14:00").startswith("❌ 半天"))
        self.assertTrue(self.desk.propose(1, 10, "add", "2026-12-09", "18:00", "14:00").startswith("❌ 有時間"))
        self.link.linked = False
        self.assertTrue(self.desk.propose(1, 10, "add", "2026-12-09").startswith("❌ 還沒連結 Notion"))

    def test_a_preview_lasts_ten_minutes(self):
        self.desk.propose(1, 10, "add", "2026-12-09")
        self.now += timedelta(minutes=11)
        self.assertTrue(self.desk.confirm(1, 11).startswith("❌ 沒有等待確認"))

    def test_cancelling_moves_my_leave_on_that_day_to_the_trash(self):
        self.read[1] = ([leave_item("p1", "2026-12-09"), leave_item("p2", "2026-12-09", person="別人"),
                         leave_item("p3", "2026-12-10")], FILTER)
        self.assertTrue(self.desk.propose(1, 10, "cancel", "2026-12-09").startswith("📝 要取消 12/9（三） 的休假（共 1 筆"))
        self.assertEqual(self.desk.confirm(1, 11), "✅ 已取消那天的休假（在 Notion 的垃圾桶，可以還原）")
        self.assertEqual(self.link.calls, [("notion-delete-pages", {"page_ids": ["p1"], "user_confirmed": True})])
        self.assertTrue(self.desk.propose(1, 12, "cancel", "2026-12-11").startswith("❌"))

    def test_listing_my_leave(self):
        self.read[1] = ([leave_item("p1", "2026-12-09T14:30:00.000+08:00", "2026-12-09T18:00:00.000+08:00"),
                         leave_item("p2", "2026-12-24", "2026-12-26")], FILTER)
        self.assertEqual(self.desk.listing(1, NOW.astimezone(ZONE).date()),
                         "你接下來的休假：\n・12/9（三） 14:30–18:00\n・12/24（四）～12/26（六） 整天")

    def test_notion_refusing_writes_nothing_and_says_so(self):
        def refuse(member_id, name, arguments):
            raise NotionMCPError("validation_error")
        self.link.tool = refuse
        self.desk.propose(1, 10, "add", "2026-12-09")
        self.assertTrue(self.desk.confirm(1, 11).startswith("❌ Notion 沒有接受"))

    def test_what_was_just_written_can_be_cancelled_before_notion_is_read_again(self):
        self.read[1] = ([], FILTER)
        self.desk.propose(1, 10, "add", "2026-12-04", "10:00", "12:00")
        self.link.readback = {"date:Date:start": "2026-12-04T02:00:00.000Z", "date:Date:end": "2026-12-04T04:00:00.000Z"}
        self.desk.confirm(1, 11)
        self.assertIn("12/4（五） 10:00–12:00", self.desk.listing(1, NOW.astimezone(ZONE).date()))
        self.assertTrue(self.desk.propose(1, 12, "cancel", "2026-12-04").startswith("📝 要取消"))
        self.desk.confirm(1, 13)
        self.assertEqual(self.link.calls[-1], ("notion-delete-pages", {"page_ids": ["new-page"], "user_confirmed": True}))
        self.read[1] = ([leave_item("new-page", "2026-12-04T10:00:00.000+08:00", "2026-12-04T12:00:00.000+08:00")], FILTER)
        self.assertIn("沒有你接下來的休假", self.desk.listing(1, NOW.astimezone(ZONE).date()))   # the old read still had it
        self.desk.after_read(1, [])
        self.assertEqual(self.desk.cancelled[1], set())

    def test_a_read_shows_whether_the_company_counts_it_as_leave(self):
        told = []
        self.desk.say = lambda member_id, text: told.append(text)
        self.desk.propose(1, 10, "add", "2026-12-04")
        self.desk.confirm(1, 11)
        self.desk.after_read(1, [])                                         # not in the read yet: nothing to say
        self.assertEqual(told, [])
        self.desk.after_read(1, [{**leave_item("new-page", "2026-12-04"), "名稱分析": ""}])
        self.assertEqual(len(told), 1)
        self.desk.after_read(1, [{**leave_item("new-page", "2026-12-04"), "名稱分析": ""}])
        self.assertEqual(len(told), 1)                                      # once

    def test_changing_a_leave_keeps_the_same_page(self):
        self.read[1] = ([leave_item("p1", "2026-12-09")], FILTER)
        preview = self.desk.propose(1, 10, "change", "2026-12-09", "14:00", "18:00", new_day="2026-12-10")
        self.assertEqual(preview, "📝 要把公司行事曆上的休假 12/9（三） 整天 改成 12/10（四） 14:00–18:00 嗎？回「好」我就改。")
        self.link.readback = {"date:Date:start": "2026-12-10T06:00:00.000Z", "date:Date:end": "2026-12-10T10:00:00.000Z"}
        self.link.tool = self._record_update(self.link.tool)
        self.assertEqual(self.desk.confirm(1, 11), "✅ 已改成：休假 12/10（四） 14:00–18:00")
        name, arguments = self.updates[0]
        self.assertEqual((arguments["page_id"], arguments["command"]), ("p1", "update_properties"))
        self.assertEqual(arguments["properties"], {"date:Date:start": "2026-12-10T14:00:00+08:00",
                                                   "date:Date:end": "2026-12-10T18:00:00+08:00", "date:Date:is_datetime": 1})
        self.assertIn("12/10（四） 14:00–18:00", self.desk.listing(1, NOW.astimezone(ZONE).date()))   # before Notion is read again
        self.desk.after_read(1, [leave_item("p1", "2026-12-09")])                  # an older read: still the new time
        self.assertIn("12/10（四） 14:00–18:00", self.desk.listing(1, NOW.astimezone(ZONE).date()))

    def test_changing_to_a_whole_day_clears_the_end_and_a_busy_day_is_refused(self):
        self.read[1] = ([leave_item("p1", "2026-12-09T09:00:00.000+08:00", "2026-12-09T12:00:00.000+08:00")], FILTER)
        self.desk.propose(1, 10, "change", "2026-12-09")
        self.link.tool = self._record_update(self.link.tool)
        self.desk.confirm(1, 11)
        self.assertEqual(self.updates[0][1]["properties"], {"date:Date:start": "2026-12-09", "date:Date:end": None,
                                                            "date:Date:is_datetime": 0})
        self.read[1] = ([leave_item("p2", "2026-12-11"), leave_item("p3", "2026-12-11T14:00:00.000+08:00", "2026-12-11T18:00:00.000+08:00")], FILTER)
        self.assertTrue(self.desk.propose(1, 12, "change", "2026-12-11", new_day="2026-12-12").startswith("❌ 12/11（五） 有 2 筆休假"))

    def _record_update(self, tool):
        self.updates = []

        def recorded(member_id, name, arguments):
            if name == "notion-update-page":
                self.updates.append((name, arguments))
                return {"page_id": arguments["page_id"]}
            return tool(member_id, name, arguments)
        return recorded

