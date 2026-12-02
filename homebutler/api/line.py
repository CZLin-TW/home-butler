"""LINE's webhook. The signature is checked on the raw body; then the request is answered at once and the
messages are handled in the background, one at a time per sender (each person's in order; one person's slow
message never holds up another's). How late LINE delivered each message, and whether it was a redelivery,
is logged: a message LINE could not hand over at first (the service restarting) arrives minutes later."""
from __future__ import annotations

import asyncio
import json
import logging
import time

from fastapi import APIRouter, HTTPException, Request
from starlette.concurrency import run_in_threadpool

from homebutler.integrations.line import signature_ok

log = logging.getLogger("homebutler.line")
router = APIRouter()
MAX_BODY = 1_000_000


@router.post("/v2/line/webhook")
@router.post("/callback")          # the address set in the LINE console since the old system; kept so no setting changes
async def webhook(request: Request):
    bot = getattr(request.app.state, "line_bot", None)
    body = await request.body()
    if bot is None or len(body) > MAX_BODY or not signature_ok(request.app.state.settings.line_channel_secret, body,
                                                               request.headers.get("X-Line-Signature", "")):
        raise HTTPException(400, "bad signature")
    try:
        events = json.loads(body).get("events", [])
    except (ValueError, AttributeError):
        raise HTTPException(400, "bad body") from None
    locks = request.app.state.line_locks
    for event in events:
        message = event.get("message") if isinstance(event, dict) else None
        if event.get("type") != "message" or not isinstance(message, dict) or message.get("type") != "text":
            continue
        user = (event.get("source") or {}).get("userId")
        token, text = event.get("replyToken", ""), str(message.get("text", ""))
        sent = event.get("timestamp")
        late = time.time() - sent / 1000 if isinstance(sent, (int, float)) else -1
        redelivered = bool((event.get("deliveryContext") or {}).get("isRedelivery"))
        log.info("LINE message arrived %.1fs after it was sent%s", late, " (redelivery)" if redelivered else "")
        lock = locks.setdefault(user or "", asyncio.Lock())

        async def handle(user=user, token=token, text=text, lock=lock):
            async with lock:
                try:
                    await run_in_threadpool(bot.message, user, token, text)
                except Exception:
                    log.exception("LINE message not handled")
        request.app.state.background.add(task := asyncio.create_task(handle()))
        task.add_done_callback(request.app.state.background.discard)
    return {"ok": True}
