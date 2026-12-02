import json
import unittest
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qs, urlparse

from homebutler.domain import households
from homebutler.integrations.notion_mcp import MCP_URL, PROTOCOL, NotionAuthError, NotionMCP, NotionMCPError, pkce
from homebutler.store.models import ExternalAccount, Member, OAuthState
from homebutler.tests.helpers import StoreTest
from homebutler.tests.test_calendar import HAVE_CRYPTO, _stand_in_fernet

NOW = datetime(2026, 12, 3, 1, 0, tzinfo=timezone.utc)
METADATA = {"issuer": "https://mcp.notion.com", "authorization_endpoint": "https://mcp.notion.com/authorize",
            "token_endpoint": "https://mcp.notion.com/token", "registration_endpoint": "https://mcp.notion.com/register",
            "code_challenge_methods_supported": ["S256"]}


class Reply:
    def __init__(self, status=200, body=None, text="", kind="application/json"):
        self.status_code, self._body, self.text, self.headers = status, body, text, {"content-type": kind}

    def json(self):
        if self._body is None:
            raise ValueError
        return self._body


class Http:
    """Answers like Notion's server; records what was sent."""
    def __init__(self):
        self.sent, self.tokens, self.refused, self.tool_answer = [], [], False, None
        self.counter = 0

    def get(self, url, timeout):
        return Reply(body=METADATA)

    def post(self, url, timeout, json=None, data=None, headers=None):
        self.sent.append((url, json, data, headers))
        if url.endswith("/register"):
            return Reply(201, {"client_id": "client-1"})
        if url.endswith("/token"):
            if self.refused:
                return Reply(400, {"error": "invalid_grant"})
            self.counter += 1
            body = {"access_token": f"access-{self.counter}", "expires_in": 28800, "refresh_token": f"refresh-{self.counter}"}
            if data.get("grant_type") == "authorization_code":
                body.update(user_id="user-cz", workspace_id="ws-1")
            return Reply(body=body)
        if url == MCP_URL:
            if headers["Authorization"] == "Bearer dead":
                return Reply(401, {})
            answer = self.tool_answer or {"content": [{"type": "text", "text": '{"ok": true}'}]}
            message = {"jsonrpc": "2.0", "id": json["id"], "result": answer}
            if json["params"].get("name") == "streamed":
                return Reply(text=f'event: message\ndata: {{"jsonrpc":"2.0","method":"notifications/progress"}}\n\n'
                                  f"data: {__import__('json').dumps(message)}\n\n", kind="text/event-stream")
            return Reply(body=message)
        raise AssertionError(url)


class ClientTests(unittest.TestCase):
    def test_pkce_and_the_sign_in_address(self):
        verifier, challenge = pkce()
        self.assertGreaterEqual(len(verifier), 43)
        self.assertNotEqual(verifier, challenge)
        url = NotionMCP("https://hb.example", Http()).sign_in_url("client-1", "s1", challenge)
        query = parse_qs(urlparse(url).query)
        self.assertEqual((query["resource"][0], query["code_challenge_method"][0], query["redirect_uri"][0]),
                         (MCP_URL, "S256", "https://hb.example/v2/oauth/notion/callback"))

    def test_calls_carry_the_protocol_headers_and_read_json_or_a_stream(self):
        http = Http()
        mcp = NotionMCP("https://hb.example", http)
        self.assertEqual(mcp.tool("tok", "notion-get-self", {}), {"ok": True})
        _, body, _, headers = http.sent[-1]
        self.assertEqual((headers["MCP-Protocol-Version"], headers["Mcp-Method"], headers["Mcp-Name"]), (PROTOCOL, "tools/call", "notion-get-self"))
        self.assertEqual(body["params"]["_meta"]["io.modelcontextprotocol/protocolVersion"], PROTOCOL)
        self.assertEqual(mcp.tool("tok", "streamed", {}), {"ok": True})

    def test_errors(self):
        http = Http()
        mcp = NotionMCP("https://hb.example", http)
        with self.assertRaises(NotionAuthError):
            mcp.tool("dead", "notion-get-self", {})
        http.tool_answer = {"isError": True, "content": [{"type": "text", "text": "bad property"}],
                            "structuredContent": {"error": {"code": "validation_error", "message": "Date is wrong"}}}
        with self.assertRaises(NotionMCPError) as raised:
            mcp.tool("tok", "notion-create-pages", {})
        self.assertEqual(raised.exception.code, "validation_error")
        http.refused = True
        with self.assertRaises(NotionAuthError):
            mcp.refresh("client-1", "old")


