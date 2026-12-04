"""To-dos with an end: a time span the same day, or several days."""
from datetime import date, datetime, time
from types import SimpleNamespace

from homebutler.domain.todos import reminders, service
from homebutler.integrations.notion import to_event
from homebutler.store.models import Todo
from homebutler.tests.test_todos import TPE, D, TodoTestBase


def span(day=None, at=None, end_day=None, end_at=None):
    return service.show_span(SimpleNamespace(due_date=day, due_time=at, end_date=end_day, end_time=end_at))


class EndRuleTests(TodoTestBase):
    def test_what_fits_and_how_it_is_kept(self):
        check = service.check_end
        self.assertEqual(check(D("2026-12-09"), time(14), None, time(16)), (None, time(16)))
        self.assertEqual(check(D("2026-12-09"), time(14), D("2026-12-09"), time(16)), (None, time(16)))   # same day: no date
        self.assertEqual(check(D("2026-12-09"), time(22), D("2026-12-10"), time(6)), (D("2026-12-10"), time(6)))
        self.assertEqual(check(D("2026-12-24"), None, D("2026-12-26"), None), (D("2026-12-26"), None))
        for wrong in ((D("2026-12-09"), time(14), None, time(13)), (D("2026-12-09"), None, None, time(16)),
                      (D("2026-12-09"), time(14), D("2026-12-10"), None), (D("2026-12-09"), None, D("2026-12-09"), None),
                      (None, None, D("2026-12-10"), None)):
            with self.assertRaises(ValueError):
                check(*wrong)

    def test_how_it_reads(self):
        self.assertEqual(span(D("2026-12-09"), time(14)), "14:00")
        self.assertEqual(span(D("2026-12-09"), time(14), None, time(16)), "14:00–16:00")
        self.assertEqual(span(D("2026-12-09"), time(22), D("2026-12-10"), time(6)), "22:00 → 12/10 06:00")
        self.assertEqual(span(D("2026-12-24"), None, D("2026-12-26")), "→ 12/26")
        self.assertEqual(span(D("2026-12-24")), "")

    def test_adding_listing_and_a_bad_end(self):
        with self.store.transaction() as s:
            outcome = service.add(s, self.m(s, "爸"), title="會議", due_date="2026-12-09", due_time="14:00", end_time="16:00")
            self.assertIn("14:00–16:00", outcome.message)
            self.assertIn("會議（2026-12-09（三） 14:00–16:00）", service.listing([outcome.todo]))
            bad = service.add(s, self.m(s, "爸"), title="怪", due_date="2026-12-09", due_time="14:00", end_time="13:00")
            self.assertEqual(bad.message, "❌ 結束要在開始之後")

    def test_moving_the_start_takes_the_end_along(self):
        with self.store.transaction() as s:
            dad = self.m(s, "爸")
            meeting = service.add(s, dad, title="會議", due_date="2026-12-09", due_time="14:00", end_time="16:00").todo
            trip = service.add(s, dad, title="出差", due_date="2026-12-24", end_date="2026-12-26").todo
            service.modify(s, dad, {"due_date": "2026-12-10", "due_time": "23:00"}, todo_id=meeting.id)
            self.assertEqual((meeting.end_date, meeting.end_time), (D("2026-12-11"), time(1)))     # two hours, past midnight
            service.modify(s, dad, {"due_date": "2026-12-25"}, todo_id=trip.id)
            self.assertEqual(trip.end_date, D("2026-12-27"))
            service.modify(s, dad, {"end_time": "02:00", "end_date": "2026-12-11"}, todo_id=meeting.id)
            self.assertEqual((meeting.end_date, meeting.end_time), (D("2026-12-11"), time(2)))
            service.modify(s, dad, {"no_end": True}, todo_id=meeting.id)
            self.assertEqual((meeting.end_date, meeting.end_time), (None, None))
            service.modify(s, dad, {"end_time": "23:30"}, todo_id=meeting.id)
            self.assertEqual((meeting.end_date, meeting.end_time), (None, time(23, 30)))
            service.modify(s, dad, {"due_time": ""}, todo_id=meeting.id)                       # no start time: no end time
            self.assertEqual((meeting.end_date, meeting.end_time), (None, None))

    def test_late_reminders_wait_for_the_end(self):
        with self.store.transaction() as s:
            service.add(s, self.m(s, "爸"), title="會議", due_date="2026-12-09", due_time="14:00", end_time="16:00")

        def stages(now):
            with self.store.transaction() as s:
                return [(d.stage, d.text) for d in reminders.due(s, datetime.fromisoformat(now).replace(tzinfo=TPE), TPE)]
        self.assertEqual(stages("2026-12-09T13:50"), [("before", "⏰ 提醒：會議（14:00–16:00）")])
        self.assertEqual(stages("2026-12-09T14:30"), [])                                   # still in the meeting
        self.assertEqual(stages("2026-12-09T16:15"), [("late", "⚠️ 未完成：會議（原訂 14:00–16:00）")])

    def test_notion_brings_the_end(self):
        def event(start, end):
            return to_event({"Event": "x", "_page_id": "p", "Date": {"start": start, "end": end}})
        self.assertEqual(event("2026-12-09T14:00:00.000+08:00", "2026-12-09T16:00:00.000+08:00").values[3:], (None, time(16)))
        self.assertEqual(event("2026-12-24", "2026-12-26").values[3:], (D("2026-12-26"), None))
        self.assertEqual(event("2026-12-09T14:00:00.000+08:00", "2026-12-09T13:00:00.000+08:00").values[3:], (None, None))
        with self.store.transaction() as s:
            from homebutler.domain.todos import notion
            notion.apply(s, self.m(s, "爸"), [event("2026-12-24", "2026-12-26")])
            todo = s.query(Todo).filter_by(external_id="p").one()
            self.assertEqual((todo.due_date, todo.end_date), (D("2026-12-24"), D("2026-12-26")))


