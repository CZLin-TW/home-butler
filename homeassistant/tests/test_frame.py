"""The e-ink frame HA hands its picture to (frame.py). HomeButler is faked; no frame and no network."""
import asyncio
from datetime import datetime, timedelta, timezone

import aiohttp
import pytest
from homeassistant.setup import async_setup_component

from custom_components.home_butler import frame as eink
from custom_components.home_butler.transport import OutboundLink

HOME = timezone(timedelta(hours=8))
JPEG = b"\xff\xd8picture"
VERSION = "20260110-0123456789ab"


def at(hour, minute=0, day=10):
    return datetime(2026, 1, day, hour, minute, tzinfo=HOME)


def test_only_a_home_address_is_accepted():
    assert eink.parse_address(" 192.168.1.20 ") == "192.168.1.20"
    assert eink.parse_address("") == eink.parse_address(None) == ""
    for bad in ("8.8.8.8", "127.0.0.1", "0.0.0.0", "frame.local", "http://192.168.1.20", "192.168.1.20:80"):
        with pytest.raises(ValueError):
            eink.parse_address(bad)


def test_the_next_visit_is_never_the_one_it_came_for():
    times = ["06:00", "18:00"]
    assert eink.next_visit(times, at(5, 0)) == at(6)
    assert eink.next_visit(times, at(5, 59)) == at(18)          # a little early is still the 06:00 visit
    assert eink.next_visit(times, at(6, 1)) == at(18)
    assert eink.next_visit(times, at(18, 1)) == at(6, day=11)
    assert eink.next_visit(["00:05"], at(23, 58)) == at(0, 5, day=12)


class Answer:
    def __init__(self, status, body):
        self.status, self.body = status, body

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    async def json(self):
        return self.body

    async def read(self):
        return self.body


class Session:
    def __init__(self):
        self.answers, self.asked = [], []

    def get(self, url, **kwargs):
        assert kwargs["headers"] == {"Authorization": "Bearer key"}
        self.asked.append(url)
        answer = self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer


def told(version=VERSION, enabled=True, times=("06:00", "18:00")):
    return Answer(200, {"enabled": enabled, "times": list(times), "version": version, "reason": ""})


def make(now, saved=None):
    session, stored, notified = Session(), [], []

    async def save(data):
        stored.append(data)

    frame = eink.Frame(session, "https://example.invalid/v2/home-assistant", "key", "192.168.1.20",
                       lambda: notified.append(1), saved, save, lambda: now[0])
    return frame, session, stored, notified


async def test_the_picture_is_downloaded_only_when_its_version_changes():
    frame, session, _, _ = make([at(5)])
    session.answers = [told(), Answer(200, JPEG), told(), told(VERSION[:-1] + "c"), Answer(200, JPEG + b"2")]
    for _ in range(3):
        await frame.read_once()
    base = "https://example.invalid/v2/home-assistant/frame"
    assert session.asked == [base, f"{base}/{VERSION}.jpg", base, base, f"{base}/{VERSION[:-1]}c.jpg"]
    assert frame.picture == JPEG + b"2"


async def test_failures_keep_the_settings_and_picture_and_are_logged_once(caplog):
    frame, session, _, _ = make([at(5)])
    session.answers = [told(times=["07:30"]), Answer(200, JPEG), aiohttp.ClientError("down"), Answer(503, None),
                       told(times=["25:00"]), Answer(200, {"times": []}), told(None, times=["07:30"]),
                       told("20260110-ba9876543210", times=["07:30"]), Answer(200, b"<html>")]
    for _ in range(7):
        await frame.read_once()
    assert frame.settings == {"enabled": True, "times": ["07:30"]}
    assert (frame.version, frame.picture) == (VERSION, JPEG)
    assert caplog.text.count("could not be read") == 2          # once for each run of failures


async def test_a_visit_shows_the_picture_and_is_done_when_the_frame_says_so():
    now = [at(5, 59)]
    frame, session, stored, notified = make(now)
    session.answers = [told(), Answer(200, JPEG)]
    await frame.read_once()
    first = await frame.pull("91", "http://192.168.1.2")
    assert (first["status"], first["type"]) == (200, "SHOW")
    assert first["data"]["next_cron_time"] == "2026-01-09T22:14:00Z"     # back in 15 minutes to check
    assert first["data"]["image_url"].startswith("http://192.168.1.2/api/home_butler/frame/image/")
    assert first["data"]["image_url"].endswith("_P.jpg")
    assert frame.snapshot() == {"battery": 91, "asked_at": int(now[0].timestamp()), "shown_at": None,
                                "next_at": int(at(18).timestamp()), "pending": True}
    await frame.shown(False)
    assert frame.snapshot()["pending"] is True
    now[0] = at(6)
    await frame.shown(True)
    assert (frame.snapshot()["shown_at"], frame.snapshot()["pending"]) == (int(at(6).timestamp()), False)
    assert len(notified) == 2
    now[0] = at(18)
    again = await frame.pull("x", "http://192.168.1.2")
    assert again["data"]["image_url"] != first["data"]["image_url"]     # a repeated name would show the old file
    assert frame.snapshot()["battery"] == 91
    restarted, *_ = make(now, stored[-1])
    assert restarted.snapshot() == frame.snapshot()


