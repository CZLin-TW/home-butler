"""Where Google sends the member back after they sign in from the butler's link (domain/accounts.py).
Answers with a small page in the member's language; never shows a token."""
from __future__ import annotations

from html import escape

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse
from starlette.concurrency import run_in_threadpool

from homebutler.integrations.google_calendar import CALLBACK_PATH

router = APIRouter()

PAGE = """<!doctype html><html lang="zh-Hant"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>家庭管家</title><body style="font-family:system-ui,sans-serif;max-width:32rem;margin:3rem auto;padding:0 1rem;line-height:1.6">
<p style="font-size:1.1rem">{message}</p></body></html>"""


@router.get(CALLBACK_PATH, response_class=HTMLResponse)
async def google_callback(request: Request, state: str = "", code: str = "", error: str = ""):
    accounts = getattr(request.app.state, "accounts", None)
    if accounts is None:
        return HTMLResponse(PAGE.format(message="Google 日曆同步沒有開啟。"), status_code=404)
    if error or not code:
        message = "沒有完成 Google 授權。需要的話回 LINE 再說一次「連結 Google 日曆」。"
        return HTMLResponse(PAGE.format(message=escape(message)), status_code=400)
    ok, message = await run_in_threadpool(accounts.finish, state, code)
    return HTMLResponse(PAGE.format(message=escape(message)), status_code=200 if ok else 400)
