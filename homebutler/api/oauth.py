"""Where Google sends the member back after they sign in from the butler's link (domain/accounts.py), and where
Google says a watched calendar changed.
Answers with a small page in the member's language; never shows a token. Also the privacy page Google's
consent screen links to (a published OAuth app needs one)."""
from __future__ import annotations

from html import escape

from fastapi import APIRouter, Header, Request, Response
from fastapi.responses import HTMLResponse
from starlette.concurrency import run_in_threadpool

from homebutler.integrations.google_calendar import CALLBACK_PATH, NOTIFY_PATH
from homebutler.integrations.notion_mcp import CALLBACK_PATH as NOTION_CALLBACK_PATH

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


PRIVACY = """家庭管家（HomeButler）是一個家庭自用的系統，只給家庭成員使用。
<p>連結 Google 日曆時，家庭管家只取得「建立並管理它自己建立的日曆」的權限：它會建立一個「待辦」日曆，只讀寫這個日曆裡的行程，看不到你的其他日曆。
<p>登入授權加密後存在家庭管家的資料庫，只用來同步你的待辦，不會分享給任何人或用在其他用途。
<p>隨時可以在 LINE 跟家庭管家說「取消 Google 日曆連結」，或到 Google 帳戶的「第三方應用程式和服務」移除存取權；取消後「待辦」日曆會留在你的 Google 帳戶，由你決定是否刪除。"""


@router.get("/privacy", response_class=HTMLResponse)
def privacy():
    return HTMLResponse(PAGE.format(message=PRIVACY))


@router.get(NOTION_CALLBACK_PATH, response_class=HTMLResponse)
async def notion_callback(request: Request, state: str = "", code: str = "", error: str = ""):
    link = getattr(request.app.state, "notion_link", None)
    if link is None:
        return HTMLResponse(PAGE.format(message="Notion 連結沒有開啟。"), status_code=404)
    if error or not code:
        return HTMLResponse(PAGE.format(message=escape("沒有完成 Notion 授權。需要的話回 LINE 再說一次「連結 Notion」。")), status_code=400)
    ok, message = await run_in_threadpool(link.finish, state, code)
    return HTMLResponse(PAGE.format(message=escape(message)), status_code=200 if ok else 400)


@router.post(NOTIFY_PATH)
async def google_notice(request: Request, x_goog_channel_id: str = Header(default=""), x_goog_channel_token: str = Header(default=""),
                        x_goog_resource_state: str = Header(default="")):
    """Google saying a watched 「待辦」 calendar changed (no details: the sync reads it). Answered at once;
    the member's sync runs a moment later in the background. Anything not ours is answered and ignored,
    so Google does not keep retrying it."""
    accounts, sync = getattr(request.app.state, "accounts", None), getattr(request.app.state, "calendar_sync", None)
    if accounts is None or sync is None or x_goog_resource_state == "sync":
        return Response(status_code=200)
    member_id = await run_in_threadpool(accounts.watcher, x_goog_channel_id, x_goog_channel_token)
    if member_id is not None:
        sync.nudge({member_id})
    return Response(status_code=200)