class LinkTests(StoreTest):
    def setUp(self):
        super().setUp()
        if not HAVE_CRYPTO:
            _stand_in_fernet()
        from cryptography.fernet import Fernet
        from homebutler.domain.notion_link import NotionLink
        with self.store.transaction() as s:
            home = households.ensure(s, "A")
            me = Member(household_id=home.id, name="爸", line_user_id="U1", active=True, notion_database_id="db1")
            s.add(me)
            s.flush()
            self.me = me.id
        self.now = NOW
        self.http, self.pushed = Http(), []
        messenger = type("Line", (), {"push": lambda _, to, text: self.pushed.append((to, text))})()
        self.link = NotionLink(self.store, NotionMCP("https://hb.example", self.http), Fernet.generate_key().decode(),
                               messenger, clock=lambda: self.now)

    def sign_in(self):
        url = self.link.start(self.me)
        state = parse_qs(urlparse(url).query)["state"][0]
        return self.link.finish(state, "code")

    def test_signing_in_registers_once_keeps_the_verifier_sealed_and_the_user(self):
        url = self.link.start(self.me)
        with self.store.transaction() as s:
            kept = s.query(OAuthState).one().verifier
        self.assertTrue(kept.startswith("sealed:") or kept.startswith("gAAAA"))
        state = parse_qs(urlparse(url).query)["state"][0]
        self.assertTrue(self.link.finish(state, "code")[0])
        exchange = [d for u, _, d, _ in self.http.sent if u.endswith("/token")][0]
        self.assertEqual((exchange["resource"], exchange["client_id"]), (MCP_URL, "client-1"))
        self.assertTrue(exchange["code_verifier"])
        self.assertEqual(self.link.user_id(self.me), "user-cz")
        self.sign_in()
        self.assertEqual(sum(1 for u, *_ in self.http.sent if u.endswith("/register")), 1)
        self.assertFalse(self.link.finish(state, "code")[0])                     # used once

    def test_a_refresh_keeps_the_new_token_and_a_refusal_breaks_the_link_once(self):
        self.sign_in()
        self.now += timedelta(hours=9)
        self.assertEqual(self.link.token(self.me), "access-2")
        refresh = [d for u, _, d, _ in self.http.sent if u.endswith("/token")][-1]
        self.assertEqual((refresh["refresh_token"], refresh["resource"]), ("refresh-1", MCP_URL))
        self.now += timedelta(hours=9)
        self.assertEqual(self.link.token(self.me), "access-3")
        self.assertEqual([d for u, _, d, _ in self.http.sent if u.endswith("/token")][-1]["refresh_token"], "refresh-2")
        self.now += timedelta(hours=9)
        self.http.refused = True
        for _ in range(2):
            with self.assertRaises(NotionAuthError):
                self.link.token(self.me)
        self.assertEqual(self.link.status(self.me), "broken")
        self.assertEqual(len(self.pushed), 1)

    def test_a_reminder_a_week_before_the_180_days_once(self):
        self.sign_in()
        self.now += timedelta(days=172)
        self.assertEqual(self.link.remind_expiring(), 0)
        self.now += timedelta(days=2)
        self.assertEqual(self.link.remind_expiring(), 1)
        self.assertEqual(self.link.remind_expiring(), 0)
        self.assertIn("再一週就到期", self.pushed[0][1])

    def test_unlinking(self):
        self.sign_in()
        self.assertTrue(self.link.unlink(self.me).startswith("✅"))
        with self.store.transaction() as s:
            self.assertEqual(s.query(ExternalAccount).one().refresh_token, "")
        with self.assertRaises(NotionAuthError):
            self.link.token(self.me)
