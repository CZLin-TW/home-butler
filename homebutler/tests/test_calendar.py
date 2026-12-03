import unittest
from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

from sqlalchemy import select

from homebutler.domain import households
from homebutler.domain.todos.calendar import DONE, CalendarSync, event_body, event_values
from homebutler.integrations.google_calendar import GoogleAuthError, GoogleError
from homebutler.store.models import CalendarLink, ExternalAccount, Member, OAuthState, Todo
from homebutler.tests.helpers import StoreTest

ZONE = ZoneInfo("Asia/Taipei")
NOW = datetime(2026, 12, 2, 9, 0, tzinfo=ZONE).astimezone(timezone.utc)
TODAY = date(2026, 12, 2)


class FakeCalendar:
    def __init__(self, clock):
        self.items, self.clock, self.made, self.calls, self.fail = {}, clock, 0, [], set()

    def _stamp(self, event):
        event["updated"] = self.clock().isoformat()
        return event

    def add(self, event_id, title, day, at=None, series=None, end=None):
        event = {"id": event_id, "status": "confirmed", **event_body(title, day, at, None, end, ZONE, "Asia/Taipei")}
        event = {k: ({kk: vv for kk, vv in v.items() if vv is not None} if isinstance(v, dict) else v) for k, v in event.items()}
        if series:
            event["recurringEventId"] = series
        self.items[event_id] = self._stamp(event)
        return event

    def events(self, calendar_id, time_min, time_max):
        return [dict(e) for e in self.items.values()]

    def event(self, calendar_id, event_id):
        return dict(self.items[event_id]) if event_id in self.items else None

    def insert(self, calendar_id, body):
        if "insert" in self.fail:
            raise GoogleError("down")
        self.made += 1
        self.calls.append(("insert", body))
        day, at = self._when(body)
        self.made_bodies = getattr(self, "made_bodies", []) + [body]
        event = self.add(f"hb{self.made}", body["summary"], day, at)
        event["start"], event["end"] = body["start"], body["end"]
        return event

    def patch(self, calendar_id, event_id, body):
        self.calls.append(("patch", event_id, body))
        event = self.items[event_id]
        for key, value in body.items():
            event[key] = {k: v for k, v in value.items() if v is not None} if isinstance(value, dict) else value
        return self._stamp(event)

    def delete(self, calendar_id, event_id):
        self.calls.append(("delete", event_id))
        self.items.pop(event_id, None)

    @staticmethod
    def _when(body):
        start = body["start"]
        if start.get("date"):
            return date.fromisoformat(start["date"]), None
        moment = datetime.fromisoformat(start["dateTime"])
        return moment.date(), moment.time()


class FakeAccounts:
    def __init__(self, calendar, member_id):
        self.cal, self.member_id = calendar, member_id

    def linked(self):
        return [(self.member_id, "cal1")]

    def calendar(self, member_id):
        return self.cal


class Base(StoreTest):
    def setUp(self):
        super().setUp()
        self.now = NOW
        self.clock = lambda: self.now
        self.cal = FakeCalendar(self.clock)
        with self.store.transaction() as s:
            home = households.ensure(s, "A")
            me = Member(household_id=home.id, name="爸", line_user_id="U1", active=True)
            other = Member(household_id=home.id, name="媽", line_user_id="U2", active=True)
            s.add_all([me, other])
            s.flush()
            self.me, self.other, self.home = me.id, other.id, home.id
        self.sync = CalendarSync(self.store, FakeAccounts(self.cal, self.me), ZONE, "Asia/Taipei", clock=self.clock)

    def later(self, minutes=1):
        self.now += timedelta(minutes=minutes)

    def todo(self, title, day=TODAY, at=None, **extra):
        with self.store.transaction() as s:
            todo = Todo(household_id=self.home, title=title, due_date=day, due_time=at, assignee_id=self.me, **extra)
            s.add(todo)
            s.flush()
            return todo.id

    def get(self, todo_id):
        with self.store.transaction() as s:
            t = s.get(Todo, todo_id)
            return (t.title, t.due_date, t.due_time, t.status, t.archived_at is not None, t.source, t.end_date, t.end_time)

    def links(self):
        with self.store.transaction() as s:
            return {l.event_id: l.todo_id for l in s.scalars(select(CalendarLink))}


