"""The Dashboard's devices: one request for the whole page, cheap enough to repeat every few seconds
(it reads only the database and the latest Home Assistant snapshot, never a cloud service), the
charts' history separately, and the AC / IR commands.

Every part carries when it was last known, so the page can say "updated N seconds ago" and mark what
is old instead of showing it as current.
"""
from __future__ import annotations

from datetime import timedelta
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select

from homebutler.api.auth import DashboardUser, dashboard_user
from homebutler.domain import areas, computers, devices, households, rooms, schedules
from homebutler.frame import service as frame
from homebutler.store.models import AcReading, Computer, ComputerMetric, Device, DeviceEntity, Household, SensorReading, utcnow

router = APIRouter(prefix="/v2")
AC_OPTIONS = {"modes": [{"value": v, "label": l} for v, l in (("cool", "冷氣"), ("heat", "暖氣"), ("dry", "除濕"), ("fan_only", "送風"),
                                                               ("heat_cool", "自動"))],
              "fan_speeds": [{"value": v, "label": l} for v, l in devices.FAN_LABELS.items()], "temperature": {"min": 16, "max": 30}}


def _devices(session, kind, household_id):
    rows = session.execute(select(Device, DeviceEntity).join(DeviceEntity, DeviceEntity.device_id == Device.id)
                           .where(Device.kind == kind, Device.household_id == household_id, Device.removed_at.is_(None), DeviceEntity.removed_at.is_(None))
                           .order_by(Device.name, DeviceEntity.id))
    found: dict[int, tuple] = {}
    for device, entity in rows:
        found.setdefault(device.id, (device, []))[1].append(entity)
    return list(found.values())


def _default(session, request: Request) -> int:
    """The household everything without a floor of its own belongs to: presence sensors on no known floor, and
    the computers, automations, theater and dehumidifiers, which are not divided."""
    return households.ensure(session, request.app.state.settings.default_household).id


def _frame(session, link, now) -> dict | None:
    """The e-ink frame's card; None until HA has one configured."""
    report = link.frame_report()
    if report is None:
        return None
    chosen = frame.settings(session)
    return {**chosen, **{k: report[k] for k in ("battery", "shown_at", "next_at")}, "late": frame.late(report, chosen["enabled"], now)}


def page(request: Request, household_id: int) -> dict:
    app = request.app
    state, now = app.state.ha.state(), utcnow()
    zone = ZoneInfo(app.state.settings.timezone)
    climates = {c["id"]: c for c in state["climates"]}
    buttons = {b["id"]: b for b in state["ir_buttons"]}
    live = devices.sensor_values(state)
    with app.state.store.transaction() as s:
        settings = devices.settings_by_name(s)
        default = _default(s, request)
        floors = {h.ha_floor_id: h.id for h in s.scalars(select(Household).where(Household.ha_floor_id.is_not(None)))}
        presence = [o for o in state["observations"] if floors.get(o.get("floor_id"), default) == household_id]
        acs = [{"name": d.name, "location": d.area, **devices.ac_view(next((climates.get(e.ha_id) for e in es if e.role == "climate"), None))}
               for d, es in _devices(s, "ac", household_id)]
        irs = [{"name": d.name, "location": d.area,
                "buttons": [{"label": e.label, "available": bool(buttons.get(e.ha_id, {}).get("available"))}
                            for e in devices.ordered_buttons(es, state)]}
               for d, es in _devices(s, "ir", household_id)]
        sensors = [{"name": d.name, "location": d.area, "available": bool(live.get(d.name)),
                    **devices.adjusted(live.get(d.name, {}), settings.get(d.name))} for d, _ in _devices(s, "sensor", household_id)]
        area_states = areas.views(s, state, household_id)
        machines = [{"id": c.id, "hostname": c.hostname, "ip": c.ip, "cpu_model": c.cpu_model, "gpu_model": c.gpu_model,
                     "online": computers.online(c, now), "last_heartbeat_at": c.last_heartbeat_at, "current": c.current}
                    for c in s.scalars(select(Computer).order_by(Computer.id))] if household_id == default else []
        planned = [schedules.as_dict(x, zone) for x in schedules.visible(s, household_id)]
        auto_off = schedules.auto_off_view(s, state, now, zone, household_id)
        shared = household_id == default
        eink = _frame(s, app.state.ha, now) if shared else None
    module = app.state.modules.get("dehumidifier")
    dehumidifiers = (module.views() if shared else []) if module else None
    with app.state.store.transaction() as s:
        ordered = rooms.ordered(s, household_id, [x["location"] for x in acs + irs + sensors + (dehumidifiers or [])]
                                + [a["name"] for a in area_states])
    return {"generated_at": now, "rooms": ordered,
            "home_assistant": {k: state[k] for k in ("connected", "online", "received_at", "age_seconds", "stale_after_seconds", "capabilities")},
            "acs": acs, "irs": irs, "areas": area_states, "sensors": sensors, "presence": presence,
            "dehumidifiers": dehumidifiers, "computers": machines,
            "schedules": planned, "auto_off": auto_off, "automations": app.state.ha.automation_log() if shared else None,
            "frame": eink, "theater": shared,
            "options": {"ac": AC_OPTIONS, "schedule_targets": sorted(app.state.schedule_targets)}}


