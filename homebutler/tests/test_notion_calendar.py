import unittest
from datetime import date, datetime, timezone
from zoneinfo import ZoneInfo

from homebutler.domain import households
from homebutler.domain.notion_calendar import KEY, NAME, NotionCalendar, body, event_id
from homebutler.jobs import todos as todo_jobs
from homebutler.integrations.google_calendar import GoogleError
from homebutler.integrations.notion import Notion
from homebutler.store.models import Member
from homebutler.tests.helpers import StoreTest

ZONE = ZoneInfo("Asia/Taipei")
NOW = datetime(2026, 12, 2, 9, 0, tzinfo=ZONE).astimezone(timezone.utc)
PAGE = "1a2b3c4d-0000-4000-8000-00000000000a"


def item(title, start, end=None, page=PAGE):
    return {"page_id": page, "title": title, "start": start, "end": end, "url": f"https://www.notion.so/{page.replace('-', '')}"}


class FakeCal:
    def __init__(self):
        self.items, self.gone, self.made = {}, set(), []

    def create_calendar(self, name, zone):
        self.made.append(name)
        return "notion-cal"

    def events(self, calendar_id, start, end):
        return [dict(e) for e in self.items.values()]

    def insert(self, calendar_id, made):
        if made["id"] in self.gone:
            raise GoogleError("duplicate", 409)
        self.items[made["id"]] = dict(made)
        return made

    def patch(self, calendar_id, event_id, change):
        event = self.items.setdefault(event_id, {"id": event_id})
        for key, value in change.items():
            event[key] = {k: v for k, v in value.items() if v is not None} if isinstance(value, dict) else value
        self.gone.discard(event_id)
        return event

    def delete(self, calendar_id, event_id):
        self.items.pop(event_id, None)
        self.gone.add(event_id)


class FakeAccounts:
    def __init__(self, cal, member_id):
        self.cal, self.member_id, self.data = cal, member_id, {}

    def linked(self):
        return [(self.member_id, "todo-cal")]

    def own_calendar(self, member_id, key, name):
        if key not in self.data:
            self.data[key] = self.cal.create_calendar(name, "Asia/Taipei")
        return self.data[key]

    def forget_calendar(self, member_id, key):
        self.data.pop(key, None)

    def calendar(self, member_id):
        return self.cal


class FakeNotion:
    """Gives Notion pages for the entries the tests describe (all of them match the member's filter)."""
    def __init__(self):
        self.entries, self.asked = [], []

    def items_for(self, entry):
        return {"Event": entry["title"], "Date": {"start": entry["start"], "end": entry["end"]}, "_page_id": entry["page_id"],
                "_url": entry["url"], "person": "CZ", "Status": "Incoming"}

    def items(self, database, since):
        self.asked.append((database, since))
        if self.entries is None or database != "db1":
            return None
        return [self.items_for(e) for e in self.entries]


