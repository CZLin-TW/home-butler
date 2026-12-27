"""The e-ink picture frame (BLOOMIN8): HA hands it the picture HomeButler drew, and tells it when to come back.

The frame sleeps and cannot be reached; it wakes at the time it was last told and asks for
`<upstream_url>/eink_pull`, downloads the picture named in the answer, and reports `/eink_signal` once it is on
the screen. So the settings and the picture are fetched from HomeButler ahead of time and the frame is answered
at once from memory. HomeButler hears how the last visit went with the snapshots.

A visit can fail without a word (2026-12-27: it took the answer and never reported), and the frame sleeps until
the time in that answer. So with every picture it is told to come back shortly: by then the picture is on the
screen and it is sent to sleep until the next update, or it is given the picture again.

The frame has no way to authenticate: only its own (fixed) address is answered, everyone else gets 404.
Protocol, limits and how to point a frame here for the first time: homeassistant/README.md「電子相框」.
"""
from __future__ import annotations

import asyncio
from datetime import datetime, time as clock_time, timedelta, timezone
import ipaddress
import logging
import re
import time

import aiohttp
from aiohttp import web
from homeassistant.components.http import KEY_HASS, HomeAssistantView

_LOGGER = logging.getLogger(__name__)
HOLDER = "home_butler_frame"           # hass.data: the frame the views answer for; views cannot be unregistered
PATH = "/api/home_butler/frame"
INTERVAL = 600
TIMEOUT = 60                           # the first download of a version waits for the backend to draw it
MAX_BYTES = 1_000_000                  # the frame failed on 1.3 MB and managed 0.87 MB
EARLY = timedelta(minutes=10)          # it may come a little early; that visit is still the planned one
CHECK = timedelta(minutes=15)          # after a picture it comes back this soon, in case it was not shown
TRIES = 3                              # visits per update that may ask for another; also ends a loop of early wakes
DEFAULT = {"enabled": True, "times": ["06:00", "18:00"]}
EMPTY = {"battery": None, "asked_at": None, "shown_at": None, "next_at": None, "pending": False}
VERSION = re.compile(r"\d{8}-[0-9a-f]{12}")


def parse_address(text: str) -> str:
    """The frame's home address, or "" for no frame. Raises ValueError on anything else."""
    text = (text or "").strip()
    if not text:
        return ""
    address = ipaddress.IPv4Address(text)
    if not address.is_private or address.is_loopback or address.is_unspecified:
        raise ValueError("Frame: its home network address only")
    return str(address)


def next_visit(times: list[str], now: datetime) -> datetime:
    """The first update time after this visit, in the zone of `now`."""
    after = now + EARLY
    days = [after.date() + timedelta(days=n) for n in (0, 1)]
    return min(moment for day in days for text in times
               if (moment := datetime.combine(day, clock_time.fromisoformat(text), now.tzinfo)) > after)


