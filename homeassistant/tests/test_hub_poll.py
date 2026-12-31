"""Real HA lifecycle/coordinator tests with only the timer clock and SDK faked."""
import asyncio
from datetime import datetime, timezone
from logging import getLogger
from unittest.mock import AsyncMock

import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.helpers.debounce import Debouncer

from custom_components.switchbot_hub_light import config_flow, poll
from custom_components.switchbot_hub_light.const import check_daily_reads, poll_interval, shortest_interval
from test_hub_light import setup_hub, cleanup_provider

pytestmark = pytest.mark.usefixtures("enable_custom_integrations", "cleanup_provider")


@pytest.fixture
def clock(monkeypatch):
    class Clock:
        now = 1000
        timers = []

        def schedule(self, hass, delay, callback):
            timer = {"at": self.now + delay, "callback": callback, "active": True}
            self.timers.append(timer)
            return lambda: timer.update(active=False)

        def advance(self, seconds):
            self.now += seconds
            for timer in list(self.timers):
                if timer["active"] and timer["at"] <= self.now:
                    timer["active"] = False
                    timer["callback"](datetime.now(timezone.utc))

        @property
        def active(self):
            return [timer for timer in self.timers if timer["active"]]

    clock = Clock()
    monkeypatch.setattr(poll, "monotonic", lambda: clock.now)
    monkeypatch.setattr(poll, "async_call_later", clock.schedule)
    return clock


async def setup(hass):
    result = await setup_hub(hass, Debouncer(hass, getLogger(__name__), cooldown=0, immediate=True))
    return (*result, hass.data["switchbot_hub_light"][result[2].entry_id])


async def drain(hass, manager):
    await asyncio.wait_for(asyncio.gather(*list(manager.tasks.values())), 3)
    await hass.async_block_till_done()


async def test_local_timer_reads_one_native_sample_and_unload_cancels(hass, clock):
    native, source, entry, coordinator, own, manager = await setup(hass)
    coordinator.update_method = AsyncMock(return_value={"temperature": 29, "humidity": 60, "lightLevel": 2})
    assert "home_butler" not in hass.data  # Works while Render/relay is absent.
    assert len(clock.active) == 1
    clock.advance(59)
    coordinator.update_method.assert_not_awaited()
    clock.advance(1)
    await drain(hass, manager)
    coordinator.update_method.assert_awaited_once()
    assert coordinator.data == {"temperature": 29, "humidity": 60, "lightLevel": 2}
    assert hass.states.get(own.entity_id).state == "2"
    attrs = hass.states.get(own.entity_id).attributes
    assert attrs["poll_interval_seconds"] == 60
    assert "last_poll_refresh_requested" in attrs and "last_push_refresh_requested" not in attrs
    clock.advance(60)
    assert manager.tasks
    assert await hass.config_entries.async_unload(entry.entry_id)
    assert manager.closed and not manager.tasks and not manager.pending and not clock.active
    clock.advance(600)
    coordinator.update_method.assert_awaited_once()


async def test_failure_retries_next_interval_and_native_reload_is_resolved(hass, clock):
    native, source, entry, coordinator, own, manager = await setup(hass)
    original = coordinator.async_request_refresh
    coordinator.async_request_refresh = AsyncMock(side_effect=RuntimeError("offline"))
    clock.advance(60)
    await drain(hass, manager)
    coordinator.async_request_refresh.assert_awaited_once()
    assert "last_poll_refresh_requested" not in manager.attributes(source.id)
    clock.advance(59)
    assert not manager.tasks
    native.mock_state(hass, ConfigEntryState.NOT_LOADED)
    clock.advance(1)
    assert not manager.tasks and len(clock.active) == 1
    coordinator.async_request_refresh = original
    coordinator.update_method = AsyncMock(return_value={"lightLevel": 12})
    native.mock_state(hass, ConfigEntryState.LOADED)
    clock.advance(60)
    await drain(hass, manager)
    coordinator.update_method.assert_awaited_once()
    assert hass.states.get(own.entity_id).state == "12"


async def test_interval_options_validate_persist_and_replace_timer(hass, clock):
    native, source, entry, coordinator, own, manager = await setup(hass)
    result = await hass.config_entries.options.async_init(entry.entry_id,
        data={"hub_sensors": [source.entity_id], "poll_interval": 59})
    assert result["errors"]["base"] == "invalid_poll_interval"
    result = await hass.config_entries.options.async_configure(result["flow_id"],
        user_input={"hub_sensors": [source.entity_id], "poll_interval": 120})
    assert result["type"] == "create_entry"
    await hass.async_block_till_done()
    replacement = hass.data["switchbot_hub_light"][entry.entry_id]
    assert entry.options["poll_interval"] == 120
    assert manager.closed and replacement.interval == 120 and len(clock.active) == 1
    assert hass.states.get(own.entity_id).attributes["poll_interval_seconds"] == 120
    clock.advance(60)
    assert not replacement.tasks
    coordinator.update_method = AsyncMock(return_value={"lightLevel": 6})
    clock.advance(60)
    await drain(hass, replacement)
    coordinator.update_method.assert_awaited_once()


async def test_too_many_hubs_for_the_daily_limit_are_not_saved(hass, clock, monkeypatch):
    native, source, entry, coordinator, own, manager = await setup(hass)
    before = dict(entry.options)
    monkeypatch.setattr(config_flow, "select_sources", lambda hass, entity_ids: list(entity_ids))
    hubs = [f"sensor.hub_{number}" for number in range(7)]
    result = await hass.config_entries.options.async_init(entry.entry_id,
        data={"hub_sensors": hubs, "poll_interval": 60})
    assert result["type"] == "form" and result["errors"]["base"] == "too_many_reads"
    assert result["description_placeholders"]["seconds"] == "68"
    assert dict(entry.options) == before and not manager.closed


def test_daily_reads():
    assert [shortest_interval(hubs) for hubs in (0, 1, 3, 6, 7, 8, 20)] == [60, 60, 60, 60, 68, 77, 192]
    check_daily_reads(6, 60)
    check_daily_reads(7, 68)
    for hubs, interval in ((7, 60), (7, 67), (20, 191)):
        with pytest.raises(ValueError, match="too_many_reads"):
            check_daily_reads(hubs, interval)


def test_interval_bounds():
    for value in (None, True, "60", 0, 59, 60.5, 3601, float("inf"), float("nan")):
        with pytest.raises(ValueError):
            poll_interval(value)
    assert poll_interval(60.0) == 60
    assert poll_interval(3600) == 3600
