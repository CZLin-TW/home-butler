"""HA-initiated link with selected AC commands; no offline command replay."""
import asyncio
import json
import logging
from urllib.parse import urlsplit

import aiohttp

from .const import HEARTBEAT_SECONDS, PROTOCOL

_LOGGER = logging.getLogger(__name__)


class LinkError(Exception):
    pass


class AuthError(LinkError):
    pass


def normalize_url(value):
    parts = urlsplit(value.strip())
    if (parts.scheme != "https" or not parts.hostname or parts.username or parts.password
            or parts.query or parts.fragment or parts.path not in ("", "/")):
        raise ValueError("Use the HTTPS backend origin")
    return value.strip().rstrip("/")


async def validate_connection(session, url, key):
    """Which backend this is: (path, protocol). The rebuilt one (path /v2, protocol 2, Bearer key) is
    tried first; the old one (path /api, protocol 1, X-API-Key) still works until it is retired."""
    url = normalize_url(url)
    for path, protocol, headers in (("/v2/home-assistant", 2, {"Authorization": f"Bearer {key}"}),
                                    ("/api/home-assistant", 1, {"X-API-Key": key})):
        try:
            async with session.get(url + path + "/health", headers=headers,
                                   timeout=aiohttp.ClientTimeout(total=15), allow_redirects=False) as response:
                if response.status == 404:
                    continue
                if response.status in (401, 403):
                    raise AuthError("Invalid HomeButler key")
                if response.status != 200:
                    raise LinkError("HomeButler HA endpoint unavailable")
                data = await response.json()
                if not isinstance(data, dict) or data.get("protocol") != protocol:
                    raise LinkError("Unsupported protocol")
                return path, protocol
        except (aiohttp.ClientError, asyncio.TimeoutError, ValueError):
            raise LinkError("HomeButler connection failed") from None
    raise LinkError("HomeButler HA endpoint unavailable")


