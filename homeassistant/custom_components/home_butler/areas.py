"""Each area's own state: temperature, humidity, CO2 and whether someone is there.

Temperature and humidity are the sensors HA has set on the area. HA has no such setting for the rest, so those
are the entities labelled LABEL, by their device class and the area they are in. An area without any is not sent.
Only a backend that accepts areas receives these; the household is decided by the floor."""
from homeassistant.helpers import area_registry as ar, entity_registry as er

from .environment import read_value
from .placement import area_of

LABEL = "qu_yu_zhuang_tai"          # 區域狀態
LABELLED = {("sensor", "carbon_dioxide"): "co2", ("binary_sensor", "occupancy"): "occupied", ("binary_sensor", "presence"): "occupied"}
LIMIT = 40                          # what the backend accepts


def _sources(hass):
    """Which entity tells what, by area: {area: {kind: entity_id}}."""
    found = {}
    for area in ar.async_get(hass).async_list_areas():
        chosen = {"temperature": area.temperature_entity_id, "humidity": area.humidity_entity_id}
        found[area.id] = {kind: entity_id for kind, entity_id in chosen.items() if entity_id}
    # The first by entity_id, so two of a kind in one area do not take turns.
    for entry in sorted(er.async_entries_for_label(er.async_get(hass), LABEL), key=lambda e: e.entity_id):
        state = hass.states.get(entry.entity_id)
        device_class = (state.attributes.get("device_class") if state else None) or entry.device_class or entry.original_device_class
        kind, area = LABELLED.get((entry.domain, device_class)), area_of(hass, entry)
        if kind and area and entry.disabled_by is None:
            found[area.id].setdefault(kind, entry.entity_id)
    return found


def entity_ids(hass):
    return {entity_id for kinds in _sources(hass).values() for entity_id in kinds.values()}


def _read(hass, kind, entity_id):
    state = hass.states.get(entity_id)
    if kind == "occupied":
        return {"on": True, "off": False}.get(state.state) if state else None
    return read_value(er.async_get(hass).async_get(entity_id), state, kind)


def snapshot(hass):
    areas, result = ar.async_get(hass), []
    for area_id, kinds in _sources(hass).items():
        if kinds:
            area = areas.async_get_area(area_id)
            result.append({"id": area_id, "name": area.name[:100], "floor_id": (area.floor_id or "")[:80],
                           "readings": {kind: _read(hass, kind, entity_id) for kind, entity_id in kinds.items()}})
    return result[:LIMIT]