class ValuesTests(unittest.TestCase):
    def test_all_day_and_timed_events_both_ways(self):
        self.assertEqual(event_values({"summary": " 看牙醫 ", "start": {"dateTime": "2026-12-09T06:00:00Z"},
                                       "end": {"dateTime": "2026-12-09T08:00:00Z"}}, ZONE),
                         ("看牙醫", date(2026, 12, 9), time(14, 0), None, time(16, 0)))
        self.assertEqual(event_values({"summary": "繳費", "start": {"date": "2026-12-09"}, "end": {"date": "2026-12-10"}}, ZONE),
                         ("繳費", date(2026, 12, 9), None, None, None))
        self.assertEqual(event_values({"summary": "出差", "start": {"date": "2026-12-24"}, "end": {"date": "2026-12-27"}}, ZONE),
                         ("出差", date(2026, 12, 24), None, date(2026, 12, 26), None))
        self.assertEqual(event_values({"summary": "夜車", "start": {"dateTime": "2026-12-09T22:00:00+08:00"},
                                       "end": {"dateTime": "2026-12-10T06:00:00+08:00"}}, ZONE),
                         ("夜車", date(2026, 12, 9), time(22, 0), date(2026, 12, 10), time(6, 0)))
        body = event_body("出差", date(2026, 12, 24), None, date(2026, 12, 26), None, ZONE, "Asia/Taipei")
        self.assertEqual((body["start"]["date"], body["end"]["date"]), ("2026-12-24", "2026-12-27"))
        body = event_body("看牙醫", date(2026, 12, 10), time(9, 0), None, time(10, 30), ZONE, "Asia/Taipei")
        self.assertEqual((body["start"]["dateTime"], body["end"]["dateTime"]), ("2026-12-10T09:00:00+08:00", "2026-12-10T10:30:00+08:00"))
        body = event_body("看牙醫", date(2026, 12, 10), time(9, 0), None, None, ZONE, "Asia/Taipei")
        self.assertEqual(body["end"]["dateTime"], "2026-12-10T09:30:00+08:00")


