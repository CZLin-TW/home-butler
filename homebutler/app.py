"""The service. Run with: uvicorn homebutler.app:create_app --factory

Startup brings the database to the newest structure, makes sure the default household exists and
starts the background jobs; a request never waits for any of the slow outside services.
"""
from __future__ import annotations

import logging
from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI

from homebutler.api import (devices_page, devices_relay, frame, home, home_assistant, household, lighting, line, oauth, pairing,
                            revisions, schedules, sign_in, telemetry)
from homebutler.api.auth import Caller, caller
from homebutler.domain import households
from homebutler.integrations.ha.link import Link
from homebutler.jobs.runner import Jobs
from homebutler.settings import Settings
from homebutler.store import migrate
from homebutler.store.db import Store, make_engine

log = logging.getLogger("homebutler")


def _background_jobs(app, jobs, settings, store, link, commands, zone) -> None:
    """The household's routine work: to-dos and their reminders, Notion, health alerts, backups."""
    from homebutler.domain import conversation, history
    from homebutler.jobs import todos as todo_jobs
    from homebutler.store.models import utcnow
    line = getattr(app.state, "line", None)
    if line is not None:
        jobs.add("todo_reminders", 300, lambda: todo_jobs.recurring_and_reminders(store, line, zone))
    else:
        from datetime import datetime
        from homebutler.domain.todos import templates
        def recurring_only():
            with store.transaction() as session:
                return templates.materialize(session, datetime.now(zone).date())
        jobs.add("todo_recurring", 300, recurring_only)
    jobs.add("light_reminders", 60, todo_jobs.LightReminders(store, commands, zone).run)
    if settings.notion_token:
        from homebutler.integrations.notion import Notion
        notion = Notion(settings.notion_token)
        calendar = None
        if getattr(app.state, "accounts", None) is not None:
            from homebutler.domain.notion_calendar import NotionCalendar
            calendar = NotionCalendar(app.state.accounts, zone, settings.timezone)
        desk = app.state.butler_services.leave_desk
        jobs.add("notion", 120, lambda: todo_jobs.notion_sync(store, notion, zone, calendar=calendar, keep=app.state.notion_read,
                                                              after_read=desk.after_read if desk else None))
    backup = None
    if settings.backup_folder:
        import httpx
        from homebutler.jobs.backup import Backup, DriveFile
        backup = Backup(store, DriveFile(settings.google_credentials, settings.backup_folder, httpx.Client()), zone, utcnow)
        jobs.add("backup", 300, backup.run)
    if line is not None:
        from homebutler.jobs.health import Health
        def theater():
            result = commands.theater("summary")
            if result.get("status") != "success":
                raise RuntimeError(result.get("message") or "theater summary failed")
        jobs.add("health", 300, Health(store, link, line.push, zone, utcnow, settings.offline_alert_seconds, backup, theater).run)

    def prune():
        with store.transaction() as session:
            now = utcnow()
            return conversation.prune(session, now) + history.prune(session, now)
    jobs.add("prune", 3600, prune)


