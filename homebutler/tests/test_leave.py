"""The evening check: private plans in working hours with no leave in the company calendar."""
from datetime import date, datetime, time, timezone
from types import SimpleNamespace
from zoneinfo import ZoneInfo

from homebutler.domain.todos import leave
from homebutler.domain.todos import service
from homebutler.jobs.daily import DailySummary
from homebutler.store.models import Member, Todo
from homebutler.tests.test_todos import D, TodoTestBase

ZONE = ZoneInfo("Asia/Taipei")
TODAY = D("2026-12-07")                                  # a Monday
FILTER = "Status:Incoming,person:CZ,名稱分析:!休假事件"


def item(title, start, end=None, person="CZ", kind="", analysis=""):
    return {"Event": title, "Date": {"start": start, "end": end}, "person": person, "類型": kind, "名稱分析": analysis,
            "Status": "Incoming", "_page_id": title, "_url": ""}


def todo(id, title, day, at=None, end_at=None, end_day=None, ok=False, source="local"):
    return SimpleNamespace(id=id, title=title, due_date=day, due_time=at, end_time=end_at, end_date=end_day, leave_ok=ok, source=source)


class GapTests(TodoTestBase):
    def check(self, todos, items):
        company, holidays = leave.company_days(items, FILTER, ZONE)
        return [(g.todo_id, g.day) for g in leave.gaps(todos, company, holidays, TODAY, ZONE)]

    def test_only_plans_in_working_hours_without_leave(self):
        plans = [todo(1, "看牙醫", D("2026-12-09"), time(14), time(15)),         # Wednesday afternoon
                 todo(2, "晚餐", D("2026-12-09"), time(19)),                      # after work
                 todo(3, "爬山", D("2026-12-12"), time(9)),                       # Saturday
                 todo(4, "繳費", D("2026-12-09")),                                # a task without a time
                 todo(5, "旅行", D("2026-12-10"), end_day=D("2026-12-11")),       # several days, no time
                 todo(6, "已說不用", D("2026-12-09"), time(10), ok=True),
                 todo(7, "Notion 的", D("2026-12-09"), time(10), source="notion"),
                 todo(8, "下下週", D("2026-12-21"), time(10))]
        self.assertEqual(self.check(plans, []), [(1, D("2026-12-09")), (5, D("2026-12-10"))])

    def test_my_leave_covers_it_and_someone_elses_does_not(self):
        plan = [todo(1, "看牙醫", D("2026-12-09"), time(14), time(15))]
        afternoon = item("休假", "2026-12-09T13:30:00.000+08:00", "2026-12-09T18:00:00.000+08:00", analysis="休假事件")
        self.assertEqual(self.check(plan, [afternoon]), [])
        self.assertEqual(self.check(plan, [{**afternoon, "person": "別人"}]), [(1, D("2026-12-09"))])
        whole_day = item("休假", "2026-12-09", analysis="休假事件")
        self.assertEqual(self.check(plan, [whole_day]), [])
        morning = item("休假", "2026-12-09T09:00:00.000+08:00", "2026-12-09T14:30:00.000+08:00", analysis="休假事件")
        self.assertEqual(self.check(plan, [morning]), [(1, D("2026-12-09"))])          # only part of it

    def test_public_holidays_are_not_working_days(self):
        plan = [todo(1, "出遊", D("2026-12-25"), time(10))]
        self.assertEqual(self.check(plan, [item("行憲紀念日", "2026-12-25", person="", kind="國定假日")]), [])

    def test_a_trip_over_several_days_is_covered_only_by_leave_on_every_working_day(self):
        plan = [todo(1, "旅行", D("2026-12-09"), end_day=D("2026-12-11"))]
        two_days = item("休假", "2026-12-09", "2026-12-10", analysis="休假事件")
        self.assertEqual(self.check(plan, [two_days]), [(1, D("2026-12-11"))])

    def test_saying_it_needs_no_leave(self):
        with self.store.transaction() as s:
            dad = self.m(s, "爸")
            made = service.add(s, dad, title="看牙醫", due_date="2026-12-09", due_time="14:00").todo
            self.assertTrue(service.leave_not_needed(s, dad, title="看牙醫").ok)
            self.assertTrue(made.leave_ok)


class EveningTests(TodoTestBase):
    def test_the_summary_ends_with_the_plans_word_for_word(self):
        with self.store.transaction() as s:
            dad = self.m(s, "爸")
            service.add(s, dad, title="看牙醫", due_date="2026-12-09", due_time="14:00", end_time="15:00")
            dad_id = dad.id

        class Claude:
            def notify(self, summary, now, style):
                return "明天天氣晴。"

        class Line:
            def __init__(self):
                self.pushed = []

            def push(self, to, text):
                self.pushed.append((to, text))
        services = SimpleNamespace(store=self.store, zone=ZONE, weather=None,
                                   clock=lambda: datetime(2026, 12, 7, 21, 5, tzinfo=ZONE).astimezone(timezone.utc))
        line = Line()
        summary = DailySummary(services, Claude(), line, 21, {dad_id: ([], FILTER)})
        summary.send(services.clock())
        self.assertTrue(dict(line.pushed)["U1"].startswith("📅 這些私人行程在上班時間"))   # nothing else tonight: only this
        with self.store.transaction() as s:
            service.add(s, s.get(Member, dad_id), title="倒垃圾", due_date="2026-12-08")
        line.pushed.clear()
        summary.send(services.clock())
        text = dict(line.pushed)["U1"]
        self.assertTrue(text.startswith("明天天氣晴。\n\n📅 這些私人行程在上班時間"))
        self.assertIn("・12/9（三） 14:00–15:00 看牙醫", text)
        self.assertNotIn("📅 這些", dict(line.pushed).get("U2", ""))                 # 媽 has no Notion read
