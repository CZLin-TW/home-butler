import time
from datetime import date, timedelta

from fastapi.testclient import TestClient

from homebutler.api.auth import sign_assertion
from homebutler.app import create_app
from homebutler.domain import households, tokens
from homebutler.domain.passwords import hash_password
from homebutler.settings import Settings
from homebutler.store.models import (AcReading, Area, AreaOccupancy, AreaReading, CalendarLink, Device, DeviceEntity, DeviceSetting, FoodItem, LightArea, Member, Remote,
                                     SensorReading, Todo, TodoTemplate, utcnow)
from homebutler.tests.helpers import StoreTest

KEY = "k" * 40


class FakeLink:
    def __init__(self):
        self.hue = []
        self.frame = None
        self.light = {"id": "g1", "hue_name": "Living", "resource_type": "grouped_light"}

    def frame_report(self):
        return self.frame

    def state(self):
        return {"connected": True, "online": True, "received_at": 1.0, "age_seconds": 3.0, "stale_after_seconds": 90,
                "capabilities": ["climate_control"], "observations": [{"name": "客廳", "kind": "occupancy", "value": True}],
                "environment": [{"name": "感測一", "kind": "humidity", "value": 50.0, "available": True}],
                "climates": [{"id": "c1", "name": "冷氣一", "available": True, "uncertain": False, "hvac_mode": "off",
                              "temperature": 26, "fan_mode": "auto", "source_updated_at": 1}],
                "ir_buttons": [{"id": "b1", "available": True}],
                "areas": [{"id": "one", "name": "房間一", "floor_id": "", "readings": {"temperature": 25.5, "occupied": True}},
                          {"id": "three", "name": "房間三", "floor_id": "", "readings": {"humidity": None}}]}

    def automation_log(self):
        return {"online": True, "shared": False, "received_at": None, "rules": [], "runs": []}

    async def hue_command(self, action, payload):
        self.hue.append((action, payload))
        if action == "hue.list_areas":
            return {"status": "success", "result": {"areas": [self.light]}}
        return {"status": "success", "result": {"ok": True}}


class FakeCommands:
    def __init__(self):
        self.sent, self.outcome = [], {"status": "success", "message": "HA 已執行"}

    def climate(self, ha_id, patch):
        self.sent.append(patch)
        return self.outcome


