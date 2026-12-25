"""The history tables keep 400 days; older rows are deleted (docs/refactor-plan.md §3.4). Whether someone
was in an area is kept for 7 days only, because it says who was home when.

Rows go one device (or computer, or area) at a time, so each delete walks the (device, t) index instead of
scanning the whole table. The dehumidifier module prunes its own table the same way.
"""
from __future__ import annotations

from datetime import datetime, timedelta

from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session

from homebutler.store.models import AcReading, Area, AreaOccupancy, AreaReading, Computer, ComputerMetric, Device, SensorReading

KEEP = timedelta(days=400)
KEEP_OCCUPANCY = timedelta(days=7)


def prune(session: Session, now: datetime) -> int:
    cutoff, removed = now - KEEP, 0
    for device_id in list(session.scalars(select(Device.id))):
        for model in (SensorReading, AcReading):
            removed += session.execute(delete(model).where(model.device_id == device_id, model.t < cutoff)).rowcount
    for computer_id in list(session.scalars(select(Computer.id))):
        removed += session.execute(delete(ComputerMetric).where(ComputerMetric.computer_id == computer_id,
                                                                ComputerMetric.t < cutoff)).rowcount
    for area_id in list(session.scalars(select(Area.id))):
        removed += session.execute(delete(AreaReading).where(AreaReading.area_id == area_id, AreaReading.t < cutoff)).rowcount
        # Rows are changes: the newest one before the cutoff still says how the seven days began.
        opening = session.scalar(select(func.max(AreaOccupancy.t)).where(AreaOccupancy.area_id == area_id,
                                                                        AreaOccupancy.t < now - KEEP_OCCUPANCY))
        if opening is not None:
            removed += session.execute(delete(AreaOccupancy).where(AreaOccupancy.area_id == area_id, AreaOccupancy.t < opening)).rowcount
    return removed