class SyncTests(Base):
    def test_a_dated_to_do_of_mine_goes_to_google_once(self):
        mine = self.todo("繳電費", at=time(20, 0))
        self.todo("沒日期", day=None)
        self.todo("Notion 的", source="notion")
        with self.store.transaction() as s:
            s.add(Todo(household_id=self.home, title="媽的", due_date=TODAY, assignee_id=self.other))
        self.assertEqual(self.sync.run()["to_google"], 1)
        self.assertEqual(list(self.links().values()), [mine])
        self.assertEqual(self.cal.items["hb1"]["start"]["dateTime"], "2026-12-02T20:00:00+08:00")
        self.later()
        self.assertEqual(self.sync.run(), {})
        self.assertEqual(len(self.cal.items), 1)

    def test_a_google_event_becomes_a_private_to_do(self):
        self.cal.add("g1", "看牙醫", date(2026, 12, 9), time(14, 0))
        self.sync.run()
        todo_id = self.links()["g1"]
        self.assertEqual(self.get(todo_id), ("看牙醫", date(2026, 12, 9), time(14, 0), "open", False, "google", None, time(14, 30)))
        with self.store.transaction() as s:
            self.assertEqual(s.get(Todo, todo_id).visibility, "private")
        self.later()
        self.sync.run()
        self.assertEqual(len(self.links()), 1)                     # not brought in twice

    def test_changes_flow_from_whichever_side_changed(self):
        mine = self.todo("剪頭髮")
        self.sync.run()
        self.later()
        with self.store.transaction() as s:                          # changed in HB
            s.get(Todo, mine).due_time = time(19, 0)
        self.sync.run()
        self.assertEqual(self.cal.items["hb1"]["start"]["dateTime"], "2026-12-02T19:00:00+08:00")
        self.later()
        self.cal.patch("cal1", "hb1", {"summary": "剪頭髮（改）"})    # changed in Google
        self.sync.run()
        self.assertEqual(self.get(mine)[0], "剪頭髮（改）")

    def test_ends_go_both_ways_and_a_to_do_without_one_stays_without(self):
        plain = self.todo("繳電費", at=time(20, 0))
        meeting = self.todo("會議", at=time(14, 0), end_time=time(16, 0))
        trip = self.todo("出差", end_date=TODAY + timedelta(days=2))
        self.sync.run()
        bodies = {b["summary"]: b for b in self.cal.made_bodies}
        self.assertEqual(bodies["會議"]["end"]["dateTime"], "2026-12-02T16:00:00+08:00")
        self.assertEqual(bodies["出差"]["end"]["date"], "2026-12-05")
        self.assertEqual(bodies["繳電費"]["end"]["dateTime"], "2026-12-02T20:30:00+08:00")
        self.later()
        self.sync.run()
        self.assertEqual(self.get(plain)[6:], (None, None))             # the half hour did not become an end
        self.assertEqual(self.get(meeting)[6:], (None, time(16, 0)))
        self.assertEqual(self.get(trip)[6:], (TODAY + timedelta(days=2), None))
        events = {e["summary"]: i for i, e in self.cal.items.items()}
        self.later()
        self.cal.patch("cal1", events["會議"], {"end": {"dateTime": "2026-12-02T17:00:00+08:00"}})   # longer in Google
        self.sync.run()
        self.assertEqual(self.get(meeting)[7], time(17, 0))
        self.later()
        with self.store.transaction() as s:
            t = s.get(Todo, meeting)
            t.end_time, t.updated_at = None, self.now                   # the end removed in HB
        self.sync.run()
        self.assertEqual(self.cal.items[events["會議"]]["end"]["dateTime"], "2026-12-02T14:30:00+08:00")
        self.later()
        self.sync.run()
        self.assertEqual(self.get(meeting)[6:], (None, None))           # and it stays removed

    def test_both_changed_the_later_wins(self):
        mine = self.todo("買菜")
        self.sync.run()
        self.later()
        with self.store.transaction() as s:
            t = s.get(Todo, mine)
            t.title, t.updated_at = "買菜（HB）", self.now                 # the test's clock, not the real one
        self.later()
        self.cal.patch("cal1", "hb1", {"summary": "買菜（Google）"})
        self.sync.run()
        self.assertEqual(self.get(mine)[0], "買菜（Google）")
        self.assertEqual(self.cal.items["hb1"]["summary"], "買菜（Google）")

    def test_done_in_hb_marks_the_event_and_is_not_brought_back(self):
        mine = self.todo("倒垃圾")
        self.sync.run()
        with self.store.transaction() as s:
            t = s.get(Todo, mine)
            t.status, t.completed_at, t.archived_at = "done", NOW, NOW
        self.sync.run()
        self.assertEqual(self.cal.items["hb1"]["summary"], f"{DONE} 倒垃圾")
        self.sync.run()
        self.assertEqual(self.links(), {})
        with self.store.transaction() as s:
            self.assertEqual(s.query(Todo).count(), 1)

    def test_reopening_brings_the_same_event_back_without_the_mark(self):
        mine = self.todo("倒垃圾")
        self.sync.run()
        with self.store.transaction() as s:
            t = s.get(Todo, mine)
            t.status, t.completed_at, t.archived_at = "done", NOW, NOW
        self.sync.run()
        self.assertEqual(self.cal.items["hb1"]["summary"], f"{DONE} 倒垃圾")
        with self.store.transaction() as s:
            t = s.get(Todo, mine)
            self.assertEqual(t.done_event_id, "hb1")
            t.status, t.completed_at, t.archived_at = "open", None, None          # reopened in HB
        self.sync.run()
        self.assertEqual(self.cal.items["hb1"]["summary"], "倒垃圾")
        self.assertEqual(self.links(), {"hb1": mine})
        self.assertEqual(len(self.cal.items), 1)                                    # no second event
        self.sync.run()
        self.assertEqual(len(self.cal.items), 1)

    def test_a_reopened_google_to_do_whose_event_is_gone_goes_out_again(self):
        self.cal.add("g1", "繳費", TODAY)
        self.sync.run()
        todo_id = self.links()["g1"]
        self.cal.patch("cal1", "g1", {"summary": f"{DONE} 繳費"})
        self.sync.run()
        self.cal.delete("cal1", "g1")
        with self.store.transaction() as s:
            t = s.get(Todo, todo_id)
            t.status, t.completed_at, t.archived_at = "open", None, None
        self.sync.run()
        self.assertEqual(list(self.links().values()), [todo_id])
        self.assertEqual([e["summary"] for e in self.cal.items.values()], ["繳費"])

    def test_done_in_google_completes_the_to_do(self):
        self.cal.add("g1", "繳費", TODAY)
        self.sync.run()
        todo_id = self.links()["g1"]
        self.cal.patch("cal1", "g1", {"summary": f"{DONE} 繳費"})
        self.sync.run()
        self.assertEqual(self.get(todo_id)[3:5], ("done", True))

    def test_deleted_on_either_side_goes_on_the_other(self):
        self.cal.add("g1", "聚餐", TODAY)
        mine = self.todo("回診")
        self.sync.run()
        theirs = self.links()["g1"]
        self.cal.delete("cal1", "g1")
        with self.store.transaction() as s:
            s.get(Todo, mine).archived_at = NOW                         # removed in HB without being done
        self.sync.run()
        self.assertEqual(self.get(theirs)[3:5], ("open", True))
        self.assertNotIn("hb1", self.cal.items)
        self.assertEqual(self.links(), {})

    def test_a_recurring_series_brings_in_one_instance_at_a_time(self):
        for n in range(3):
            self.cal.add(f"s1_{n}", "倒垃圾", TODAY + timedelta(days=7 * n), series="s1")
        self.sync.run()
        self.assertEqual(list(self.links()), ["s1_0"])
        first = self.links()["s1_0"]
        with self.store.transaction() as s:
            t = s.get(Todo, first)
            t.status, t.completed_at, t.archived_at = "done", NOW, NOW
        self.sync.run()                                              # marks s1_0 done
        self.sync.run()                                              # the next one comes in
        self.assertEqual(self.cal.items["s1_0"]["summary"], f"{DONE} 倒垃圾")
        self.assertEqual(list(self.links()), ["s1_1"])

    def test_a_google_error_waits_for_the_next_run(self):
        self.todo("寄信")
        self.cal.fail.add("insert")
        self.assertEqual(self.sync.run(), {})
        self.cal.fail.clear()
        self.assertEqual(self.sync.run()["to_google"], 1)

    def test_a_watched_member_gets_the_regular_pass_every_ten_minutes_only(self):
        self.sync.accounts.is_watched = lambda member_id: True
        self.todo("寄信")
        self.assertEqual(self.sync.run()["to_google"], 1)
        self.todo("寄包裹")
        self.later(5)
        self.assertEqual(self.sync.run(), {})                       # watched: not yet
        self.assertEqual(self.sync.run(only={self.me})["to_google"], 1)   # a nudge goes at once
        self.todo("繳費")
        self.later(11)
        self.assertEqual(self.sync.run()["to_google"], 1)

    def test_a_refused_sign_in_stops_only_that_member(self):
        class Refusing(FakeCalendar):
            def events(self, *a):
                raise GoogleAuthError("revoked")
        self.sync.accounts.cal = Refusing(self.clock)
        self.assertEqual(self.sync.run(), {})