@router.get("/devices")
def devices_page(request: Request, user: DashboardUser = Depends(dashboard_user)):
    view = page(request, user.household_id)
    if user.member is None:
        del view["presence"]      # who is in which room is for the family, not the remote
        for area in view["areas"]:
            area.pop("occupied", None)
    return view


class RoomOrder(BaseModel):
    model_config = ConfigDict(extra="forbid")
    rooms: list[str] = Field(max_length=100)


@router.put("/rooms/order")
def save_room_order(body: RoomOrder, request: Request, user: DashboardUser = Depends(dashboard_user)):
    """The household's room order, first to last. Members only: the order is shared by the whole family."""
    if user.member is None:
        raise HTTPException(403, "遙控器不能調整房間順序")
    names = [n.strip() for n in body.rooms]
    if any(not n or len(n) > 100 for n in names) or len(set(names)) != len(names):
        raise HTTPException(422, "房間名稱不可空白或重複")
    with request.app.state.store.transaction() as s:
        rooms.save(s, user.household_id, names)
    return {"rooms": names}


SENSOR_FIELDS = ("t", "temperature", "humidity", "co2", "light_level")
AC_FIELDS = ("t", "power", "mode", "temperature", "fan")
COMPUTER_FIELDS = ("t", "cpu_pct", "ram_pct", "gpu_pct", "cpu_temp", "gpu_temp", "soc_temp",
                   "mem_pressure_pct", "mem_pressure_level", "power_w")


def _reading(row, part: str) -> dict:
    return {k: getattr(row, k) for k in (SENSOR_FIELDS if part == "sensors" else AC_FIELDS)}


@router.get("/history")
def history(request: Request, hours: int = 24, parts: str = "areas,sensors,acs,computers,dehumidifiers",
            user: DashboardUser = Depends(dashboard_user)):
    """`parts` limits what is sent (computers report every minute, so theirs is the largest).
    `areas` brings `occupancy` with it, for members only."""
    if not 1 <= hours <= 24 * 31:
        raise HTTPException(422, "hours 需介於 1 至 744")
    wanted = set(parts.split(","))
    since = utcnow() - timedelta(hours=hours)
    out = {"areas": {}, "sensors": {}, "acs": {}, "computers": {}, "dehumidifiers": {}}
    with request.app.state.store.transaction() as s:
        shared = user.household_id == _default(s, request)
        if user.member is not None:
            out["occupancy"] = {}
        for area in areas.of_household(s, user.household_id) if "areas" in wanted else []:
            rows = areas.readings_since(s, area, since)
            if rows:
                out["areas"][area.name] = rows
            changes = areas.occupancy_since(s, area, since) if user.member is not None else []
            if changes:
                out["occupancy"][area.name] = changes
        # One device at a time, so each query walks the (device, t) index rather than the whole table.
        if "sensors" in wanted or "acs" in wanted:
            for device in list(s.scalars(select(Device).where(Device.kind.in_(("sensor", "ac")), Device.household_id == user.household_id)
                                         .order_by(Device.id))):
                model, part = (SensorReading, "sensors") if device.kind == "sensor" else (AcReading, "acs")
                if part not in wanted:
                    continue
                rows = list(s.scalars(select(model).where(model.device_id == device.id, model.t >= since).order_by(model.t)))
                if rows:
                    out[part][device.name] = [_reading(r, part) for r in rows]
        if "computers" in wanted and shared:
            for computer_id in list(s.scalars(select(Computer.id).order_by(Computer.id))):
                rows = list(s.scalars(select(ComputerMetric).where(ComputerMetric.computer_id == computer_id,
                                                                   ComputerMetric.t >= since).order_by(ComputerMetric.t)))
                if rows:
                    out["computers"][str(computer_id)] = [{k: getattr(r, k) for k in COMPUTER_FIELDS} for r in rows]
    module = request.app.state.modules.get("dehumidifier")
    if module and shared and "dehumidifiers" in wanted:
        out["dehumidifiers"] = module.history(since)
    return out


class AcCommand(BaseModel):
    model_config = ConfigDict(extra="forbid")
    power: str | None = None
    temperature: float | None = None
    mode: str | None = None
    fan_speed: str | None = None


class IrCommand(BaseModel):
    model_config = ConfigDict(extra="forbid")
    button: str = Field(min_length=1, max_length=60)


def _send(request: Request, kind: str, name: str, params: dict) -> dict:
    target = request.app.state.schedule_targets[kind]
    with request.app.state.store.transaction() as s:
        try:
            _, clean = target.check(s, name, params)
        except schedules.Invalid as error:
            raise HTTPException(409, str(error)) from None
    result = target.run(name, clean)
    if result.get("status") == "success":
        if kind == "ac":
            try:
                request.app.state.scheduler.reconcile()       # its automatic shutdown shows on the next read
            except Exception:
                pass
        return {"status": "success", "message": result.get("message", "")}
    # Unknown means it may have happened: the caller must not retry on its own.
    raise HTTPException(504 if result.get("status") == "unknown" else 502, result.get("message") or "指令失敗")


@router.post("/devices/ac/{name}")
def ac_command(name: str, body: AcCommand, request: Request, user: DashboardUser = Depends(dashboard_user)):
    return _send(request, "ac", name, body.model_dump(exclude_none=True))


@router.post("/devices/ir/{name}")
def ir_command(name: str, body: IrCommand, request: Request, user: DashboardUser = Depends(dashboard_user)):
    return _send(request, "ir", name, {"button": body.button})
