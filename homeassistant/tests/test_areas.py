"""Each area's own state, from the sensors set on it and the entities labelled for it, passed on to HomeButler."""
import asyncio
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.helpers import area_registry as ar, device_registry as dr, entity_registry as er, floor_registry as fr
from homeassistant.setup import async_setup_component
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.home_butler import areas
from custom_components.home_butler.const import DOMAIN
from custom_components.home_butler.transport import OutboundLink

UNITS = {"temperature": "°C", "humidity": "%", "carbon_dioxide": "ppm", "illuminance": "lx"}


def add(hass, name, device_class, value, area=None, labelled=True, **kwargs):
    domain = "sensor" if device_class in UNITS else "binary_sensor"
    registry = er.async_get(hass)
    entry = registry.async_get_or_create(domain, "test", name, suggested_object_id=name, **kwargs)
    registry.async_update_entity(entry.entity_id, area_id=area, labels={areas.LABEL} if labelled else set())
    hass.states.async_set(entry.entity_id, value, {"device_class": device_class, "unit_of_measurement": UNITS.get(device_class)})
    return entry.entity_id


async def test_an_area_tells_what_it_has_a_sensor_for(hass):
    registry = ar.async_get(hass)
    floor = fr.async_get(hass).async_create("一樓").floor_id
    temperature = add(hass, "t", "temperature", "25.5", labelled=False)
    humidity = add(hass, "h", "humidity", "60", labelled=False)
    one = registry.async_create("房間一", floor_id=floor, temperature_entity_id=temperature, humidity_entity_id=humidity).id
    two = registry.async_create("房間二", temperature_entity_id=temperature).id
    registry.async_create("房間三")                                                 # nothing to tell: not sent
    add(hass, "co2", "carbon_dioxide", "700", one)
    add(hass, "presence_b", "occupancy", "off", one)
    first = add(hass, "presence_a", "presence", "on", one)                          # two of a kind: the first by entity_id
    add(hass, "lux", "illuminance", "30", one)                                      # brightness is not shown
    add(hass, "unlabelled", "occupancy", "on", two, labelled=False)
    assert areas.snapshot(hass) == [
        {"id": one, "name": "房間一", "floor_id": floor, "readings": {"temperature": 25.5, "humidity": 60, "co2": 700, "occupied": True}},
        {"id": two, "name": "房間二", "floor_id": "", "readings": {"temperature": 25.5}}]
    assert areas.entity_ids(hass) == {temperature, humidity, first, "sensor.co2"}


async def test_an_unreadable_sensor_keeps_its_kind(hass):
    temperature = add(hass, "t", "temperature", "25", labelled=False)
    one = ar.async_get(hass).async_create("房間一", temperature_entity_id=temperature).id
    presence = add(hass, "presence", "occupancy", "on", one, original_device_class="occupancy")
    for value in ("unavailable", "unknown", "nan", "200"):
        hass.states.async_set(temperature, value, {"device_class": "temperature", "unit_of_measurement": "°C"})
        hass.states.async_set(presence, value, {})
        assert areas.snapshot(hass)[0]["readings"] == {"temperature": None, "occupied": None}
    hass.states.async_remove(presence)
    assert areas.snapshot(hass)[0]["readings"] == {"temperature": None, "occupied": None}


async def test_a_labelled_entity_is_where_its_device_is(hass):
    config = MockConfigEntry(domain="test")
    config.add_to_hass(hass)
    one = ar.async_get(hass).async_create("房間一").id
    device = dr.async_get(hass).async_get_or_create(config_entry_id=config.entry_id, identifiers={("test", "one")})
    dr.async_get(hass).async_update_device(device.id, area_id=one)
    add(hass, "presence", "occupancy", "off", device_id=device.id)
    assert areas.snapshot(hass)[0]["readings"] == {"occupied": False}


async def snapshots(capabilities, **kwargs):
    frames = []

    class Socket:
        acks = asyncio.Queue()

        async def send_json(self, frame):
            frames.append(frame)
            if frame["type"] == "hello":
                self.acks.put_nowait({"type": "hello_ack", "protocol": 2, "capabilities": capabilities})
            else:
                link.closed = True
                self.acks.put_nowait({"type": "snapshot_ack", "sequence": frame["sequence"], "accepted": True})

        async def receive_json(self):
            return await self.acks.get()

    class Connection:
        async def __aenter__(self):
            return Socket()

        async def __aexit__(self, *args):
            return False

    class Session:
        def ws_connect(self, url, **kwargs):
            return Connection()

    link = OutboundLink(Session(), "https://example.invalid", "x" * 40, lambda: [], protocol=2, place=lambda items: items,
                        areas=lambda: [{"id": "one"}], **kwargs)
    await asyncio.wait_for(link.run(), 2)
    return [f for f in frames if f["type"] == "snapshot"]


@pytest.mark.parametrize("kwargs", [{}, {"environment": lambda: []}])               # both ways a snapshot is put together
async def test_areas_go_only_to_a_backend_that_accepts_them(kwargs):
    assert (await snapshots(["environment", "areas"], **kwargs))[0]["areas"] == [{"id": "one"}]
    assert "areas" not in (await snapshots(["environment"], **kwargs))[0]


@pytest.mark.usefixtures("enable_custom_integrations")
async def test_a_change_in_an_area_is_sent_at_once(hass):
    assert await async_setup_component(hass, "http", {})
    one = ar.async_get(hass).async_create("房間一").id
    presence = add(hass, "presence", "occupancy", "off", one)
    entry = MockConfigEntry(domain=DOMAIN, data={"url": "https://example.invalid", "api_key": "x" * 40, "sources": []})
    entry.add_to_hass(hass)
    with (
        patch("custom_components.home_butler.validate_connection", new=AsyncMock(return_value=("/v2/home-assistant", 2))),
        patch("custom_components.home_butler.OutboundLink.run", new=AsyncMock()),
        patch("custom_components.home_butler.OutboundLink.notify") as notify,
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        notify.reset_mock()
        hass.states.async_set("sensor.other", "1")
        await hass.async_block_till_done()
        notify.assert_not_called()
        hass.states.async_set(presence, "on", {"device_class": "occupancy"})
        await hass.async_block_till_done()
        notify.assert_called_once()
        assert await hass.config_entries.async_unload(entry.entry_id)
