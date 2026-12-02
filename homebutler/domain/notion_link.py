"""A member's link to Notion's MCP server (integrations/notion_mcp.py), used only to write their own leave.

Like the Google link (domain/accounts.py): a one-use sign-in link from the butler (15 minutes), tokens kept
sealed with ACCOUNT_KEY, refreshed when needed. Differences that matter:
- Every refresh replaces the refresh token and retires the old one; using a retired one can revoke the
  whole grant. So refreshes go one at a time (a lock) and the new token is saved before anything else.
- A grant lasts at most 180 days: a week before, the member is reminded once on LINE to link again.
- A refused sign-in marks the link broken and tells the member once; nothing retries it.
HB registers itself with Notion once and keeps the client id (system_state), since registering again would
orphan earlier grants.
"""
from __future__ import annotations

import hashlib
import json
import logging
import secrets
import threading
from datetime import timedelta

from sqlalchemy import delete, select

from homebutler.domain import system_state
from homebutler.integrations.notion_mcp import NotionAuthError, NotionMCPError, pkce
from homebutler.store.models import ExternalAccount, Member, OAuthState, utcnow

log = logging.getLogger("homebutler.notion_link")

NOTION = "notion"
CLIENT_KEY = "notion_mcp_client"
LINK_MINUTES = 15
GRANT_DAYS, REMIND_BEFORE = 180, timedelta(days=7)
BROKEN_NOTICE = "⚠️ Notion 的連結失效了（可能在 Notion 那邊中斷了連線，或改了密碼），管家暫時不能幫你寫休假。跟我說「連結 Notion」就能重新連結。"
EXPIRY_NOTICE = "⏳ Notion 的連結再一週就到期了（Notion 規定最長 180 天），跟我說「連結 Notion」重新登入一次就好。"


def _hash(state: str) -> str:
    return hashlib.sha256(state.encode()).hexdigest()


