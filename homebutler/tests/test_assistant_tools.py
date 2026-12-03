from types import SimpleNamespace

from homebutler.assistant import tools as tool_module
from homebutler.assistant.line import LineBot
from homebutler.assistant.prompt import DEFAULT_STYLE
from homebutler.assistant.tool_prompt import TOOL_RULES
from homebutler.assistant.tools import ToolButler
from homebutler.domain import memory
from homebutler.integrations.line import LineError
from homebutler.store.models import FoodItem, Member, MemberMemory
from homebutler.tests.test_assistant import NOW, ZONE as ZONE_FOR_TESTS, Base, FakeLine


def use(_tool, _id="t1", **arguments):
    return SimpleNamespace(type="tool_use", id=_id, name=_tool, input=arguments)


def say(text):
    return SimpleNamespace(type="text", text=text)


def step(*blocks):
    stop = "tool_use" if any(b.type == "tool_use" for b in blocks) else "end_turn"
    return SimpleNamespace(stop_reason=stop, content=list(blocks))


class FakeToolClaude:
    def __init__(self):
        self.steps, self.requests = [], []

    def tools_turn(self, system, tools, messages, timeout):
        self.requests.append((system, tools, list(messages), timeout))
        found = self.steps.pop(0)
        if isinstance(found, Exception):
            raise found
        return found


class Clock:
    def __init__(self):
        self.now, self.per_call = 0.0, 0.0

    def __call__(self):
        value = self.now
        self.now += self.per_call
        return value


class ToolBase(Base):
    def setUp(self):
        super().setUp()
        self.tool_claude, self.clock = FakeToolClaude(), Clock()
        self.tools = ToolButler(self.services, self.tool_claude, lambda: "1.80.0", clock=self.clock)
        self.bot = LineBot(self.butler, self.line, self.tools, lambda name: name == "爸")


