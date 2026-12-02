"""Notion's hosted MCP server, as plain HTTPS calls (no MCP SDK): signing a member in, and calling its tools.

Used only to write the member's own leave into the company calendar (docs/assistant-upgrade-plan.md §5); all
reading stays on the read-only integration (integrations/notion.py), which also sees formula values.

Sign-in (https://developers.notion.com/guides/mcp/build-mcp-client): OAuth with PKCE (S256) and the
`resource` parameter on every authorization and token request; the endpoints come from the authorization
server's metadata; HB registers itself once as a public client and keeps the client id. Access tokens last
about eight hours; every refresh hands out a new refresh token and retires the old one, and using a retired
one can revoke the whole grant, so refreshes must never overlap (the caller holds a lock). A grant lasts at
most 180 days.

Calls use the stateless 2026-07-28 protocol: each request stands alone (no initialize, no session), with the
Mcp-Method / Mcp-Name headers; the answer is JSON or a short event stream.
"""
from __future__ import annotations

import base64
import hashlib
import json
import secrets
from urllib.parse import urlencode

MCP_URL = "https://mcp.notion.com/mcp"
METADATA_URL = "https://mcp.notion.com/.well-known/oauth-authorization-server"
PROTOCOL = "2026-07-28"
CALLBACK_PATH = "/v2/oauth/notion/callback"
CLIENT = {"name": "HomeButler", "version": "1"}


class NotionMCPError(RuntimeError):
    def __init__(self, message: str, status: int = 0, code: str = ""):
        super().__init__(message)
        self.status, self.code = status, code


class NotionAuthError(NotionMCPError):
    """The sign-in no longer works (refused, revoked, expired after 180 days): the member must link again."""


def pkce() -> tuple[str, str]:
    """(verifier, challenge)"""
    verifier = base64.urlsafe_b64encode(secrets.token_bytes(32)).rstrip(b"=").decode()
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    return verifier, challenge


