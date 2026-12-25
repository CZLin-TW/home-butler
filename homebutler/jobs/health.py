"""Health alerts on LINE, every 5 minutes. They only watch; nothing here controls a device.

Checks (each on its own; one failing never skips the others):
- each computer that reports its health: silent for more than AGENT_OFFLINE_ALERT_SECONDS (15 min); one that
  reports through HA is not judged while HA is away (that alert covers it);
- Home Assistant's connection to this service: down for more than 15 minutes (new: HA is now the only
  way to the devices, so its absence matters more than any one computer);
- the small unattended services on a machine HA reads (its "watchdogs"): one of them unhealthy for more than
  30 minutes (2026-12-11: the phone's way into the home Mac lost its login and no one knew for 16 hours).
  Judged only on a fresh report; one that is paused on purpose is not judged;
- the theater relay: 3 failed status reads in a row, checked only while HA is online and offers it;
- presence: any occupancy sensor HA shares (the camera zones, the room groups) unavailable for more than
  15 minutes while HA itself is connected (2026-10-26: the camera sat waiting for a manual reconnect for
  19 hours and no one knew; the living room's automations were idle all that time);
- HA's own system health: its Supervisor calls the system unhealthy for more than 30 minutes (2026-11: an
  update rolled back on 10/29 and every automatic update stayed blocked for nine days; HA otherwise ran
  normally, so no one noticed). Judged only while HA is connected and says (home_butler 1.13.0 and later);
- the e-ink frame, once HA has one: an update over an hour late to reach its screen (it shows yesterday's
  weather without looking broken), and its battery under 20% (fine again from 30%, its reading wavers).
  Judged only while HA is connected;
- the daily backup: no success for 30 hours.

Only a change between fine and not fine is announced (LINE's free plan allows 200 pushes a month, and
these run 288 times a day). The marker ("ok" or "bad:<when first seen>") is stored after the push went
out, so a failed push is retried and the recovery message can say how long it lasted. A check seen for
the first time and fine says nothing. Recipients: members who asked for alerts, else everyone active.
"""
from __future__ import annotations

import logging
from datetime import datetime, timedelta

from sqlalchemy import select

from homebutler.domain import computers, members, system_state
from homebutler.frame import service as frame
from homebutler.store.models import Computer

log = logging.getLogger("homebutler.jobs.health")
HA_GRACE = timedelta(minutes=15)
PRESENCE_GRACE = timedelta(minutes=15)
THEATER_STREAK = 3
UNHEALTHY_GRACE = timedelta(minutes=30)
WATCHDOG_GRACE = timedelta(minutes=30)
FRAME_BATTERY_LOW, FRAME_BATTERY_FINE = 20, 30
# What each service is for and what a person can do; one not listed is shown by its name.
WATCHDOGS = {
    "funnel": ("外網通道看門狗", ""),
    "ha-core": ("HA 看門狗", ""),
    "ha-webhook-relay": ("SwitchBot 推送轉送", ""),
    "mac-metrics": ("電腦監控", ""),
    "backup": ("每日備份", ""),
    "claude-remote": ("Claude 手機遙控", "多半是登入過期：在那台電腦執行 claude auth login 重新登入，約半分鐘後自己恢復"),
}
# Supervisor's reasons, in words; others are shown as HA names them.
UNHEALTHY_REASONS = {
    "update_rollback": "上次的更新失敗、已退回舊版",
    "supervisor": "管理程式（Supervisor）更新失敗",
    "data_filesystem_check_error": "資料磁碟的檔案系統檢查失敗（多半是斷電留下的）",
    "os_filesystem_check_error": "系統磁碟的檔案系統檢查失敗",
    "oserror_bad_message": "磁碟讀寫錯誤",
    "docker": "Docker 設定不對",
    "setup": "啟動設定失敗",
}


def humanize(seconds) -> str:
    if seconds is None:
        return "未知時間"
    seconds = max(0, int(seconds))
    days, rest = divmod(seconds, 86400)
    hours, rest = divmod(rest, 3600)
    if days:
        return f"{days} 天 {hours} 小時"
    if hours:
        return f"{hours} 小時 {rest // 60} 分"
    return f"{rest // 60} 分鐘"


