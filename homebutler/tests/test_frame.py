"""The e-ink frame: what the picture says, when a new one is made, and who may change its settings."""
import io
import time
from datetime import date, datetime
from zoneinfo import ZoneInfo

from fastapi.testclient import TestClient
from PIL import Image

from homebutler.api.auth import sign_assertion
from homebutler.app import create_app
from homebutler.domain import households, tokens
from homebutler.domain.passwords import hash_password
from homebutler.frame import poster
from homebutler.frame.service import Frame, Unavailable, symbol
from homebutler.settings import Settings
from homebutler.store.models import Member, Remote
from homebutler.tests.helpers import StoreTest

ZONE = ZoneInfo("Asia/Taipei")
KEY = "k" * 40


class FakeWeather:
    def __init__(self):
        self.days = {"2026-10-21": {"min_t": 18, "max_t": 27, "pop": 20, "wx": "多雲時晴", "whole_day": True},
                     "2026-10-22": {"min_t": 16, "max_t": 22, "pop": 70, "wx": "陰短暫雨", "whole_day": True}}

    def summary_data(self, date_text="today", location=None):
        return self.days.get(date_text, {"error": "連線失敗"})


class FrameTests(StoreTest):
    def setUp(self):
        super().setUp()
        self.weather, self.at = FakeWeather(), datetime(2026, 10, 21, 5, 50, tzinfo=ZONE)
        self.frame = Frame(self.store, self.weather, ZONE, lambda: self.at)

    def test_the_agencys_words_become_a_symbol_or_nothing(self):
        for text, expected in {"晴": "sunny", "晴時多雲": "partly_cloudy", "多雲時晴": "partly_cloudy", "多雲": "cloudy", "多雲時陰": "cloudy",
                               "陰": "overcast", "陰時多雲": "overcast", "短暫雨": "showers", "多雲短暫陣雨": "showers", "晴午後短暫雷陣雨": "thunderstorm",
                               "陰短暫雨": "rain", "雨": "rain", "雨或雪": "snow", "有霧": "fog", "多雲有靄": "fog", "": None, "無資料": None, None: None}.items():
            self.assertEqual(symbol(text), expected, text)
            self.assertTrue(expected is None or expected in poster.WEATHER)

    def test_the_picture_is_a_plain_jpeg_the_frame_accepts(self):
        version = self.frame.status()["version"]
        self.assertTrue(version.startswith("20261021-"))
        body = self.frame.picture(version)
        image = Image.open(io.BytesIO(body))
        self.assertEqual((image.format, image.size, image.info.get("progressive")), ("JPEG", (1200, 1600), None))
        self.assertLess(len(body), 800_000)                      # 1.3 MB failed on the real one, 0.87 MB worked
        self.assertIs(self.frame.picture(version), body)
        self.assertIsNone(self.frame.picture("20261020-000000000000"))

    def test_every_weekday_is_level_with_the_date(self):
        def middle(image, left, right):
            top, bottom = image.crop((left, 0, right, 250)).convert("L").point(lambda v: 255 * (v < 128)).getbbox()[1::2]
            return (top + bottom) / 2

        same = {"low": 18, "high": 27, "rain": 20, "weather": "sunny"}
        for day in range(21, 28):
            image = poster.draw(date(2026, 12, day), same, same)
            numerals = middle(image, 80, 170)                    # 12, before the slash
            self.assertAlmostEqual(middle(image, 375, 440), numerals, delta=1.5, msg=day)        # the character
            self.assertAlmostEqual(middle(image, 440, 470), numerals, delta=1.5, msg=day)        # the closing bracket

    def test_the_evening_keeps_the_whole_days_range_and_takes_the_newest_weather(self):
        self.frame.status()
        self.weather.days["2026-10-21"] = {"min_t": 19, "max_t": 21, "pop": 80, "wx": "陰有雨", "whole_day": False}
        self.at = datetime(2026, 10, 21, 18, tzinfo=ZONE)
        _, day, today, _ = self.frame.content()
        self.assertEqual((day, today), (date(2026, 10, 21), {"low": 18, "high": 27, "rain": 80, "weather": "rain"}))
        self.weather.days["2026-10-21"].update(max_t=29)         # hotter than was forecast
        self.assertEqual(self.frame.content()[2]["high"], 29)

    def test_a_range_kept_from_another_day_is_not_used(self):
        self.frame.status()
        self.at = datetime(2026, 10, 22, 18, tzinfo=ZONE)
        self.weather.days["2026-10-22"]["whole_day"] = False
        self.weather.days["2026-10-23"] = {"min_t": 10, "max_t": 12, "pop": 0, "wx": "晴", "whole_day": True}
        self.assertEqual(self.frame.content()[2]["high"], 22)

    def test_the_version_changes_only_with_what_is_shown(self):
        first = self.frame.status()["version"]
        self.assertEqual(self.frame.status()["version"], first)
        self.weather.days["2026-10-22"]["pop"] = 60
        self.assertNotEqual(self.frame.status()["version"], first)

    def test_no_picture_rather_than_a_wrong_one(self):
        good = dict(self.weather.days["2026-10-22"])
        for broken in ({"error": "連線失敗"}, {**good, "pop": None}, {**good, "min_t": None}, {**good, "wx": "無資料"}):
            self.weather.days["2026-10-22"] = broken
            with self.assertLogs("homebutler.frame", "WARNING"):
                status = self.frame.status()
            self.assertIsNone(status["version"])
            self.assertTrue(status["reason"])
        with self.assertRaises(Unavailable):
            Frame(self.store, None, ZONE).content()