class Frame:
    """`saved` is what the last run stored, `save` an async function storing it, `now` the time at home."""

    def __init__(self, session, url, key, address, notify, saved, save, now, interval=INTERVAL):
        self.session, self.url, self.key, self.address = session, url, key, address
        self.notify, self.save, self.now, self.interval = notify, save, now, interval
        self.settings = {**DEFAULT, **((saved or {}).get("settings") or {})}
        self.state = {**EMPTY, **((saved or {}).get("state") or {})}
        self.version: str | None = None
        self.picture: bytes | None = None
        self.failing = False
        self.tries = 0                      # visits for the current update
        self.downloaded: bool | None = None  # whether the picture last offered was fetched; None: nothing to tell

    async def _get(self, path: str, read):
        async with self.session.get(self.url + path, headers={"Authorization": f"Bearer {self.key}"},
                                    timeout=aiohttp.ClientTimeout(total=TIMEOUT), allow_redirects=False) as answer:
            if answer.status != 200:
                raise ValueError(f"HTTP {answer.status}")
            return await read(answer)

    async def read_once(self) -> None:
        """Bring the settings and picture up to date. Failing keeps both; the picture is only used on its day."""
        try:
            told = await self._get("/frame", lambda answer: answer.json())
            settings = {"enabled": bool(told["enabled"]), "times": [str(t) for t in told["times"]]}
            next_visit(settings["times"], self.now())           # refuses times it could not plan with
            if settings != self.settings:
                self.settings = settings
                await self._store()
            version = told["version"]
            if version is not None and version != self.version:
                if not VERSION.fullmatch(version):
                    raise ValueError("Unexpected version")
                picture = await self._get(f"/frame/{version}.jpg", lambda answer: answer.read())
                if not picture.startswith(b"\xff\xd8") or len(picture) > MAX_BYTES:
                    raise ValueError("Not a picture the frame can show")
                self.version, self.picture = version, picture
        except (aiohttp.ClientError, asyncio.TimeoutError, ValueError, KeyError, TypeError, AttributeError):
            if not self.failing:
                _LOGGER.warning("The frame's picture could not be read from HomeButler")
            self.failing = True
            return
        if self.failing:
            _LOGGER.info("The frame's picture is readable again")
        self.failing = False

    async def run(self) -> None:
        while True:
            await self.read_once()
            await asyncio.sleep(self.interval)

    async def _store(self) -> None:
        await self.save({"settings": self.settings, "state": self.state})

    async def _changed(self, **changes) -> None:
        self.state = {**self.state, **changes}
        self.notify()
        await self._store()

    async def pull(self, battery: str | None, origin: str) -> dict:
        """The frame woke. Always answers with the next visit: without one it would stop coming.
        `next_at` is the next planned update; coming back to check in between stays between HA and the frame."""
        now = self.now()
        following = next_visit(self.settings["times"], now)
        enabled = self.settings["enabled"]
        before = self.state
        if self.downloaded is not None:
            _LOGGER.warning("The frame was given a picture and never said it was shown; it %s the file",
                            "asked for" if self.downloaded else "did not ask for")
            self.downloaded = None
        again = (before["asked_at"] is not None and before["next_at"] == int(following.timestamp())
                 and timedelta() <= now - datetime.fromtimestamp(before["asked_at"], now.tzinfo) < 2 * CHECK)
        self.tries = self.tries + 1 if again else 1
        done = again and before["shown_at"] is not None and before["shown_at"] >= before["asked_at"]
        wanted = enabled and not done
        ready = wanted and self.picture is not None and self.version[:8] == f"{now:%Y%m%d}"
        if wanted and not ready:
            _LOGGER.warning("The frame came but there is no picture for today; it keeps the one it has")
        level = int(battery) if battery and battery.isascii() and battery.isdigit() and int(battery) <= 100 else self.state["battery"]
        await self._changed(battery=level, asked_at=int(now.timestamp()), next_at=int(following.timestamp()), pending=wanted)
        back = min(now + CHECK, following) if wanted and self.tries < TRIES else following
        data = {"next_cron_time": back.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")}
        if not ready:
            return {"status": 204, "message": "Nothing to show", "data": data}
        self.downloaded = False
        # A name it has seen before makes it show the file it kept, so every visit gets a new one.
        data["image_url"] = f"{origin}{PATH}/image/{int(now.timestamp() * 1000)}_P.jpg"
        return {"status": 200, "type": "SHOW", "message": "Weather", "data": data}

    async def shown(self, success: bool) -> None:
        self.downloaded = None
        if success:
            await self._changed(shown_at=int(self.now().timestamp()), pending=False)
        else:
            _LOGGER.warning("The frame could not show the picture")

    def snapshot(self) -> dict:
        return self.state


class _View(HomeAssistantView):
    requires_auth = False

    def _frame(self, request) -> Frame:
        frame = request.app[KEY_HASS].data.get(HOLDER)
        if frame is None or request.remote != frame.address:
            raise web.HTTPNotFound
        return frame


class PullView(_View):
    url = f"{PATH}/eink_pull"
    name = "api:home_butler:frame:pull"

    async def get(self, request):
        frame = self._frame(request)
        # Plain responses with a length: the frame reads neither compressed nor chunked ones.
        return web.json_response(await frame.pull(request.query.get("battery"), str(request.url.origin())))


class SignalView(_View):
    url = f"{PATH}/eink_signal"
    name = "api:home_butler:frame:signal"

    async def get(self, request):
        await self._frame(request).shown(request.query.get("success") == "1")
        return web.json_response({"status": 200, "message": "ok"})


class ImageView(_View):
    url = PATH + "/image/{name}"
    name = "api:home_butler:frame:image"

    async def get(self, request, name):
        frame = self._frame(request)
        if frame.picture is None:
            raise web.HTTPNotFound
        if frame.downloaded is not None:
            frame.downloaded = True
        return web.Response(body=frame.picture, content_type="image/jpeg")


def register(hass, frame: Frame) -> None:
    if HOLDER not in hass.data:
        for view in (PullView, SignalView, ImageView):
            hass.http.register_view(view())
    hass.data[HOLDER] = frame


def unregister(hass) -> None:
    hass.data[HOLDER] = None           # the key stays: the views are registered once per HA run
