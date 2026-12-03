"""The tool-based butler (docs/assistant-upgrade-plan.md §2): Claude calls the old actions as tools, sees
their results and writes the reply after everything ran. Turned on per member (ASSISTANT_TOOLS_FOR); the
others keep the old pipeline.

What the code guarantees, whatever the model does:
- A device command goes out at most once per device per message; a second one is answered, not sent
  (an unknown result is never resent automatically, AGENTS.md).
- A failure (❌) or a to-do completion/change that did not plainly succeed is shown in the handler's own
  words, added to the reply when Claude's reply does not already carry it.
- What was remembered or forgotten is said at the end of the reply.
- One message stops after ROUNDS requests or SECONDS, so the reply goes out while LINE's reply token is
  still good (one minute); the member is told what was done so far.
"""
from __future__ import annotations

import json
import logging
import time
from datetime import timedelta

from homebutler.assistant import actions, context
from homebutler.assistant.pipeline import TRUTHFUL, WEEKDAY, coerce, nest_schedule
from homebutler.assistant.prompt import ARG_KEY_TYPES
from homebutler.assistant.tool_prompt import (CALENDAR_TOOLS, DEHUMIDIFIER_TOOLS, LEAVE_TOOLS, NOTION_TOOLS, TOOL_CONTEXT, TOOL_RULES,
                                              TOOLS)
from homebutler.domain import conversation, memory

log = logging.getLogger("homebutler.assistant")

ROUNDS = 8
SECONDS = 45
HISTORY = 20
HISTORY_SPAN = timedelta(hours=24)
LOG_ARGUMENTS, LOG_RESULT, LOG_TOTAL = 80, 120, 800       # the record kept with each reply stays short
# The tools and rules are cached for an hour, not the default five minutes: a family's messages are often more
# than five minutes apart, and a cache hit is what makes the long fixed part fast to read.
CACHE = {"type": "ephemeral", "ttl": "1h"}
DEVICE_KINDS = {"control_ac": ("ac", "空調"), "control_ir": ("ir", "IR 設備"), "control_dehumidifier": (None, "除濕機")}
TYPES = {"str": {"type": "string"}, "int": {"type": "integer"}, "num": {"type": "number"}, "bool": {"type": "boolean"},
         "intlist": {"type": "array", "items": {"type": "integer"}}}
ARG_TYPES = {**ARG_KEY_TYPES, "todo_id": "int", "content": "str", "end_date": "str", "end_time": "str", "no_end": "bool",
             "action": "str", "start_time": "str"}
FAILED = "抱歉，系統暫時出了點問題，請稍後再試。"
NOT_UNDERSTOOD = "抱歉，我沒有理解您的意思，可以再說一次嗎？"
VERBATIM = {"request_leave", "confirm_leave", "my_leave"}   # their result is the reply, word for word
REFUSED = "抱歉，這個要求我沒辦法處理，可以換個說法再試一次。"     # the model's safety check declined


def tool_definitions(with_dehumidifier: bool, with_calendar: bool = False, with_notion: bool = False,
                     with_leave: bool = False) -> list[dict]:
    found = []
    for name, description, arguments in TOOLS:
        if ((name in DEHUMIDIFIER_TOOLS and not with_dehumidifier) or (name in CALENDAR_TOOLS and not with_calendar)
                or (name in NOTION_TOOLS and not with_notion) or (name in LEAVE_TOOLS and not with_leave)):
            continue
        found.append({"name": name, "description": description,
                      "input_schema": {"type": "object", "properties": {a: dict(TYPES[ARG_TYPES[a]]) for a in arguments}}})
    found[-1]["cache_control"] = CACHE
    return found


def _text(response) -> str:
    return "".join(b.text for b in response.content if getattr(b, "type", None) == "text").strip()


def _logged(name: str, arguments, result: str) -> str:
    """One line of the record kept with the reply: what ran, with what, and how it came out (first line)."""
    shown = json.dumps({k: v for k, v in (arguments or {}).items() if v not in ("", None)}, ensure_ascii=False)
    first = result.strip().splitlines()[0] if result.strip() else ""
    return f"{name} {shown[:LOG_ARGUMENTS]} → {first[:LOG_RESULT]}"