class OutboundLink:
    def __init__(self, session, url, key, snapshot, climates=None, commands=None, ir_buttons=None, ir_commands=None, environment=None, hue_commands=None, theater_commands=None, automations=None, computers=None, system_health=None, frame=None, areas=None,
                 path="/api/home-assistant", protocol=PROTOCOL, place=None):
        self.session = session
        self.url = normalize_url(url).replace("https://", "wss://", 1) + path + "/ws"
        # Protocol 2 adds each item's area and floor (place); protocol 1 must not, since that backend
        # refuses unknown fields.
        self.protocol = protocol
        self.place = place if protocol >= 2 else None
        self.key, self.snapshot = key, snapshot
        self.changed = asyncio.Event()
        self.closed = False
        self.connected = False
        self.climates, self.commands = climates, commands
        self.ir_buttons, self.ir_commands = ir_buttons, ir_commands
        self.environment, self.hue_commands = environment, hue_commands
        # The theater relay runs in its own lane: a Dashboard page load must never
        # block an AC command, and a concurrent relay call must never tear down the
        # link the way the shared command guard below does.
        self.theater_commands = theater_commands
        # Machines HA reads on the home network (computers.py); like the automation report, sent only
        # to a backend that accepts it.
        self.computers = computers
        self._computers_enabled = False
        # Supervisor's unhealthy reasons (system_health.py); sent only to a backend that accepts them.
        self.system_health = system_health
        self._health_enabled = False
        # How the e-ink frame's last visit went (frame.py); sent only to a backend that accepts it.
        self.frame = frame
        self._frame_enabled = False
        # Each area's own state (areas.py), floor included; sent only to a backend that accepts it.
        self.areas = areas
        self._areas_enabled = False
        # Optional display-only report; sent only to a backend that says it accepts it,
        # because an older one rejects unknown snapshot fields and would drop the link.
        self.automations = automations
        self._automations_enabled = False

    async def _serve_climates(self, ws):
        """Receive commands while waiting for the next sensor heartbeat."""
        acknowledgements = asyncio.Queue(maxsize=2)
        command_task = None
        theater_task = None

        async def execute(frame):
            controller = {"ir_command": self.ir_commands, "climate_command": self.commands,
                          "hue_command": self.hue_commands, "theater_command": self.theater_commands}[frame["type"]]
            response = await controller.execute(frame)
            if self.place and response.get("type") == "climate_result" and isinstance(response.get("state"), dict):
                response = {**response, "state": self.place([response["state"]])[0]}
            await ws.send_json(response)
            self.notify()

        async def receive():
            nonlocal command_task, theater_task
            while not self.closed:
                frame = await ws.receive_json()
                if not isinstance(frame, dict):
                    raise LinkError("Invalid frame")
                if frame.get("type") == "snapshot_ack":
                    if acknowledgements.full():
                        raise LinkError("Unexpected acknowledgement")
                    acknowledgements.put_nowait(frame)
                elif frame.get("type") == "theater_command" and self.theater_commands:
                    # Busy is an ordinary refusal here, not a protocol violation.
                    if theater_task and not theater_task.done():
                        await ws.send_json({"type": "theater_result", "status": "failed",
                                            "request_id": frame.get("request_id", ""),
                                            "message": "劇院中繼忙碌中"})
                    else:
                        if theater_task:
                            theater_task.result()
                        theater_task = asyncio.create_task(execute(frame))
                elif (frame.get("type") == "climate_command" and self.commands) or (frame.get("type") == "ir_command" and self.ir_commands) or (frame.get("type") == "hue_command" and self.hue_commands):
                    if command_task and not command_task.done():
                        raise LinkError("Concurrent command rejected")
                    if command_task:
                        command_task.result()
                    command_task = asyncio.create_task(execute(frame))
                else:
                    raise LinkError("Unsupported frame")

        async def send():
            sequence = 0
            self.changed.set()
            while not self.closed:
                try:
                    await asyncio.wait_for(self.changed.wait(), HEARTBEAT_SECONDS)
                except asyncio.TimeoutError:
                    pass
                self.changed.clear()
                await asyncio.sleep(0.2)
                sequence += 1
                place = self.place or (lambda items: items)
                frame = {"type": "snapshot", "sequence": sequence, "observations": place(self.snapshot()),
                         "climates": place(self.climates()) if self.climates else []}
                if self.environment:
                    frame["environment"] = place(self.environment())
                if self.ir_buttons:
                    frame["ir_buttons"] = place(self.ir_buttons())
                if self._automations_enabled:
                    frame["automations"] = self.automations()
                if self._computers_enabled:
                    frame["computers"] = self.computers()
                if self._health_enabled:
                    frame["unhealthy"] = self.system_health()
                if self._frame_enabled:
                    frame["frame"] = self.frame()
                if self._areas_enabled:
                    frame["areas"] = self.areas()
                if len(json.dumps(frame).encode("utf-8")) > 131072:
                    raise LinkError("Snapshot too large")
                await ws.send_json(frame)
                ack = await asyncio.wait_for(acknowledgements.get(), 20)
                if ack.get("sequence") != sequence or ack.get("accepted") is not True:
                    raise LinkError("Invalid acknowledgement")
        tasks = [asyncio.create_task(receive()), asyncio.create_task(send())]
        try:
            done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            for task in done:
                task.result()
        finally:
            for extra in (command_task, theater_task):
                if extra:
                    tasks.append(extra)
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    def notify(self):
        self.changed.set()

    async def run(self):
        delay = 5
        failed = False
        while not self.closed:
            try:
                async with self.session.ws_connect(self.url, heartbeat=20, max_msg_size=131072,
                                                    timeout=aiohttp.ClientWSTimeout(ws_receive=45)) as ws:
                    await ws.send_json({"type": "hello", "protocol": self.protocol, "token": self.key,
                                        "climate_control": self.commands is not None, "ir_control": self.ir_commands is not None, "hue_control": self.hue_commands is not None,
                                        "theater_relay": self.theater_commands is not None,
                                        "computer_reports": self.computers is not None})
                    hello = await asyncio.wait_for(ws.receive_json(), 15)
                    if not isinstance(hello, dict) or hello.get("type") != "hello_ack" or hello.get("protocol") != self.protocol:
                        raise LinkError("Invalid handshake")
                    self._automations_enabled = self.automations is not None and "automation_log" in hello.get("capabilities", [])
                    self._computers_enabled = self.computers is not None and "computer_reports" in hello.get("capabilities", [])
                    self._health_enabled = self.system_health is not None and "system_health" in hello.get("capabilities", [])
                    self._frame_enabled = self.frame is not None and "frame" in hello.get("capabilities", [])
                    self._areas_enabled = self.areas is not None and "areas" in hello.get("capabilities", [])
                    self.connected = True
                    if failed:
                        _LOGGER.info("HomeButler local link recovered")
                    failed = False
                    if self.commands is not None:
                        if "climate_control" not in hello.get("capabilities", []):
                            raise LinkError("Backend upgrade required")
                        if self.ir_commands and "ir_control" not in hello.get("capabilities", []):
                            raise LinkError("Backend IR upgrade required")
                    if self.environment and "environment" not in hello.get("capabilities", []):
                        raise LinkError("Backend sensor upgrade required")
                    if self.hue_commands and "hue_control" not in hello.get("capabilities", []):
                        raise LinkError("Backend Hue upgrade required")
                    if self.theater_commands and "theater_relay" not in hello.get("capabilities", []):
                        raise LinkError("Backend theater upgrade required")
                    if (self.commands is not None or self.environment
                            or self.hue_commands or self.theater_commands):
                        await self._serve_climates(ws)
                        delay = 5
                        continue
                    sequence = 0
                    self.changed.set()  # Fresh full snapshot on every new session.
                    while not self.closed:
                        try:
                            await asyncio.wait_for(self.changed.wait(), HEARTBEAT_SECONDS)
                        except asyncio.TimeoutError:
                            pass
                        self.changed.clear()
                        await asyncio.sleep(0.2)  # coalesce zone transitions
                        sequence += 1
                        frame = {"type": "snapshot", "sequence": sequence, "observations": (self.place or (lambda i: i))(self.snapshot())}
                        if self._automations_enabled:
                            frame["automations"] = self.automations()
                        if self._computers_enabled:
                            frame["computers"] = self.computers()
                        if self._health_enabled:
                            frame["unhealthy"] = self.system_health()
                        if self._frame_enabled:
                            frame["frame"] = self.frame()
                        if self._areas_enabled:
                            frame["areas"] = self.areas()
                        if len(json.dumps(frame).encode("utf-8")) > 131072:
                            raise LinkError("Snapshot too large")
                        await ws.send_json(frame)
                        ack = await asyncio.wait_for(ws.receive_json(), 20)
                        if (not isinstance(ack, dict) or ack.get("type") != "snapshot_ack"
                                or ack.get("sequence") != sequence or ack.get("accepted") is not True):
                            raise LinkError("Snapshot not acknowledged")
                        delay = 5
            except asyncio.CancelledError:
                raise
            except (aiohttp.ClientError, asyncio.TimeoutError, ValueError, TypeError, LinkError):
                if not failed:
                    _LOGGER.warning("HomeButler local link unavailable; local HA devices remain independent")
                failed = True
            finally:
                self.connected = False
            if not self.closed:
                await asyncio.sleep(delay)
                delay = min(60, delay * 2)
