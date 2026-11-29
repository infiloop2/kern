"""Public-client OAuth endpoints pinned from TradingView's RFC 8414 metadata."""

from __future__ import annotations

import ipaddress
import secrets
import threading
from urllib.parse import urlencode, urlsplit

from host.tools.host_api import ConnectionAccount, HostAPI, StoredCredential
from host.tools.json_types import JSONObject
from host.tools.shared.oauth2 import (
    IntegrationReconnectRequired, OAuth2CredentialStore, access_token_is_fresh,
    clear_if_still_loaded, now, pkce_verifier_and_challenge, save_if_still_connected,
)
from host.tools.shared.web import WebRequestError, json_request, request_bytes
from host.tools.tool import OAuthStartConnectParams, OAuthStartConnectResult, OAuthCompleteConnectParams, OAuthCompleteConnectResult

ENDPOINT = "https://mcp.tradingview.com/mcp"
OAUTH = "https://www.tradingview.com/mcp/oauth"
SCOPES = "mcp:read mcp:tools"
RECONNECT = "Connect TradingView again under Home > Integrations."
# Serialize credential mutations, including single-use code and refresh exchanges.
_LOCK = threading.RLock()


def token_string(value: object) -> str:
    if not isinstance(value, str) or not 1 <= len(value) <= 16384 or not all(33 <= ord(c) <= 126 for c in value):
        raise ValueError("TradingView returned an invalid OAuth credential.")
    return value


def _post(path: str, **kwargs) -> JSONObject:
    return json_request("POST", OAUTH + path, max_bytes=65536, max_error_bytes=1,
                        failure_message="TradingView authorization request failed.",
                        invalid_response_message="TradingView returned invalid OAuth data.", **kwargs)


def _revoke(client_id: str, response: JSONObject) -> None:
    token = response.get("refresh_token") or response.get("access_token")
    if token:
        body = urlencode({"client_id": client_id, "token": token_string(token)}).encode()
        request_bytes("POST", OAUTH + "/revoke", headers={"Content-Type": "application/x-www-form-urlencoded"},
                      data=body, max_bytes=4096, failure_message="Remove Kern from your TradingView connections to revoke access.")


def _credential(client_id: str, response: JSONObject, previous: StoredCredential | None) -> StoredCredential:
    lifetime = response.get("expires_in")
    if str(response.get("token_type")).lower() != "bearer" or type(lifetime) is not int or lifetime <= 0:
        raise ValueError("TradingView returned an invalid token type or expiry.")
    scopes = response.get("scope", SCOPES)
    if not isinstance(scopes, str) or not set(SCOPES.split()).issubset(scopes.split()):
        raise ValueError("TradingView did not grant both MCP scopes.")
    grant = previous["account"]["id"] if previous else "grant-" + secrets.token_hex(16)
    account: ConnectionAccount = {"id": grant, "label": "TradingView " + grant[-6:], "scopes": scopes.split()}
    refresh = response.get("refresh_token") or (previous["secret"].get("refresh_token") if previous else None)
    secret: JSONObject = {"client_id": client_id, "access_token": token_string(response.get("access_token")),
                          "expires_at": now() + lifetime}
    if refresh:
        secret["refresh_token"] = token_string(refresh)
    return {"account": account, "secret": secret, "metadata": previous["metadata"] if previous else {"created_at": now()}}


class TradingViewOAuth(OAuth2CredentialStore):
    reconnect_message = RECONNECT
    required_scopes = frozenset(SCOPES.split())

    def start_connect(self, params: OAuthStartConnectParams, api: HostAPI) -> OAuthStartConnectResult:
        redirect = params["redirect_uri"]
        parsed = urlsplit(redirect)
        try:
            loopback = ipaddress.ip_address(parsed.hostname or "").is_loopback
        except ValueError:
            loopback = parsed.hostname == "localhost"
        if (not parsed.hostname or parsed.username or parsed.password or parsed.query or parsed.fragment
                or parsed.path != "/oauth/callback" or not (parsed.scheme == "https" or parsed.scheme == "http" and loopback)):
            raise ValueError("Use Kern's HTTPS or loopback OAuth callback.")
        with _LOCK:
            if api.credentials.load() is not None:
                raise ValueError("Disconnect TradingView before connecting a new account.")
            client = _post("/register", body={"client_name": "Kern", "redirect_uris": [redirect],
                           "token_endpoint_auth_method": "none", "grant_types": ["authorization_code", "refresh_token"],
                           "response_types": ["code"], "scope": SCOPES})
            if client.get("token_endpoint_auth_method", "none") != "none":
                raise ValueError("TradingView did not register a public OAuth client.")
            client_id = token_string(client.get("client_id"))
            verifier, challenge = pkce_verifier_and_challenge()
            state = secrets.token_urlsafe(32)
            api.secrets.save({"state": state, "verifier": verifier, "client_id": client_id,
                              "redirect_uri": redirect, "expires_at": now() + 900})
        query = urlencode({"client_id": client_id, "redirect_uri": redirect, "response_type": "code",
                           "scope": SCOPES, "state": state, "resource": ENDPOINT,
                           "code_challenge_method": "S256", "code_challenge": challenge})
        return {"authorization_url": OAUTH + "/authorize?" + query, "state": state}

    def complete_connect(self, params: OAuthCompleteConnectParams, api: HostAPI) -> OAuthCompleteConnectResult:
        with _LOCK:
            pending = api.secrets.load() or {}
            state, expiry = pending.get("state"), pending.get("expires_at")
            if (not isinstance(state, str) or not secrets.compare_digest(state.encode(), params["state"].encode())
                    or type(expiry) is not int or now() >= expiry or pending.get("redirect_uri") != params["redirect_uri"]):
                raise ValueError("TradingView sign-in expired or was cancelled. Click Connect again.")
            api.secrets.clear()
            client_id = token_string(pending.get("client_id"))
            response = _post("/token", form={"grant_type": "authorization_code", "code": params["code"],
                             "code_verifier": token_string(pending.get("verifier")), "redirect_uri": params["redirect_uri"],
                             "client_id": client_id, "resource": ENDPOINT})
            try:
                credential = _credential(client_id, response, None)
                api.credentials.save(credential)
            except Exception:
                _revoke(client_id, response)
                raise
            return {"account": credential["account"]}

    def connected(self, api: HostAPI) -> StoredCredential:
        with _LOCK:
            previous = self.load_connected(api)
            secret = previous["secret"]
            if access_token_is_fresh(secret, now()):
                return previous
            if not secret.get("refresh_token"):
                clear_if_still_loaded(api, previous)
                raise IntegrationReconnectRequired(RECONNECT)
            client_id = token_string(secret["client_id"])
            try:
                response = _post("/token", form={"grant_type": "refresh_token", "client_id": client_id,
                                 "refresh_token": token_string(secret["refresh_token"]), "resource": ENDPOINT})
            except WebRequestError as exc:
                if exc.status in (400, 401):
                    clear_if_still_loaded(api, previous)
                    raise IntegrationReconnectRequired(RECONNECT) from None
                raise
            try:
                credential = _credential(client_id, response, previous)
                save_if_still_connected(api, previous, credential, reconnect_message=RECONNECT)
            except Exception:
                clear_if_still_loaded(api, previous)
                _revoke(client_id, response)
                raise
            return credential

    def disconnect(self, api: HostAPI) -> None:
        with _LOCK:
            credential = api.credentials.load()
            api.secrets.clear()
            api.credentials.clear()
            if credential:
                _revoke(token_string(credential["secret"]["client_id"]), credential["secret"])
