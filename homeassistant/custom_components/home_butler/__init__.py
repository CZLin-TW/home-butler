"""Selected observations and opt-in native AC control; FP2 pairing is unchanged."""
import asyncio

from homeassistant.core import callback
from homeassistant.exceptions import ConfigEntryAuthFailed, ConfigEntryNotReady
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .const import CONF_KEY, CONF_SOURCES, CONF_THEATER_ENTRY, CONF_THEATER_KEY, CONF_THEATER_URL, CONF_URL, DOMAIN
from .observations import snapshot
from .transport import AuthError, LinkError, OutboundLink, validate_connection
from .climates import ClimateCommands, snapshot as climate_snapshot
from .ir_buttons import IRCommands, snapshot as ir_snapshot
from . import areas, environment
from .hue import HueCommands
from .theater import LocalTheaterRelay, TheaterRelay
from .automations import AutomationLog
from .computers import ComputerReader
from . import frame as eink
from . import system_health
from .placement import placer


async def async_setup_entry(hass, entry):
    session = async_get_clientsession(hass)
    try:
        path, protocol = await validate_connection(session, entry.data[CONF_URL], entry.data[CONF_KEY])
    except AuthError as err:
        raise ConfigEntryAuthFailed(str(err)) from None
    except LinkError as err:
        raise ConfigEntryNotReady(str(err)) from None
    sources = entry.options.get(CONF_SOURCES, entry.data.get(CONF_SOURCES, []))
    climates = entry.options.get("climates", [])
    buttons = entry.options.get("ir_buttons", [])
    sensors = entry.options.get("environment", [])
    groups = entry.options.get("hue_groups", [])
    theater_url = entry.options.get(CONF_THEATER_URL, "")
    theater_key = entry.options.get(CONF_THEATER_KEY, "")
    # Relaying stays off until both the address and the key are configured; a
    # half-filled form must not produce unauthenticated local calls.
    theater_entry = entry.options.get(CONF_THEATER_ENTRY, "")
    if theater_entry:
        theater = LocalTheaterRelay(hass, theater_entry)
    else:
        theater = TheaterRelay(session, theater_url, theater_key) if theater_url and theater_key else None
    automation_log = AutomationLog(hass) if entry.options.get("automation_log") else None
    machines = entry.options.get("computers", [])
    reader = ComputerReader(session, machines, lambda: link.notify()) if machines else None
    frame = None
    if address := entry.options.get("frame", ""):
        store = Store(hass, 1, eink.HOLDER)
        frame = eink.Frame(session, entry.data[CONF_URL] + path, entry.data[CONF_KEY], address, lambda: link.notify(),
                           await store.async_load(), store.async_save, dt_util.now)
    link = OutboundLink(session, entry.data[CONF_URL], entry.data[CONF_KEY], lambda: snapshot(hass, sources),
                        climates=(lambda: climate_snapshot(hass, climates)) if climates else None,
                        commands=ClimateCommands(hass, climates) if climates or buttons else None,
                        ir_buttons=(lambda: ir_snapshot(hass, buttons)) if buttons else None,
                        ir_commands=IRCommands(hass, buttons) if buttons else None,
                        environment=(lambda: environment.snapshot(hass, sensors)) if sensors else None,
                        hue_commands=HueCommands(hass, groups) if groups else None,
                        theater_commands=theater,
                        automations=automation_log.snapshot if automation_log else None,
                        computers=reader.snapshot if reader else None,
                        system_health=lambda: system_health.unhealthy(hass),
                        frame=frame.snapshot if frame else None,
                        areas=lambda: areas.snapshot(hass),
                        path=path, protocol=protocol, place=placer(hass))

    @callback
    def changed(event):
        # Only selected states are serialized; other events just wake a coalesced
        # sender when an entity/area is renamed or removed.
        if event.event_type != "state_changed":
            link.notify()
            return
        from .observations import current_entity_ids
        entity_id = event.data.get("entity_id")
        # An automation switched on or off should show up without waiting for the heartbeat.
        if automation_log and isinstance(entity_id, str) and entity_id.startswith("automation."):
            link.notify()
        elif entity_id in current_entity_ids(hass, sources + climates + buttons + sensors) or entity_id in areas.entity_ids(hass):
            link.notify()

    @callback
    def automation_ran(event):
        if automation_log.record(event):
            link.notify()

    if automation_log:
        entry.async_on_unload(hass.bus.async_listen("automation_triggered", automation_ran))

    for event_type in ("state_changed", "entity_registry_updated", "area_registry_updated", "device_registry_updated",
                       "repairs_issue_registry_updated"):
        entry.async_on_unload(hass.bus.async_listen(event_type, changed))
    task = hass.async_create_background_task(link.run(), "HomeButler outbound link")
    if reader:
        reading = hass.async_create_background_task(reader.run(), "HomeButler computer reader")

        def stop_reading() -> None:
            # Task.cancel() returns True; HA 2026.12 treats a non-None result from an
            # on_unload callback as a job to schedule and fails the whole unload.
            reading.cancel()

        entry.async_on_unload(stop_reading)
    if frame:
        eink.register(hass, frame)
        fetching = hass.async_create_background_task(frame.run(), "HomeButler frame picture")

        def stop_frame() -> None:
            fetching.cancel()           # None, as above
            eink.unregister(hass)

        entry.async_on_unload(stop_frame)
    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = (link, task)
    entry.async_on_unload(entry.add_update_listener(async_reload_entry))
    return True


async def async_reload_entry(hass, entry):
    await hass.config_entries.async_reload(entry.entry_id)


async def async_unload_entry(hass, entry):
    link, task = hass.data[DOMAIN].pop(entry.entry_id)
    link.closed = True
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass
    return True
