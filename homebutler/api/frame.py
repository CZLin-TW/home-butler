"""The e-ink frame: HA fetches its settings and picture, the family changes when it updates."""
from __future__ import annotations

import re

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field

from homebutler.api.auth import Caller, DashboardUser, caller, dashboard_user
from homebutler.domain import households
from homebutler.frame import service

router = APIRouter(prefix="/v2")
TIME = re.compile(r"([01]\d|2[0-3]):[0-5]\d")


@router.get("/home-assistant/frame")
def for_home_assistant(request: Request, _: Caller = Depends(caller("home_assistant"))):
    return request.app.state.frame.status()


@router.get("/home-assistant/frame/{version}.jpg")
def picture(version: str, request: Request, _: Caller = Depends(caller("home_assistant"))):
    found = request.app.state.frame.picture(version)
    if found is None:
        raise HTTPException(404, "這個版本的圖已經換掉")
    return Response(found, media_type="image/jpeg")


class FrameSettings(BaseModel):
    model_config = ConfigDict(extra="forbid")
    enabled: bool = Field(strict=True)
    times: list[str] = Field(min_length=1, max_length=4)


@router.put("/frame")
def save(body: FrameSettings, request: Request, user: DashboardUser = Depends(dashboard_user)):
    """Takes effect when the frame next wakes: it sleeps in between and cannot be reached."""
    if user.member is None:
        raise HTTPException(403, "遙控器不能更改電子相框")
    if any(not TIME.fullmatch(t) for t in body.times) or len(set(body.times)) != len(body.times):
        raise HTTPException(422, "更新時間需為不重複的 HH:MM")
    with request.app.state.store.transaction() as s:
        if user.household_id != households.ensure(s, request.app.state.settings.default_household).id:
            raise HTTPException(404, "這一戶沒有電子相框")
        return service.save_settings(s, body.enabled, body.times)