class ToolButlerTests(ToolBase):
    def test_tools_run_and_the_reply_comes_after_their_results(self):
        self.tool_claude.steps = [step(use("add_food", name="牛奶", quantity=1, unit="瓶", expiry="2026-10-25")),
                                  step(say("牛奶已登記 🥛"))]
        self.assertEqual(self.say("買了牛奶"), "牛奶已登記 🥛")
        with self.store.transaction() as s:
            self.assertEqual(s.query(FoodItem).count(), 1)
        _, _, messages, _ = self.tool_claude.requests[1]
        result = messages[-1]["content"][0]
        self.assertEqual((result["type"], result["tool_use_id"]), ("tool_result", "t1"))
        self.assertTrue(result["content"].startswith("✅"))

    def test_the_rules_are_cached_and_the_facts_follow(self):
        self.tool_claude.steps = [step(say("好的"))]
        self.say("你好")
        system, tools, messages, timeout = self.tool_claude.requests[0]
        self.assertEqual(system[0]["text"], TOOL_RULES)
        self.assertEqual(system[0]["cache_control"], {"type": "ephemeral", "ttl": "1h"})
        facts = system[1]["text"]
        self.assertIn("爸（稱謂：爸爸）", facts)
        self.assertTrue(facts.endswith("關於爸你記得的事：目前沒有"))      # last, closest to the message
        self.assertIn("冷氣一（類型：空調，位置：，目前狀態：開機 26°C 冷氣 風速自動）", facts)
        self.assertNotIn(DEFAULT_STYLE, facts)                               # no style: it is a memory now
        names = [t["name"] for t in tools]
        self.assertIn("remember", names)
        self.assertNotIn("control_dehumidifier", names)          # the module is not installed here
        self.assertNotIn("unclear", names)
        self.assertNotIn("set_style", names)
        self.assertEqual(tools[-1]["cache_control"], {"type": "ephemeral", "ttl": "1h"})
        self.assertEqual(tools[names.index("add_recurring_todo")]["input_schema"]["properties"]["weekdays"],
                         {"type": "array", "items": {"type": "integer"}})
        self.assertEqual(messages, [{"role": "user", "content": "你好"}])
        self.assertLessEqual(timeout, tool_module.SECONDS)

    def test_a_device_gets_one_command_per_message(self):
        self.tool_claude.steps = [step(use("control_ac", "a", power="on", temperature=26)),
                                  step(use("control_ac", "b", device_name="冷氣一", power="on", temperature=26)),
                                  step(say("冷氣已開 26 度"))]
        reply = self.say("開冷氣")
        self.assertEqual(len(self.commands.sent), 1)
        second = self.tool_claude.requests[2][2][-1]["content"][0]["content"]
        self.assertIn("不再重送", second)
        self.assertIn("不再重送", reply)                          # the refusal is shown, not hidden by the reply

    def test_what_ran_is_kept_for_the_next_message_but_never_shown(self):
        self.tool_claude.steps = [step(use("add_food", name="牛奶", quantity=1)), step(say("牛奶已登記")), step(say("好"))]
        self.assertEqual(self.say("買了牛奶"), "牛奶已登記")
        self.say("謝謝")
        history = self.tool_claude.requests[2][2]
        self.assertEqual(history[0], {"role": "user", "content": "［10/21 09:00］買了牛奶"})      # when it was said
        self.assertTrue(history[1]["content"].startswith('［10/21 09:00］牛奶已登記\n\n【執行紀錄】add_food {"name": "牛奶", "quantity": 1} → ✅'))
        self.assertIn("【執行紀錄】", TOOL_RULES)
        with self.store.transaction() as s:                       # the old butler reads the same rows without it
            from homebutler.domain import conversation
            old = conversation.recent(s, s.get(Member, self.dad))
        self.assertEqual(old[1], {"role": "assistant", "content": "牛奶已登記"})

    def test_calendar_tools_appear_only_when_sync_is_on_and_the_link_is_always_shown(self):
        self.tool_claude.steps = [step(say("好"))]
        self.say("你好")
        self.assertNotIn("link_google_calendar", [t["name"] for t in self.tool_claude.requests[0][1]])

        class Accounts:
            def start(self, member_id):
                return f"https://accounts.example/auth?state=s{member_id}"

            def unlink(self, member_id):
                return "✅ 已取消 Google 日曆的連結"
        self.services.accounts = Accounts()
        self.tool_claude.steps = [step(use("link_google_calendar")), step(say("請點上面的連結登入 Google")),
                                  step(use("link_google_calendar")), step(say("點這裡：https://accounts.example/auth?state=s1"))]
        self.assertEqual(self.say("連結 Google 日曆"),
                         "請點上面的連結登入 Google\n🔗 請在 15 分鐘內打開這個連結登入 Google 並同意：\nhttps://accounts.example/auth?state=s1")
        self.assertEqual(self.say("連結 Google 日曆"), "點這裡：https://accounts.example/auth?state=s1")
        self.assertIn("unlink_google_calendar", [t["name"] for t in self.tool_claude.requests[-1][1]])

    def test_a_to_do_can_be_given_an_end_and_lose_it(self):
        self.tool_claude.steps = [step(use("add_todo", item="開會", date="2026-10-22", time="14:00", end_time="16:00")), step(say("好")),
                                  step(use("modify_todo", item="開會", no_end=True)), step(say("好"))]
        self.say("明天兩點到四點開會")
        from homebutler.store.models import Todo
        with self.store.transaction() as s:
            self.assertEqual(s.query(Todo).one().end_time.strftime("%H:%M"), "16:00")
        self.say("開會不用結束時間")
        with self.store.transaction() as s:
            self.assertIsNone(s.query(Todo).one().end_time)
        names = {t["name"]: t for t in self.tool_claude.requests[0][1]}
        self.assertIn("end_time", names["add_todo"]["input_schema"]["properties"])
        self.assertEqual(names["modify_todo"]["input_schema"]["properties"]["no_end"], {"type": "boolean"})

    def test_a_recurring_to_do_can_have_an_end(self):
        self.tool_claude.steps = [step(use("add_recurring_todo", item="週會", recur_type="每週", weekdays=[4], time="09:00", end_time="10:00")),
                                  step(say("好"))]
        self.say("每週四九點到十點開週會")
        from homebutler.store.models import TodoTemplate
        with self.store.transaction() as s:
            self.assertEqual(s.query(TodoTemplate).one().end_time.strftime("%H:%M"), "10:00")

    def test_leave_is_previewed_word_for_word_and_written_on_the_next_message(self):
        from homebutler.domain.leave_desk import LeaveDesk
        from homebutler.tests.test_leave_desk import Link
        link = Link()
        self.services.notion_link = link
        self.services.leave_desk = LeaveDesk(link, "source-1", "", ZONE_FOR_TESTS, {}, clock=lambda: NOW)
        self.tool_claude.steps = [step(say("你好"))]
        self.say("你好")
        self.assertNotIn("request_leave", [t["name"] for t in self.tool_claude.requests[-1][1]])   # no Notion database yet
        with self.store.transaction() as s:
            s.get(Member, self.dad).notion_database_id = "db1"
        self.tool_claude.steps = [step(use("request_leave", action="add", date="2026-10-28")), step(say("我幫你請好了！")),
                                  step(use("confirm_leave")), step(say("好了"))]
        self.assertEqual(self.say("下週三請假"), "📝 要在公司行事曆加上：休假 10/28（三） 整天（人員：你）嗎？回「好」我就寫進去。")
        self.assertEqual(link.calls, [])
        self.assertEqual(self.say("好"), "✅ 已寫進公司行事曆：休假 10/28（三） 整天")
        self.assertEqual(link.calls[0][0], "notion-create-pages")

    def test_a_reminder_is_part_of_the_conversation_so_done_means_that_to_do(self):
        from datetime import datetime
        from homebutler.domain.todos import service
        from homebutler.jobs import todos as todo_jobs
        with self.store.transaction() as s:
            todo_id = service.add(s, s.get(Member, self.dad), title="剪頭髮", due_date="2026-10-21", due_time="11:00", end_time="12:00").todo.id
        pushed = []
        messenger = type("Line", (), {"push": lambda _, to, text: pushed.append((to, text))})()
        todo_jobs.recurring_and_reminders(self.store, messenger, ZONE_FOR_TESTS, datetime(2026, 10, 21, 10, 50, tzinfo=ZONE_FOR_TESTS))
        self.assertEqual(pushed, [("U1", "⏰ 提醒：剪頭髮（11:00–12:00）")])
        self.tool_claude.steps = [step(say("好"))]
        self.say("完成了")
        history = self.tool_claude.requests[-1][2]
        self.assertEqual(history[0], {"role": "user", "content": "（接續之前的對話）"})
        self.assertEqual(history[1], {"role": "assistant",
                                      "content": "［10/21 10:50］⏰ 提醒：剪頭髮（11:00–12:00）\n\n【執行紀錄】提醒的待辦 todo_id=" + str(todo_id)})
        self.assertEqual(history[2], {"role": "user", "content": "完成了"})

    def test_failures_are_shown_in_the_handlers_words(self):
        self.tool_claude.steps = [step(use("delete_food", name="蛋")), step(say("已劃掉"))]
        self.assertEqual(self.say("蛋吃完了"), "已劃掉\n❌ 找不到 蛋")

    def test_remembering_is_announced_used_and_shown(self):
        self.tool_claude.steps = [step(use("remember", content="冷氣習慣 26 度")), step(say("好的")),
                                  step(say("好")),
                                  step(use("forget", content="26 度")), step(say("好的，不記了"))]
        self.assertEqual(self.say("我冷氣都開 26 度"), "好的\n（已記下：冷氣習慣 26 度）")
        self.say("早")
        self.assertIn("關於爸你記得的事：\n・冷氣習慣 26 度", self.tool_claude.requests[2][0][1]["text"])
        self.assertEqual(self.say("我的風格"), "🧠 我記得的事：\n・冷氣習慣 26 度")
        self.assertEqual(self.say("我的風格", user="U2"), f"📝 您目前沒有自訂風格，使用預設管家風格：\n{DEFAULT_STYLE}")
        self.assertEqual(self.say("26 度那個不用了"), "好的，不記了\n（已忘記：冷氣習慣 26 度）")
        with self.store.transaction() as s:
            self.assertEqual(s.query(MemberMemory).count(), 0)

    def test_a_note_already_in_the_reply_is_not_repeated(self):
        self.tool_claude.steps = [step(use("remember", content="平日 8 點出門")), step(say("好的\n（已記下：平日 8 點出門）"))]
        self.assertEqual(self.say("我平日 8 點出門"), "好的\n（已記下：平日 8 點出門）")

    def test_a_long_message_stops_in_time_and_says_what_was_done(self):
        self.clock.per_call = 15
        self.tool_claude.steps = [step(use("add_food", "a", name="牛奶")), step(use("add_food", "b", name="蛋")), step(say("不會到這裡"))]
        reply = self.say("買了牛奶和蛋")
        self.assertTrue(reply.startswith("⏱️ 處理時間太長，先停在這裡。\n已做的：\n✅"))
        self.assertEqual(len(self.tool_claude.requests), 2)

    def test_a_declined_request_says_so(self):
        self.tool_claude.steps = [SimpleNamespace(stop_reason="refusal", content=[])]
        self.assertEqual(self.say("你好"), tool_module.REFUSED)

    def test_an_api_failure_says_so_and_keeps_what_ran(self):
        self.tool_claude.steps = [step(use("add_food", name="牛奶")), RuntimeError("down")]
        reply = self.say("買了牛奶")
        self.assertTrue(reply.startswith(tool_module.FAILED + "\n已做的：\n✅"))

    def test_only_the_chosen_members_get_the_tool_butler(self):
        self.claude.answers = [{"actions": [], "reply": "舊的管家"}]
        self.assertEqual(self.say("你好", user="U2"), "舊的管家")
        self.assertEqual(self.tool_claude.requests, [])

    def test_a_reply_too_late_for_its_token_is_pushed(self):
        class LateLine(FakeLine):
            def reply(self, token, text):
                raise LineError("expired")
        self.bot.line = self.line = LateLine()
        self.tool_claude.steps = [step(say("好的"))]
        self.bot.message("U1", "token", "你好")
        self.assertEqual(self.line.pushes, [("U1", "好的")])


    def test_the_app_turns_it_on_for_the_named_members_only(self):
        from homebutler.app import create_app
        from homebutler.settings import Settings
        base = dict(database_schema=self.schema, line_channel_secret="s" * 32, line_channel_token="t", anthropic_api_key="k")
        bot = create_app(Settings(**base), store=self.store, start_jobs=False).state.line_bot
        self.assertIsNone(bot.tool_butler)
        bot = create_app(Settings(**base, assistant_tools_for=frozenset({"爸"})), store=self.store, start_jobs=False).state.line_bot
        self.assertIsInstance(bot.tool_butler, ToolButler)
        self.assertEqual((bot.butler.claude.model, bot.tool_butler.claude.model), ("claude-sonnet-5", "claude-sonnet-5-5"))
        self.assertEqual((bot.uses_tools("爸"), bot.uses_tools("媽")), (True, False))
        bot = create_app(Settings(**base, assistant_tools_for=frozenset({"*"})), store=self.store, start_jobs=False).state.line_bot
        self.assertTrue(bot.uses_tools("媽"))


    def test_each_sender_waits_only_for_their_own_messages(self):
        import base64, hashlib, hmac, json, time
        from fastapi.testclient import TestClient
        from homebutler.app import create_app
        from homebutler.settings import Settings
        app = create_app(Settings(database_schema=self.schema, line_channel_secret="s" * 32, line_channel_token="t",
                                  anthropic_api_key="k"), store=self.store, start_jobs=False)
        app.state.line_bot = self.bot
        events = [{"type": "message", "replyToken": f"r{n}", "source": {"userId": user}, "timestamp": int(time.time() * 1000),
                   "deliveryContext": {"isRedelivery": n == 1}, "message": {"type": "text", "text": "我的風格"}}
                  for n, user in enumerate(("U1", "U2"))]
        body = json.dumps({"events": events}).encode()
        signature = base64.b64encode(hmac.new(b"s" * 32, body, hashlib.sha256).digest()).decode()
        with TestClient(app) as client:
            with self.assertLogs("homebutler.line", "INFO") as logged:
                self.assertEqual(client.post("/callback", content=body, headers={"X-Line-Signature": signature}).status_code, 200)
            for _ in range(50):
                if len(self.line.replies) == 2:
                    break
                time.sleep(0.02)
        self.assertEqual(set(app.state.line_locks), {"U1", "U2"})
        self.assertEqual(len(self.line.replies), 2)
        self.assertTrue(any("(redelivery)" in line for line in logged.output))


class MemoryTests(ToolBase):
    def test_limits_duplicates_and_ambiguous_forgetting(self):
        with self.store.transaction() as s:
            dad = s.get(Member, self.dad)
            self.assertEqual(memory.remember(s, dad, "  週末不用叫我  "), "✅ 已記下：週末不用叫我")
            self.assertEqual(memory.remember(s, dad, "週末不用叫我"), "✅ 本來就記得：週末不用叫我")
            memory.remember(s, dad, "週一倒垃圾")
            self.assertTrue(memory.forget(s, dad, "週").startswith("❌ 有多筆符合"))
            self.assertTrue(memory.forget(s, dad, "游泳").startswith("❌ 沒有記著「游泳」"))
            for n in range(memory.LIMIT - 2):
                memory.remember(s, dad, f"事情{n}")
            self.assertTrue(memory.remember(s, dad, "再一件").startswith("❌ 記住的事已經有"))
            self.assertEqual(memory.notes(s, s.get(Member, self.mom)), [])
