"""What the e-ink frame shows and when: the family's settings, the picture for today, and whether it is stuck.

HA asks for the settings and the picture's version every few minutes and downloads the picture when the
version changed; the frame wakes by itself at the times set here and takes it from HA. So the picture is
always made ahead of time, and one that cannot be made leaves the frame showing what it had.
"""
from __future__ import annotations

import hashlib
import json
import logging
import threading
from datetime import date, datetime, timedelta

from homebutler.domain import system_state
from homebutler.frame import poster

log = logging.getLogger("homebutler.frame")
SETTINGS, TODAY = "frame:settings", "frame:today"
DEFAULT_TIMES = ("06:00", "18:00")          # half an hour after the agency's 05:30 and 17:30 forecasts
LATE = timedelta(hours=1)


class Unavailable(Exception):
    """No picture can be made now; the message says why."""


def symbol(text: str) -> str | None:
    """The agency's description of the weather as one of the poster's symbols; None if it says nothing known."""
    text = str(text or "")
    if "雪" in text:
        return "snow"
    if "雷" in text:
        return "thunderstorm"
    if "雨" in text:
        return "showers" if not text.startswith("陰") and any(w in text for w in ("陣雨", "短暫", "局部", "午後")) else "rain"
    if any(w in text for w in ("霧", "靄", "霾")):
        return "fog"
    if text.startswith("陰"):
        return "overcast"
    if "晴" in text:
        return "partly_cloudy" if "多雲" in text else "sunny"
    return "cloudy" if "多雲" in text else None


def settings(session) -> dict:
    try:
        saved = json.loads(system_state.get(session, SETTINGS, "{}"))
    except ValueError:
        saved = {}
    return {"enabled": bool(saved.get("enabled", True)), "times": list(saved.get("times") or DEFAULT_TIMES)}


def save_settings(session, enabled: bool, times: list[str]) -> dict:
    value = {"enabled": enabled, "times": sorted(times)}
    system_state.set_(session, SETTINGS, json.dumps(value))
    return value


def late(report: dict | None, enabled: bool, now: datetime) -> bool:
    """Over an hour past an update that has not reached the screen: the frame did not come back when it was
    told to, or it came and the picture was never shown. A frame that has not come even once is not late."""
    if not enabled or not report or report["next_at"] is None:
        return False
    limit = now.timestamp() - LATE.total_seconds()
    return report["next_at"] < limit or bool(report["pending"] and (report["asked_at"] or 0) < limit)


class Frame:
    def __init__(self, store, weather, zone, now=None):
        self.store, self.weather = store, weather
        self.now = now or (lambda: datetime.now(zone))
        self.lock = threading.Lock()
        self.made: tuple[str, bytes] | None = None         # version, JPEG

    def _day(self, when: date) -> dict:
        found = self.weather.summary_data(when.isoformat())
        if "error" in found:
            raise Unavailable(str(found["error"]))
        day = {"low": found["min_t"], "high": found["max_t"], "rain": found["pop"], "weather": symbol(found["wx"])}
        missing = [name for name, value in day.items() if value is None]
        if missing:
            raise Unavailable(f"預報缺少 {'、'.join(missing)}（{found['wx']}）")
        return {**day, "whole_day": found["whole_day"]}

    def _whole_range(self, today: date, day: dict) -> dict:
        """The day's temperatures from morning to night. As the day passes the agency drops the periods
        already over, so what the last forecast of the whole day said is remembered and kept in."""
        low, high = day["low"], day["high"]
        with self.store.transaction() as s:
            if day["whole_day"]:
                system_state.set_(s, TODAY, json.dumps({"date": today.isoformat(), "low": low, "high": high}))
            else:
                try:
                    kept = json.loads(system_state.get(s, TODAY, "{}"))
                except ValueError:
                    kept = {}
                if kept.get("date") == today.isoformat():
                    low, high = min(low, kept["low"]), max(high, kept["high"])
        return {"low": low, "high": high, "rain": day["rain"], "weather": day["weather"]}

    def content(self) -> tuple[str, date, dict, dict]:
        """The version, the date and both days; raises Unavailable. The version changes with what is shown."""
        if self.weather is None:
            raise Unavailable("沒有設定天氣來源")
        today = self.now().date()
        first = self._whole_range(today, self._day(today))
        second = {k: v for k, v in self._day(today + timedelta(days=1)).items() if k != "whole_day"}
        digest = hashlib.sha256(json.dumps([first, second], sort_keys=True).encode()).hexdigest()[:12]
        return f"{today:%Y%m%d}-{digest}", today, first, second

    def status(self) -> dict:
        """For HA: the settings, and the version of today's picture (None when there is none, with the reason)."""
        with self.store.transaction() as s:
            answer = settings(s)
        try:
            return {**answer, "version": self.content()[0], "reason": ""}
        except Unavailable as error:
            log.warning("no picture for the frame: %s", error)
            return {**answer, "version": None, "reason": str(error)}

    def picture(self, version: str) -> bytes | None:
        """The JPEG of that version; None when it is no longer the current one (HA asks again)."""
        with self.lock:
            if self.made and self.made[0] == version:
                return self.made[1]
            try:
                current, today, first, second = self.content()
            except Unavailable:
                return None
            if current != version:
                return None
            self.made = version, poster.jpeg(today, first, second)
            return self.made[1]