def create_app(settings: Settings | None = None, store: Store | None = None, sheets=None, start_jobs: bool = True) -> FastAPI:
    settings = settings or Settings.from_env()
    store = store or Store(make_engine(settings.database_url, settings.database_schema))
    jobs = Jobs()
    if sheets is None and settings.spreadsheet_id:
        from homebutler.integrations.sheets_config.source import GoogleSheetsSource
        sheets = GoogleSheetsSource(settings.spreadsheet_id, settings.google_credentials)
    if sheets is not None:
        from homebutler.integrations.sheets_config.sync import ConfigSync
        config = ConfigSync(store, sheets, settings.default_household)
        jobs.add("config", settings.config_check_seconds, config.run)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        import asyncio
        app.state.loop = asyncio.get_running_loop()
        migrate.upgrade(store.engine, settings.database_schema)
        with store.transaction() as session:
            households.ensure(session, settings.default_household)
            if settings.keys():
                from homebutler.domain import tokens
                log.info("keys from the environment: %s", tokens.from_environment(session, settings.keys()))
        if start_jobs:
            jobs.start()
        yield
        jobs.stop()
        store.close()

    link = Link()
    from homebutler.jobs import devices as device_jobs
    jobs.add("devices", 60, lambda: device_jobs.sync_registry(store, link, settings.default_household))
    jobs.add("history", 300, lambda: device_jobs.sample_history(store, link))
    from homebutler.domain.areas import OccupancyLog
    jobs.add("occupancy", 5, OccupancyLog(store, link).run)
    jobs.add("computers", 30, lambda: device_jobs.record_computers(store, link))

    app = FastAPI(title="HomeButler", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    app.state.settings, app.state.store, app.state.jobs = settings, store, jobs
    app.state.ha = link
    app.include_router(home_assistant.router)
    app.include_router(telemetry.router)
    app.include_router(devices_relay.router)
    app.include_router(schedules.router)
    app.include_router(line.router)
    app.include_router(pairing.router)
    app.include_router(oauth.router)
    app.include_router(revisions.router)
    for module in (sign_in, household, home, devices_page, lighting, frame):
        app.include_router(module.router)
    from homebutler.domain.remotes import Guard
    app.state.remote_guard = Guard()
    from homebutler.domain.device_targets import ACTarget, IRTarget
    from homebutler.integrations.ha.commands import Commands
    commands = Commands(link, lambda: getattr(app.state, "loop", None))
    app.state.ha_commands = commands
    app.state.schedule_targets = {"ac": ACTarget(store, commands), "ir": IRTarget(store, commands)}
    from zoneinfo import ZoneInfo
    from homebutler.assistant.actions import Services
    zone = ZoneInfo(settings.timezone)
    app.state.butler_services = Services(store, link, app.state.schedule_targets, None, zone)
    if settings.weather_api_key:
        import httpx
        from homebutler.integrations.weather import Weather, tls_context
        app.state.butler_services.weather = Weather(settings.weather_api_key, httpx.Client(verify=tls_context()), zone)
    from homebutler.frame.service import Frame
    app.state.frame = Frame(store, app.state.butler_services.weather, zone)
    from homebutler import modules
    modules.install(app, jobs)          # may add schedule targets and butler actions of their own
    from homebutler.jobs.schedules import Scheduler
    app.state.scheduler = app.state.butler_services.scheduler = Scheduler(store, link, app.state.schedule_targets, zone)
    if settings.schedules_enabled:
        jobs.add("schedules", 60, app.state.scheduler.run)
    import asyncio
    app.state.line_locks, app.state.background = {}, set()     # one asyncio.Lock per LINE sender
    app.state.notion_read = {}           # the Notion job's latest read per member, for the evening leave check
    if settings.line_channel_secret:
        import httpx
        from homebutler.assistant.claude import Claude
        from homebutler.assistant.line import LineBot
        from homebutler.assistant.pipeline import Butler
        from homebutler.integrations.line import Line
        from homebutler.integrations.version import DashboardVersion
        app.state.line = Line(settings.line_channel_token, httpx.Client())
        claude = Claude(settings.assistant_model, api_key=settings.anthropic_api_key)
        version = DashboardVersion(settings.dashboard_url, httpx.Client())
        butler = Butler(app.state.butler_services, claude, version)
        tool_butler, chosen = None, settings.assistant_tools_for
        if chosen:
            from homebutler.assistant.tools import ToolButler
            tool_butler = ToolButler(app.state.butler_services, Claude(settings.assistant_tools_model, api_key=settings.anthropic_api_key,
                                                                       effort=settings.assistant_effort), version)
        app.state.line_bot = LineBot(butler, app.state.line, tool_butler, lambda name: "*" in chosen or name in chosen)
        from homebutler.jobs.daily import DailySummary
        jobs.add("daily_summary", 300, DailySummary(app.state.butler_services, butler.claude, app.state.line,
                                                    settings.daily_push_hour, app.state.notion_read).run)
    if settings.google_calendar:
        import httpx
        from homebutler.domain.accounts import Accounts
        from homebutler.domain.todos.calendar import CalendarSync
        from homebutler.integrations.google_calendar import GoogleOAuth
        google_http = httpx.Client()
        from homebutler.integrations.google_calendar import NOTIFY_PATH
        app.state.accounts = Accounts(store, GoogleOAuth(settings.google_client_id, settings.google_client_secret, settings.public_url,
                                                         google_http),
                                      settings.account_key, settings.timezone, google_http, getattr(app.state, "line", None),
                                      notify_address=settings.public_url + NOTIFY_PATH)
        app.state.butler_services.accounts = app.state.accounts
        calendar_sync = app.state.calendar_sync = CalendarSync(store, app.state.accounts, zone, settings.timezone)
        jobs.add("calendar_sync", 60, calendar_sync.run)
        jobs.add("calendar_watch", 3600, app.state.accounts.keep_watching)   # Google's watches last a week; renewed a day early
        # Notion's MCP server, only to write a member's own leave (domain/notion_link.py); same key and address.
        from homebutler.domain.notion_link import NotionLink
        from homebutler.integrations.notion_mcp import NotionMCP
        app.state.notion_link = NotionLink(store, NotionMCP(settings.public_url, httpx.Client()), settings.account_key,
                                           getattr(app.state, "line", None))
        app.state.butler_services.notion_link = app.state.notion_link
        if settings.notion_leave_source:
            from homebutler.domain.leave_desk import LeaveDesk
            desk = app.state.butler_services.leave_desk = LeaveDesk(app.state.notion_link, settings.notion_leave_source,
                                                                    settings.notion_leave_template, zone, app.state.notion_read)
            desk.say = app.state.notion_link._push
        jobs.add("notion_link", 3600, app.state.notion_link.remind_expiring)
        # A change to someone's to-dos goes to their Google calendar a moment later, not at the next minute.
        store.revisions.listen(lambda kinds, members: calendar_sync.nudge(members) if "todos" in kinds else None)
    _background_jobs(app, jobs, settings, store, link, commands, zone)

    @app.api_route("/", methods=["GET", "HEAD"])
    @app.get("/v2/health")
    def health():
        """For uptime checks: says nothing about the household."""
        return {"ok": True}

    @app.get("/v2/system/status")
    def system_status(_: Caller = Depends(caller("admin"))):
        return {"revision": migrate.current(store.engine, settings.database_schema), "jobs": jobs.status(),
                "modules": sorted(app.state.modules)}

    return app
