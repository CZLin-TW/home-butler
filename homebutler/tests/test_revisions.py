import threading
import time
from datetime import date

from sqlalchemy import update

from homebutler.domain import households
from homebutler.domain.todos.calendar import CalendarSync
from homebutler.store.models import FoodItem, Member, Schedule, Todo
from homebutler.tests.helpers import StoreTest


class RevisionTests(StoreTest):
    def setUp(self):
        super().setUp()
        self.seen = []
        self.store.revisions.listen(lambda kinds, members: self.seen.append((kinds, members)))
        with self.store.transaction() as s:
            home = households.ensure(s, "A")
            dad, mom = Member(household_id=home.id, name="爸", active=True), Member(household_id=home.id, name="媽", active=True)
            s.add_all([dad, mom])
            s.flush()
            self.home, self.dad, self.mom = home.id, dad.id, mom.id
        self.seen.clear()

    def test_a_committed_change_moves_its_kind_only(self):
        before = self.store.revisions.snapshot()
        with self.store.transaction() as s:
            s.add(Todo(household_id=self.home, title="倒垃圾", assignee_id=self.dad))
        after = self.store.revisions.snapshot()
        self.assertEqual(after["todos"], before["todos"] + 1)
        self.assertEqual(after["food"], before["food"])
        self.assertEqual(self.seen, [({"todos"}, {self.dad})])

    def test_nothing_moves_for_a_rollback_or_a_read(self):
        before = self.store.revisions.snapshot()
        with self.assertRaises(RuntimeError):
            with self.store.transaction() as s:
                s.add(FoodItem(household_id=self.home, name="牛奶", added_on=date(2026, 12, 2)))
                s.flush()
                raise RuntimeError
        with self.store.transaction() as s:
            s.query(Todo).all()
        self.assertEqual(self.store.revisions.snapshot(), before)
        self.assertEqual(self.seen, [])

    def test_a_reassigned_to_do_tells_both_people(self):
        with self.store.transaction() as s:
            todo = Todo(household_id=self.home, title="繳費", assignee_id=self.dad)
            s.add(todo)
            s.flush()
            todo_id = todo.id
        self.seen.clear()
        with self.store.transaction() as s:
            s.get(Todo, todo_id).assignee_id = self.mom
        self.assertEqual(self.seen, [({"todos"}, {self.dad, self.mom})])

    def test_bulk_updates_count_too(self):
        with self.store.transaction() as s:
            s.execute(update(Schedule).where(Schedule.id == 1).values(status="cancelled"))
        self.assertEqual(self.seen, [({"schedules"}, set())])

    def test_the_dashboard_can_ask(self):
        from fastapi.testclient import TestClient
        from homebutler.api.auth import AUDIENCE, sign_assertion
        from homebutler.app import create_app
        from homebutler.domain import tokens
        from homebutler.settings import Settings
        key = "a" * 40
        app = create_app(Settings(database_schema=self.schema, dashboard_assertion_key=key), store=self.store, start_jobs=False)
        with self.store.transaction() as s:
            s.get(Member, self.dad).line_user_id = "U1"
            _, token = tokens.issue(s, "dashboard", "Dashboard")
        with TestClient(app) as client:
            self.assertEqual(client.get("/v2/revisions").status_code, 401)
            now = int(time.time())
            who = sign_assertion(key, {"role": "member", "sub": "U1", "aud": AUDIENCE, "iat": now, "exp": now + 60})
            found = client.get("/v2/revisions", headers={"Authorization": "Bearer " + token, "X-Dashboard-Assertion": who}).json()
        self.assertEqual(set(found), {"devices", "food", "lighting", "schedules", "todos"})


class NudgeTests(StoreTest):
    def test_a_nudge_syncs_only_those_people_soon_and_a_sync_does_not_nudge_itself(self):
        done = threading.Event()
        runs = []

        class Accounts:
            def linked(self):
                return [(1, "c1"), (2, "c2")]

        sync = CalendarSync(self.store, Accounts(), None, "Asia/Taipei", wait=lambda seconds: None)

        def fake(member_id, calendar_id):
            runs.append(member_id)
            sync.nudge({member_id})                     # its own changes: ignored
            done.set()
            return {}
        sync.sync = fake
        sync.nudge({2})
        self.assertTrue(done.wait(5))
        time.sleep(0.1)
        self.assertEqual(runs, [2])