async def test_without_a_picture_for_today_the_frame_keeps_the_one_it_has():
    now = [at(6)]
    frame, session, _, _ = make(now)
    assert (await frame.pull("90", "http://h"))["status"] == 204
    assert frame.snapshot()["pending"] is True
    session.answers = [told(), Answer(200, JPEG)]
    await frame.read_once()
    now[0] = at(6, day=11)
    old = await frame.pull("90", "http://h")                            # yesterday's picture is not shown
    assert old == {"status": 204, "message": "Nothing to show", "data": {"next_cron_time": "2026-01-10T22:15:00Z"}}
    session.answers = [told("20260111-0123456789ab", enabled=False), Answer(200, JPEG)]
    await frame.read_once()
    off = await frame.pull("90", "http://h")                            # switched off: still told when to come back
    assert off["status"] == 204 and off["data"]["next_cron_time"]
    assert frame.snapshot()["pending"] is False


async def visit(frame):
    answer = await frame.pull("90", "http://h")
    told_back = datetime.strptime(answer["data"]["next_cron_time"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    return answer["status"], told_back.astimezone(HOME)


async def test_it_comes_back_once_to_check_and_then_sleeps_until_the_next_update():
    now = [at(5, 52)]
    frame, session, _, _ = make(now)
    session.answers = [told(), Answer(200, JPEG)]
    await frame.read_once()
    assert await visit(frame) == (200, at(6, 7))
    await frame.shown(True)
    now[0] = at(6, 6)
    assert await visit(frame) == (204, at(18))                          # shown: not drawn a second time
    assert (frame.snapshot()["pending"], frame.snapshot()["next_at"]) == (False, int(at(18).timestamp()))
    now[0] = at(17, 52)
    assert await visit(frame) == (200, at(18, 7))                       # the next update starts over


async def test_a_picture_that_was_not_shown_is_given_again_up_to_three_times(caplog):
    now = [at(5, 52)]
    frame, session, _, _ = make(now)
    session.answers = [told(), Answer(200, JPEG)]
    await frame.read_once()
    seen = []
    for minute in (52, 67, 82):
        now[0] = at(5) + timedelta(minutes=minute)
        seen.append(await visit(frame))
        assert frame.snapshot()["next_at"] == int(at(18).timestamp())   # HomeButler hears the planned update only
        assert frame.snapshot()["pending"] is True
    assert seen == [(200, at(6, 7)), (200, at(6, 22)), (200, at(18))]
    assert caplog.text.count("did not ask for the file") == 2
    await frame.shown(True)
    assert frame.snapshot()["pending"] is False


async def test_a_visit_later_the_same_day_gets_the_picture_even_if_it_was_shown():
    now = [at(5, 52)]
    frame, session, _, _ = make(now)
    session.answers = [told(), Answer(200, JPEG)]
    await frame.read_once()
    await visit(frame)
    await frame.shown(True)
    now[0] = at(9)                                                      # woken by hand, or set up again
    assert await visit(frame) == (200, at(9, 15))


async def test_coming_back_never_skips_an_update_that_is_sooner():
    now = [at(5, 52)]
    frame, session, _, _ = make(now)
    session.answers = [told(times=["06:00", "06:05"]), Answer(200, JPEG)]
    await frame.read_once()
    assert await visit(frame) == (200, at(6, 5))


async def test_only_the_frame_itself_is_answered(hass, hass_client_no_auth):
    frame, session, _, _ = make([at(6)])
    session.answers = [told(), Answer(200, JPEG)]
    await frame.read_once()
    assert await async_setup_component(hass, "http", {})
    eink.register(hass, frame)
    eink.register(hass, frame)                                          # a reload registers again
    client = await hass_client_no_auth()
    paths = [f"{eink.PATH}/eink_pull?battery=80", f"{eink.PATH}/eink_signal?success=1", f"{eink.PATH}/image/1_P.jpg"]
    assert [(await client.get(p)).status for p in paths] == [404, 404, 404]
    frame.address = "127.0.0.1"
    pulled = await client.get(paths[0], headers={"Accept-Encoding": "gzip"})
    assert pulled.status == 200 and "Content-Encoding" not in pulled.headers and pulled.content_length
    url = (await pulled.json())["data"]["image_url"]
    image = await client.get(url[url.index("/api/"):])
    assert frame.downloaded is True
    assert (image.status, image.content_type, image.content_length, await image.read()) == (200, "image/jpeg", len(JPEG), JPEG)
    assert await (await client.get(paths[1])).json() == {"status": 200, "message": "ok"}
    assert frame.snapshot()["pending"] is False and frame.snapshot()["battery"] == 80 and frame.downloaded is None
    eink.unregister(hass)
    assert (await client.get(paths[0])).status == 404


async def test_the_report_goes_only_to_a_backend_that_accepts_it():
    async def snapshot(capabilities):
        frames = []

        class Socket:
            async def send_json(self, frame):
                frames.append(frame)

            async def receive_json(self):
                if len(frames) == 1:
                    return {"type": "hello_ack", "protocol": 1, "capabilities": capabilities}
                link.closed = True
                return {"type": "snapshot_ack", "sequence": 1, "accepted": True}

        class Connection:
            async def __aenter__(self):
                return Socket()

            async def __aexit__(self, *args):
                return False

        class Links:
            def ws_connect(self, url, **kwargs):
                return Connection()

        link = OutboundLink(Links(), "https://example.invalid", "x" * 40, lambda: [], frame=lambda: dict(eink.EMPTY))
        await asyncio.wait_for(link.run(), 2)
        return frames[1]

    assert (await snapshot(["frame"]))["frame"] == eink.EMPTY
    assert "frame" not in await snapshot([])
