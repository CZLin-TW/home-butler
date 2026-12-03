"""What the tool-based butler reads of the conversation: the current stretch, the butler's last own message,
and no reminders that were dealt with."""
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from homebutler.domain import conversation, households
from homebutler.store.models import Member, Todo
from homebutler.tests.helpers import StoreTest

ZONE = ZoneInfo("Asia/Taipei")
NOW = datetime(2026, 12, 3, 14, 0, tzinfo=ZONE).astimezone(timezone.utc)


class CurrentTests(StoreTest):
    def setUp(self):
        super().setUp()
        with self.store.transaction() as s:
            home = households.ensure(s, "A")
            me = Member(household_id=home.id, name="爸", active=True)
            s.add(me)
            s.flush()
            self.me, self.home = me.id, home.id

    def add(self, minutes_ago, role, text, log=None):
        with self.store.transaction() as s:
            conversation.save(s, s.get(Member, self.me), role, text, NOW - timedelta(minutes=minutes_ago), log)

    def read(self):
        with self.store.transaction() as s:
            return [m["content"].split("］", 1)[1].split("\n\n")[0] for m in conversation.current(s, s.get(Member, self.me), NOW, ZONE)]

    def test_only_the_current_stretch_and_the_last_own_message(self):
        self.add(17 * 60, "assistant", "每晚推播")                       # 21:00 last night
        self.add(16 * 60, "user", "昨晚的事")
        self.add(16 * 60 - 1, "assistant", "昨晚的回覆")
        self.add(90, "user", "下午的事")                                  # 12:30
        self.add(89, "assistant", "好的")
        self.add(5, "user", "還有")                                       # 13:55, within two hours of 12:30
        self.add(4, "assistant", "收到")
        self.assertEqual(self.read(), ["每晚推播", "下午的事", "好的", "還有", "收到"])

    def test_after_a_long_pause_only_the_last_own_message_comes(self):
        self.add(5 * 60, "user", "早上的事")
        self.add(5 * 60 - 1, "assistant", "早上的回覆")
        self.assertEqual(self.read(), [])
        self.add(3 * 60, "assistant", "⏰ 提醒：繳費（11:00）")
        self.assertEqual(self.read(), ["⏰ 提醒：繳費（11:00）"])

    def test_a_reminder_for_a_to_do_already_done_is_left_out(self):
        with self.store.transaction() as s:
            done = Todo(household_id=self.home, title="剪頭髮", assignee_id=self.me, status="done")
            open_ = Todo(household_id=self.home, title="繳費", assignee_id=self.me)
            s.add_all([done, open_])
            s.flush()
            done_id, open_id = done.id, open_.id
        self.add(30, "assistant", "⏰ 提醒：剪頭髮", f"提醒的待辦 todo_id={done_id}")
        self.add(20, "assistant", "⏰ 提醒：繳費", f"提醒的待辦 todo_id={open_id}")
        self.add(10, "user", "好")
        self.assertEqual(self.read(), ["⏰ 提醒：繳費", "好"])

    def test_a_long_stretch_is_cut_at_thirty(self):
        for n in range(40):
            self.add(80 - n, "user", f"第{n}句")
        found = self.read()
        self.assertEqual((len(found), found[0], found[-1]), (30, "第10句", "第39句"))
