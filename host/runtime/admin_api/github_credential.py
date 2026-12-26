"""Admin-owned GitHub credentials, keyed by canonical owner/repo or the empty default.

Each scope holds an encrypted PAT or App identity and signing key. Only working
tokens reach the proxy table. A failed override remains reserved so requests
cannot change identity by falling back. App mints run through a fixed helper
because the admin service has no outbound access.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import threading
from typing import Any

from host.runtime.core import state
from host.runtime.core.network_policy import managed_integration
from host.runtime.core.root_helpers import HelperError, run_helper_json

MINT_COMMAND = ["/usr/bin/sudo", "-n", "/usr/local/lib/kern-host/mint-github-app-token"]
HELPER_TIMEOUT_SECONDS = 60
# Re-mint when the current app token has less than this left; installation
# tokens live one hour, so this refreshes roughly every 45 minutes.
REFRESH_MARGIN = timedelta(minutes=15)
# One lock serializes every credential mutation (set/delete/reconcile) across
# the API threads and the poller: without it, a reconcile that is mid-mint
# when an operator deletes the credential or disables GitHub would publish
# its token after the removal. Each mint is bounded by the helper timeout.
_CREDENTIAL_LOCK = threading.RLock()


def metadata() -> dict[str, Any]:
    result = state.read_github_credential_metadata()
    scopes = state.github_credential_scopes()
    if scopes:
        result["repository_credentials"] = {
            scope: state.read_github_credential_metadata(scope) for scope in scopes
        }
    return result


def active_scopes() -> set[str]:
    config = managed_integration("github")
    if not config.get("enabled"):
        return set()
    return {""} | {f"{item['owner']}/{item['repo']}" for item in config.get("write_repositories", [])}


def set_pat(token: str, scope: str = "") -> dict[str, Any]:
    with _CREDENTIAL_LOCK:
        state.save_github_credential(
            {
                "mode": "pat",
                "token": token,
                "updated_at": state.utc_now(),
                "validation": {"status": "not_checked"},
            }, scope,
        )
        _refresh(scope, True, scope in active_scopes())
        return metadata()


def set_app(app_id: str, installation_id: str, private_key_pem: str, scope: str = "") -> dict[str, Any]:
    with _CREDENTIAL_LOCK:
        state.save_github_credential(
            {
                "mode": "app",
                "app_id": app_id,
                "installation_id": installation_id,
                "private_key_pem": private_key_pem,
                "updated_at": state.utc_now(),
                "validation": {"status": "not_checked"},
            }, scope,
        )
        _refresh(scope, True, scope in active_scopes())
        return metadata()


def delete(scope: str = "") -> dict[str, Any]:
    with _CREDENTIAL_LOCK:
        state.save_github_credential(None, scope)
        return metadata()


def reconcile(mint_fresh: bool = False) -> None:
    """Refresh only active bindings. A rejected mint affects just its own scope."""
    with _CREDENTIAL_LOCK:
        active = active_scopes()
        for scope in ["", *state.github_credential_scopes()]:
            _refresh(scope, mint_fresh, scope in active)


def _refresh(scope: str, mint_fresh: bool, enabled: bool) -> None:
    credential = state.read_github_credential(scope)
    if not credential or not enabled:
        state.save_proxy_github_token(None, scope=scope)
        return
    try:
        if credential.get("mode") == "pat":
            state.save_proxy_github_token(_pat_token(credential), scope=scope)
        else:
            published = state.read_proxy_github_token_record(scope)
            if mint_fresh or published is None or _token_stale(published.get("expires_at")):
                token, expires_at = _mint_app_token(credential)
                state.save_proxy_github_token(token, expires_at, scope)
    except HelperError as exc:
        state.save_proxy_github_token(None, scope=scope)
        state.set_github_credential_validation(
            {"status": "error", "message": str(exc), "checked_at": state.utc_now()}, scope
        )
        return
    state.set_github_credential_validation({"status": "ok", "checked_at": state.utc_now()}, scope)


def _pat_token(credential: dict[str, Any]) -> str:
    token = credential.get("token")
    if not isinstance(token, str) or not token:
        raise HelperError("stored PAT credential has no token")
    return token


def _mint_app_token(credential: dict[str, Any]) -> tuple[str, str]:
    minted = _run_helper_json(
        MINT_COMMAND,
        {
            "app_id": credential.get("app_id"),
            "installation_id": credential.get("installation_id"),
            "private_key_pem": credential.get("private_key_pem"),
        },
    )
    token, expires_at = minted.get("token"), minted.get("expires_at")
    if not isinstance(token, str) or not token or not isinstance(expires_at, str):
        raise HelperError("mint returned an unexpected shape")
    return token, expires_at


def _run_helper_json(
    command: list[str],
    payload: dict[str, Any],
    *,
    timeout: int = HELPER_TIMEOUT_SECONDS,
) -> dict[str, Any]:
    """Compatibility seam for tests and callers that patch the mint helper."""
    return run_helper_json(command, payload, timeout=timeout)


def _token_stale(expires_at: Any) -> bool:
    """Within the refresh margin (or past expiry): re-mint proactively."""
    if not isinstance(expires_at, str) or not expires_at:
        return True
    try:
        expiry = datetime.fromisoformat(expires_at.replace("Z", "+00:00"))
    except ValueError:
        return True
    return datetime.now(timezone.utc) + REFRESH_MARGIN >= expiry