def _memory_info(notes) -> str:
    return ("\n" + memory.listing(notes)) if notes else "目前沒有"


class ToolButler:
    def __init__(self, services: actions.Services, claude, version=lambda: "未知", clock=time.monotonic):
        self.services, self.claude, self.version, self.clock = services, claude, version, clock

    def _today(self, turn) -> str:
        local = turn.local
        return f"{local.strftime('%Y-%m-%d')}（{WEEKDAY[local.weekday()]}）"

    def system(self, turn) -> tuple[list[dict], list[dict]]:
        """The system blocks (the fixed rules cached, then this message's facts) and the recent conversation."""
        extra = self.services.extra_actions.get("_devices")
        state = self.services.link.state()
        with self.services.store.transaction() as s:
            member = turn.member(s)
            facts = TOOL_CONTEXT.format(
                family_info=context.family(s), current_user=member.name,
                memory_info=_memory_info(memory.notes(s, member)), food_info=context.food_info(s, member),
                todo_info=context.todo_info(s, member), device_info=context.device_info(s, state, extra() if extra else []),
                lighting_info=context.lighting_info(s, member), schedule_info=context.schedule_info(s, self.services.zone),
                today=self._today(turn), now_time=turn.local.strftime("%H:%M"), app_version=self.version())
            history = conversation.recent(s, member, HISTORY, since=turn.now - HISTORY_SPAN, with_tool_log=True,
                                          zone=self.services.zone)
        if history and history[0]["role"] != "user":
            # The conversation must start with the member; what the butler sent first (a reminder, the evening
            # summary) is kept, not dropped, since the member's next words are often about it.
            history.insert(0, {"role": "user", "content": "（接續之前的對話）"})
        system = [{"type": "text", "text": TOOL_RULES, "cache_control": CACHE}, {"type": "text", "text": facts}]
        return system, history

    def _has_notion(self, turn) -> bool:
        """Only members whose to-dos come from a Notion database get the Notion tools."""
        with self.services.store.transaction() as s:
            return bool(turn.member(s).notion_database_id)

    def _device_key(self, turn, name: str, data: dict) -> tuple | None:
        if name not in DEVICE_KINDS:
            return None
        kind, label = DEVICE_KINDS[name]
        wanted = str(data.get("device_name") or "")
        if kind:
            with self.services.store.transaction() as s:
                found, _ = actions.resolve(s, kind, wanted, label)
            if found:
                return name, found
        return name, wanted

    def run(self, turn, name: str, arguments, sent: set) -> str:
        data = {"action": name}
        for key, value in (arguments or {}).items():
            if isinstance(value, str) and not value.strip():
                continue
            data[key] = coerce(key, value)
        data = nest_schedule(data)
        if name == "remember":
            with self.services.store.transaction() as s:
                return memory.remember(s, turn.member(s), data.get("content"))
        if name == "forget":
            with self.services.store.transaction() as s:
                return memory.forget(s, turn.member(s), data.get("content"))
        if name in CALENDAR_TOOLS:
            accounts = self.services.accounts
            if accounts is None:
                return "❌ Google 日曆同步沒有開啟"
            if name == "unlink_google_calendar":
                return accounts.unlink(turn.member_id)
            return f"🔗 請在 15 分鐘內打開這個連結登入 Google 並同意：\n{accounts.start(turn.member_id)}"
        if name in LEAVE_TOOLS:
            desk = self.services.leave_desk
            if desk is None:
                return "❌ 公司休假功能沒有開啟"
            if name == "my_leave":
                return desk.listing(turn.member_id, turn.local.date())
            if name == "confirm_leave":
                return desk.confirm(turn.member_id, turn.serial)
            if data.get("action") not in ("add", "cancel"):
                return "❌ action 要是 add 或 cancel"
            return desk.propose(turn.member_id, turn.serial, data["action"], data.get("date"), data.get("start_time"),
                                data.get("end_time"), data.get("end_date"))
        if name in NOTION_TOOLS:
            link = self.services.notion_link
            if link is None:
                return "❌ Notion 連結沒有開啟"
            if name == "unlink_notion":
                return link.unlink(turn.member_id)
            try:
                return f"🔗 請在 15 分鐘內打開這個連結，用公司的 Notion 帳號登入並同意：\n{link.start(turn.member_id)}"
            except Exception:
                log.exception("Notion sign-in link could not be made")
                return "❌ 現在連不上 Notion，請稍後再試"
        handler = actions.handler(self.services, name)
        if handler is None or name.startswith("_") or name == "unclear":
            return f"❌ 沒有「{name}」這個工具"
        key = self._device_key(turn, name, data)
        if key is not None and key in sent:
            return "❌ 這則訊息已經對這台設備送過指令，結果待確認，不再重送；請看一下設備，需要的話再跟我說一次"
        try:
            result = handler(turn, data)
        except Exception:
            log.exception("tool %s failed", name)
            result = "❌ 處理時發生錯誤，請稍後再試"
        if key is not None:
            sent.add(key)
        return "（完成）" if result is None else str(result)

    def handle(self, turn: actions.Turn, text: str) -> str:
        """Never raises; the reply is always something to show."""
        started = self.clock()
        system, history = self.system(turn)
        has_notion = self.services.notion_link is not None and self._has_notion(turn)
        tools = tool_definitions("control_dehumidifier" in self.services.extra_actions, self.services.accounts is not None,
                                 has_notion, has_notion and self.services.leave_desk is not None)
        messages = history + [{"role": "user", "content": text}]
        sent, results, must_show, notes = set(), [], [], []
        reply, finished, requests, verbatim = "", False, 0, []
        for _ in range(ROUNDS):
            left = SECONDS - (self.clock() - started)
            if left <= 5:
                break
            requests += 1
            try:
                response = self.claude.tools_turn(system, tools, messages, timeout=left)
            except Exception:
                log.exception("butler request failed")
                return self._unfinished(results, must_show, notes, FAILED)
            messages.append({"role": "assistant", "content": response.content})
            calls = [b for b in response.content if getattr(b, "type", None) == "tool_use"]
            if response.stop_reason == "refusal":
                reply, finished = REFUSED, True
                break
            if response.stop_reason != "tool_use" or not calls:
                reply, finished = _text(response), True
                break
            answers = []
            for call in calls:
                result = self.run(turn, call.name, call.input, sent)
                results.append(result)
                stripped = result.lstrip()
                if call.name in VERBATIM:
                    verbatim.append(result)
                elif stripped.startswith(("❌", "🔗")) or (call.name in TRUTHFUL and not stripped.startswith("✅")):
                    must_show.append(result)
                if call.name in ("remember", "forget") and stripped.startswith("✅ 已"):
                    notes.append(f"（{stripped[2:]}）")
                answers.append({"type": "tool_result", "tool_use_id": call.id, "content": result})
                turn.tool_log = "；".join(filter(None, [turn.tool_log, _logged(call.name, call.input, result)]))[:LOG_TOTAL]
            messages.append({"role": "user", "content": answers})
        log.info("butler tool results: %s", results)
        log.info("butler used %d request(s) in %.1fs%s", requests, self.clock() - started, "" if finished else " (stopped)")
        if not finished:
            return self._unfinished(results, must_show, notes, "⏱️ 處理時間太長，先停在這裡。")
        if verbatim:                        # leave previews and writes: the code's words, never a paraphrase
            return self._compose("\n".join(verbatim), must_show, notes)
        return self._compose(reply or ("\n".join(results) if results else NOT_UNDERSTOOD), must_show, notes)

    @staticmethod
    def _compose(reply: str, must_show: list[str], notes: list[str]) -> str:
        # A sign-in link counts as shown when its address is in the reply, whatever words surround it.
        lines = [reply] + [m for m in must_show if (m.strip().splitlines()[-1] if m.startswith("🔗") else m.strip()) not in reply]
        lines += [n for n in notes if n[1:-1] not in reply]
        return "\n".join(line for line in lines if line)

    def _unfinished(self, results, must_show, notes, opening: str) -> str:
        done = [r for r in results if r not in must_show]
        body = opening + ("\n已做的：\n" + "\n".join(done) if done else "")
        return self._compose(body, must_show, notes)