try:
    import cryptography  # noqa: F401
    HAVE_CRYPTO = True
except ImportError:
    HAVE_CRYPTO = False


def _stand_in_fernet():
    """Only where `cryptography` is not installed (a local checkout): a reversible stand-in so the account
    tests still run. CI installs the real library and uses it."""
    import base64
    import sys
    import types

    class Fernet:
        def __init__(self, key):
            self.key = key

        @staticmethod
        def generate_key():
            return base64.urlsafe_b64encode(b"k" * 32)

        def encrypt(self, data):
            return b"sealed:" + base64.urlsafe_b64encode(data[::-1])

        def decrypt(self, token):
            return base64.urlsafe_b64decode(token[len(b"sealed:"):])[::-1]
    module = types.ModuleType("cryptography.fernet")
    module.Fernet = Fernet
    sys.modules.setdefault("cryptography", types.ModuleType("cryptography"))
    sys.modules["cryptography.fernet"] = module


class FakeOAuth:
    def __init__(self):
        self.revoked, self.refused = [], False
        self.counter = 0

    def sign_in_url(self, state):
        return "https://accounts.example/auth?state=" + state

    def exchange(self, code):
        if code == "bad":
            raise GoogleError("no")
        return {"access_token": "access-1", "expires_in": 3600, "refresh_token": "refresh-1"}

    def refresh(self, token):
        if self.refused:
            raise GoogleAuthError("revoked")
        self.counter += 1
        return {"access_token": f"access-{self.counter + 1}", "expires_in": 3600}

    def revoke(self, token):
        self.revoked.append(token)


