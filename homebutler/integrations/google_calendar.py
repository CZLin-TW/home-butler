"""Google sign-in (OAuth, for one member's own calendar) and the Calendar API, as plain HTTPS calls.

The scope is `calendar.app.created`: HB can make its own calendar and change events in calendars it made,
and sees nothing else of the member's calendars.

Errors: `GoogleAuthError` when the sign-in no longer works (revoked, expired, wrong client), which needs the
member to link again; `GoogleError` for anything else, which the next sync simply tries again.
"""
from __future__ import annotations

from urllib.parse import urlencode

AUTH = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN = "https://oauth2.googleapis.com/token"
REVOKE = "https://oauth2.googleapis.com/revoke"
API = "https://www.googleapis.com/calendar/v3"
SCOPE = "https://www.googleapis.com/auth/calendar.app.created"
CALLBACK_PATH = "/v2/oauth/google/callback"
NOTIFY_PATH = "/v2/google/notify"            # where Google says a watched calendar changed


class GoogleError(RuntimeError):
    def __init__(self, message: str, status: int = 0):
        super().__init__(message)
        self.status = status


class GoogleAuthError(GoogleError):
    pass


class GoogleOAuth:
    def __init__(self, client_id: str, client_secret: str, public_url: str, http):
        self.client_id, self.client_secret, self.http = client_id, client_secret, http
        self.redirect_uri = public_url + CALLBACK_PATH

    def sign_in_url(self, state: str) -> str:
        return AUTH + "?" + urlencode({"client_id": self.client_id, "redirect_uri": self.redirect_uri, "response_type": "code",
                                       "scope": SCOPE, "access_type": "offline", "prompt": "consent", "state": state})

    def _token(self, form: dict) -> dict:
        try:
            response = self.http.post(TOKEN, data={**form, "client_id": self.client_id, "client_secret": self.client_secret}, timeout=15)
            body = response.json()
        except Exception as error:
            raise GoogleError(f"token request failed ({type(error).__name__})") from None
        if response.status_code == 200 and body.get("access_token"):
            return body
        if body.get("error") in ("invalid_grant", "invalid_client", "unauthorized_client"):
            raise GoogleAuthError(f"token refused ({body.get('error')})", response.status_code)
        raise GoogleError(f"token request: HTTP {response.status_code}", response.status_code)

    def exchange(self, code: str) -> dict:
        """{"access_token", "expires_in", "refresh_token"?}"""
        return self._token({"grant_type": "authorization_code", "code": code, "redirect_uri": self.redirect_uri})

    def refresh(self, refresh_token: str) -> dict:
        return self._token({"grant_type": "refresh_token", "refresh_token": refresh_token})

    def revoke(self, token: str) -> None:
        try:
            self.http.post(REVOKE, data={"token": token}, timeout=15)
        except Exception:
            pass                                  # unlinking goes on; the member can also remove access in Google


class Calendar:
    """One member's calendar access; `token()` returns a valid access token (refreshing it when needed)."""

    def __init__(self, token, http):
        self.token, self.http = token, http

    def _call(self, method: str, path: str, *, params=None, body=None, missing_ok=False):
        try:
            response = self.http.request(method, API + path, params=params, json=body, timeout=20,
                                         headers={"Authorization": "Bearer " + self.token()})
        except GoogleError:
            raise
        except Exception as error:
            raise GoogleError(f"{method} {path.split('/')[1]}: {type(error).__name__}") from None
        if missing_ok and response.status_code in (404, 410):
            return None
        if response.status_code == 401:
            raise GoogleAuthError("calendar refused the token", 401)
        if response.status_code >= 300:
            raise GoogleError(f"{method} {path.split('/')[1]}: HTTP {response.status_code}", response.status_code)
        return response.json() if response.content else {}

    def create_calendar(self, summary: str, zone: str) -> str:
        return self._call("POST", "/calendars", body={"summary": summary, "timeZone": zone})["id"]

    def calendar_exists(self, calendar_id: str) -> bool:
        return self._call("GET", f"/calendars/{_quote(calendar_id)}", missing_ok=True) is not None

    def events(self, calendar_id: str, time_min: str, time_max: str) -> list[dict]:
        """Every event in the window, recurring ones as separate instances; cancelled ones left out."""
        found, page = [], None
        while True:
            params = {"singleEvents": "true", "timeMin": time_min, "timeMax": time_max, "maxResults": 250}
            if page:
                params["pageToken"] = page
            data = self._call("GET", f"/calendars/{_quote(calendar_id)}/events", params=params)
            found += [e for e in data.get("items", []) if e.get("status") != "cancelled"]
            page = data.get("nextPageToken")
            if not page:
                return found

    def event(self, calendar_id: str, event_id: str) -> dict | None:
        data = self._call("GET", f"/calendars/{_quote(calendar_id)}/events/{_quote(event_id)}", missing_ok=True)
        return None if data is None or data.get("status") == "cancelled" else data

    def insert(self, calendar_id: str, body: dict) -> dict:
        return self._call("POST", f"/calendars/{_quote(calendar_id)}/events", body=body)

    def patch(self, calendar_id: str, event_id: str, body: dict) -> dict | None:
        return self._call("PATCH", f"/calendars/{_quote(calendar_id)}/events/{_quote(event_id)}", body=body, missing_ok=True)

    def delete(self, calendar_id: str, event_id: str) -> None:
        self._call("DELETE", f"/calendars/{_quote(calendar_id)}/events/{_quote(event_id)}", missing_ok=True)

    def watch(self, calendar_id: str, channel_id: str, address: str, token: str, seconds: int) -> dict:
        """Ask Google to say when this calendar's events change. {"id", "resourceId", "expiration" (ms)}."""
        return self._call("POST", f"/calendars/{_quote(calendar_id)}/events/watch",
                          body={"id": channel_id, "type": "web_hook", "address": address, "token": token,
                                "params": {"ttl": str(seconds)}})

    def stop(self, channel_id: str, resource_id: str) -> None:
        self._call("POST", "/channels/stop", body={"id": channel_id, "resourceId": resource_id}, missing_ok=True)


def _quote(value: str) -> str:
    from urllib.parse import quote
    return quote(value, safe="")