class ApiTests(StoreTest):
    def setUp(self):
        super().setUp()
        self.app = create_app(Settings(database_schema=self.schema, dashboard_assertion_key=KEY), store=self.store, start_jobs=False)
        self.client = TestClient(self.app); self.client.__enter__()
        self.addCleanup(self.client.__exit__, None, None, None)
        self.app.state.frame = Frame(self.store, FakeWeather(), ZONE, lambda: datetime(2026, 10, 21, 6, tzinfo=ZONE))
        with self.store.transaction() as s:
            s.add(Member(household_id=households.ensure(s, "A").id, name="爸", line_user_id="U1", active=True))
            _, self.dashboard = tokens.issue(s, "dashboard", "Dashboard")
            _, self.ha = tokens.issue(s, "home_assistant", "HA")

    def headers(self, sub="U1", role="member"):
        now = int(time.time())
        return {"Authorization": "Bearer " + self.dashboard,
                "X-Dashboard-Assertion": sign_assertion(KEY, {"aud": "homebutler", "sub": sub, "role": role, "iat": now, "exp": now + 60})}

    def test_ha_fetches_the_settings_and_the_picture(self):
        ha = {"Authorization": "Bearer " + self.ha}
        status = self.client.get("/v2/home-assistant/frame", headers=ha).json()
        self.assertEqual((status["enabled"], status["times"]), (True, ["06:00", "18:00"]))
        answer = self.client.get(f"/v2/home-assistant/frame/{status['version']}.jpg", headers=ha)
        self.assertEqual((answer.status_code, answer.headers["content-type"], answer.content[:2]), (200, "image/jpeg", b"\xff\xd8"))
        self.assertEqual(self.client.get("/v2/home-assistant/frame/other.jpg", headers=ha).status_code, 404)
        self.assertIn(self.client.get("/v2/home-assistant/frame").status_code, (401, 403))
        self.assertIn(self.client.get("/v2/home-assistant/frame", headers={"Authorization": "Bearer " + self.dashboard}).status_code, (401, 403))

    def test_a_member_changes_the_times_and_the_card_shows_them(self):
        self.assertIsNone(self.client.get("/v2/devices", headers=self.headers()).json()["frame"])      # none configured in HA
        saved = self.client.put("/v2/frame", headers=self.headers(), json={"enabled": True, "times": ["21:15", "07:30"]})
        self.assertEqual(saved.json(), {"enabled": True, "times": ["07:30", "21:15"]})
        now = time.time()
        self.app.state.ha.frame = {"battery": 88, "asked_at": now - 40000, "shown_at": now - 39990, "next_at": now - 3700, "pending": False}
        card = self.client.get("/v2/devices", headers=self.headers()).json()["frame"]
        self.assertEqual((card["times"], card["battery"], card["late"]), (["07:30", "21:15"], 88, True))
        self.assertNotIn("pending", card)

    def test_bad_times_and_remotes_are_refused(self):
        for body in ({"enabled": True, "times": []}, {"enabled": True, "times": ["24:00"]}, {"enabled": True, "times": ["6:00"]},
                     {"enabled": True, "times": ["06:00", "06:00"]}, {"enabled": 1, "times": ["06:00"]}, {"enabled": True, "times": ["06:00\n"]},
                     {"enabled": True, "times": [f"0{h}:00" for h in range(5)]}):
            self.assertEqual(self.client.put("/v2/frame", headers=self.headers(), json=body).status_code, 422, body)
        with self.store.transaction() as s:
            remote = Remote(household_id=households.ensure(s, "A").id, name="遙控", password_hash=hash_password("1234"))
            s.add(remote); s.flush()
            sub = str(remote.id)
        self.assertEqual(self.client.put("/v2/frame", headers=self.headers(sub, "remote"),
                                         json={"enabled": False, "times": ["06:00"]}).status_code, 403)
