"""Members' linked outside accounts (Google Calendar for now): the sign-in link the butler hands out, the
tokens it brings back (encrypted with ACCOUNT_KEY), refreshing them, and unlinking.

- A sign-in link works once, for 15 minutes; only a hash of its state is stored.
- Linking makes (or finds again) the member's 「待辦」 calendar; its id stays across unlinking.
- A sign-in Google no longer accepts marks the account broken and tells the member once on LINE, so they
  can link again; nothing retries a refused sign-in.
"""
from __future__ import annotations

import hashlib
import logging
import secrets
import threading
from datetime import timedelta

from sqlalchemy import delete, select

from homebutler.integrations.google_calendar import Calendar, GoogleAuthError, GoogleError
from homebutler.store.models import ExternalAccount, Member, OAuthState, utcnow

log = logging.getLogger("homebutler.accounts")

GOOGLE = "google"
LINK_MINUTES = 15
CALENDAR_NAME = "待辦"
BROKEN_NOTICE = "⚠️ Google 日曆的連結失效了（可能在 Google 那邊取消了授權），待辦暫停同步。跟我說「連結 Google 日曆」就能重新連結。"


def _hash(state: str) -> str:
    return hashlib.sha256(state.encode()).hexdigest()


class Accounts:
    def __init__(self, store, oauth, key: str, zone_name: str, http, messenger=None, clock=utcnow):
        from cryptography.fernet import Fernet
        self.store, self.oauth, self.zone_name, self.http, self.messenger, self.clock = store, oauth, zone_name, http, messenger, clock
        self.fernet = Fernet(key.encode())
        self.lock = threading.Lock()

    def _seal(self, value: str) -> str:
        return self.fernet.encrypt(value.encode()).decode() if value else ""

    def _open(self, value: str) -> str:
        return self.fernet.decrypt(value.encode()).decode() if value else ""

    # ── linking ────────────────────────────────────────────────────────────

    def start(self, member_id: int) -> str:
        state = secrets.token_urlsafe(32)
        with self.store.transaction() as s:
            s.execute(delete(OAuthState).where(OAuthState.expires_at < self.clock()))
            s.add(OAuthState(state_hash=_hash(state), member_id=member_id, provider=GOOGLE,
                             expires_at=self.clock() + timedelta(minutes=LINK_MINUTES)))
        return self.oauth.sign_in_url(state)

    def finish(self, state: str, code: str) -> tuple[bool, str]:
        """What the sign-in page says: whether it worked, and the words for the member."""
        with self.store.transaction() as s:
            found = s.scalar(select(OAuthState).where(OAuthState.state_hash == _hash(state or "")))
            if found is not None:
                s.delete(found)
            if found is None or found.expires_at < self.clock() or found.provider != GOOGLE:
                return False, "這個連結已經用過或過期了，請回 LINE 再說一次「連結 Google 日曆」。"
            member_id = found.member_id
        try:
            tokens = self.oauth.exchange(code)
        except GoogleError:
            log.warning("Google sign-in could not be completed")
            return False, "Google 登入沒有完成，請回 LINE 再試一次。"
        if not tokens.get("refresh_token"):
            return False, "Google 沒有給長期授權，請回 LINE 再試一次。"
        with self.lock, self.store.transaction() as s:
            account = s.scalar(select(ExternalAccount).where(ExternalAccount.member_id == member_id, ExternalAccount.provider == GOOGLE))
            if account is None:
                account = ExternalAccount(member_id=member_id, provider=GOOGLE, data={})
                s.add(account)
            account.status, account.access_token = "linked", self._seal(tokens["access_token"])
            account.refresh_token = self._seal(tokens["refresh_token"])
            account.expires_at = self.clock() + timedelta(seconds=int(tokens.get("expires_in") or 3600) - 60)
            calendar_id = (account.data or {}).get("calendar_id")
        try:
            calendar = self.calendar(member_id)
            if not calendar_id or not calendar.calendar_exists(calendar_id):
                calendar_id = calendar.create_calendar(CALENDAR_NAME, self.zone_name)
        except GoogleError:
            log.warning("the 待辦 calendar could not be made")
            return False, "已登入，但建立「待辦」日曆失敗，請回 LINE 再說一次「連結 Google 日曆」。"
        with self.store.transaction() as s:
            account = s.scalar(select(ExternalAccount).where(ExternalAccount.member_id == member_id, ExternalAccount.provider == GOOGLE))
            account.data = {**(account.data or {}), "calendar_id": calendar_id}
        return True, "✅ 已連結 Google 日曆。之後放在「待辦」日曆的行程會出現在待辦，HB 的待辦也會出現在「待辦」日曆。可以回 LINE 了。"

    def unlink(self, member_id: int) -> str:
        with self.lock, self.store.transaction() as s:
            account = s.scalar(select(ExternalAccount).where(ExternalAccount.member_id == member_id, ExternalAccount.provider == GOOGLE))
            if account is None or account.status == "unlinked":
                return "❌ 目前沒有連結 Google 日曆"
            token = self._open(account.refresh_token)
            account.status, account.access_token, account.refresh_token, account.expires_at = "unlinked", "", "", None
        if token:
            self.oauth.revoke(token)
        return "✅ 已取消 Google 日曆的連結；「待辦」日曆和裡面的行程留在 Google，不會刪除"

    def status(self, member_id: int) -> str:
        with self.store.transaction() as s:
            account = s.scalar(select(ExternalAccount).where(ExternalAccount.member_id == member_id, ExternalAccount.provider == GOOGLE))
            return account.status if account else "unlinked"

    # ── using it ───────────────────────────────────────────────────────────

    def linked(self) -> list[tuple[int, str]]:
        """(member id, calendar id) of every working link."""
        with self.store.transaction() as s:
            rows = s.scalars(select(ExternalAccount).where(ExternalAccount.provider == GOOGLE, ExternalAccount.status == "linked"))
            return [(a.member_id, a.data["calendar_id"]) for a in rows if (a.data or {}).get("calendar_id")]

    def own_calendar(self, member_id: int, key: str, name: str) -> str:
        """Another calendar HB keeps for the member (the Notion copy): made the first time, its id kept in
        the account's data under `key`. Raises like any calendar call."""
        with self.store.transaction() as s:
            account = s.scalar(select(ExternalAccount).where(ExternalAccount.member_id == member_id, ExternalAccount.provider == GOOGLE))
            found = (account.data or {}).get(key)
        if found:
            return found
        made = self.calendar(member_id).create_calendar(name, self.zone_name)
        with self.store.transaction() as s:
            account = s.scalar(select(ExternalAccount).where(ExternalAccount.member_id == member_id, ExternalAccount.provider == GOOGLE))
            account.data = {**(account.data or {}), key: made}
        return made

    def forget_calendar(self, member_id: int, key: str) -> None:
        """The calendar under `key` is gone (deleted in Google): the next run makes a new one."""
        with self.store.transaction() as s:
            account = s.scalar(select(ExternalAccount).where(ExternalAccount.member_id == member_id, ExternalAccount.provider == GOOGLE))
            if account is not None:
                account.data = {k: v for k, v in (account.data or {}).items() if k != key}

    def calendar(self, member_id: int) -> Calendar:
        return Calendar(lambda: self.token(member_id), self.http)

    def token(self, member_id: int) -> str:
        with self.lock:
            with self.store.transaction() as s:
                account = s.scalar(select(ExternalAccount).where(ExternalAccount.member_id == member_id, ExternalAccount.provider == GOOGLE))
                if account is None or account.status != "linked":
                    raise GoogleAuthError("not linked")
                if account.expires_at and account.expires_at > self.clock():
                    return self._open(account.access_token)
                refresh = self._open(account.refresh_token)
            try:
                tokens = self.oauth.refresh(refresh)
            except GoogleAuthError:
                self._broken(member_id)
                raise
            with self.store.transaction() as s:
                account = s.scalar(select(ExternalAccount).where(ExternalAccount.member_id == member_id, ExternalAccount.provider == GOOGLE))
                account.access_token = self._seal(tokens["access_token"])
                if tokens.get("refresh_token"):
                    account.refresh_token = self._seal(tokens["refresh_token"])
                account.expires_at = self.clock() + timedelta(seconds=int(tokens.get("expires_in") or 3600) - 60)
            return tokens["access_token"]

    def _broken(self, member_id: int) -> None:
        with self.store.transaction() as s:
            account = s.scalar(select(ExternalAccount).where(ExternalAccount.member_id == member_id, ExternalAccount.provider == GOOGLE))
            if account is None or account.status != "linked":
                return
            account.status, account.access_token, account.refresh_token = "broken", "", ""
            target = s.get(Member, member_id).line_user_id
        log.warning("a Google Calendar link stopped working")
        if self.messenger is not None and target:
            try:
                self.messenger.push(target, BROKEN_NOTICE)
            except Exception:
                log.warning("broken-link notice not delivered")