class NotionMCP:
    def __init__(self, public_url: str, http):
        self.redirect_uri, self.http = public_url + CALLBACK_PATH, http
        self._metadata = None

    # ── sign-in ─────────────────────────────────────────────────────────────

    def metadata(self) -> dict:
        if self._metadata is None:
            try:
                response = self.http.get(METADATA_URL, timeout=15)
                found = response.json()
            except Exception as error:
                raise NotionMCPError(f"metadata: {type(error).__name__}") from None
            if response.status_code != 200 or "S256" not in (found.get("code_challenge_methods_supported") or []):
                raise NotionMCPError(f"metadata: HTTP {response.status_code}", response.status_code)
            self._metadata = found
        return self._metadata

    def register(self) -> dict:
        """Once per issuer: {"client_id", ...}. Registering again orphans earlier grants, so keep the result."""
        try:
            response = self.http.post(self.metadata()["registration_endpoint"], timeout=15, json={
                "client_name": "HomeButler（家庭管家）", "redirect_uris": [self.redirect_uri],
                "grant_types": ["authorization_code", "refresh_token"], "response_types": ["code"],
                "token_endpoint_auth_method": "none"}, headers={"Accept": "application/json"})
            found = response.json()
        except NotionMCPError:
            raise
        except Exception as error:
            raise NotionMCPError(f"register: {type(error).__name__}") from None
        if response.status_code not in (200, 201) or not found.get("client_id"):
            raise NotionMCPError(f"register: HTTP {response.status_code}", response.status_code)
        return found

    def sign_in_url(self, client_id: str, state: str, challenge: str) -> str:
        return self.metadata()["authorization_endpoint"] + "?" + urlencode({
            "response_type": "code", "client_id": client_id, "redirect_uri": self.redirect_uri, "state": state,
            "code_challenge": challenge, "code_challenge_method": "S256", "resource": MCP_URL, "prompt": "consent"})

    def _token(self, form: dict) -> dict:
        try:
            response = self.http.post(self.metadata()["token_endpoint"], data={**form, "resource": MCP_URL}, timeout=15)
            body = response.json()
        except NotionMCPError:
            raise
        except Exception as error:
            raise NotionMCPError(f"token: {type(error).__name__}") from None
        if response.status_code == 200 and body.get("access_token"):
            return body
        if body.get("error") in ("invalid_grant", "invalid_client", "unauthorized_client"):
            raise NotionAuthError(f"token refused ({body.get('error')})", response.status_code)
        raise NotionMCPError(f"token: HTTP {response.status_code}", response.status_code)

    def exchange(self, client_id: str, code: str, verifier: str) -> dict:
        """{"access_token", "expires_in", "refresh_token", "user_id", "workspace_id", ...}; the identity fields
        come only here, not on refresh."""
        return self._token({"grant_type": "authorization_code", "code": code, "client_id": client_id,
                            "redirect_uri": self.redirect_uri, "code_verifier": verifier})

    def refresh(self, client_id: str, refresh_token: str) -> dict:
        return self._token({"grant_type": "refresh_token", "refresh_token": refresh_token, "client_id": client_id})

    # ── calls ───────────────────────────────────────────────────────────────

    def call(self, token: str, method: str, params: dict | None = None, timeout: float = 30) -> dict:
        params = dict(params or {})
        params["_meta"] = {"io.modelcontextprotocol/protocolVersion": PROTOCOL,
                           "io.modelcontextprotocol/clientCapabilities": {}, "io.modelcontextprotocol/clientInfo": CLIENT}
        headers = {"Authorization": "Bearer " + token, "Content-Type": "application/json",
                   "Accept": "application/json, text/event-stream", "MCP-Protocol-Version": PROTOCOL, "Mcp-Method": method}
        if method == "tools/call":
            headers["Mcp-Name"] = params.get("name", "")
        request_id = secrets.token_hex(8)
        try:
            response = self.http.post(MCP_URL, headers=headers, timeout=timeout,
                                      json={"jsonrpc": "2.0", "id": request_id, "method": method, "params": params})
        except Exception as error:
            raise NotionMCPError(f"{method}: {type(error).__name__}") from None
        if response.status_code == 401:
            raise NotionAuthError(f"{method}: the sign-in was refused", 401)
        if response.status_code >= 300:
            raise NotionMCPError(f"{method}: HTTP {response.status_code}", response.status_code)
        message = _answer(response, request_id)
        if "error" in message:
            raise NotionMCPError(f"{method}: {message['error'].get('message', 'error')}", code=str(message["error"].get("code", "")))
        return message.get("result") or {}

    def tool(self, token: str, name: str, arguments: dict) -> dict:
        """A tool's answer as data (its JSON text content parsed); a tool error is raised with its words."""
        result = self.call(token, "tools/call", {"name": name, "arguments": arguments})
        text = next((c.get("text", "") for c in result.get("content") or [] if c.get("type") == "text"), "")
        try:
            data = json.loads(text) if text else (result.get("structuredContent") or {})
        except ValueError:
            data = {"text": text}
        if result.get("isError"):
            error = (result.get("structuredContent") or {}).get("error") or (data.get("error") if isinstance(data, dict) else None) or {}
            raise NotionMCPError(f"{name}: {error.get('message') or text[:200]}", code=str(error.get("code", "")))
        return data


def _answer(response, request_id: str) -> dict:
    """The JSON-RPC response for our request, from a JSON body or an event stream."""
    kind = response.headers.get("content-type", "")
    if "text/event-stream" not in kind:
        try:
            return response.json()
        except ValueError:
            raise NotionMCPError("answer: not JSON") from None
    for block in response.text.split("\n\n"):
        data = "\n".join(line[5:].lstrip() for line in block.splitlines() if line.startswith("data:"))
        if not data:
            continue
        try:
            message = json.loads(data)
        except ValueError:
            continue
        if message.get("id") == request_id:
            return message
    raise NotionMCPError("answer: no response in the stream")