class CopyTests(StoreTest):
    def setUp(self):
        super().setUp()
        with self.store.transaction() as s:
            home = households.ensure(s, "A")
            me = Member(household_id=home.id, name="爸", line_user_id="U1", active=True, notion_database_id="db1",
                        notion_filter="Status:Incoming,person:CZ,名稱分析:!休假事件")
            s.add_all([me, Member(household_id=home.id, name="媽", active=True, notion_database_id="db2")])
            s.flush()
            self.me = me.id
        self.cal, self.notion = FakeCal(), FakeNotion()
        self.accounts = FakeAccounts(self.cal, self.me)
        self.calendar = NotionCalendar(self.accounts, ZONE, "Asia/Taipei", clock=lambda: NOW)

    def sync_once(self):
        """One run of the Notion job: returns what the copy did."""
        done = {}
        update = self.calendar.update
        self.calendar.update = lambda member_id, entries: done.update(update(member_id, entries)) or {}
        todo_jobs.notion_sync(self.store, self.notion, ZONE, NOW.astimezone(ZONE), calendar=self.calendar)
        self.calendar.update = update
        return done

    def test_spans_are_kept_and_the_page_is_linked(self):
        leave = body(item("休假", "2026-12-24", "2026-12-26"), "Asia/Taipei")
        self.assertEqual((leave["start"], leave["end"]), ({"date": "2026-12-24"}, {"date": "2026-12-27"}))
        meeting = body(item("會議", "2026-12-09T14:00:00.000+08:00", "2026-12-09T16:00:00.000+08:00"), "Asia/Taipei")
        self.assertEqual(meeting["end"]["dateTime"], "2026-12-09T16:00:00+08:00")
        short = body(item("電話", "2026-12-09T14:00:00.000+08:00"), "Asia/Taipei")
        self.assertEqual(short["end"]["dateTime"], "2026-12-09T14:30:00+08:00")
        self.assertEqual((meeting["id"], meeting["description"]), (event_id(PAGE), "https://www.notion.so/" + PAGE.replace("-", "")))
        self.assertEqual(event_id(PAGE), "1a2b3c4d000040008000" + "00000000000a")

    def test_the_copy_follows_notion(self):
        self.notion.entries = [item("休假", "2026-12-24", "2026-12-26")]
        self.assertEqual(self.sync_once(), {"added": 1})
        self.assertEqual(self.cal.made, [NAME])
        self.assertEqual(self.notion.asked[:2], [("db1", date(2026, 11, 2)), ("db2", date(2026, 11, 2))])   # one read each
        self.assertEqual(self.sync_once(), {})                       # nothing to do
        self.notion.entries = [item("休假（延長）", "2026-12-24", "2026-12-27")]
        self.assertEqual(self.sync_once(), {"changed": 1})
        self.assertEqual(self.cal.items[event_id(PAGE)]["summary"], "休假（延長）")
        self.cal.items[event_id(PAGE)]["summary"] = "在 Google 改的"     # changed in Google: put back
        self.assertEqual(self.sync_once(), {"changed": 1})
        self.notion.entries = []
        self.assertEqual(self.sync_once(), {"removed": 1})
        self.notion.entries = [item("休假", "2026-12-24")]              # back again after being removed
        self.assertEqual(self.sync_once(), {"added": 1})
        self.assertEqual(self.cal.items[event_id(PAGE)]["status"], "confirmed")

    def test_switching_between_all_day_and_timed(self):
        self.notion.entries = [item("拜訪", "2026-12-09")]
        self.sync_once()
        self.notion.entries = [item("拜訪", "2026-12-09T10:00:00.000+08:00", "2026-12-09T11:00:00.000+08:00")]
        self.sync_once()
        start = self.cal.items[event_id(PAGE)]["start"]
        self.assertNotIn("date", start)
        self.assertEqual(start["dateTime"], "2026-12-09T10:00:00+08:00")

    def test_notion_not_answering_leaves_the_copy_alone(self):
        self.notion.entries = [item("會議", "2026-12-09")]
        self.sync_once()
        self.notion.entries = None
        self.assertEqual(self.sync_once(), {})
        self.assertEqual(len(self.cal.items), 1)

    def test_a_calendar_deleted_in_google_is_made_again(self):
        class Gone(FakeCal):
            def events(self, *a):
                raise GoogleError("not found", 404)
        self.accounts.cal = Gone()
        self.notion.entries = [item("會議", "2026-12-09")]
        self.sync_once()
        self.assertNotIn(KEY, self.accounts.data)


class FakeHttp:
    def __init__(self, pages):
        self.pages = pages

    def post(self, url, headers, json):
        class Reply:
            status_code = 200

            def __init__(self, pages):
                self.data = {"results": pages, "has_more": False}

            def json(self):
                return self.data
        return Reply(self.pages)


def page(title, start, end=None, person="CZ", kind="會議", status="Incoming", page_id=PAGE):
    return {"id": page_id, "url": "https://www.notion.so/x",
            "properties": {"Event": {"type": "title", "title": [{"text": {"content": title}}]},
                           "Date": {"type": "date", "date": {"start": start, "end": end}},
                           "person": {"type": "people", "people": [{"name": person}]},
                           "名稱分析": {"type": "select", "select": {"name": kind}},
                           "Status": {"type": "status", "status": {"name": status}}}}


class NotionItemsTests(unittest.TestCase):
    def test_the_copy_keeps_my_leave_but_the_to_dos_do_not(self):
        pages = [page("請假", "2026-12-24", "2026-12-26", kind="休假事件"), page("週會", "2026-12-09", page_id="p2"),
                 page("同事的會", "2026-12-09", person="別人", page_id="p3"), page("做完的", "2026-12-09", status="Done", page_id="p4"),
                 page("上個月", "2026-10-01", page_id="p5")]
        notion = Notion("token", FakeHttp(pages))
        filters = "Status:Incoming,person:CZ,名稱分析:!休假事件"
        copied = notion.calendar_items("db", filters, date(2026, 11, 2))
        self.assertEqual([c["title"] for c in copied], ["請假", "週會"])
        self.assertEqual((copied[0]["start"], copied[0]["end"]), ("2026-12-24", "2026-12-26"))
        self.assertEqual([e.title for e in notion.upcoming("db", filters, date(2026, 12, 2))], ["週會"])