class Health:
    def __init__(self, store, link, push, zone, clock, offline_seconds: int = 900, backup=None, theater=None):
        """`push(line_user_id, text)` raises if not sent; `theater()` raises unless the relay answered."""
        self.store, self.link, self.push, self.zone, self.clock = store, link, push, zone, clock
        self.offline = timedelta(seconds=max(300, offline_seconds))
        self.backup, self.theater = backup, theater
        self.theater_failures = 0
        self.ha_lost_at: datetime | None = None
        self.presence_lost: dict[str, datetime] = {}     # sensor name -> first seen unavailable
        self.unhealthy_since: datetime | None = None
        self.watchdogs_down: dict[str, datetime] = {}    # state key -> first seen unhealthy

    def _report(self, key: str, bad: bool, bad_text: str, ok_text) -> None:
        now = self.clock()
        with self.store.transaction() as s:
            previous = system_state.get(s, "health:" + key)
            recipients = [m.line_user_id for m in members.alert_recipients(s)]
        was_bad = previous.startswith("bad")
        if previous and was_bad == bad:
            return
        marker = f"bad:{int(now.timestamp())}" if bad else "ok"
        if previous or bad:
            outage = None
            if was_bad and not bad:
                try:
                    outage = now.timestamp() - float(previous.partition(":")[2])
                except ValueError:
                    pass
            text = bad_text if bad else ok_text(outage)
            delivered = 0
            for target in recipients:
                try:
                    self.push(target, text)
                    delivered += 1
                except Exception:
                    log.warning("alert to one member not delivered")
            if recipients and not delivered:
                return                         # nothing went out: try again next time
        with self.store.transaction() as s:
            system_state.set_(s, "health:" + key, marker)

    def computers(self) -> None:
        now = self.clock()
        with self.store.transaction() as s:
            found = [(c.id, c.hostname or "電腦", c.last_heartbeat_at, c.source) for c in s.scalars(select(Computer))]
        ha_up = self.link.online()
        for computer_id, name, last, source in found:
            if last is None or (source and not ha_up):
                continue                       # reported through HA: HA's own alert covers its absence
            silent = now - last
            self._report(f"computer:{computer_id}", silent > self.offline,
                         f"🔴 電腦監控失聯\n\n{name}\n最後回報：{last.astimezone(self.zone).strftime('%m/%d %H:%M')}"
                         f"（{humanize(silent.total_seconds())}前）\n\n處理：確認那台電腦開著、監控程式在執行",
                         lambda outage, name=name: f"🟢 電腦監控恢復\n\n{name}\n失聯約 {humanize(outage)}")

    def home_assistant(self) -> None:
        now = self.clock()
        if self.link.online():
            self.ha_lost_at = None
            self._report("home_assistant", False, "", lambda outage: f"🟢 Home Assistant 已重新連上\n\n中斷約 {humanize(outage)}")
            return
        self.ha_lost_at = self.ha_lost_at or now
        if now - self.ha_lost_at >= HA_GRACE:
            self._report("home_assistant", True,
                         "🔴 Home Assistant 已超過 15 分鐘沒有連上 HomeButler\n\n"
                         "這段期間看不到也控制不了家電，排程會等到恢復（超過兩小時的會過期）。\n"
                         "處理：確認家裡的網路與 Mac mini、HA 是否正常", lambda outage: "")

    def presence(self) -> None:
        if not self.link.online():
            self.presence_lost = {}        # HA's own alert covers this, and no sensor can be judged
            return
        now = self.clock()
        down = [o["name"] for o in self.link.state().get("observations", [])
                if o.get("kind") == "occupancy" and not o.get("available")]
        self.presence_lost = {name: self.presence_lost.get(name, now) for name in down}
        long = [name for name, since in self.presence_lost.items() if now - since >= PRESENCE_GRACE]
        if long:
            self._report("presence", True,
                         f"🔴 空間感測無法使用\n\n{'、'.join(long)}\n已超過 15 分鐘沒有資料，這段期間依它動作的自動化（開關燈、冷氣）不會觸發。\n\n"
                         "處理：打開 Floor Presence 頁面看主相機；顯示需要手動連線時，按「使用已儲存帳密連線」", lambda outage: "")
        elif not down:
            self._report("presence", False, "", lambda outage: f"🟢 空間感測恢復\n\n中斷約 {humanize(outage)}")

    def ha_system(self) -> None:
        reasons = self.link.system_unhealthy()
        if reasons is None:
            self.unhealthy_since = None    # HA away (its own alert covers that) or an HA that does not say
            return
        if not reasons:
            self.unhealthy_since = None
            self._report("ha_system", False, "", lambda outage: f"🟢 Home Assistant 系統恢復健康\n\n從通知起約 {humanize(outage)}")
            return
        now = self.clock()
        self.unhealthy_since = self.unhealthy_since or now
        if now - self.unhealthy_since >= UNHEALTHY_GRACE:
            words = "、".join(UNHEALTHY_REASONS.get(r, r) for r in reasons)
            self._report("ha_system", True,
                         f"⚠️ Home Assistant 回報系統「不健康」\n\n原因：{words}\n"
                         "HA 和自動化照常運作，但它的自動更新（系統、應用程式、核心）會全部停住。\n\n"
                         "處理：請 Claude 查看（ha resolution info）；更新失敗退回的，通常手動更新一次就好",
                         lambda outage: "")

    def watchdogs(self) -> None:
        if not self.link.online():
            self.watchdogs_down = {}       # no fresh report: HA's own alert covers this
            return
        now = self.clock()
        with self.store.transaction() as s:
            found = [(c.id, c.hostname or "電腦", (c.current or {}).get("watchdogs") or [])
                     for c in s.scalars(select(Computer)) if c.source and computers.online(c, now)]
        down = {}
        for computer_id, host, services in found:
            for service in services:
                name = service["name"]
                key = f"watchdog:{computer_id}:{name}"
                label, remedy = WATCHDOGS.get(name, (name, ""))
                if service.get("paused"):
                    continue
                if service["healthy"]:
                    self._report(key, False, "", lambda outage, label=label: f"🟢 背景服務恢復：{label}\n\n從通知起約 {humanize(outage)}")
                    continue
                down[key] = self.watchdogs_down.get(key, now)
                if now - down[key] >= WATCHDOG_GRACE:
                    self._report(key, True, f"🔴 背景服務異常：{label}\n\n{host}\n已超過 30 分鐘不正常\n\n"
                                            f"處理：{remedy or '請 Claude 查看那台電腦的背景服務狀態'}", lambda outage: "")
        self.watchdogs_down = down

    def theater_relay(self) -> None:
        if self.theater is None or not self.link.can("theater_relay"):
            self.theater_failures = 0
            return
        try:
            self.theater()
            self.theater_failures, reason = 0, ""
        except Exception as error:
            self.theater_failures += 1
            reason = str(error)[:120] or type(error).__name__
            if self.theater_failures < THEATER_STREAK:
                return
        self._report("theater", bool(reason), f"🔴 劇院服務無回應\n\nHA 在線，但劇院狀態連續讀取失敗\n錯誤：{reason}",
                     lambda outage: f"🟢 劇院服務恢復\n\n無回應約 {humanize(outage)}")

    def eink_frame(self) -> None:
        report = self.link.frame_report() if self.link.online() else None
        if report is None:
            return
        with self.store.transaction() as s:
            enabled = frame.settings(s)["enabled"]
        if enabled:
            shown = (datetime.fromtimestamp(report["shown_at"], self.zone).strftime("%m/%d %H:%M") if report["shown_at"] else "從未")
            self._report("frame", frame.late(report, True, self.clock()),
                         f"🔴 電子相框沒有更新\n\n上次更新：{shown}\n已超過更新時間 1 小時\n\n處理：確認相框有電、連得到家裡的 Wi-Fi",
                         lambda outage: f"🟢 電子相框恢復更新\n\n從通知起約 {humanize(outage)}")
        battery = report["battery"]
        if battery is not None and (battery < FRAME_BATTERY_LOW or battery >= FRAME_BATTERY_FINE):
            self._report("frame_battery", battery < FRAME_BATTERY_LOW, f"🔴 電子相框電量剩 {battery}%\n\n處理：請充電",
                         lambda outage: f"🟢 電子相框電量恢復（{battery}%）")

    def backups(self) -> None:
        if self.backup is None:
            return
        reason = self.backup.last_error or "還沒有任何一次成功"
        self._report("backup", self.backup.stale(),
                     f"⚠️ HomeButler 的資料庫備份已超過 30 小時沒有成功（{reason}）。"
                     "請確認 Google 雲端硬碟的備份資料夾與 homebutler-backup.json.gz 還在、仍共用給服務帳號。",
                     lambda outage: "✅ HomeButler 的資料庫備份恢復正常。")

    def run(self) -> None:
        for check in (self.computers, self.home_assistant, self.presence, self.ha_system, self.watchdogs, self.theater_relay,
                      self.eink_frame, self.backups):
            try:
                check()
            except Exception:
                log.exception("health check %s failed", check.__name__)
