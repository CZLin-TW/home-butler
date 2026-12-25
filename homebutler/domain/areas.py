"""Areas and their state (temperature, humidity, CO2, whether someone is there), as Home Assistant works
them out with one group per area. Like the device list this is a mirror: which areas exist, what they are
called and which kinds each one has follow HA, judged only while HA is online and says (an older
integration does not). `ha_id` identifies an area, so renaming it keeps its history.

The spreadsheet's sensor offsets are not applied here: an area's value is its group's.
"""
from __future__ import annotations

from datetime import datetime

from sqlalchemy import select
from sqlalchemy.orm import Session

from homebutler.store.db import Store
from homebutler.store.models import Area, AreaOccupancy, AreaReading, utcnow

MEASURED = ("temperature", "humidity", "co2")


def sync(session: Session, state: dict, floors: dict[str, int], default: int) -> None:
    """Bring the areas in line with what HA shares; `floors` maps an HA floor to its household."""
    if not state["online"] or state.get("areas") is None:
        return
    existing = {a.ha_id: a for a in session.scalars(select(Area))}
    now, seen = utcnow(), set()
    for item in state["areas"]:
        area = existing.get(item["id"])
        if area is None:
            area = Area(ha_id=item["id"])
            session.add(area)
        area.name, area.ha_floor_id, area.kinds = item["name"], item["floor_id"], sorted(item["readings"])
        area.household_id = floors.get(item["floor_id"], default)
        area.last_seen_at, area.removed_at = now, None
        seen.add(item["id"])
    for ha_id, area in existing.items():
        if ha_id not in seen and area.removed_at is None:
            area.removed_at = now
    session.flush()


def of_household(session: Session, household_id: int) -> list[Area]:
    return list(session.scalars(select(Area).where(Area.household_id == household_id, Area.removed_at.is_(None))
                                .order_by(Area.name)))


def _live(state: dict) -> dict[str, dict]:
    return {a["id"]: a["readings"] for a in state.get("areas") or []}


def views(session: Session, state: dict, household_id: int) -> list[dict]:
    """Each area with its values now (null: nothing measures it, or not known now); `occupied` only where
    something can tell."""
    live, out = _live(state), []
    for area in of_household(session, household_id):
        readings = live.get(area.ha_id, {})
        view = {"name": area.name, **{k: readings.get(k) for k in MEASURED}}
        if "occupied" in area.kinds:
            view["occupied"] = readings.get("occupied")
        out.append(view)
    return out


def sample(session: Session, state: dict, at: datetime) -> int:
    """One history sample of every area with a known measurement now."""
    live, taken = _live(state), 0
    for area in session.scalars(select(Area).where(Area.removed_at.is_(None))):
        values = {k: live.get(area.ha_id, {}).get(k) for k in MEASURED}
        if any(v is not None for v in values.values()):
            session.add(AreaReading(area_id=area.id, t=at, **values))
            taken += 1
    return taken


def readings_since(session: Session, area: Area, since: datetime) -> list[dict]:
    rows = session.scalars(select(AreaReading).where(AreaReading.area_id == area.id, AreaReading.t >= since).order_by(AreaReading.t))
    return [{"t": r.t, **{k: getattr(r, k) for k in MEASURED}} for r in rows]


def occupancy_since(session: Session, area: Area, since: datetime) -> list[dict]:
    """Every change since then, opening with the state the period began in."""
    before = session.scalars(select(AreaOccupancy).where(AreaOccupancy.area_id == area.id, AreaOccupancy.t <= since)
                             .order_by(AreaOccupancy.t.desc(), AreaOccupancy.id.desc()).limit(1)).first()
    rows = session.scalars(select(AreaOccupancy).where(AreaOccupancy.area_id == area.id, AreaOccupancy.t > since)
                           .order_by(AreaOccupancy.t, AreaOccupancy.id))
    return ([{"t": since, "occupied": before.occupied}] if before else []) + [{"t": r.t, "occupied": r.occupied} for r in rows]


class OccupancyLog:
    """Records an area's "someone is here" when it changes, not on a schedule. Null while nobody can say (HA
    away, sensor unavailable or gone), short gaps included. The database is asked only when something changed."""

    def __init__(self, store: Store, link, clock=utcnow):
        self.store, self.link, self.clock = store, link, clock
        self.last: dict[str, bool | None] | None = None      # by ha_id; None until read back from the database

    def run(self) -> int:
        if self.last is None:
            self.last = self._recorded()
        now = {ha_id: readings["occupied"] for ha_id, readings in _live(self.link.state()).items() if "occupied" in readings}
        changed = {ha_id: now.get(ha_id) for ha_id in now.keys() | self.last.keys()
                   if ha_id not in self.last or self.last[ha_id] is not now.get(ha_id)}
        if not changed:
            return 0
        with self.store.transaction() as session:
            # An area HA has just started sharing is recorded once the device sync has added it.
            ids = dict(session.execute(select(Area.ha_id, Area.id).where(Area.ha_id.in_(changed))).all())
            at = self.clock()
            session.add_all(AreaOccupancy(area_id=area_id, t=at, occupied=changed[ha_id]) for ha_id, area_id in ids.items())
        self.last.update({ha_id: changed[ha_id] for ha_id in ids})
        return len(ids)

    def _recorded(self) -> dict[str, bool | None]:
        found = {}
        with self.store.transaction() as session:
            for area_id, ha_id in session.execute(select(Area.id, Area.ha_id)).all():
                row = session.scalars(select(AreaOccupancy).where(AreaOccupancy.area_id == area_id)
                                      .order_by(AreaOccupancy.t.desc(), AreaOccupancy.id.desc()).limit(1)).first()
                if row is not None:
                    found[ha_id] = row.occupied
        return found