class NotionLink:
    def __init__(self, store, mcp, key: str, messenger=None, clock=utcnow):
        from cryptography.fernet import Fernet
        self.store, self.mcp, self.messenger, self.clock = store, mcp, messenger, clock
        self.fernet = Fernet(key.encode())
        self.lock = threading.Lock()

    def _seal(self, value: str) -> str:
        return self.fernet.encrypt(value.encode()).decode() if value else ""

    def _open(self, value: str) -> str:
        return self.fernet.decrypt(value.encode()).decode() if value else ""

    def _account(self, s, member_id):
        return s.scalar(select(ExternalAccount).where(ExternalAccount.member_id == member_id, ExternalAccount.provider == NOTION))

    def client_id(self) -> str:
        with self.store.transaction() as s:
            kept = system_state.get(s, CLIENT_KEY)
        if kept:
            return json.loads(kept)["client_id"]
        made = self.mcp.register()
        with self.store.transaction() as s:
            system_state.set_(s, CLIENT_KEY, json.dumps({"client_id": made["client_id"]}))
        return made["client_id"]

    # ── linking ────────────────────────────────────────────────────────────

    def start(self, member_id: int) -> str:
        state, (verifier, challenge) = secrets.token_urlsafe(32), pkce()
        url = self.mcp.sign_in_url(self.client_id(), state, challenge)
        with self.store.transaction() as s:
            s.execute(delete(OAuthState).where(OAuthState.expires_at < self.clock()))
            s.add(OAuthState(state_hash=_hash(state), member_id=member_id, provider=NOTION, verifier=self._seal(verifier),
                             expires_at=self.clock() + timedelta(minutes=LINK_MINUTES)))
        return url

    def finish(self, state: str, code: str) -> tuple[bool, str]:
        with self.store.transaction() as s:
            found = s.scalar(select(OAuthState).where(OAuthState.state_hash == _hash(state or "")))
            if found is not None:
                s.delete(found)
            if found is None or found.expires_at < self.clock() or found.provider != NOTION:
                return False, "這個連結已經用過或過期了，請回 LINE 再說一次「連結 Notion」。"
            member_id, verifier = found.member_id, self._open(found.verifier or "")
        try:
            tokens = self.mcp.exchange(self.client_id(), code, verifier)
        except NotionMCPError:
            log.warning("Notion sign-in could not be completed")
            return False, "Notion 登入沒有完成，請回 LINE 再試一次。"
        if not tokens.get("refresh_token"):
            return False, "Notion 沒有給長期授權，請回 LINE 再試一次。"
        with self.lock, self.store.transaction() as s:
            account = self._account(s, member_id)
            if account is None:
                account = ExternalAccount(member_id=member_id, provider=NOTION, data={})
                s.add(account)
            account.status = "linked"
            account.access_token, account.refresh_token = self._seal(tokens["access_token"]), self._seal(tokens["refresh_token"])
            account.expires_at = self.clock() + timedelta(seconds=int(tokens.get("expires_in") or 3600) - 60)
            account.data = {"user_id": tokens.get("user_id", ""), "workspace_id": tokens.get("workspace_id", ""),
                            "linked_at": self.clock().isoformat()}
        return True, "✅ 已連結 Notion。之後可以跟管家說「下週三請假」，管家會先給你看要寫什麼，你同意才寫進公司行事曆。可以回 LINE 了。"

    def unlink(self, member_id: int) -> str:
        with self.lock, self.store.transaction() as s:
            account = self._account(s, member_id)
            if account is None or account.status == "unlinked":
                return "❌ 目前沒有連結 Notion"
            account.status, account.access_token, account.refresh_token, account.expires_at = "unlinked", "", "", None
        return "✅ 已取消 Notion 的連結。也可以到 Notion 的「設定 → 連線」把「HomeButler（家庭管家）」移除。"

    def status(self, member_id: int) -> str:
        with self.store.transaction() as s:
            account = self._account(s, member_id)
            return account.status if account else "unlinked"

    def user_id(self, member_id: int) -> str:
        with self.store.transaction() as s:
            account = self._account(s, member_id)
            return (account.data or {}).get("user_id", "") if account else ""

    # ── using it ───────────────────────────────────────────────────────────

    def token(self, member_id: int) -> str:
        with self.lock:
            with self.store.transaction() as s:
                account = self._account(s, member_id)
                if account is None or account.status != "linked":
                    raise NotionAuthError("not linked")
                if account.expires_at and account.expires_at > self.clock():
                    return self._open(account.access_token)
                refresh = self._open(account.refresh_token)
            try:
                tokens = self.mcp.refresh(self.client_id(), refresh)
            except NotionAuthError:
                self._broken(member_id)
                raise
            with self.store.transaction() as s:                       # the new refresh token first: the old one is gone
                account = self._account(s, member_id)
                account.access_token = self._seal(tokens["access_token"])
                if tokens.get("refresh_token"):
                    account.refresh_token = self._seal(tokens["refresh_token"])
                account.expires_at = self.clock() + timedelta(seconds=int(tokens.get("expires_in") or 3600) - 60)
            return tokens["access_token"]

    def tool(self, member_id: int, name: str, arguments: dict) -> dict:
        try:
            return self.mcp.tool(self.token(member_id), name, arguments)
        except NotionAuthError:
            self._broken(member_id)
            raise

    def _push(self, member_id: int, text: str) -> None:
        with self.store.transaction() as s:
            target = s.get(Member, member_id).line_user_id
        if self.messenger is not None and target:
            try:
                self.messenger.push(target, text)
            except Exception:
                log.warning("a Notion link notice was not delivered")

    def _broken(self, member_id: int) -> None:
        with self.store.transaction() as s:
            account = self._account(s, member_id)
            if account is None or account.status != "linked":
                return
            account.status, account.access_token, account.refresh_token = "broken", "", ""
        log.warning("a Notion link stopped working")
        self._push(member_id, BROKEN_NOTICE)

    def remind_expiring(self) -> int:
        """Once, a week before the 180 days are up. Returns how many were reminded."""
        reminded = []
        with self.store.transaction() as s:
            for account in s.scalars(select(ExternalAccount).where(ExternalAccount.provider == NOTION, ExternalAccount.status == "linked")):
                data = account.data or {}
                try:
                    from datetime import datetime
                    linked = datetime.fromisoformat(data.get("linked_at", ""))
                except ValueError:
                    continue
                if not data.get("reminded") and self.clock() >= linked + timedelta(days=GRANT_DAYS) - REMIND_BEFORE:
                    account.data = {**data, "reminded": True}
                    reminded.append(account.member_id)
        for member_id in reminded:
            self._push(member_id, EXPIRY_NOTICE)
        return len(reminded)