class FakeHttpCalendar:
    """Stands in for Calendar inside Accounts (calendar creation during linking, watches)."""
    made, watches, stopped = [], [], []
    now = NOW

    def __init__(self, token, http):
        self.token = token

    def watch(self, calendar_id, channel_id, address, token, seconds):
        self.token()
        FakeHttpCalendar.watches.append((calendar_id, channel_id, address, token))
        ends = (FakeHttpCalendar.now + timedelta(seconds=seconds)).timestamp() * 1000
        return {"id": channel_id, "resourceId": "r-" + channel_id, "expiration": str(int(ends))}

    def stop(self, channel_id, resource_id):
        FakeHttpCalendar.stopped.append(channel_id)

    def calendar_exists(self, calendar_id):
        return calendar_id in FakeHttpCalendar.made

    def create_calendar(self, summary, zone):
        self.token()
        FakeHttpCalendar.made.append(f"c{len(FakeHttpCalendar.made) + 1}")
        return FakeHttpCalendar.made[-1]


class Pushes:
    def __init__(self):
        self.sent = []

    def push(self, target, text):
        self.sent.append((target, text))


class AccountTests(Base):
    def setUp(self):
        super().setUp()
        if not HAVE_CRYPTO:
            _stand_in_fernet()
        from cryptography.fernet import Fernet
        from homebutler.domain import accounts as module
        self.addCleanup(setattr, module, "Calendar", module.Calendar)
        module.Calendar = FakeHttpCalendar
        FakeHttpCalendar.made, FakeHttpCalendar.watches, FakeHttpCalendar.stopped = [], [], []
        self.oauth, self.pushes = FakeOAuth(), Pushes()
        self.accounts = module.Accounts(self.store, self.oauth, Fernet.generate_key().decode(), "Asia/Taipei", None,
                                        self.pushes, clock=self.clock, notify_address="https://hb.example/v2/google/notify")

    def link(self):
        url = self.accounts.start(self.me)
        return self.accounts.finish(url.split("state=")[1], "code")

    def test_linking_stores_sealed_tokens_and_makes_the_calendar(self):
        ok, message = self.link()
        self.assertTrue(ok, message)
        with self.store.transaction() as s:
            account = s.scalar(select(ExternalAccount))
            self.assertEqual((account.status, account.data["calendar_id"]), ("linked", "c1"))
            self.assertNotIn("refresh-1", account.refresh_token)
            self.assertEqual(s.query(OAuthState).count(), 0)
        self.assertEqual(self.accounts.linked(), [(self.me, "c1")])
        self.assertEqual(self.accounts.token(self.me), "access-1")

    def test_a_link_works_once_and_not_after_15_minutes(self):
        url = self.accounts.start(self.me)
        state = url.split("state=")[1]
        self.assertTrue(self.accounts.finish(state, "code")[0])
        self.assertFalse(self.accounts.finish(state, "code")[0])
        late = self.accounts.start(self.me).split("state=")[1]
        self.later(16)
        self.assertFalse(self.accounts.finish(late, "code")[0])
        self.assertFalse(self.accounts.finish("guess", "code")[0])

    def test_tokens_are_refreshed_and_a_refusal_breaks_the_link_once(self):
        self.link()
        self.later(61)
        self.assertEqual(self.accounts.token(self.me), "access-2")
        self.later(61)
        self.oauth.refused = True
        with self.assertRaises(GoogleAuthError):
            self.accounts.token(self.me)
        with self.assertRaises(GoogleAuthError):
            self.accounts.token(self.me)
        self.assertEqual(self.accounts.status(self.me), "broken")
        self.assertEqual(len(self.pushes.sent), 1)
        self.assertEqual(self.accounts.linked(), [])

    def test_unlinking_revokes_and_linking_again_reuses_the_calendar(self):
        self.link()
        self.assertTrue(self.accounts.unlink(self.me).startswith("✅"))
        self.assertEqual(self.oauth.revoked, ["refresh-1"])
        self.assertTrue(self.accounts.unlink(self.me).startswith("❌"))
        self.assertTrue(self.link()[0])
        self.assertEqual(self.accounts.linked(), [(self.me, "c1")])
        self.assertEqual(FakeHttpCalendar.made, ["c1"])

    def test_linking_starts_a_watch_that_is_renewed_a_day_early_and_stopped_on_unlink(self):
        self.link()
        self.assertEqual(len(FakeHttpCalendar.watches), 1)
        calendar_id, channel, address, token = FakeHttpCalendar.watches[0]
        self.assertEqual((calendar_id, address), ("c1", "https://hb.example/v2/google/notify"))
        self.assertTrue(self.accounts.is_watched(self.me))
        self.assertEqual(self.accounts.watcher(channel, token), self.me)
        self.assertIsNone(self.accounts.watcher(channel, "guess"))
        self.assertIsNone(self.accounts.watcher("other", token))
        with self.store.transaction() as s:
            self.assertNotIn(token, str(s.scalar(select(ExternalAccount)).data))   # only a hash is kept
        self.assertEqual(self.accounts.keep_watching(), 0)                     # still a week to go
        self.later(60 * 24 * 6 + 1)                                            # less than a day left
        FakeHttpCalendar.now = self.now
        self.assertEqual(self.accounts.keep_watching(), 1)
        self.assertEqual(FakeHttpCalendar.stopped, [channel])                  # the old one is stopped
        new_channel = FakeHttpCalendar.watches[-1][1]
        self.accounts.unlink(self.me)
        self.assertEqual(FakeHttpCalendar.stopped, [channel, new_channel])
        self.assertFalse(self.accounts.is_watched(self.me))
        FakeHttpCalendar.now = NOW

    def test_google_notices_nudge_the_right_member(self):
        from fastapi.testclient import TestClient
        from homebutler.app import create_app
        from homebutler.settings import Settings
        self.link()
        _, channel, _, token = FakeHttpCalendar.watches[0]
        nudged = []
        app = create_app(Settings(database_schema=self.schema), store=self.store, start_jobs=False)
        app.state.accounts = self.accounts
        app.state.calendar_sync = type("Sync", (), {"nudge": lambda self, members: nudged.append(members)})()
        with TestClient(app) as client:
            notice = {"X-Goog-Channel-ID": channel, "X-Goog-Channel-Token": token, "X-Goog-Resource-State": "exists"}
            self.assertEqual(client.post("/v2/google/notify", headers={**notice, "X-Goog-Resource-State": "sync"}).status_code, 200)
            self.assertEqual(client.post("/v2/google/notify", headers={**notice, "X-Goog-Channel-Token": "x"}).status_code, 200)
            self.assertEqual(nudged, [])
            self.assertEqual(client.post("/v2/google/notify", headers=notice).status_code, 200)
        self.assertEqual(nudged, [{self.me}])

    def test_the_sign_in_page(self):
        from fastapi.testclient import TestClient
        from homebutler.app import create_app
        from homebutler.settings import Settings
        app = create_app(Settings(database_schema=self.schema), store=self.store, start_jobs=False)
        with TestClient(app) as client:
            self.assertEqual(client.get("/v2/oauth/google/callback?state=x&code=y").status_code, 404)
            self.assertIn("只讀寫這個日曆", client.get("/privacy").text)
            app.state.accounts = self.accounts
            self.assertEqual(client.get("/v2/oauth/google/callback?error=access_denied").status_code, 400)
            state = self.accounts.start(self.me).split("state=")[1]
            page = client.get(f"/v2/oauth/google/callback?state={state}&code=code")
            self.assertEqual(page.status_code, 200)
            self.assertIn("已連結 Google 日曆", page.text)
            self.assertNotIn("access-1", page.text)