class RecurringEndTests(TodoTestBase):
    def made(self, s, title):
        return s.query(Todo).filter_by(title=title, status="open").one()

    def test_each_to_do_gets_the_span_and_the_summary_shows_it(self):
        from homebutler.domain.todos import templates
        with self.store.transaction() as s:
            dad = self.m(s, "爸")
            outcome = templates.add(s, dad, D("2026-12-07"), title="週會", rule="weekly", weekdays=[1], due_time="09:00", end_time="10:00")
            self.assertIn("每週一 09:00–10:00", outcome.message)
            todo = self.made(s, "週會")
            self.assertEqual((todo.due_date, todo.due_time, todo.end_date, todo.end_time), (D("2026-12-07"), time(9), None, time(10)))
            templates.add(s, dad, D("2026-12-07"), title="夜班", rule="每天", due_time="22:00", end_time="06:00")
            night = self.made(s, "夜班")
            self.assertEqual((night.end_date, night.end_time), (D("2026-12-08"), time(6)))
            self.assertIn("22:00–06:00（隔天）", templates.listing(templates.active(s, dad)))
            bad = templates.add(s, dad, D("2026-12-07"), title="怪", rule="每天", end_time="10:00")
            self.assertEqual(bad.message, "❌ 要先有時間才能設結束時間")

    def test_moving_the_time_keeps_the_length_and_the_end_can_be_removed(self):
        from homebutler.domain.todos import templates
        with self.store.transaction() as s:
            dad = self.m(s, "爸")
            templates.add(s, dad, D("2026-12-07"), title="週會", rule="weekly", weekdays=[1], due_time="09:00", end_time="10:30")
            templates.modify(s, dad, D("2026-12-07"), {"due_time": "14:00"}, title="週會")
            rule = templates.active(s, dad)[0]
            self.assertEqual((rule.due_time, rule.end_time), (time(14), time(15, 30)))
            templates.modify(s, dad, D("2026-12-07"), {"no_end": True}, title="週會")
            self.assertIsNone(templates.active(s, dad)[0].end_time)


class ReopenTests(TodoTestBase):
    def test_a_to_do_done_by_mistake_comes_back_with_its_settings(self):
        from datetime import timedelta
        from homebutler.tests.test_todos import TPE
        now = datetime(2026, 12, 3, 13, 0, tzinfo=TPE)
        with self.store.transaction() as s:
            dad = self.m(s, "爸")
            todo = service.add(s, dad, title="收衣服", due_date="2026-12-03", due_time="20:00", light_reminder=True).todo
            service.complete(s, dad, now.replace(hour=0), todo_id=todo.id)
            self.assertEqual((todo.status, todo.archived_at is not None), ("done", True))
            self.assertTrue(service.reopen(s, dad, now, title="收衣服").ok)
            self.assertEqual((todo.status, todo.archived_at, todo.light_reminder), ("open", None, True))
            self.assertTrue(service.reopen(s, dad, now, title="收衣服").message.startswith("❌ 最近 7 天沒有"))
            service.complete(s, dad, now.replace(hour=0), todo_id=todo.id)
            todo.completed_at = now                                                    # not the real clock
            later = now + timedelta(days=8)
            self.assertFalse(service.reopen(s, dad, later, title="收衣服").ok)          # too long ago