class ApiTests(StoreTest):
    def setUp(self):
        super().setUp()
        self.app = create_app(Settings(database_schema=self.schema, dashboard_assertion_key=KEY), store=self.store, start_jobs=False)
        self.client = TestClient(self.app); self.client.__enter__()
        self.addCleanup(self.client.__exit__, None, None, None)
        self.app.state.ha = self.link = FakeLink()
        self.commands = FakeCommands()
        self.app.state.schedule_targets["ac"].commands = self.commands
        today = date.today()
        with self.store.transaction() as s:
            home = households.ensure(s, "A")
            dad = Member(household_id=home.id, name="爸", line_user_id="U1", active=True)
            s.add_all([dad, Remote(household_id=home.id, name="牆上", password_hash=hash_password("1234"))])
            ac, sensor = Device(kind="ac", name="冷氣一", household_id=home.id), Device(kind="sensor", name="感測一", household_id=home.id, area="房間一")
            s.add_all([ac, sensor, DeviceSetting(name="感測一", kind="sensor", location="試算表的位置")])
            s.flush()
            s.add_all([DeviceEntity(device_id=ac.id, ha_id="c1", entity_id="climate.one", role="climate"),
                       DeviceEntity(device_id=sensor.id, ha_id="h1", entity_id="sensor.h", role="humidity"),
                       SensorReading(device_id=sensor.id, t=utcnow(), humidity=52.0),
                       Todo(household_id=home.id, title="繳費", assignee_id=dad.id, due_date=today + timedelta(days=1)),
                       Todo(household_id=home.id, title="很久以後", assignee_id=dad.id, due_date=today + timedelta(days=30)),
                       FoodItem(household_id=home.id, name="牛奶", quantity=1, unit="瓶", expires_on=today, added_on=today)])
            _, self.key = tokens.issue(s, "dashboard", "Dashboard")
            self.remote_id = s.query(Remote).one().id

    def headers(self, sub="U1", role="member", **claims):
        now = int(time.time())
        return {"Authorization": "Bearer " + self.key,
                "X-Dashboard-Assertion": sign_assertion(KEY, {"aud": "homebutler", "sub": sub, "role": role, "iat": now, "exp": now + 60, **claims})}

    def test_sign_in_questions(self):
        key = {"Authorization": "Bearer " + self.key}
        self.assertEqual(self.client.post("/v2/sign-in/member", json={"line_user_id": "U1"}, headers=key).json(), {"active": True, "name": "爸"})
        self.assertFalse(self.client.post("/v2/sign-in/member", json={"line_user_id": "U9"}, headers=key).json()["active"])
        self.assertEqual(self.client.post("/v2/sign-in/remote", json={"password": "nope"}, headers=key).status_code, 401)
        self.assertEqual(self.client.post("/v2/sign-in/remote", json={"password": "1234"}, headers=key).json()["name"], "牆上")
        self.assertTrue(self.client.get(f"/v2/sign-in/remote/{self.remote_id}", headers=key).json()["active"])
        self.assertEqual(self.client.post("/v2/sign-in/member", json={"line_user_id": "U1"}).status_code, 401)

    def test_todos_and_food_by_id_and_members_only(self):
        page = self.client.get("/v2/todos", headers=self.headers()).json()
        first = page["todos"][0]
        self.assertEqual((first["title"], first["assignee"], page["members"]), ("繳費", "爸", ["爸"]))
        self.assertEqual(self.client.get("/v2/todos", headers=self.headers(str(self.remote_id), "remote")).status_code, 403)
        made = self.client.post("/v2/todos", json={"title": "買菜", "due_date": date.today().isoformat(), "due_time": "18:00"},
                                headers=self.headers()).json()
        self.assertEqual(made["item"]["due_time"], "18:00")
        self.assertEqual(self.client.patch(f"/v2/todos/{made['item']['id']}", json={"due_time": ""}, headers=self.headers()).json()["item"]["due_time"], None)
        self.assertEqual(self.client.post(f"/v2/todos/{made['item']['id']}/complete", headers=self.headers()).status_code, 200)
        self.assertEqual(self.client.post(f"/v2/todos/{made['item']['id']}/complete", headers=self.headers()).status_code, 409)
        self.assertEqual(self.client.post("/v2/todo-templates", json={"title": "倒垃圾", "rule": "weekly", "weekdays": [1, 4]},
                                          headers=self.headers()).status_code, 200)
        self.assertEqual(self.client.get("/v2/todos", headers=self.headers()).json()["templates"][0]["weekdays"], [1, 4])
        food = self.client.get("/v2/food", headers=self.headers()).json()["food"]
        self.assertEqual(self.client.patch(f"/v2/food/{food[0]['id']}", json={"quantity": 3}, headers=self.headers()).status_code, 200)
        self.assertEqual(self.client.delete(f"/v2/food/{food[0]['id']}", headers=self.headers()).status_code, 200)
        self.assertEqual(self.client.get("/v2/food", headers=self.headers()).json()["food"], [])

    def test_home_shows_what_needs_attention(self):
        home = self.client.get("/v2/home", headers=self.headers()).json()
        self.assertEqual([t["title"] for t in home["todos"]], ["繳費"])
        self.assertEqual([f["name"] for f in home["food"]], ["牛奶"])
        self.assertEqual(self.client.get("/v2/weather", headers=self.headers()).status_code, 503)

    def test_devices_page_history_and_commands(self):
        page = self.client.get("/v2/devices", headers=self.headers(str(self.remote_id), "remote")).json()
        self.assertEqual((page["acs"][0]["name"], page["acs"][0]["power"]), ("冷氣一", "off"))
        self.assertEqual(page["sensors"], [{"name": "感測一", "location": "房間一", "available": True, "humidity": 50.0}])
        self.assertEqual(page["home_assistant"]["age_seconds"], 3.0)
        self.assertIn("dehumidifier", page["options"]["schedule_targets"])
        self.assertEqual(page["dehumidifiers"], [])
        self.assertNotIn("presence", page)                     # the tablet is not told who is where
        self.assertEqual(self.client.get("/v2/devices", headers=self.headers()).json()["presence"][0]["name"], "客廳")
        with self.store.transaction() as s:
            sensor, ac = s.query(Device).filter_by(name="感測一").one(), s.query(Device).filter_by(name="冷氣一").one()
            s.add_all([SensorReading(device_id=sensor.id, t=utcnow() - timedelta(hours=1), humidity=51.0),
                       SensorReading(device_id=sensor.id, t=utcnow() - timedelta(hours=7), humidity=40.0),
                       AcReading(device_id=ac.id, t=utcnow(), power="off")])
        history = self.client.get("/v2/history?hours=6", headers=self.headers()).json()
        self.assertEqual([r["humidity"] for r in history["sensors"]["感測一"]], [51.0, 52.0])   # oldest first, 6 hours only
        self.assertEqual(history["acs"]["冷氣一"][0]["power"], "off")
        self.assertEqual(self.client.get("/v2/history?hours=6&parts=acs", headers=self.headers()).json()["sensors"], {})
        self.assertEqual(self.client.post("/v2/devices/ac/冷氣一", json={"power": "on", "temperature": 25.5}, headers=self.headers()).status_code, 200)
        self.assertEqual(self.commands.sent, [{"power": "on", "temperature": 26}])
        self.assertEqual(self.client.post("/v2/devices/ac/冷氣一", json={"temperature": 40}, headers=self.headers()).status_code, 409)
        self.commands.outcome = {"status": "unknown", "message": "未確認"}
        self.assertEqual(self.client.post("/v2/devices/ac/冷氣一", json={"power": "off"}, headers=self.headers()).status_code, 504)
        self.assertEqual(self.client.post("/v2/devices/ac/沒有", json={"power": "off"}, headers=self.headers()).status_code, 409)

    def test_areas_and_who_is_there_only_for_members(self):
        remote, now = self.headers(str(self.remote_id), "remote"), utcnow()
        with self.store.transaction() as s:
            home, other = s.query(Member).one().household_id, households.ensure(s, "B").id
            one = Area(ha_id="one", name="房間一", household_id=home, kinds=["occupied", "temperature"])
            s.add_all([one, Area(ha_id="three", name="房間三", household_id=home, kinds=["humidity"]),
                       Area(ha_id="two", name="房間二", household_id=other, kinds=["temperature"])])
            s.flush()
            s.add_all([AreaReading(area_id=one.id, t=now - timedelta(hours=h), temperature=20.0 + h) for h in (30, 2, 1)])
            s.add_all([AreaOccupancy(area_id=one.id, t=now - timedelta(hours=h), occupied=o) for h, o in ((30, True), (2, None))])
        nothing = {"temperature": None, "humidity": None, "co2": None}
        page = self.client.get("/v2/devices", headers=self.headers()).json()
        self.assertEqual(page["areas"], [{"name": "房間一", **nothing, "temperature": 25.5, "occupied": True}, {"name": "房間三", **nothing}])
        self.assertEqual(page["rooms"], ["房間一", "房間三"])                     # an area counts as a room without any device
        self.assertEqual(self.client.get("/v2/devices", headers=remote).json()["areas"][0], {"name": "房間一", **nothing, "temperature": 25.5})
        history = self.client.get("/v2/history", headers=self.headers()).json()
        self.assertEqual({k: [r["temperature"] for r in v] for k, v in history["areas"].items()}, {"房間一": [22.0, 21.0]})
        self.assertEqual([r["occupied"] for r in history["occupancy"]["房間一"]], [True, None])
        seen = self.client.get("/v2/history", headers=remote).json()
        self.assertEqual((list(seen["areas"]), "occupancy" in seen), (["房間一"], False))
        self.assertEqual(self.client.get("/v2/history?parts=acs", headers=self.headers()).json()["areas"], {})

    def test_room_order_is_shared_and_set_by_members(self):
        with self.store.transaction() as s:
            home = s.query(Member).one().household_id
            ir = Device(kind="ir", name="風扇一", household_id=home, area="房間二")
            s.add(ir); s.flush()
            s.add(DeviceEntity(device_id=ir.id, ha_id="b1", entity_id="button.one", role="button", label="開"))
        remote = self.headers(str(self.remote_id), "remote")
        self.assertEqual(self.client.get("/v2/devices", headers=remote).json()["rooms"], ["房間一", "房間二"])
        self.assertEqual(self.client.put("/v2/rooms/order", json={"rooms": ["房間二"]}, headers=self.headers()).json(), {"rooms": ["房間二"]})
        self.assertEqual(self.client.get("/v2/devices", headers=remote).json()["rooms"], ["房間二", "房間一"])
        self.assertEqual(self.client.put("/v2/rooms/order", json={"rooms": ["房間一"]}, headers=remote).status_code, 403)
        self.assertEqual(self.client.put("/v2/rooms/order", json={"rooms": ["房間一", "房間一"]}, headers=self.headers()).status_code, 422)
        self.assertEqual(self.client.put("/v2/rooms/order", json={"rooms": [" "]}, headers=self.headers()).status_code, 422)
        self.assertEqual(self.client.get("/v2/devices", headers=self.headers()).json()["rooms"], ["房間二", "房間一"])

    def test_lighting_keeps_the_area_table_and_names(self):
        listed = self.client.get("/v2/lighting", headers=self.headers()).json()["areas"]
        area_id = listed[0]["area_id"]
        self.assertEqual(self.client.patch(f"/v2/lighting/areas/{area_id}", json={"display_name": "客廳燈", "is_default": True},
                                           headers=self.headers()).json()["display_name"], "客廳燈")
        self.assertEqual(self.client.patch(f"/v2/lighting/areas/{area_id}", json={"display_name": "x"},
                                           headers=self.headers(str(self.remote_id), "remote")).status_code, 403)
        self.assertEqual(self.client.patch("/v2/lighting/g1/state", json={"on": True, "brightness": 40}, headers=self.headers()).status_code, 200)
        self.assertEqual(self.client.patch("/v2/lighting/g1/state", json={}, headers=self.headers()).status_code, 422)
        self.assertEqual(self.link.hue[-1], ("hue.set_state", {"area_id": "g1", "on": True, "brightness": 40.0, "resource_type": "grouped_light"}))
        with self.store.transaction() as s:
            area = s.query(LightArea).one()
            self.assertEqual((area.name, area.is_default, area.usable), ("客廳燈", True, True))

    def test_only_the_household_being_looked_at_is_sent(self):
        with self.store.transaction() as s:
            other = households.ensure(s, "B")
            ac = Device(kind="ac", name="冷氣二", household_id=other.id)
            s.add_all([ac, FoodItem(household_id=other.id, name="雞蛋", quantity=6, unit="顆", expires_on=date.today(), added_on=date.today())])
            s.flush()
            s.add(DeviceEntity(device_id=ac.id, ha_id="c2", entity_id="climate.two", role="climate"))
            a, b = s.query(Member).one().household_id, other.id
        there = self.headers(household=b)
        self.assertEqual(self.client.get("/v2/households", headers=there).json(),
                         {"current": b, "households": [{"id": a, "name": "A"}, {"id": b, "name": "B"}]})
        page = self.client.get("/v2/devices", headers=there).json()
        self.assertEqual(([x["name"] for x in page["acs"]], page["sensors"], page["presence"], page["computers"], page["theater"]),
                         (["冷氣二"], [], [], [], False))
        self.assertEqual(self.client.get("/v2/history", headers=there).json()["sensors"], {})
        self.assertEqual(self.client.get("/v2/lighting", headers=there).json()["areas"], [])
        self.assertEqual([f["name"] for f in self.client.get("/v2/food", headers=there).json()["food"]], ["雞蛋"])
        self.assertEqual(len(self.client.get("/v2/todos", headers=there).json()["todos"]), 2)     # to-dos follow the person
        home = self.client.get("/v2/devices", headers=self.headers(household=999)).json()          # unknown: the member's own
        self.assertEqual(([x["name"] for x in home["acs"]], home["theater"], len(home["presence"])), (["冷氣一"], True, 1))
        remote = self.headers(str(self.remote_id), "remote", household=b)                            # a remote cannot choose
        self.assertEqual(self.client.get("/v2/households", headers=remote).json(), {"current": a, "households": [{"id": a, "name": "A"}]})
        self.assertEqual([x["name"] for x in self.client.get("/v2/devices", headers=remote).json()["acs"]], ["冷氣一"])

    def test_food_moves_household_and_used_up_is_not_removed(self):
        with self.store.transaction() as s:
            b = households.ensure(s, "B").id
        food = lambda **claims: self.client.get("/v2/food", headers=self.headers(**claims)).json()
        item = food()["food"][0]["id"]
        self.assertEqual(self.client.patch(f"/v2/food/{item}", json={"household_id": 999, "name": "x"}, headers=self.headers()).status_code, 409)
        self.assertEqual(food()["food"][0]["name"], "牛奶")
        self.assertEqual(self.client.patch(f"/v2/food/{item}", json={"household_id": b}, headers=self.headers()).status_code, 200)
        self.assertEqual((food()["food"], food(household=b)["food"][0]["household_id"]), ([], b))
        self.assertEqual(self.client.delete(f"/v2/food/{item}", headers=self.headers(household=b)).status_code, 200)
        self.assertEqual([f["name"] for f in food(household=b)["used"]], ["牛奶"])
        self.assertEqual(self.client.post(f"/v2/food/{item}/restore", headers=self.headers(household=b)).status_code, 200)
        self.assertEqual((food(household=b)["food"][0]["quantity"], food(household=b)["used"]), (1, []))
        self.assertEqual(self.client.post(f"/v2/food/{item}/remove", headers=self.headers(household=b)).status_code, 200)
        self.assertEqual((food(household=b)["food"], food(household=b)["used"]), ([], []))
        made = {"name": "麵包", "expires_on": date.today().isoformat()}
        self.client.post("/v2/food", json=made, headers=self.headers(household=b))
        self.client.post("/v2/food", json={**made, "name": "起司", "household_id": b}, headers=self.headers())
        self.assertEqual({f["name"] for f in food(household=b)["food"]}, {"麵包", "起司"})

    def _todos(self):
        return self.client.get("/v2/todos", headers=self.headers()).json()

    def test_deleting_a_to_do_is_not_completing_it(self):
        first, later = [t["id"] for t in self._todos()["todos"]]
        self.assertEqual(self.client.delete(f"/v2/todos/{first}", headers=self.headers()).status_code, 200)
        self.assertEqual(self._todos()["done"], [])
        self.client.post(f"/v2/todos/{later}/complete", headers=self.headers())
        page = self._todos()
        self.assertEqual((page["todos"], [t["title"] for t in page["done"]]), ([], ["很久以後"]))
        self.assertEqual(self.client.post(f"/v2/todos/{later}/reopen", headers=self.headers()).status_code, 200)
        self.assertEqual([t["title"] for t in self._todos()["todos"]], ["很久以後"])
        self.client.post("/v2/todo-templates", json={"title": "澆花", "rule": "daily"}, headers=self.headers())
        now = next(t for t in self._todos()["todos"] if t["title"] == "澆花")
        self.client.delete(f"/v2/todos/{now['id']}", headers=self.headers())
        after = [t for t in self._todos()["todos"] if t["title"] == "澆花"]
        self.assertEqual([t["due_date"] for t in after], [(date.fromisoformat(now["due_date"]) + timedelta(days=1)).isoformat()])
        with self.store.transaction() as s:
            s.get(Todo, later).source = "notion"
        self.assertEqual(self.client.delete(f"/v2/todos/{later}", headers=self.headers()).status_code, 409)

    def test_the_to_do_on_the_list_follows_its_rule(self):
        self.client.post("/v2/todo-templates", json={"title": "澆花", "rule": "daily", "due_time": "08:00"}, headers=self.headers())
        page = self._todos()
        rule, todo = page["templates"][0]["id"], next(t for t in page["todos"] if t["title"] == "澆花")
        self.client.patch(f"/v2/todos/{todo['id']}", json={"due_time": "09:30"}, headers=self.headers())       # this time only
        self.client.patch(f"/v2/todo-templates/{rule}", json={"title": "澆陽台的花"}, headers=self.headers())
        now = next(t for t in self._todos()["todos"] if t["id"] == todo["id"])
        self.assertEqual((now["title"], now["due_time"], now["due_date"]), ("澆陽台的花", "09:30", todo["due_date"]))
        wanted = date.fromisoformat(todo["due_date"]) + timedelta(days=2)
        self.client.patch(f"/v2/todo-templates/{rule}", json={"rule": "weekly", "weekdays": [wanted.isoweekday()], "due_time": "10:00"},
                          headers=self.headers())
        mine = [t for t in self._todos()["todos"] if t["template_id"] == rule]
        self.assertEqual([(t["due_date"], t["due_time"]) for t in mine], [(wanted.isoformat(), "10:00")])
        self.assertEqual(self.client.patch(f"/v2/todo-templates/{rule}", json={"title": "x", "weekdays": []}, headers=self.headers()).status_code, 409)
        self.assertEqual(self._todos()["templates"][0]["title"], "澆陽台的花")

    def test_a_to_do_can_become_a_recurring_one(self):
        first, later = self._todos()["todos"]
        path, due = f"/v2/todos/{first['id']}", date.fromisoformat(first["due_date"])
        self.assertEqual(self.client.patch(path, json={"title": "x", "repeat": {"rule": "weekly"}}, headers=self.headers()).status_code, 409)
        self.assertEqual(self._todos()["todos"][0]["title"], "繳費")
        weekday = (due + timedelta(days=3)).isoweekday()
        made = self.client.patch(path, json={"title": "繳水費", "repeat": {"rule": "weekly", "weekdays": [weekday]}}, headers=self.headers())
        self.assertEqual((made.status_code, made.json()["item"]["due_date"]), (200, (due + timedelta(days=3)).isoformat()))
        page = self._todos()
        self.assertEqual([t["title"] for t in page["todos"]].count("繳水費"), 1)
        rule = page["templates"][0]["id"]
        self.assertEqual(made.json()["item"]["template_id"], rule)
        self.assertEqual(self.client.patch(path, json={"repeat": {"rule": "daily"}}, headers=self.headers()).status_code, 409)
        self.client.delete(f"/v2/todo-templates/{rule}", headers=self.headers())
        self.assertEqual(self.client.patch(path, json={"repeat": {"rule": "daily"}}, headers=self.headers()).status_code, 200)
        self.client.post(path + "/complete", headers=self.headers())
        with self.store.transaction() as s:
            self.assertEqual(s.query(TodoTemplate).filter_by(active=True).count(), 1)
            member = s.query(Member).one()
            s.add(CalendarLink(member_id=member.id, todo_id=later["id"], event_id="e", series_id="series"))
        self.assertEqual(self.client.patch(f"/v2/todos/{later['id']}", json={"repeat": {"rule": "daily"}}, headers=self.headers()).status_code, 409)

    def test_a_light_is_shown_in_the_area_ha_puts_it_in(self):
        area_id = self.client.get("/v2/lighting", headers=self.headers()).json()["areas"][0]["area_id"]
        remote = self.headers(str(self.remote_id), "remote")
        self.assertEqual(self.client.patch(f"/v2/lighting/areas/{area_id}", json={"display_name": "燈一"}, headers=remote).status_code, 403)
        self.assertEqual(self.client.patch(f"/v2/lighting/areas/{area_id}", json={"room": "房間一"}, headers=self.headers()).status_code, 422)
        for place in ("房間二", ""):
            self.link.light["area"] = place
            self.assertEqual(self.client.get("/v2/lighting", headers=remote).json()["areas"][0]["room"], place)
        self.link.light["area"] = "房間二"
        self.client.get("/v2/lighting", headers=remote)
        del self.link.light["area"]                                                  # an older integration does not say: it stays
        self.assertEqual(self.client.get("/v2/lighting", headers=remote).json()["areas"][0]["room"], "房間二")
