#!/usr/bin/env python3
"""Serve the admin UI against a deterministic local mock backend.

This is for browser/UI development only. It does not import the real admin API
handler because the real handler reads host state and invokes privileged helper
paths. The mock keeps just enough in-memory state to exercise the single-page
admin UI at ``host/runtime/admin_api/admin_ui/index.html``, and ships with seeded history plus
time-based turn progression so the UI looks and behaves like a live host.
"""

from __future__ import annotations

import argparse
import base64
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import math
from pathlib import Path
import re
import sys
import threading
import time
from typing import Any
from urllib.parse import parse_qs, unquote, urlparse

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT))

import workspace_mocks
import secrets
from host.config import ConfigError, parse_network_controls
from host.constants import LOOPBACK
from host.runtime.admin_api import admin_auth, database_storage
from host.session_options import session_config_error
from host.runtime.tools.tools_host import BUNDLED_TOOLS

RUNTIME_DIR = REPO_ROOT / "host/runtime/admin_api"
ADMIN_UI_DIR = RUNTIME_DIR / "admin_ui"
WORKSPACE_DIR = REPO_ROOT / "host/runtime/workspace"
TOOLS_DIR = REPO_ROOT / "host/tools"
VERSION = (REPO_ROOT / "VERSION").read_text().strip()
UI_ASSETS = {
    "/": (ADMIN_UI_DIR / "index.html", "text/html; charset=utf-8"),
    "/browser.html": (ADMIN_UI_DIR / "browser.html", "text/html; charset=utf-8"),
    "/oauth/callback": (ADMIN_UI_DIR / "index.html", "text/html; charset=utf-8"),
    "/admin_ui.css": (ADMIN_UI_DIR / "admin_ui.css", "text/css; charset=utf-8"),
    "/manifest.webmanifest": (ADMIN_UI_DIR / "manifest.webmanifest", "application/manifest+json"),
    "/service-worker.js": (ADMIN_UI_DIR / "service-worker.js", "application/javascript; charset=utf-8"),
    "/favicon.ico": (ADMIN_UI_DIR / "favicon.svg", "image/svg+xml"),
    "/favicon.svg": (ADMIN_UI_DIR / "favicon.svg", "image/svg+xml"),
    "/icons/kern-180.png": (ADMIN_UI_DIR / "icons/kern-180.png", "image/png"),
    "/icons/kern-192.png": (ADMIN_UI_DIR / "icons/kern-192.png", "image/png"),
    "/icons/kern-512.png": (ADMIN_UI_DIR / "icons/kern-512.png", "image/png"),
    "/icons/kern-maskable-512.png": (ADMIN_UI_DIR / "icons/kern-maskable-512.png", "image/png"),
}
UI_ASSETS.update({
    f"/admin_ui/{module.name}": (module, "application/javascript; charset=utf-8")
    for module in sorted(ADMIN_UI_DIR.glob("*.js"))
})
UI_ASSETS.update({
    "/workspace/chat.html": (WORKSPACE_DIR / "chat/ui/index.html", "text/html; charset=utf-8"),
    "/workspace/chat.js": (WORKSPACE_DIR / "chat/ui/agent_chat.js", "application/javascript; charset=utf-8"),
    "/workspace/chat.css": (WORKSPACE_DIR / "chat/ui/agent_chat.css", "text/css; charset=utf-8"),
    "/workspace/rich_text.js": (WORKSPACE_DIR / "chat/ui/rich_text.js", "application/javascript; charset=utf-8"),
    "/workspace/rich_text.css": (WORKSPACE_DIR / "chat/ui/rich_text.css", "text/css; charset=utf-8"),
    "/workspace/dictation.js": (WORKSPACE_DIR / "ui/dictation.js", "application/javascript; charset=utf-8"),
    "/workspace/dictation-worklet.js": (WORKSPACE_DIR / "ui/dictation-worklet.js", "application/javascript; charset=utf-8"),
    "/workspace/composer-drafts.js": (WORKSPACE_DIR / "ui/composer-drafts.js", "application/javascript; charset=utf-8"),
    "/workspace/reminders.js": (WORKSPACE_DIR / "ui/reminders.js", "application/javascript; charset=utf-8"),
    "/workspace/reminders.css": (WORKSPACE_DIR / "ui/reminders.css", "text/css; charset=utf-8"),
    "/workspace/composer.css": (WORKSPACE_DIR / "ui/composer.css", "text/css; charset=utf-8"),
    "/workspace/web-apps.html": (WORKSPACE_DIR / "web_apps/ui/index.html", "text/html; charset=utf-8"),
    "/workspace/web-apps.js": (WORKSPACE_DIR / "web_apps/ui/personal_web_app_builder.js", "application/javascript; charset=utf-8"),
    "/workspace/web-apps.css": (WORKSPACE_DIR / "web_apps/ui/personal_web_app_builder.css", "text/css; charset=utf-8"),
    "/workspace/global.html": (WORKSPACE_DIR / "ui/index.html", "text/html; charset=utf-8"),
    "/workspace/global.js": (WORKSPACE_DIR / "ui/workspace.js", "application/javascript; charset=utf-8"),
    "/workspace/global.css": (WORKSPACE_DIR / "ui/workspace.css", "text/css; charset=utf-8"),
    "/workspace/capability-worker-sandbox.js": (WORKSPACE_DIR / "web_apps/ui/capability_worker_sandbox.js", "application/javascript; charset=utf-8"),
})
for asset in sorted(TOOLS_DIR.glob("**/guide_assets/**/*.png")):
    route = f"/guide-assets/{asset.name}"
    if route in UI_ASSETS:
        raise RuntimeError(f"duplicate tool guide asset filename: {asset.name}")
    UI_ASSETS[route] = (asset, "image/png")
SECURITY_HEADERS = {
    "Content-Security-Policy": (
        "default-src 'self'; "
        "base-uri 'none'; "
        "connect-src 'self'; "
        "font-src 'self'; "
        "form-action 'self'; "
        "frame-ancestors 'none'; "
        "img-src 'self' data: blob:; "
        "media-src blob:; "
        "object-src 'none'; "
        "script-src 'self'; "
        "style-src 'self' blob:"
    ),
    "Referrer-Policy": "no-referrer",
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
}
PASSWORD = "dev"
# Session tokens minted by the mock /v1/login, mirroring the real cookie flow.
MOCK_SESSIONS: set[str] = set()
FAILED_UPLOADS_ONCE: set[str] = set()
THREAD_RE = re.compile(r"^/v1/threads/([^/]+)(?:/(messages|stop|clear-memory|events))?$")
TOOL_ACTION_RE = re.compile(
    r"^/v1/tools/([a-z0-9_]+)/"
    r"(enable|disable|oauth_connect/start|oauth_connect/complete|oauth_connect/disconnect|"
    r"service/connect|service/status|service/disconnect)$"
)
GITHUB_PENDING_PUSH_RE = re.compile(r"^/v1/network-tools/github-pending-pushes/([a-z0-9]+)/(approve|reject)$")
TOOL_APPROVALS_LIST_RE = re.compile(r"^/v1/tools/([a-z0-9_]+)/approvals$")
TOOL_APPROVAL_RE = re.compile(r"^/v1/tools/([a-z0-9_]+)/approvals/([^/]+)/(approve|deny)$")
TOOL_APPROVAL_GET_RE = re.compile(r"^/v1/tools/([a-z0-9_]+)/approvals/([^/]+)$")
TOOL_CONFIG_RE = re.compile(r"^/v1/tools/([a-z0-9_]+)/config$")
TOOL_EVENT_RE = re.compile(r"^/v1/tools/events/([1-9][0-9]*)$")
MOCK_OAUTH_CODE = "mock-auth-code"
MOCK_LINKED_DEVICE_QR = (
    "data:image/png;base64,"
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
)
# RUNTIMES is the task-session matrix. Every connected agent runtime is
# selectable in the demo, including Grok's ACP turn adapter.
RUNTIMES = ("codex", "codex-2", "codex-3", "claude_code", "grok", "grok-2", "hermes")
CONNECTION_RUNTIMES = ("codex", "codex-2", "codex-3", "claude_code", "grok", "grok-2", "hermes")
PROVIDER_BY_RUNTIME = {
    "codex": "openai",
    "codex-2": "openai",
    "codex-3": "openai",
    "claude_code": "claude",
    "grok": "xai",
    "grok-2": "xai",
    "hermes": "bedrock",
}
RUNTIME_LABELS = {
    "codex": "Codex",
    "codex-2": "Codex 2",
    "codex-3": "Codex 3",
    "claude_code": "Claude Code",
    "grok": "Grok",
    "grok-2": "Grok 2",
    "hermes": "Hermes",
}
TURN_LIMIT_PER_RUNTIME = 50

# Timed progression script for running turns: (fraction of duration, message).
PROGRESS_SCRIPT = [
    (0.2, "Reading the workspace and planning the change."),
    (0.55, "Applying edits and running the relevant checks."),
    (0.85, "Checks passed; writing up the result."),
]
# Provider traffic emitted alongside progress milestones, keyed by runtime.
PROVIDER_TRAFFIC = {
    "codex": ("api.openai.com", "/v1/responses"),
    "codex-2": ("api.openai.com", "/v1/responses"),
    "codex-3": ("api.openai.com", "/v1/responses"),
    "claude_code": ("api.anthropic.com", "/v1/messages"),
    "grok": ("cli-chat-proxy.grok.com", "/v1/responses"),
    "grok-2": ("cli-chat-proxy.grok.com", "/v1/responses"),
    "hermes": ("bedrock-runtime.us-east-1.amazonaws.com", "/model/qwen.qwen3-coder-next/converse-stream"),
}


class ApiError(Exception):
    def __init__(self, status: HTTPStatus, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.message = message


@dataclass
class MockState:
    xai_video_storage: dict[str, Any] = field(default_factory=lambda: {"configured": False})
    host_inference_providers: dict[str, dict[str, Any]] = field(default_factory=lambda: {
        "openai": {
            "provider": "openai", "enabled": False,
            "configured": False, "features": {},
            "updated_at": "1970-01-01T00:00:00Z",
            "usage": {
                "month_to_date": 0.001234, "currency": "USD", "requests": 12,
                "measured_requests": 12, "priced_requests": 11,
                "input_tokens": 4_200, "cached_input_tokens": 1_000,
                "output_tokens": 300,
            },
        },
        "typesafe": {
            "provider": "typesafe", "enabled": False,
            "configured": False, "features": {},
            "updated_at": "1970-01-01T00:00:00Z",
            "usage": {
                "month_to_date": 0.000084, "currency": "USD", "requests": 7,
                "measured_requests": 7, "priced_requests": 7,
                "input_tokens": 2_000, "cached_input_tokens": 0,
                "output_tokens": 56,
            },
        },
    })
    lock: threading.Lock = field(default_factory=threading.Lock)
    public_https_preview: bool = False
    passkey_configured: bool = False
    passkey_credential_id: str | None = None
    next_turn_number: int = 1
    next_agent_event_seq: int = 1
    next_network_event_seq: int = 1
    next_tool_event_seq: int = 1
    agent_events: list[dict[str, Any]] = field(default_factory=list)
    # thread_id -> thread record. Public keys mirror the admin API's thread
    # object; underscore keys are the mock's in-memory turn state (the real
    # host keeps the same distinction: rows in thread_sessions, live turns in
    # orchestrator memory).
    threads: dict[str, dict[str, Any]] = field(default_factory=dict)
    network_events: list[dict[str, Any]] = field(default_factory=list)
    host_diagnostics: list[dict[str, Any]] = field(default_factory=list)
    policy: dict[str, Any] = field(
        default_factory=lambda: {"network_integrations": {}}
    )
    logged_in: dict[str, bool] = field(
        default_factory=lambda: {
            "codex": False, "codex-2": False, "codex-3": False, "claude_code": False,
            "grok": False, "grok-2": False,
        }
    )
    github_credential: dict[str, Any] | None = None
    github_overrides: dict[str, dict[str, Any]] = field(default_factory=dict)
    codex_oauth: dict[str, str] = field(default_factory=dict)
    codex_2_oauth: dict[str, str] = field(default_factory=dict)
    codex_3_oauth: dict[str, str] = field(default_factory=dict)
    claude_oauth: dict[str, str] = field(default_factory=dict)
    grok_oauth: dict[str, str] = field(default_factory=dict)
    grok_2_oauth: dict[str, str] = field(default_factory=dict)
    bedrock_access_key_id: str | None = None
    bedrock_region: str | None = None
    reboot_requested: bool = False
    usage_refreshes: int = 0
    github_pending_pushes: list[dict[str, Any]] = field(default_factory=list)
    tool_enabled: set[str] = field(default_factory=set)
    # Config is scoped per tool: tool_id -> set of configured keys.
    tool_config: dict[str, set[str]] = field(default_factory=dict)
    tool_connections: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    tool_linked_devices: dict[str, dict[str, Any]] = field(default_factory=dict)
    tool_approvals: list[dict[str, Any]] = field(default_factory=list)
    tool_events: list[dict[str, Any]] = field(default_factory=list)
    next_approval_number: int = 1

    def add_tool_approval(
        self, tool_id: str, action: str, summary: str, payload: dict[str, Any], status: str = "pending",
        created_at: int | None = None, result: str = "",
    ) -> dict[str, Any]:
        approval = {
            "approval_id": f"approval_{self.next_approval_number}",
            "tool_id": tool_id,
            "action_id": action,
            "status": status,
            "summary": summary,
            "payload": payload,
            # Terminal outcome text (the executed action's message or the
            # failure error); empty until executed/failed, like the real API.
            "result": result,
            "created_at": created_at if created_at is not None else int(time.time()),
            "decided_at": 0 if status == "pending" else int(time.time()),
            "connection_id": "default",
            "account_id": "",
            "account_label": "",
        }
        self.next_approval_number += 1
        self.tool_approvals.append(approval)
        return approval

    def now(self) -> str:
        return iso(datetime.now(timezone.utc))

    def add_agent_event(
        self, event_type: str, thread_id: str | None, payload: dict[str, Any], timestamp: str | None = None
    ) -> None:
        event = {
            "seq": self.next_agent_event_seq,
            "timestamp": timestamp or self.now(),
            "event_type": event_type,
            "thread_id": thread_id,
            "payload": payload,
        }
        self.next_agent_event_seq += 1
        self.agent_events.append(event)

    def add_network_event(self, method: str, host: str, path: str, decision: str, timestamp: str | None = None) -> None:
        parsed = urlparse(path)
        event = {
            "seq": self.next_network_event_seq,
            "timestamp": timestamp or self.now(),
            "method": method,
            "protocol": "https",
            "host": host,
            "port": 443,
            "path": parsed.path or "/",
            "query": parsed.query,
            "decision": decision,
        }
        if decision == "denied":
            event["reason_code"] = "host_not_allowed"
        self.network_events.append(event)
        self.next_network_event_seq += 1

    def add_tool_event(
        self,
        tool_id: str,
        action: str,
        outcome: str,
        detail: str = "",
        timestamp: str | None = None,
        arguments: dict[str, Any] | None = None,
    ) -> None:
        self.tool_events.append({
            "seq": self.next_tool_event_seq,
            "timestamp": timestamp or self.now(),
            "tool_id": tool_id,
            "action_id": action,
            "outcome": outcome,
            "detail": detail,
            "arguments": arguments,
        })
        self.next_tool_event_seq += 1

    def public_thread(self, thread: dict[str, Any]) -> dict[str, Any]:
        latest_event = max(
            (
                event
                for event in self.agent_events
                if event.get("thread_id") == thread["thread_id"]
            ),
            key=lambda event: int(event["seq"]),
            default=None,
        )
        latest_event_seq = int(latest_event["seq"]) if latest_event else 0
        latest_message_seq = max(
            (
                int(event["seq"])
                for event in self.agent_events
                if event.get("thread_id") == thread["thread_id"]
                and event.get("event_type") == "thread.message"
            ),
            default=0,
        )
        return {
            "thread_id": thread["thread_id"],
            "agent_runtime": thread["agent_runtime"],
            "model": thread["model"],
            "effort": thread["effort"],
            "last_used_at": thread["last_used_at"],
            "status": "running" if thread.get("_running") else "idle",
            "latest_event_seq": latest_event_seq,
            "latest_event_type": latest_event["event_type"] if latest_event else None,
            "latest_message_seq": latest_message_seq,
            "task": thread.get("task"),
        }

    def runtime_status(self, runtime: str) -> str:
        provider = PROVIDER_BY_RUNTIME[runtime]
        managed = self.policy.get("network_integrations", {})
        integration = managed.get(provider) if isinstance(managed, dict) else None
        if not isinstance(integration, dict) or integration.get("enabled") is not True:
            return "deactivated"
        if runtime == "hermes":
            return "active" if self.bedrock_access_key_id else "awaiting_login"
        if self.logged_in.get(runtime):
            return "active"
        return "awaiting_login"


STATE = MockState()


def iso(moment: datetime) -> str:
    return moment.replace(microsecond=0).isoformat().replace("+00:00", "Z")


def ago(minutes: float) -> str:
    return iso(datetime.now(timezone.utc) - timedelta(minutes=minutes))


def seed_state() -> None:
    """Populate history that resembles a host that has been in use for a while.

    The seeded story: the operator ran a few threads earlier today, one deploy
    turn failed against the network policy, and provider access was later
    switched off, which is why every runtime starts out deactivated. Each entry
    is one turn on a thread; the thread records are derived from the turns.
    """
    seed_turns = [
        {
            "thread_id": "main",
            "agent_runtime": "codex",
            "status": "completed",
            "input_message": "Review the failing deploy workflow in acme/infra and summarize the root cause.",
            "output_message": (
                "Root cause: the deploy job pins actions/setup-node to a yanked version, so the runner "
                "falls back to Node 16 and the build script fails on `Array.prototype.toSorted`.\n"
                "Recommend pinning setup-node to the current v4 commit SHA and adding a node --version guard."
            ),
            "created_min": 205,
            "started_min": 204,
            "completed_min": 197,
        },
        {
            "thread_id": "main",
            "agent_runtime": "codex",
            "status": "completed",
            "input_message": "Apply that fix on a branch and open a PR with the workflow change.",
            "output_message": (
                "Opened acme/infra#128 pinning actions/setup-node to the v4 commit SHA with a version guard "
                "step. CI is green on the branch; requested review from @platform-team."
            ),
            "created_min": 191,
            "started_min": 190,
            "completed_min": 178,
        },
        {
            "thread_id": "thread-4",
            "agent_runtime": "claude_code",
            "status": "completed",
            "input_message": "Audit the marketing site for mobile layout issues and list concrete fixes.",
            "output_message": (
                "Found 6 issues: hero overflows at <390px, nav does not collapse, pricing table needs "
                "horizontal scroll, two tap targets under 40px, CLS from unsized images, and a fixed "
                "footer covering CTAs. Wrote fixes to workspace/acme-web/notes in priority order."
            ),
            "created_min": 96,
            "started_min": 95,
            "completed_min": 84,
        },
        {
            "thread_id": "thread-4",
            "agent_runtime": "claude_code",
            "status": "failed",
            "input_message": "Push the responsive fixes to staging and verify the deploy.",
            "error_message": "network access to deploy.acme.dev denied by policy (no custom domain rule)",
            "created_min": 81,
            "started_min": 80,
            "completed_min": 78,
        },
        {
            "thread_id": "dependency-audit",
            "agent_runtime": "codex",
            "status": "cancelled",
            "input_message": "Upgrade all npm dependencies in acme-web and note any breaking changes.",
            "created_min": 1510,
            "started_min": 1509,
            "completed_min": 1490,
        },
        {
            "thread_id": "incident-response",
            "agent_runtime": "codex",
            "status": "running",
            "input_message": "Investigate the production alert and draft the mitigation plan.",
            "created_min": 18,
            "started_min": 17,
            "completed_min": 16,
        },
        {
            "thread_id": "docs-cleanup",
            "agent_runtime": "claude_code",
            "status": "completed",
            "input_message": "Rewrite the onboarding notes to match the current deploy flow.",
            "output_message": (
                "Rewrote docs/onboarding.md around the current deploy flow: staging deploys from main, "
                "the preview environment steps are gone, and the rollback section now points at the "
                "one-command helper. Removed the stale legacy-pipeline appendix."
            ),
            "created_min": 10,
            "started_min": 9,
            "completed_min": 7,
        },
        # Agent Chat threads (generated successive names): a long finished
        # conversation, a live one with a steerable running turn, and one that
        # hit a policy denial before a later retry succeeded. Together they
        # give the chat UI several screens of history on a phone.
        {
            "thread_id": "thread-1",
            "agent_runtime": "codex",
            "status": "completed",
            "input_message": "Clone acme-web into the workspace and give me a tour of the codebase.",
            "output_message": (
                "Cloned acme-web into workspace/acme-web. The tour:\n\n"
                "- src/index.ts wires the nav toggle and boots the page; no framework, plain Vite + TypeScript.\n"
                "- src/app.css holds all styling. One brand token (--brand) and a 768px nav breakpoint.\n"
                "- package.json has three scripts: dev (vite), build (vite build), lint (eslint src).\n"
                "- There is no test runner configured yet; lint is the only automated check.\n"
                "- Deploys go to staging from main; there is no preview environment.\n\n"
                "Weak spots worth knowing: the nav collapse is CSS-only and loses state on resize, images ship "
                "unsized (layout shift on slow connections), and the pricing table relies on a fixed min-width. "
                "Happy to take any of these as follow-ups."
            ),
            "created_min": 2905,
            "started_min": 2904,
            "completed_min": 2896,
        },
        {
            "thread_id": "thread-1",
            "agent_runtime": "codex",
            "status": "completed",
            "input_message": "Add a dark mode toggle to the settings page and respect the system preference by default.",
            "output_message": (
                "Done. Implementation notes:\n\n"
                "1. Added a theme store in src/theme.ts: reads prefers-color-scheme, persists an explicit "
                "operator choice to localStorage under acme-theme, and exposes subscribe/set.\n"
                "2. The settings page renders a three-state control: System, Light, Dark. System is the default "
                "and clears the stored override.\n"
                "3. Colors moved to custom properties on :root with a [data-theme=dark] override block; "
                "components reference tokens only, so future palette work is one file.\n"
                "4. The toggle applies before first paint via a small inline script in index.html that sets "
                "data-theme from storage synchronously.\n\n"
                "npm run lint passes. Manual check: toggling System while the OS is in dark mode keeps the page "
                "dark; an explicit Light choice survives a reload."
            ),
            "created_min": 2890,
            "started_min": 2889,
            "completed_min": 2878,
        },
        {
            "thread_id": "thread-1",
            "agent_runtime": "codex",
            "status": "completed",
            "input_message": "Write unit tests for the theme store and run whatever suite exists.",
            "output_message": (
                "Added vitest (devDependency) plus a test script and six tests in src/theme.test.ts:\n\n"
                "- defaults to system when storage is empty\n"
                "- explicit choice persists and wins over the media query\n"
                "- clearing back to system removes the storage key\n"
                "- subscribers fire on set and on media-query flips\n"
                "- corrupt storage values fall back to system\n"
                "- set is idempotent (no duplicate notifications)\n\n"
                "Result: 6 passed in 0.41s. Lint stays clean. The suite runs in CI via npm test with no browser "
                "dependency (matchMedia is stubbed)."
            ),
            "created_min": 2874,
            "started_min": 2873,
            "completed_min": 2866,
        },
        {
            "thread_id": "thread-1",
            "agent_runtime": "codex",
            "status": "completed",
            "input_message": "The toggle still flashes light theme for a frame on a cold load. Fix the flash.",
            "stream": [
                ("agent", "Reproduced the flash with CPU throttling on: first paint uses the light tokens before the boot script runs."),
                ("agent", "The inline script is placed after the stylesheet link, so the stylesheet paints first. Moving it up."),
                ("user", "Also make sure the scrollbar matches, it flashes white too."),
                ("agent", "Good catch. Added color-scheme to :root so the scrollbar and native controls follow the theme from the first frame."),
                ("user", "The toggle still flashes light theme for a frame on a cold load. Fix the flash."),
            ],
            "activities": [
                {
                    "provider": "codex",
                    "activity_id": "reasoning-11",
                    "kind": "reasoning",
                    "phase": "completed",
                    "title": "Reasoning",
                    "detail": "The stylesheet can paint before the theme bootstrap runs.",
                },
                {
                    "provider": "codex",
                    "activity_id": "plan-11",
                    "kind": "plan",
                    "phase": "completed",
                    "title": "Fix first-paint ordering",
                    "detail": "Move the bootstrap above CSS, then cover native controls.",
                },
                {
                    "provider": "codex",
                    "activity_id": "command-11",
                    "kind": "command",
                    "phase": "started",
                    "title": "npm test",
                    "detail": "Working directory: /workspace/acme-web",
                    "status": "running",
                },
                {
                    "provider": "codex",
                    "activity_id": "command-11",
                    "kind": "command",
                    "phase": "started",
                    "title": "Command output",
                    "output": "6 passed",
                    "status": "running",
                    "append_output": True,
                },
                {
                    "provider": "codex",
                    "activity_id": "command-11",
                    "kind": "command",
                    "phase": "completed",
                    "title": "npm test",
                    "status": "exit 0",
                },
                {
                    "provider": "codex",
                    "activity_id": "files-11",
                    "kind": "file_change",
                    "phase": "completed",
                    "title": "File changes",
                    "detail": "index.html\nsrc/app.css",
                },
                {
                    "provider": "codex",
                    "activity_id": "tool-11",
                    "kind": "tool",
                    "phase": "started",
                    "title": "Tool: browser",
                    "detail": "Cold-load trace",
                },
                {
                    "provider": "codex",
                    "activity_id": "tool-11",
                    "kind": "tool",
                    "phase": "completed",
                    "title": "Tool result",
                    "output": "No light frame detected",
                    "status": "completed",
                },
                {
                    "provider": "codex",
                    "activity_id": "tool-failed-11",
                    "kind": "tool",
                    "phase": "completed",
                    "title": "Tool: screenshot",
                    "output": "Viewport was already closed",
                    "status": "failed",
                },
                {
                    "provider": "codex",
                    "activity_id": "agent-11",
                    "kind": "agent",
                    "phase": "completed",
                    "title": "Sub-agent activity",
                    "detail": "Review theme boot order",
                },
                {
                    "provider": "codex",
                    "activity_id": "search-11",
                    "kind": "search",
                    "phase": "completed",
                    "title": "Web search",
                    "detail": "CSS color-scheme native controls",
                },
                {
                    "provider": "codex",
                    "activity_id": "image-11",
                    "kind": "image",
                    "phase": "completed",
                    "title": "Viewed image",
                    "detail": "/workspace/first-paint.png",
                },
                {
                    "provider": "codex",
                    "activity_id": "wait-11",
                    "kind": "wait",
                    "phase": "completed",
                    "title": "Waiting for cold load",
                    "detail": "Network idle",
                },
                {
                    "provider": "codex",
                    "activity_id": "status-11",
                    "kind": "status",
                    "phase": "completed",
                    "title": "Browser session initialized",
                },
            ],
            "output_message": (
                "Root cause: the inline script ran after the stylesheet link, so first paint could happen with "
                "the default light tokens. Moved the script above the stylesheet in <head> and made it set "
                "data-theme on <html> rather than <body> (body does not exist yet at that point). Also added "
                "color-scheme to :root so the scrollbar and form controls match from the first frame.\n\n"
                "Verified with CPU and network throttling in a private window: no flash in 20 cold loads."
            ),
            "created_min": 2860,
            "started_min": 2859,
            "completed_min": 2853,
        },
        {
            "thread_id": "thread-1",
            "agent_runtime": "codex",
            "status": "completed",
            "input_message": "Nice. Document the theming setup in the README and open a PR with all of it.",
            "output_message": (
                "README gains a Theming section: the token file, the data-theme contract, how System/Light/Dark "
                "resolve, and the no-flash boot script with a warning not to move it below the stylesheet.\n\n"
                "Opened acme/acme-web#214 with the store, settings control, tests, boot script, and docs. CI is "
                "green (lint + 6 tests). Requested review from @frontend. "
                "See [README.md](/mnt/kern-agent/agent-home/workspace/acme-web/README.md:1)."
            ),
            "created_min": 2848,
            "started_min": 2847,
            "completed_min": 2839,
        },
        {
            "thread_id": "thread-2",
            "agent_runtime": "claude_code",
            "status": "completed",
            "input_message": "Draft a launch blog post for the acme mobile app. Friendly but concrete; around 600 words.",
            "output_message": (
                "Draft is in workspace/acme-web/notes/launch-post.md. Structure and the argument it makes:\n\n"
                "Opening: the phone is where acme actually gets used; the desktop site was designed first and it "
                "showed. The post owns that directly instead of pretending the app was always the plan.\n\n"
                "Section 1, Built for one hand: navigation moved to the bottom bar, every primary action within "
                "thumb reach, and the checkout flow cut from five screens to two. Numbers included: median "
                "checkout time dropped from 74s to 31s in beta.\n\n"
                "Section 2, Fast on bad networks: the app renders from a local cache first and reconciles in the "
                "background, so a subway ride does not mean a blank screen. Product list loads in under 400ms "
                "on a throttled 3G profile.\n\n"
                "Section 3, What is next: offline order drafts and price alerts, both shipping this quarter, "
                "with a one-line invitation to the beta channel.\n\n"
                "Close: download links and a thank-you to the 900 beta testers by count, not by name.\n\n"
                "It reads at about 640 words. Want me to tighten it to 600, or is the overage fine?"
            ),
            "created_min": 55,
            "started_min": 54,
            "completed_min": 41,
        },
        {
            "thread_id": "thread-2",
            "agent_runtime": "claude_code",
            "status": "running",
            "input_message": "Tighten the intro, add a short section on offline mode, and get it to exactly 600 words.",
            "stream": [
                ("agent", "Cut the intro from four sentences to two and led with the one-hand stat; it reads harder now."),
                ("agent", "Drafting the offline section: local cache first, background reconcile, order drafts that survive a dead zone."),
            ],
            "activities": [
                {
                    "provider": "claude_code",
                    "activity_id": "reasoning-14",
                    "kind": "reasoning",
                    "phase": "completed",
                    "title": "Reasoning",
                    "detail": "The draft needs another 38 words after tightening.",
                },
                {
                    "provider": "claude_code",
                    "activity_id": "command-14",
                    "kind": "command",
                    "phase": "started",
                    "title": "python word_count.py launch-post.md",
                    "detail": "Working directory: /workspace/acme-web",
                    "status": "running",
                },
            ],
            "created_min": 14,
            "started_min": 13,
            "completed_min": 12,
        },
        {
            "thread_id": "thread-3",
            "agent_runtime": "codex",
            "status": "failed",
            "input_message": "Push the release build to TestFlight so the beta group gets tonight's fixes.",
            "error_message": (
                "network access to appstoreconnect.apple.com denied by policy (no custom domain rule).\n"
                "The build and signing steps completed locally; only the upload was blocked. Add a domain rule "
                "for appstoreconnect.apple.com (POST) under Home > Integrations > Manual, or run the "
                "upload from a machine with App Store Connect access."
            ),
            "created_min": 150,
            "started_min": 149,
            "completed_min": 141,
        },
        {
            "thread_id": "thread-3",
            "agent_runtime": "codex",
            "status": "completed",
            "input_message": "Access is being sorted out. Run the upload again and verify the build number this time.",
            "output_message": (
                "Upload succeeded on the retry. Verified the build number first: 214 (1.4.2), matching the "
                "release branch. TestFlight is processing the build; the beta group gets tonight's fixes "
                "once Apple finishes validation."
            ),
            "created_min": 8,
            "started_min": 7,
            "completed_min": 5,
        },
        {
            "thread_id": "thread-5",
            "agent_runtime": "codex",
            "status": "completed",
            "input_message": "Conversation marker before dense activity",
            "activities": [
                {
                    "provider": "codex",
                    "activity_id": f"dense-command-{index}",
                    "kind": "command",
                    "phase": "completed",
                    "title": f"Dense command {index}",
                    "output": "done",
                    "status": "exit 0",
                }
                for index in range(40)
            ],
            "output_message": "Conversation marker after dense activity",
            "created_min": 4,
            "started_min": 3,
            "completed_min": 2,
        },
        {
            "thread_id": "thread-6",
            "agent_runtime": "codex",
            "status": "completed",
            "input_message": "Research the migration approach for a delegated task.",
            "output_message": "Keep the Chat id and record its spawning thread in Workspace.",
            "created_min": 30,
            "started_min": 29,
            "completed_min": 24,
        },
    ]
    for spec in seed_turns:
        thread_id = spec["thread_id"]
        thread = STATE.threads.get(thread_id)
        if thread is None:
            thread = {
                "thread_id": thread_id,
                "agent_runtime": spec["agent_runtime"],
                "model": (
                    "claude-opus-5-6"
                    if spec["agent_runtime"] == "claude_code"
                    else "grok-4.7"
                    if spec["agent_runtime"] in {"grok", "grok-2"}
                    else "gpt-6.3-astra"
                ),
                "effort": "high",
                "last_used_at": ago(spec["completed_min"]),
            }
            STATE.threads[thread_id] = thread
        thread["last_used_at"] = max(thread["last_used_at"], ago(spec["completed_min"]))

        # Match the host's admission-time opening prompt.
        STATE.add_agent_event(
            "thread.message",
            thread_id,
            {"message": spec["input_message"], "source": "user"},
            ago(spec["started_min"]),
        )
        STATE.add_agent_event(
            "thread.message",
            thread_id,
            {"message": "Reading the workspace and planning the change.", "source": "agent"},
            ago(spec["started_min"] - 1),
        )
        # Optional mid-turn conversation: interim agent progress and any
        # operator steering, so a finished thread shows the full stream,
        # not just prompt and answer. Timestamps fall between start and
        # finish so ordering by seq matches the wall clock.
        stream = spec.get("stream") or []
        span = max(spec["started_min"] - spec["completed_min"], 1)
        for index, (source, message) in enumerate(stream, start=1):
            moment = spec["started_min"] - span * index / (len(stream) + 1)
            STATE.add_agent_event("thread.message", thread_id, {"message": message, "source": source}, ago(moment))
        for activity in spec.get("activities") or []:
            STATE.add_agent_event(
                "thread.activity",
                thread_id,
                {"activity": activity},
                ago(spec["completed_min"] + 0.5),
            )
        if spec["status"] == "completed":
            STATE.add_agent_event(
                "thread.message", thread_id, {"message": spec["output_message"], "source": "agent"}, ago(spec["completed_min"])
            )
        elif spec["status"] == "failed":
            STATE.add_agent_event(
                "thread.error", thread_id, {"error_message": spec["error_message"]}, ago(spec["completed_min"])
            )
        elif spec["status"] == "cancelled":
            STATE.add_agent_event("thread.stopped", thread_id, {}, ago(spec["completed_min"]))
        else:
            # A seeded open turn: it stays running (there is no timed script
            # attached, so it never progresses or finishes on its own) until
            # it is stopped or its runtime deactivates and fails it.
            thread["_running"] = True

    # One long title exercises the sidebar ellipsis without clipping stored text.
    STATE.threads["thread-1"]["task"] = (
        "Document the theming setup and open a pull request with the implementation and test evidence"
    )
    # More than one host page ensures the browser session log follows the
    # thread-list keyset cursor instead of silently hiding older sessions.
    for index in range(101):
        thread_id = f"thread-{1000 + index}"
        STATE.threads[thread_id] = {
            "thread_id": thread_id,
            "agent_runtime": "codex",
            "model": "gpt-6-luna",
            "effort": "high",
            "last_used_at": ago(2000 + index),
        }

    # Providers were switched off ~70 minutes ago; every runtime is deactivated.
    for runtime in CONNECTION_RUNTIMES:
        STATE.add_agent_event("agent_runtime.deactivated", None, {"agent_runtime": runtime}, ago(70))

    STATE.host_diagnostics.extend([
        {
            "id": 1,
            "seq": 1,
            "diagnostic_id": "host_diagnostic_1",
            "first_seen_at": ago(52),
            "last_seen_at": ago(49),
            "service": "kern-admin-api",
            "component": "orchestrator.execution",
            "severity": "error",
            "kind": "unexpected_exception",
            "exception_type": "RuntimeError",
            "summary": "execution observed a thread without its provider session",
            "traceback": (
                'File "host/runtime/agent_runtime/orchestrator.py", line 1042, in execute_thread\n'
                '  raise RuntimeError("thread session missing")'
            ),
            "context": {"agent_runtime": "codex", "thread_id": "thread_16"},
            "fingerprint": "1" * 64,
            "occurrence_count": 3,
            "host_version": VERSION,
            "boot_id": "mock-boot-20260728",
            "pid": 1420,
            "has_details": True,
        },
        {
            "id": 2,
            "seq": 2,
            "diagnostic_id": "host_diagnostic_2",
            "first_seen_at": ago(12),
            "last_seen_at": ago(12),
            "service": "kern-workspace",
            "component": "agentic_web_app.request",
            "severity": "warning",
            "kind": "unexpected_exception",
            "exception_type": "KeyError",
            "summary": "selected workspace was missing from the loaded row",
            "traceback": (
                'File "host/runtime/workspace/web_apps/backend.py", line 518, in workspace_state\n'
                "  workspace = rows[workspace_id]"
            ),
            "context": {"method": "GET", "route": "/workspaces/mock/state",
                        "provider_response": json.dumps({"explanation": "detail " * 200, "payment_options": ["fixture-mode"]}),
                        "provider_response_truncated": True},
            "fingerprint": "2" * 64,
            "occurrence_count": 1,
            "host_version": VERSION,
            "boot_id": "mock-boot-20260728",
            "pid": 1664,
            "has_details": True,
        },
        {
            "id": 3, "seq": 3, "diagnostic_id": "host_diagnostic_3",
            "first_seen_at": ago(1), "last_seen_at": ago(1),
            "service": "kern-admin-api", "component": "admin_api.codex_session_sweep",
            "severity": "info", "kind": "maintenance", "exception_type": "",
            "summary": "Codex cleanup completed for codex: retired 3 roots",
            "traceback": "", "context": {"runtime": "codex", "retired_roots": 3, "skip_referenced": 5},
            "fingerprint": "3" * 64, "occurrence_count": 1, "host_version": VERSION,
            "boot_id": "mock-boot-20260728", "pid": 1420, "has_details": True,
        },
    ])

    for minutes, method, host, path, decision in [
        (204, "POST", "api.openai.com", "/v1/responses", "allowed"),
        (203, "GET", "api.github.com", "/repos/acme/infra/actions/runs?status=failure", "allowed"),
        (201, "GET", "raw.githubusercontent.com", "/acme/infra/main/.github/workflows/deploy.yml", "allowed"),
        (198, "POST", "api.openai.com", "/v1/responses", "allowed"),
        (190, "GET", "api.github.com", "/repos/acme/infra/git/ref/heads/main", "allowed"),
        (186, "POST", "api.github.com", "/repos/acme/infra/pulls", "allowed"),
        (184, "POST", "api.openai.com", "/v1/responses", "allowed"),
        (95, "POST", "api.anthropic.com", "/v1/messages", "allowed"),
        (92, "GET", "registry.npmjs.org", "/postcss", "allowed"),
        (90, "GET", "telemetry.acme-analytics.io", "/v2/collect", "denied"),
        (86, "POST", "api.anthropic.com", "/v1/messages", "allowed"),
        (80, "POST", "deploy.acme.dev", "/api/releases", "denied"),
        (79, "POST", "deploy.acme.dev", "/api/releases", "denied"),
        (78, "POST", "api.anthropic.com", "/v1/messages", "allowed"),
    ]:
        STATE.add_network_event(method, host, path, decision, ago(minutes))

    # Tools: the Google tools are configured, enabled, and connected; Brave
    # Search is still unconfigured. One calendar change already executed and
    # one Gmail send is waiting for the operator's decision.
    for tool_id in ("gmail", "google_calendar"):
        STATE.tool_config[tool_id] = {"GOOGLE_OAUTH_CLIENT_ID", "GOOGLE_OAUTH_CLIENT_SECRET"}
    STATE.tool_enabled.update({"gmail", "google_calendar"})
    for tool_id in ("gmail", "google_calendar"):
        STATE.tool_connections[tool_id] = [{
            "connection_id": "default",
            "account": {"id": "mock-google-sub", "label": "akshay@infiloop.io", "scopes": ["email"]},
        }]
    STATE.add_tool_approval(
        "google_calendar",
        "event_change",
        'Create Google Calendar event "Team retro".',
        {
            "action": "event_change",
            "calendar_account": {"email": "akshay@infiloop.io", "sub": "mock-google-sub"},
            "proposal": {"operation": "create", "summary": "Team retro"},
            "tool_id": "google_calendar",
        },
        status="executed",
        created_at=int(time.time()) - 3600,
        result='Created Google Calendar event "Team retro".',
    )
    STATE.add_tool_approval(
        "gmail",
        "send_email",
        'Send Gmail message to billing@acme.dev with subject "Invoice follow-up".',
        {
            "action": "send_email",
            "action_type": "gmail_propose_send",
            "gmail_account": {"email": "akshay@infiloop.io", "sub": "mock-google-sub"},
            "proposal": {
                "draft": {
                    "to": "billing@acme.dev",
                    "subject": "Invoice follow-up",
                    "body": "Following up on invoice #1042 from last week.",
                },
            },
            "tool_id": "gmail",
        },
    )
    STATE.add_tool_approval(
        "google_calendar",
        "event_change",
        'Delete Google Calendar event "Quarterly planning" (starts 2026-07-10T09:00) [id evt_planning; 4 guests].',
        {
            "action": "event_change",
            "calendar_account": {"email": "akshay@infiloop.io", "sub": "mock-google-sub"},
            "proposal": {"operation": "delete", "event_id": "evt_planning"},
            "tool_id": "google_calendar",
        },
    )
    # Tool audit log: a read, the executed approval, and a connect.
    for tool_id, action, outcome, detail, minutes, arguments in [
        ("google_calendar", "oauth_connect", "connected", "akshay@infiloop.io", 120, None),
        ("gmail", "search_messages", "executed", "", 90, {"query": "invoice from last week"}),
        ("google_calendar", "event_change", "executed", "approval_1", 60, {"operation": "create", "title": "Team retro"}),
        ("brave_search", "web_search", "failed", "Brave Search API rejected the configured API key.", 20, {"query": "quarterly market trends"}),
    ]:
        STATE.add_tool_event(tool_id, action, outcome, detail, ago(minutes), arguments)


class Handler(BaseHTTPRequestHandler):
    # Keep the socket alive while large catalog responses drain. On a live
    # host, closing it early can leave retransmits without the socket owner
    # required by the preview-port network policy. Responses carry a length.
    protocol_version = "HTTP/1.1"
    server_version = "KernMock/0.2"

    def do_GET(self) -> None:
        self._handle("GET")

    def do_POST(self) -> None:
        self._handle("POST")

    def do_PUT(self) -> None:
        self._handle("PUT")

    def do_DELETE(self) -> None:
        self._handle("DELETE")

    def log_message(self, fmt: str, *args: object) -> None:
        return

    def _handle(self, method: str) -> None:
        parsed = urlparse(self.path)
        try:
            if method == "GET" and parsed.path in UI_ASSETS:
                asset, content_type = UI_ASSETS[parsed.path]
                data = asset.read_bytes()
                if parsed.path == "/workspace/capability-worker-sandbox.js":
                    self._send_capability_worker(data, content_type)
                    return
                self._send(HTTPStatus.OK, data, content_type)
                return
            if method == "POST" and parsed.path == "/v1/login":
                self._handle_login()
                return
            if (
                STATE.public_https_preview
                and method == "GET"
                and parsed.path == "/v1/login/status"
            ):
                self._send_json(
                    HTTPStatus.OK,
                    {"passkey_configured": STATE.passkey_configured},
                )
                return
            if (
                STATE.public_https_preview
                and method == "POST"
                and parsed.path == "/v1/login/passkey"
            ):
                self._handle_passkey_login()
                return
            self._authenticate()
            if method == "POST" and parsed.path == "/v1/logout":
                self._handle_logout()
                return
            if (
                STATE.public_https_preview
                and parsed.path.startswith("/v1/admin-passkeys")
            ):
                self._handle_admin_passkeys(method, parsed.path)
                return
            if method == "GET" and parsed.path == "/v1/agent-files/content":
                file_path = (parse_qs(parsed.query).get("path") or [""])[0]
                if file_path.lower().endswith(".png"):
                    self._send(
                        HTTPStatus.OK,
                        base64.b64decode(
                            "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwC"
                            "AAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
                        ),
                        "image/png",
                    )
                    return
                self._send(HTTPStatus.OK, b"\x00\x00\x00\x18ftypmp42mock-video", "video/mp4")
                return
            if method == "GET" and parsed.path == "/v1/agent-files/download":
                file_path = (parse_qs(parsed.query).get("path") or [""])[0]
                file = read_agent_file(file_path)
                self._send(
                    HTTPStatus.OK,
                    file["content"].encode(),
                    "application/octet-stream",
                )
                return
            if method == "POST" and parsed.path == "/v1/agent-files/upload":
                length = int(self.headers.get("Content-Length", "0") or "0")
                self.rfile.read(length)
                filename = (parse_qs(parsed.query).get("filename") or ["upload.bin"])[0]
                if filename == "brief.pdf" and filename not in FAILED_UPLOADS_ONCE:
                    FAILED_UPLOADS_ONCE.add(filename)
                    self._send(HTTPStatus.SERVICE_UNAVAILABLE, b"mock proxy failure", "text/plain")
                    return
                stored_name = f"20260722T120000.000000Z_{filename}"
                self._send_json(HTTPStatus.OK, {"file": {
                    "path": f"user-files/{stored_name}",
                    "name": stored_name,
                    "original_name": filename,
                    "size_bytes": length,
                    "uploaded_at": "2026-07-22T12:00:00Z",
                }})
                return
            response = route(method, parsed.path, parse_qs(parsed.query), self._read_body())
            self._send_json(HTTPStatus.OK, response)
        except ApiError as exc:
            self._send_json(exc.status, {"error": {"message": exc.message}})
        except Exception as exc:
            self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": {"message": str(exc)}})

    def _authenticate(self) -> None:
        # The session cookie minted by /v1/login is the only accepted credential,
        # and cookie-authenticated requests must carry the CSRF header.
        token = admin_auth.parse_session_token(
            self.headers.get("Cookie", ""),
            context=admin_auth.LOCAL_SSH_FORWARD,
        )
        if token in MOCK_SESSIONS and self.headers.get(admin_auth.CSRF_HEADER_NAME):
            return
        raise ApiError(HTTPStatus.UNAUTHORIZED, "missing or invalid admin session")

    def _handle_login(self) -> None:
        body = self._read_body()
        password = body.get("password") if isinstance(body, dict) else None
        if password != PASSWORD:
            self._send_json(HTTPStatus.UNAUTHORIZED, {"error": {"message": "missing or invalid admin password"}})
            return
        if STATE.public_https_preview and STATE.passkey_configured:
            self._send_json(
                HTTPStatus.OK,
                {
                    "passkey_required": True,
                    "publicKey": self._passkey_login_options(),
                },
            )
            return
        self._mint_session()

    def _mint_session(self) -> None:
        token = secrets.token_urlsafe(32)
        MOCK_SESSIONS.add(token)
        self._send_json(
            HTTPStatus.OK,
            {"ok": True},
            set_cookie=admin_auth._session_cookie(
                token, context=admin_auth.LOCAL_SSH_FORWARD
            ),
        )

    def _handle_passkey_login(self) -> None:
        if not STATE.passkey_configured:
            raise ApiError(HTTPStatus.UNAUTHORIZED, "no mock passkey is configured")
        if not self.headers.get(admin_auth.CSRF_HEADER_NAME):
            raise ApiError(HTTPStatus.FORBIDDEN, "missing passkey login request header")
        # Preview-only: the browser performs the real WebAuthn ceremony against
        # localhost. The mock accepts its serialized result instead of storing
        # or validating credential material.
        if not isinstance(self._read_body(), dict):
            raise ApiError(HTTPStatus.BAD_REQUEST, "missing passkey response")
        self._mint_session()

    def _handle_admin_passkeys(self, method: str, path: str) -> None:
        if method == "GET" and path == "/v1/admin-passkeys":
            self._send_json(
                HTTPStatus.OK,
                {
                    "configured": STATE.passkey_configured,
                    "credential_count": 1 if STATE.passkey_configured else 0,
                    "setup_available": True,
                    "rp_id": self._mock_rp_id(),
                },
            )
            return
        if method == "POST" and path == "/v1/admin-passkeys/register/options":
            self._send_json(
                HTTPStatus.OK,
                {"publicKey": self._passkey_registration_options()},
            )
            return
        if method == "POST" and path == "/v1/admin-passkeys/register":
            body = self._read_body()
            credential_id = body.get("id") if isinstance(body, dict) else None
            if not isinstance(credential_id, str) or not credential_id:
                raise ApiError(HTTPStatus.BAD_REQUEST, "missing passkey credential")
            STATE.passkey_credential_id = credential_id
            STATE.passkey_configured = True
            self._send_json(
                HTTPStatus.OK,
                {"configured": True, "credential_count": 1},
            )
            return
        raise ApiError(HTTPStatus.NOT_FOUND, "route not found")

    def _mock_rp_id(self) -> str:
        host = self.headers.get("Host", "localhost").split(":", 1)[0].lower()
        return host if host in {"localhost", "127.0.0.1"} else "localhost"

    def _passkey_registration_options(self) -> dict[str, Any]:
        return {
            "challenge": _mock_b64(secrets.token_bytes(32)),
            "timeout": 300_000,
            "rp": {"id": self._mock_rp_id(), "name": "Kern · mock preview"},
            "user": {
                "id": _mock_b64(b"kern-mock-admin"),
                "name": "admin",
                "displayName": "Kern administrator",
            },
            "pubKeyCredParams": [{"type": "public-key", "alg": -7}],
            "authenticatorSelection": {
                "residentKey": "required",
                "requireResidentKey": True,
                "userVerification": "required",
            },
            "excludeCredentials": [],
            "attestation": "none",
        }

    def _passkey_login_options(self) -> dict[str, Any]:
        credential_id = STATE.passkey_credential_id
        return {
            "challenge": _mock_b64(secrets.token_bytes(32)),
            "timeout": 300_000,
            "rpId": self._mock_rp_id(),
            "allowCredentials": (
                [{"type": "public-key", "id": credential_id}]
                if credential_id is not None
                else []
            ),
            "userVerification": "required",
        }

    def _handle_logout(self) -> None:
        token = admin_auth.parse_session_token(
            self.headers.get("Cookie", ""),
            context=admin_auth.LOCAL_SSH_FORWARD,
        )
        MOCK_SESSIONS.discard(token or "")
        self._send_json(
            HTTPStatus.OK,
            {"ok": True},
            set_cookie=admin_auth._clear_session_cookie(
                context=admin_auth.LOCAL_SSH_FORWARD
            ),
        )

    def _read_body(self) -> Any:
        length = int(self.headers.get("Content-Length", "0") or "0")
        if length == 0:
            return None
        return json.loads(self.rfile.read(length))

    def _send_json(self, status: HTTPStatus, data: dict[str, Any], set_cookie: str | None = None) -> None:
        self._send(status, json.dumps(data).encode(), "application/json", set_cookie=set_cookie)

    def _send_capability_worker(self, data: bytes, content_type: str) -> None:
        self.send_response(HTTPStatus.OK.value)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store, max-age=0")
        self.send_header("Pragma", "no-cache")
        self.send_header("Expires", "0")
        self.send_header(
            "Content-Security-Policy",
            "default-src 'none'; base-uri 'none'; connect-src 'none'; "
            "object-src 'none'; script-src 'none'; worker-src data:",
        )
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.end_headers()
        self.wfile.write(data)

    def _send(self, status: HTTPStatus, data: bytes, content_type: str, set_cookie: str | None = None) -> None:
        self.send_response(status.value)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        if set_cookie is not None:
            self.send_header("Set-Cookie", set_cookie)
        if content_type.startswith(("text/html", "text/css", "application/javascript")):
            self.send_header("Cache-Control", "no-store, max-age=0")
            self.send_header("Pragma", "no-cache")
            self.send_header("Expires", "0")
        for name, value in SECURITY_HEADERS.items():
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(data)

def swarm_snapshot() -> dict[str, Any]:
    agents = []
    for index in range(100):
        kind = "app" if index < 30 else "standing" if index < 55 else "spawned" if index < 65 else "on-demand"
        prefix = "app" if kind == "app" else "schedule" if kind == "standing" else "thread"
        name = ["Release notes", "Billing desk", "Launch copy", "Deploy watcher"][index] if index < 4 else f"{kind.title()} agent {index + 1}"
        agents.append({
            "thread_id": f"{prefix}-{index + 1}", "kind": kind, "name": name,
            "purpose": "Keep the project moving" if kind in {"app", "standing"} else "",
            "agent_runtime": "codex", "model": "gpt-5.6-terra",
            "state": "busy" if index < 8 else "failed" if 13 <= index < 16 else "idle",
            "task": ["Prepare the next release", "Review customer invoices", "Draft launch copy", "Check deployment health"][index % 4],
            "pending_approval_count": 1 if 8 <= index < 13 else 0,
            "spawned_by_thread_id": "app-1" if kind == "spawned" else None,
            "next_run_at": ago(-90) if kind == "standing" else None,
        })
    return {
        "generated_at": STATE.now(), "agents": agents,
    }


def swarm_interactions() -> dict[str, Any]:
    today = STATE.now()[:10]
    links = [
        ("operator", "app-1", 24, 24), ("operator", "thread-66", 2, 1.2),
        ("kern-host", "schedule-31", 14, 9.5), ("kern-host", "app-1", 3, 3),
        ("kern-host", "thread-66", 1, .1), ("app-1", "app-2", 18, 16), ("app-2", "app-1", 5, 5),
        ("app-1", "thread-56", 3, 3), ("schedule-31", "app-2", 11, 7),
    ]

    def weighted(messages: float, peers: float, tokens: float | None) -> dict[str, Any]:
        return {"operator_messages": messages, "agent_peers": peers, "total_tokens": tokens}
    return {"interactions": [
        {"sender_thread_id": sender, "target_thread_id": target, "count": count, "weight": weight, "last_day": today}
        for sender, target, count, weight in links
    ], "earlier": [
        {"sender_thread_id": "app-1", "target_thread_id": "thread-60", "count": 4, "last_day": "2026-08-20"},
    ], "metrics": {
        "app-1": {"operator_messages": 24, "agent_peers": 2, "total_tokens": 123456, "tokens_partial": False,
                  "weighted": weighted(24, 2, 123456)},
        "app-2": {"operator_messages": 0, "agent_peers": 2, "total_tokens": 500000, "tokens_partial": True,
                  "weighted": weighted(0, 2, 400000)},
        "thread-66": {"operator_messages": 2, "agent_peers": 0, "total_tokens": None, "tokens_partial": True,
                      "weighted": weighted(1.2, 0, None)},
        "thread-56": {"operator_messages": 0, "agent_peers": 1, "total_tokens": None, "tokens_partial": True,
                      "weighted": weighted(0, 1, None)},
        "schedule-31": {"operator_messages": 0, "agent_peers": 1, "total_tokens": 0, "tokens_partial": False,
                        "weighted": weighted(0, .8, 0)},
    }}


def route(method: str, path: str, query: dict[str, list[str]], body: Any) -> dict[str, Any]:
    if method == "POST" and path == "/v1/browser/list":
        return {"accounts": []}
    if method == "GET" and path == "/v1/swarm":
        return swarm_snapshot()
    if method == "GET" and path == "/v1/swarm/interactions":
        return swarm_interactions()
    if method == "GET" and path == "/v1/analytics":
        from analytics_smokes import fixture
        return fixture()
    if method == "GET" and path == "/v1/health":
        return health()
    if method == "GET" and path == "/v1/agent-runtime/status":
        return agent_runtime_status()
    if method == "GET" and path == "/v1/agent-runtime/account":
        return agent_accounts()
    if method == "POST" and path == "/v1/agent-runtime/refresh":
        return refresh_agent_accounts(body)
    app_response = workspace_mocks.route_workspace_api(method, path, query, body, ApiError, route)
    if app_response is not None:
        return app_response
    if path == "/v1/agent-runtime/codex-oauth-login":
        return oauth("codex", method)
    if path == "/v1/agent-runtime/codex-2-oauth-login":
        return oauth("codex-2", method)
    if path == "/v1/agent-runtime/codex-3-oauth-login":
        return oauth("codex-3", method)
    if path == "/v1/agent-runtime/claude-oauth-login":
        return oauth("claude_code", method)
    if path == "/v1/agent-runtime/grok-oauth-login":
        return oauth("grok", method)
    if path == "/v1/agent-runtime/grok-2-oauth-login":
        return oauth("grok-2", method)
    if path == "/v1/agent-runtime/claude-oauth-login/complete" and method == "POST":
        return complete_claude_oauth(body)
    if path == "/v1/agent-runtime/bedrock-credentials":
        if method == "GET":
            return bedrock_credential_metadata()
        if method == "POST":
            return connect_bedrock_credentials(body)
        if method == "DELETE":
            return disconnect_bedrock_credentials()
    if path == "/v1/agent-runtime/reset-linked-account" and method == "POST":
        return reset_linked_account(body)
    if method == "GET" and path == "/v1/approvals":
        view = query.get("view", ["pending"])[0]
        with STATE.lock:
            rows = []
            for approval in STATE.tool_approvals:
                tool = BUNDLED_TOOLS[approval["tool_id"]]
                rows.append({**{k: v for k, v in approval.items() if k != "payload"},
                             "id": approval["approval_id"], "kind": "tool",
                             "source": tool.manifest.display_name,
                             "updated_at": approval["decided_at"] or approval["created_at"]})
            for push in STATE.github_pending_pushes:
                rows.append({**push, "kind": "github_push", "source": "GitHub",
                             "summary": f"Push to {push['owner']}/{push['repo']}",
                             "created_at": push["requested_at"],
                             "updated_at": push.get("resolved_at", push["requested_at"])})
            pending_count = sum(row["status"] == "pending" for row in rows)
            history_count = len(rows) - pending_count
            rows = [row for row in rows if (row["status"] == "pending") == (view == "pending")]
            rows.sort(key=lambda row: row["created_at" if view == "pending" else "updated_at"], reverse=True)
            pages = max(1, math.ceil(len(rows) / 10))
            page = min(max(1, int(query.get("page", ["1"])[0])), pages)
            return {"items": rows[(page-1)*10:page*10], "page": page, "pages": pages,
                    "total": len(rows), "page_size": 10,
                    "pending_count": pending_count, "history_count": history_count}
    if method == "GET" and path == "/v1/threads":
        return list_threads(query)
    thread_match = THREAD_RE.fullmatch(path)
    if thread_match:
        return thread_route(method, unquote(thread_match.group(1)), thread_match.group(2), query, body)
    if method == "GET" and path == "/v1/events":
        before, limit = event_page_query(query, {"before", "limit"}, "event")
        return {"events": agent_events_before(before, limit)}
    if method == "GET" and path == "/v1/tools/events":
        before, limit = event_page_query(query, {"before", "limit"}, "tool event")
        return {"events": tool_events_before(before, limit)}
    tool_event_match = TOOL_EVENT_RE.fullmatch(path)
    if method == "GET" and tool_event_match:
        if query:
            raise ApiError(HTTPStatus.BAD_REQUEST, "tool event detail does not accept query parameters")
        seq = int(tool_event_match.group(1))
        with STATE.lock:
            event = next((dict(item) for item in STATE.tool_events if item["seq"] == seq), None)
        if event is None:
            raise ApiError(HTTPStatus.NOT_FOUND, "tool event not found")
        event["has_arguments"] = isinstance(event.get("arguments"), dict)
        return {"event": event}
    if method == "GET" and path == "/v1/database-storage":
        examples = [
            ("agent_events", 7_500_000, 3 * 1024 ** 3),
            ("turn_usage", 12_000, 8 * 1024 ** 2),
            ("chat_threads", 42, 1024 ** 2),
            ("tool_costs", 100, 65536),
            ("memory_pages", None, 8192),
        ]
        return {"database_bytes": 4 * 1024 ** 3, "tables": [
            {"name": name, "estimated_rows": rows, "total_bytes": size,
             "description": database_storage.POLICIES[name][0],
             "retention": database_storage.POLICIES[name][1],
             "row_target": database_storage.ROW_TARGETS.get(name)}
            for name, rows, size in examples
        ]}
    if method == "GET" and path == "/v1/host-diagnostics":
        before, limit = event_page_query(
            query, {"before", "limit", "service", "severity", "component"}, "host diagnostic"
        )
        return {
            "events": host_diagnostics_before(
                before, limit, one(query, "service"), one(query, "severity"), one(query, "component")
            ),
            "components": sorted({row["component"] for row in STATE.host_diagnostics}),
        }
    host_diagnostic_match = re.fullmatch(r"^/v1/host-diagnostics/([1-9][0-9]*)$", path)
    if method == "GET" and host_diagnostic_match:
        if query:
            raise ApiError(HTTPStatus.BAD_REQUEST, "host diagnostic detail does not accept query parameters")
        diagnostic_id = int(host_diagnostic_match.group(1))
        with STATE.lock:
            error = next((dict(item) for item in STATE.host_diagnostics if item["id"] == diagnostic_id), None)
        if error is None:
            raise ApiError(HTTPStatus.NOT_FOUND, "host diagnostic not found")
        return {"diagnostic": error}
    if path == "/v1/network/policy":
        if method == "GET":
            return {"network_controls": STATE.policy}
        if method == "PUT":
            return replace_policy(body)
    if method == "GET" and path == "/v1/host-inference/providers":
        with STATE.lock:
            return {"providers": [dict(provider) for provider in STATE.host_inference_providers.values()]}
    host_inference_match = re.fullmatch(r"/v1/host-inference/providers/([a-z0-9_-]+)", path)
    if method == "PUT" and host_inference_match:
        provider_id = host_inference_match.group(1)
        if provider_id not in STATE.host_inference_providers or not isinstance(body, dict):
            raise ApiError(HTTPStatus.NOT_FOUND, "host inference provider not found")
        with STATE.lock:
            provider = STATE.host_inference_providers[provider_id]
            if isinstance(body.get("api_key"), str) and body["api_key"]:
                provider["configured"] = True
            if isinstance(body.get("enabled"), bool):
                provider["enabled"] = body["enabled"]
            if isinstance(body.get("features"), dict):
                provider["features"] = dict(body["features"])
            provider["updated_at"] = STATE.now()
            return {"provider": dict(provider)}
    if method == "DELETE" and host_inference_match:
        with STATE.lock:
            provider = STATE.host_inference_providers[host_inference_match.group(1)]
            provider["enabled"] = False
            provider["configured"] = False
            provider["updated_at"] = STATE.now()
            return {"provider": dict(provider)}
    if path == "/v1/network-tools/xai-video-storage":
        with STATE.lock:
            if method == "PUT":
                if not isinstance(body, dict) or not all(body.get(k) for k in ("bucket", "region", "access_key_id", "secret_access_key")):
                    raise ApiError(HTTPStatus.BAD_REQUEST, "All video storage fields are required")
                STATE.xai_video_storage = {"configured": True, "bucket": body["bucket"], "region": body["region"]}
            elif method == "DELETE":
                STATE.xai_video_storage = {"configured": False}
            return dict(STATE.xai_video_storage)
    if path.startswith("/v1/network-tools/github-credential/"):
        return github_credential_route(method, body, path.removeprefix("/v1/network-tools/github-credential/"))
    if path == "/v1/network-tools/github-credential":
        return github_credential_route(method, body)
    if method == "GET" and path == "/v1/network-tools/github-pending-pushes":
        with STATE.lock:
            return {"pending_pushes": [dict(push) for push in STATE.github_pending_pushes]}
    pending_push_match = GITHUB_PENDING_PUSH_RE.fullmatch(path)
    if method == "POST" and pending_push_match:
        return decide_github_pending_push(pending_push_match.group(1), pending_push_match.group(2))
    if method == "POST" and path == "/v1/network-tools/github-audit":
        return github_credential_route("GET", None)
    if method == "GET" and path == "/v1/network/events":
        before, limit = event_page_query(query, {"before", "decision", "limit"}, "network event")
        decision = (query.get("decision") or ["all"])[0]
        return {"events": network_events_before(before, decision, limit)}
    if method == "GET" and path == "/v1/agent-files":
        return list_agent_files(one(query, "path") or "/")
    if method == "GET" and path == "/v1/agent-files/read":
        return read_agent_file(one(query, "path") or "/")
    if method == "GET" and path == "/v1/agent-processes":
        return agent_processes()
    if method == "GET" and path == "/v1/tools":
        return list_tools()
    if method == "GET" and path == "/v1/tools/usage":
        return {"month_to_date": "1.20664",
                "tools": [{"tool_id": name, "display_name": label, "enabled": True,
                           "month_to_date": amount}
                          for name, label, amount in [
                              ("runway", "Runway", "1.2"),
                              ("google_search", "Google Search (Serper)", "0.001"),
                              ("reddit_scrapecreators", "Reddit ScrapeCreators Search", "0.00564")]]}
    tool_config_match = TOOL_CONFIG_RE.fullmatch(path)
    if method == "PUT" and tool_config_match:
        return put_tool_config(tool_config_match.group(1), body)
    approvals_list = TOOL_APPROVALS_LIST_RE.fullmatch(path)
    if method == "GET" and approvals_list:
        # Summary-only (payloads fetched on demand), scoped to one tool, mirroring the real API.
        tool_id = approvals_list.group(1)
        return {"approvals": [
            {k: v for k, v in a.items() if k != "payload"}
            for a in reversed(STATE.tool_approvals) if a["tool_id"] == tool_id
        ]}
    approval_get = TOOL_APPROVAL_GET_RE.fullmatch(path)
    if method == "GET" and approval_get:
        for approval in STATE.tool_approvals:
            if approval["approval_id"] == approval_get.group(2) and approval["tool_id"] == approval_get.group(1):
                return {"approval": approval}
        raise ApiError(HTTPStatus.NOT_FOUND, "unknown approval")
    approval_match = TOOL_APPROVAL_RE.fullmatch(path)
    if method == "POST" and approval_match:
        return decide_tool_approval(approval_match.group(2), approval_match.group(3))
    tool_match = TOOL_ACTION_RE.fullmatch(path)
    if method == "POST" and tool_match:
        return tool_action(tool_match.group(1), tool_match.group(2), body)
    if method == "POST" and path == "/v1/host-runtime/reboot":
        STATE.reboot_requested = True
        return {"status": "accepted"}
    raise ApiError(HTTPStatus.NOT_FOUND, "route not found")


def list_tools() -> dict[str, Any]:
    entries = []
    with STATE.lock:
        for tool_id, tool in BUNDLED_TOOLS.items():
            manifest = tool.manifest
            entry: dict[str, Any] = {
                "tool_id": tool_id,
                "display_name": manifest.display_name,
                "description": manifest.description,
                "connection": manifest.connection,
                "enabled": tool_id in STATE.tool_enabled,
                "reports_cost": manifest.reports_cost,
                "actions": [
                    {
                        "id": spec.id,
                        "description": spec.description,
                        "data_policy": spec.data_policy,
                        "approval": spec.approval,
                        "input_schema": spec.input_schema,
                        "input_protections": {name: asdict(protection) for name, protection in spec.input_protections.items()},
                        "output_schema": spec.output_schema,
                        "returns_asset": spec.returns_asset,
                        "cost_description": spec.cost_description,
                    }
                    for spec in manifest.actions
                ],
                "config": [
                    {
                        "key": requirement.key,
                        "description": requirement.description,
                        "set": requirement.key in STATE.tool_config.get(tool_id, set()),
                    }
                    for requirement in manifest.config
                ],
                "protections": list(manifest.protections),
                "technical_details": list(manifest.technical_details),
                "setup_steps": [
                    {
                        "title": step.title,
                        "description": step.description,
                        "link_url": step.link_url,
                        "link_label": step.link_label,
                        "image_path": step.image_path,
                        "image_alt": step.image_alt,
                        "show_callback": step.show_callback,
                        "show_config": step.show_config,
                        "code": step.code,
                    }
                    for step in manifest.setup_steps
                ],
                "data_summary": {
                    "cards": [
                        {
                            "title": card.title,
                            "description": card.description,
                            "points": [{"label": point.label, "text": point.text} for point in card.points],
                            "links": [{"label": link.label, "url": link.url} for link in card.links],
                        }
                        for card in manifest.data_summary.cards
                    ],
                },
            }
            if manifest.connection in {"oauth", "mcp_oauth"}:
                connections = STATE.tool_connections.get(tool_id) or []
                entry["connected_accounts"] = connections
                entry["connection_status"] = (
                    {"connected": True, "account": connections[0]["account"]}
                    if connections else {"connected": False}
                )
            elif manifest.connection == "whatsapp_linked_device":
                entry["connection_status"] = dict(STATE.tool_linked_devices.get(tool_id) or {
                    "status": "disabled" if tool_id not in STATE.tool_enabled else "disconnected",
                    "connected": False, "retained_data": False, "account": None,
                    "qr_data_url": "", "error": "",
                })
            entries.append(entry)
    return {"tools": entries}


def put_tool_config(tool_id: str, body: Any) -> dict[str, Any]:
    tool = BUNDLED_TOOLS.get(tool_id)
    if tool is None:
        raise ApiError(HTTPStatus.NOT_FOUND, f"unknown tool: {tool_id}")
    key = body.get("key") if isinstance(body, dict) else None
    value = body.get("value", "") if isinstance(body, dict) else ""
    declared = {req.key for req in tool.manifest.config}
    if not isinstance(key, str) or key not in declared:
        raise ApiError(HTTPStatus.BAD_REQUEST, f"key must be a config key declared by {tool_id}")
    with STATE.lock:
        keys = STATE.tool_config.setdefault(tool_id, set())
        if isinstance(value, str) and value.strip():
            keys.add(key)
        else:
            keys.discard(key)
        return {"tool_id": tool_id, "key": key, "set": key in keys}


def tool_action(tool_id: str, operation: str, body: Any) -> dict[str, Any]:
    tool = BUNDLED_TOOLS.get(tool_id)
    if tool is None:
        raise ApiError(HTTPStatus.NOT_FOUND, f"unknown tool: {tool_id}")
    manifest = tool.manifest
    with STATE.lock:
        if operation == "enable":
            # Enablement is not gated on config, matching the real API.
            STATE.tool_enabled.add(tool_id)
            return {"tool_id": tool_id, "enabled": True}
        if operation == "disable":
            STATE.tool_enabled.discard(tool_id)
            return {"tool_id": tool_id, "enabled": False}
        if manifest.connection == "whatsapp_linked_device":
            if operation == "service/connect":
                if tool_id not in STATE.tool_enabled:
                    raise ApiError(HTTPStatus.CONFLICT, f"{tool_id} is not enabled")
                status = {
                    "status": "qr", "connected": False, "retained_data": True,
                    "account": None,
                    "qr_data_url": MOCK_LINKED_DEVICE_QR,
                    "error": "",
                }
                STATE.tool_linked_devices[tool_id] = status
                return dict(status)
            if operation == "service/status":
                return dict(STATE.tool_linked_devices.get(tool_id) or {
                    "status": "disabled" if tool_id not in STATE.tool_enabled else "disconnected",
                    "connected": False, "retained_data": False, "account": None,
                    "qr_data_url": "", "error": "",
                })
            if operation == "service/disconnect":
                status = {
                    "status": "disconnected", "connected": False, "retained_data": False,
                    "account": None, "qr_data_url": "", "error": "",
                }
                STATE.tool_linked_devices[tool_id] = status
                return dict(status)
        if manifest.connection not in {"oauth", "mcp_oauth"}:
            raise ApiError(HTTPStatus.CONFLICT, f"{tool_id} has no connect flow")
        if tool_id not in STATE.tool_enabled:
            raise ApiError(HTTPStatus.CONFLICT, f"{tool_id} is not enabled")
        if operation == "oauth_connect/start":
            connection_id = (
                body.get("connection_id")
                if isinstance(body, dict) and isinstance(body.get("connection_id"), str)
                else "default" if manifest.connection == "mcp_oauth" else f"connection_{tool_id}"
            )
            return {
                "authorization_url": f"/oauth/callback?code={MOCK_OAUTH_CODE}&state=mock-state",
                "state": "mock-state",
                "connection_id": connection_id,
            }
        if operation == "oauth_connect/complete":
            code = body.get("code") if isinstance(body, dict) else None
            if code != MOCK_OAUTH_CODE:
                raise ApiError(HTTPStatus.BAD_REQUEST, "invalid authorization code")
            account = {"id": "mock-google-sub", "label": "operator@example.com", "scopes": ["email"]}
            connection_id = body.get("connection_id") if isinstance(body, dict) else None
            if not isinstance(connection_id, str) or not connection_id:
                raise ApiError(HTTPStatus.BAD_REQUEST, "connection_id is required")
            connections = STATE.tool_connections.setdefault(tool_id, [])
            connections[:] = [item for item in connections if item["connection_id"] != connection_id]
            connections.append({"connection_id": connection_id, "account": account})
            return {"account": account, "connection_id": connection_id}
        connection_id = body.get("connection_id") if isinstance(body, dict) else None
        if not isinstance(connection_id, str) or not connection_id:
            raise ApiError(HTTPStatus.BAD_REQUEST, "connection_id is required")
        connections = STATE.tool_connections.get(tool_id, [])
        STATE.tool_connections[tool_id] = [
            item for item in connections if item["connection_id"] != connection_id
        ]
        return {"tool_id": tool_id, "connection_id": connection_id, "connected": False}


def decide_tool_approval(approval_id: str, decision: str) -> dict[str, Any]:
    with STATE.lock:
        approval = next((entry for entry in STATE.tool_approvals if entry["approval_id"] == approval_id), None)
        if approval is None or approval["status"] != "pending":
            raise ApiError(HTTPStatus.CONFLICT, f"Approval {approval_id} is not pending.")
        approval["decided_at"] = int(time.time())
        if decision == "deny":
            approval["status"] = "denied"
            STATE.add_tool_event(approval["tool_id"], approval["action_id"], "denied", approval_id)
            return {"approval": approval}
        approval["status"] = "executed"
        message = f"{approval['tool_id']} action completed after approval."
        approval["result"] = message
        result = {"status": "executed", "message": message}
        STATE.add_tool_event(approval["tool_id"], approval["action_id"], "executed", approval_id)
    return {"approval": approval, "result": result}


def health() -> dict[str, Any]:
    with STATE.lock:
        complete_due_device_logins_locked()
        progress_running_turns_locked()
        runtime = agent_runtime_status_locked()
        running = sum(1 for thread in STATE.threads.values() if thread.get("_running"))
    # Gentle drift so the dashboard feels alive; busier while turns run.
    wave = math.sin(time.time() / 47.0)
    cpu = round(6.5 + 3.5 * wave + 24.0 * min(running, 2), 1)
    memory_used = int((0.92 + 0.05 * wave + 0.35 * min(running, 2)) * 1024**3)
    gib = 1024**3
    return {
        "status": "ok",
        "agent_name": "kern-mock",
        "version": {"status": "ok", "runtime": VERSION, "state": VERSION},
        "upgrade": {
            "available": True,
            "latest": "99.0.0",
        },
        "agent_runtime": runtime,
        "network_controls": {"status": "active"},
        "lifetime_tokens": {
            "input_tokens": 1234567890,
            "cached_input_tokens": 9876543210987654,
            "cache_write_tokens": 23456789,
            "output_tokens": 345678901,
        },
        "history": {
            "threads": 24,
            "messages": 1286,
            "activities": 9431,
        },
        "host_runtime": {
            "cpu": {"usage_percent": cpu},
            "memory": {"used_bytes": memory_used, "total_bytes": 2 * gib},
            "filesystem": {
                "mounts": {
                    "root": {"used_bytes": int(11.2 * gib), "total_bytes": 30 * gib},
                    "admin": {"used_bytes": int(0.4 * gib), "total_bytes": 8 * gib},
                    "agent": {"used_bytes": int(2.6 * gib), "total_bytes": 8 * gib},
                },
            },
            "swap": {"used_bytes": int(0.5 * gib), "allocated_bytes": 6 * gib},
        },
    }


def agent_runtime_status() -> dict[str, Any]:
    with STATE.lock:
        complete_due_device_logins_locked()
        progress_running_turns_locked()
        return agent_runtime_status_locked()


def agent_runtime_status_locked() -> dict[str, Any]:
    active: dict[str, list[str]] = {runtime: [] for runtime in CONNECTION_RUNTIMES}
    for thread in STATE.threads.values():
        if thread.get("_running"):
            active[thread["agent_runtime"]].append(thread["thread_id"])
    runtimes = []
    for runtime in CONNECTION_RUNTIMES:
        status = STATE.runtime_status(runtime)
        record = {"type": runtime, "status": status, "active_thread_ids": sorted(active[runtime])}
        runtimes.append(record)
    return {"runtimes": runtimes}


def agent_accounts() -> dict[str, Any]:
    with STATE.lock:
        complete_due_device_logins_locked()
        checked_at = STATE.now()
        accounts: list[dict[str, Any]] = []
        for runtime in ("codex", "codex-2", "codex-3", "claude_code", "grok", "grok-2"):
            if runtime == "hermes":
                continue
            status = STATE.runtime_status(runtime)
            if runtime in {"codex", "codex-2", "codex-3"}:
                account = {"agent_runtime": runtime, "provider": "openai", "status": status}
                suffix = {"codex": "", "codex-2": "_2", "codex-3": "_3"}[runtime]
                email = {
                    "codex": "akshay@infiloop.io",
                    "codex-2": "codex_2@example.invalid",
                    "codex-3": "codex_3@example.invalid",
                }[runtime]
                if status == "active":
                    account.update(
                        {
                            "account_id": f"acct_mock_openai{suffix}",
                            "email": email,
                            "plan_type": "pro",
                            # Deliberately mixed so the top bar shows every
                            # ring state at once: a healthy 5h window resetting
                            # in minutes, and a near-full weekly window (warning
                            # threshold) resetting days out. Codex 3 omits the
                            # 5h window to exercise partial usage snapshots.
                            "codex_usage": {
                                "last_checked_at": checked_at,
                                "rate_limits": {
                                    **(
                                        {}
                                        if runtime == "codex-3"
                                        else {
                                            "primary": {
                                                "used_percent": 8,
                                                "window_duration_mins": 300,
                                                "resets_at": int(time.time()) + 40 * 60,
                                            }
                                        }
                                    ),
                                    "secondary": {
                                        "used_percent": 84,
                                        "window_duration_mins": 10080,
                                        "resets_at": int(time.time()) + 6 * 24 * 60 * 60,
                                    },
                                    "credits": {"has_credits": False, "unlimited": False, "balance": "0"},
                                },
                            },
                        }
                    )
                elif STATE.logged_in.get(runtime):
                    # The account anchor outlives sessions and deactivation:
                    # identity stays visible while the runtime is not active.
                    account.update({
                        "account_id": f"acct_mock_openai{suffix}",
                        "email": email,
                    })
            elif runtime == "claude_code":
                account = {"agent_runtime": runtime, "provider": "claude", "status": status}
                if status == "active":
                    account.update(
                        {
                            "account_id": "acct_mock_claude",
                            "email": "claude@example.invalid",
                            "plan_type": "max",
                            # Mixed on purpose: a critical (red) 5h session
                            # resetting in hours, a healthy (green) weekly, and
                            # a warning (amber) Fable weekly window, so all
                            # three ring thresholds appear side by side.
                            "claude_usage": {
                                "current_session_used_percent": 63 if STATE.usage_refreshes else 97,
                                "current_session_resets_at": int(time.time()) + 90 * 60,
                                "weekly_used_percent": 46,
                                "weekly_resets_at": int(time.time()) + 5 * 24 * 60 * 60,
                                "fable_weekly_used_percent": 88,
                                "fable_weekly_resets_at": int(time.time()) + 5 * 24 * 60 * 60,
                                "last_checked_at": checked_at,
                            },
                        }
                    )
                elif STATE.logged_in.get(runtime):
                    account.update({"account_id": "acct_mock_claude", "email": "claude@example.invalid"})
            else:
                account = {"agent_runtime": runtime, "provider": "xai", "status": status}
                xai_suffix = "" if runtime == "grok" else "_2"
                if status == "active":
                    account.update(
                        {
                            "account_id": f"acct_mock_xai{xai_suffix}",
                            "email": "grok@example.invalid" if runtime == "grok" else "grok_2@example.invalid",
                            "plan_type": "SuperGrok",
                            "coding_data_retention_opt_out": True,
                            # Daily on purpose: the preview exercises the period
                            # label that prompted the final review fix.
                            "grok_usage": {
                                "usage_percent": 27,
                                "period_type": "daily",
                                "resets_at": int(time.time()) + 18 * 60 * 60,
                                "last_checked_at": checked_at,
                            },
                        }
                    )
                elif STATE.logged_in.get(runtime):
                    account.update({"account_id": "acct_mock_xai", "email": "grok@example.invalid"})
            accounts.append(account)
        bedrock_status = STATE.runtime_status("hermes")
        bedrock_account: dict[str, Any] = {
            "provider": "bedrock",
            "agent_runtimes": ["hermes"],
            "status": bedrock_status,
            # Live usage is always present, mirroring the real
            # accounts payload: the proxy's counters exist independent of the
            # credential state.
            "bedrock_usage": {
                "month_to_date": 12.75,
                "currency": "USD",
                "requests": 210,
                "metered_requests": 208,
                "input_tokens": 1_804_211,
                "output_tokens": 96_407,
                "cache_read_tokens": 600_000,
                "cache_write_tokens": 200_000,
            },
        }
        if STATE.bedrock_access_key_id and bedrock_status == "active":
            bedrock_account.update(
                {
                    "account_id": "123456789012",
                    "arn": "arn:aws:iam::123456789012:user/kern-bedrock",
                }
            )
        accounts.append(bedrock_account)
        return {"accounts": accounts}


def refresh_agent_accounts(body: Any) -> dict[str, Any]:
    if body is not None and not isinstance(body, dict):
        raise ApiError(HTTPStatus.BAD_REQUEST, "request body must be an object")
    runtime = body.get("agent_runtime") if isinstance(body, dict) else None
    if runtime is not None and runtime not in CONNECTION_RUNTIMES:
        raise ApiError(
            HTTPStatus.BAD_REQUEST,
            "agent_runtime must be one of " + ", ".join(CONNECTION_RUNTIMES),
        )
    with STATE.lock:
        STATE.usage_refreshes += 1
    return agent_accounts()


def oauth(runtime: str, method: str) -> dict[str, str]:
    now = STATE.now()
    expires = iso(datetime.now(timezone.utc) + timedelta(minutes=15))
    with STATE.lock:
        status = STATE.runtime_status(runtime)
        if status == "deactivated":
            provider = {
                "codex": "OpenAI", "codex-2": "OpenAI", "codex-3": "OpenAI",
                "claude_code": "Claude", "grok": "xAI", "grok-2": "xAI",
            }[runtime]
            raise ApiError(HTTPStatus.CONFLICT, f"{runtime_label(runtime)} OAuth login is unavailable while {provider} provider access is disabled")
        if status != "awaiting_login":
            raise ApiError(HTTPStatus.CONFLICT, f"{runtime_label(runtime)} OAuth login is only available while awaiting_login")
    if runtime in {"codex", "codex-2", "codex-3", "grok", "grok-2"}:
        if method not in {"GET", "POST"}:
            raise ApiError(HTTPStatus.NOT_FOUND, "route not found")
        with STATE.lock:
            oauth_record = {
                "codex": STATE.codex_oauth,
                "codex-2": STATE.codex_2_oauth,
                "codex-3": STATE.codex_3_oauth,
                "grok": STATE.grok_oauth,
                "grok-2": STATE.grok_2_oauth,
            }[runtime]
            if method == "GET" and not oauth_record:
                raise ApiError(
                    HTTPStatus.NOT_FOUND,
                    f"{runtime_label(runtime)} OAuth login has not been started",
                )
            if not oauth_record:
                # The real device flow completes out of band after the
                # operator enters the code in their browser. Keep the mock
                # awaiting_login through at least one 5-second dashboard poll,
                # then complete on the following status read. This makes the
                # device-code card a stable surface instead of a transient the
                # same poll can render and immediately wipe mid-assertion.
                oauth_record = {
                    "status": "awaiting_login",
                    "device_code": {
                        "codex": "MOCK-CODEX", "codex-2": "MOCK-CODEX-2",
                        "codex-3": "MOCK-CODEX-3",
                        "grok": "MOCK-GROK", "grok-2": "MOCK-GROK-2",
                    }[runtime],
                    "login_url": (
                        "https://auth.openai.com/activate"
                        if runtime in {"codex", "codex-2", "codex-3"}
                        else f"https://accounts.x.ai/oauth2/device?user_code=MOCK-GROK{'' if runtime == 'grok' else '-2'}"
                    ),
                    "expires_at": expires,
                    "_completes_at": time.time() + 6,
                }
                if runtime == "codex":
                    STATE.codex_oauth = oauth_record
                elif runtime == "codex-2":
                    STATE.codex_2_oauth = oauth_record
                elif runtime == "grok-2":
                    STATE.grok_2_oauth = oauth_record
                elif runtime == "codex-3":
                    STATE.codex_3_oauth = oauth_record
                else:
                    STATE.grok_oauth = oauth_record
            return {key: value for key, value in oauth_record.items() if not key.startswith("_")}
    if method not in {"GET", "POST"}:
        raise ApiError(HTTPStatus.NOT_FOUND, "route not found")
    with STATE.lock:
        if method == "GET" and not STATE.claude_oauth:
            raise ApiError(HTTPStatus.NOT_FOUND, "Claude OAuth login has not been started")
        if not STATE.claude_oauth:
            STATE.claude_oauth = {
                "status": "awaiting_code",
                "login_url": "https://claude.com/cai/oauth/authorize?client=kern-mock",
                "expires_at": expires,
            }
        return dict(STATE.claude_oauth)


def complete_claude_oauth(body: Any) -> dict[str, str]:
    if not isinstance(body, dict) or not isinstance(body.get("code"), str) or not body["code"].strip():
        raise ApiError(HTTPStatus.BAD_REQUEST, "code must be a non-empty string")
    with STATE.lock:
        if STATE.runtime_status("claude_code") != "awaiting_login":
            raise ApiError(HTTPStatus.CONFLICT, "Claude OAuth login is only available while awaiting_login")
        STATE.logged_in["claude_code"] = True
        STATE.claude_oauth = {}
        STATE.add_agent_event("agent_runtime.login_completed", None, {"agent_runtime": "claude_code"})
        STATE.add_agent_event("agent_runtime.active", None, {"agent_runtime": "claude_code"})
    return {"status": "accepted"}


def connect_bedrock_credentials(body: Any) -> dict[str, str]:
    if not isinstance(body, dict):
        raise ApiError(HTTPStatus.BAD_REQUEST, "request body must be an object")
    unexpected = sorted(set(body) - {"access_key_id", "secret_access_key", "region"})
    if unexpected:
        raise ApiError(HTTPStatus.BAD_REQUEST, "unexpected request fields: " + ", ".join(unexpected))
    access_key_id = body.get("access_key_id")
    secret_access_key = body.get("secret_access_key")
    region = body.get("region")
    if not isinstance(access_key_id, str) or not access_key_id.strip():
        raise ApiError(HTTPStatus.BAD_REQUEST, "access_key_id must be a non-empty string")
    if not isinstance(secret_access_key, str) or not secret_access_key.strip():
        raise ApiError(HTTPStatus.BAD_REQUEST, "secret_access_key must be a non-empty string")
    if not access_key_id.strip().startswith("AKIA"):
        raise ApiError(HTTPStatus.BAD_REQUEST, "access_key_id must be a long-term IAM access key id (AKIA...)")
    if region not in ("us-east-1", "us-east-2", "us-west-2"):
        raise ApiError(HTTPStatus.BAD_REQUEST, "region must be one of us-east-1, us-east-2, us-west-2")
    with STATE.lock:
        STATE.bedrock_access_key_id = access_key_id.strip()
        STATE.bedrock_region = region
        enabled = STATE.runtime_status("hermes") != "deactivated"
        if not enabled:
            return {"status": "accepted"}
        STATE.add_agent_event("agent_runtime.active", None, {"agent_runtime": "hermes"})
        return {"status": "accepted"}


def bedrock_credential_metadata() -> dict[str, Any]:
    with STATE.lock:
        if STATE.bedrock_access_key_id is None:
            return {"connected": False}
        return {
            "connected": True,
            "access_key_id": STATE.bedrock_access_key_id,
            "region": STATE.bedrock_region,
        }


def disconnect_bedrock_credentials() -> dict[str, str]:
    with STATE.lock:
        STATE.bedrock_access_key_id = None
        STATE.bedrock_region = None
        fail_running_turns_locked("hermes", "the AWS Bedrock connection was reset by the operator")
        STATE.add_agent_event("agent_runtime.linked_account_reset", None, {"agent_runtime": "hermes"})
    return {"status": "accepted"}


def reset_linked_account(body: Any) -> dict[str, str]:
    oauth_runtimes = ("codex", "codex-2", "codex-3", "claude_code", "grok", "grok-2")
    if not isinstance(body, dict) or body.get("agent_runtime") not in oauth_runtimes:
        raise ApiError(HTTPStatus.BAD_REQUEST, "agent_runtime must be one of " + ", ".join(oauth_runtimes))
    runtime = body["agent_runtime"]
    with STATE.lock:
        # The real reset fails running turns as part of clearing the anchor.
        fail_running_turns_locked(runtime, "the linked provider account was reset by the operator")
        STATE.logged_in[runtime] = False
        STATE.add_agent_event("agent_runtime.linked_account_reset", None, {"agent_runtime": runtime})
        if runtime == "codex":
            STATE.codex_oauth = {}
        elif runtime == "codex-2":
            STATE.codex_2_oauth = {}
        elif runtime == "codex-3":
            STATE.codex_3_oauth = {}
        elif runtime == "claude_code":
            STATE.claude_oauth = {}
        elif runtime == "grok-2":
            STATE.grok_2_oauth = {}
        else:
            STATE.grok_oauth = {}
        return {"status": "accepted"}


def runtime_label(runtime: str) -> str:
    return {
        "codex": "Codex", "codex-2": "Codex 2", "codex-3": "Codex 3", "claude_code": "Claude",
        "grok": "Grok", "grok-2": "Grok 2", "hermes": "Hermes",
    }[runtime]


def thread_route(
    method: str, thread_id: str, action: str | None, query: dict[str, list[str]], body: Any
) -> dict[str, Any]:
    if action is None and method == "GET":
        if query:
            raise ApiError(HTTPStatus.BAD_REQUEST, "thread detail does not accept query parameters")
        with STATE.lock:
            progress_running_turns_locked()
            thread = STATE.threads.get(thread_id)
            if thread is None:
                raise ApiError(HTTPStatus.NOT_FOUND, "thread not found")
            return {"thread": STATE.public_thread(thread)}
    if action == "messages" and method == "POST":
        return send_thread_message(thread_id, body)
    if action == "stop" and method == "POST":
        return stop_thread(thread_id)
    if action == "clear-memory" and method == "POST":
        return clear_thread_memory(thread_id)
    if action == "events" and method == "GET":
        return list_thread_events(thread_id, query)
    raise ApiError(HTTPStatus.NOT_FOUND, "thread route not found")


def send_thread_message(thread_id: str, body: Any) -> dict[str, Any]:
    """The one write path for agent work, mirroring the real admin API: start
    a turn on an idle thread (creating the thread on its first message) or
    steer the thread's running turn. There is no queue — a message that cannot
    run now is rejected and the caller decides."""
    if not isinstance(body, dict):
        raise ApiError(HTTPStatus.BAD_REQUEST, "request body must be a JSON object")
    message = body.get("message")
    if not isinstance(message, str) or not message:
        raise ApiError(HTTPStatus.BAD_REQUEST, "message must be a non-empty string")
    with STATE.lock:
        progress_running_turns_locked()
        thread = STATE.threads.get(thread_id)
        fields = ("agent_runtime", "model", "effort")
        supplied = [field for field in fields if field in body]
        switching_session = False
        stored: tuple[str, Any, Any] | None = None
        if supplied and len(supplied) != len(fields):
            raise ApiError(HTTPStatus.BAD_REQUEST, "agent_runtime, model, and effort must be provided together")
        if thread is not None:
            stored = (thread["agent_runtime"], thread["model"], thread["effort"])
            requested = (
                (str(body["agent_runtime"]), body["model"], body["effort"])
                if supplied
                else stored
            )
            agent_runtime, model, effort = requested
            if (
                agent_runtime not in RUNTIMES
                or session_config_error(agent_runtime, model, effort) is not None
            ):
                raise ApiError(HTTPStatus.BAD_REQUEST, "invalid session configuration")
            if thread.get("_running") and requested != stored:
                agent_runtime, model, effort = stored
            switching_session = requested != stored
        else:
            if not supplied:
                raise ApiError(
                    HTTPStatus.BAD_REQUEST,
                    "agent_runtime, model, and effort are required when starting a new thread",
                )
            agent_runtime = str(body["agent_runtime"])
            model = body["model"]
            effort = body["effort"]
            if (
                agent_runtime not in RUNTIMES
                or session_config_error(agent_runtime, model, effort) is not None
            ):
                raise ApiError(HTTPStatus.BAD_REQUEST, "invalid session configuration")
            assert isinstance(model, str) and isinstance(effort, str)
        label = RUNTIME_LABELS[agent_runtime]
        if thread is not None and thread.get("_running"):
            if agent_runtime == "hermes":
                raise ApiError(
                    HTTPStatus.CONFLICT,
                    "Hermes cannot accept another message while running; wait for it to finish",
                )
            STATE.add_agent_event("thread.message", thread_id, {"message": message, "source": "user"})
            thread["last_used_at"] = STATE.now()
            return {"status": "accepted", "thread": STATE.public_thread(thread)}
        status = STATE.runtime_status(agent_runtime)
        if status == "deactivated":
            raise ApiError(
                HTTPStatus.CONFLICT,
                f"{label} runtime is deactivated; enable its provider under Home > Agent runtimes",
            )
        if status != "active":
            raise ApiError(
                HTTPStatus.CONFLICT,
                f"{label} runtime is {status}; messages run only while it is active",
            )
        running = sum(
            1
            for candidate in STATE.threads.values()
            if candidate.get("_running") and candidate["agent_runtime"] == agent_runtime
        )
        if running >= TURN_LIMIT_PER_RUNTIME:
            raise ApiError(
                HTTPStatus.TOO_MANY_REQUESTS,
                f"{label} runtime is already running {TURN_LIMIT_PER_RUNTIME} concurrent threads; retry when one finishes",
            )
        if thread is None:
            thread = {
                "thread_id": thread_id,
                "agent_runtime": agent_runtime,
                "model": model,
                "effort": effort,
                "last_used_at": STATE.now(),
            }
            STATE.threads[thread_id] = thread
        elif switching_session:
            assert stored is not None
            previous_runtime, previous_model, previous_effort = stored
            thread["agent_runtime"] = agent_runtime
            thread["model"] = model
            thread["effort"] = effort
            title = (
                "Agent provider changed"
                if previous_runtime != agent_runtime
                else "Agent session changed"
            )
            STATE.add_agent_event(
                "thread.activity",
                thread_id,
                {
                    "activity": {
                        "provider": "kern",
                        "activity_id": "session-change",
                        "kind": "status",
                        "phase": "completed",
                        "title": title,
                        "status": "completed",
                        "detail": (
                            f"{RUNTIME_LABELS[previous_runtime]} · {previous_model} · {previous_effort}"
                            f" → {RUNTIME_LABELS[agent_runtime]} · {model} · {effort}"
                        ),
                    }
                },
            )
        thread["last_used_at"] = STATE.now()
        thread["_running"] = True
        thread["_started_monotonic"] = time.monotonic()
        thread["_progress_emitted"] = 0
        thread["_turn_number"] = STATE.next_turn_number
        thread["_input_message"] = message
        STATE.next_turn_number += 1
        STATE.add_agent_event("thread.message", thread_id, {"message": message, "source": "user"})
        return {"status": "accepted", "thread": STATE.public_thread(thread)}


def stop_thread(thread_id: str) -> dict[str, str]:
    with STATE.lock:
        progress_running_turns_locked()
        thread = STATE.threads.get(thread_id)
        if thread is None:
            raise ApiError(HTTPStatus.NOT_FOUND, "thread not found")
        if not thread.get("_running"):
            raise ApiError(HTTPStatus.CONFLICT, "the thread has no running work")
        finish_turn_locked(thread)
        STATE.add_agent_event("thread.stopped", thread_id, {})
        return {"status": "accepted"}


def clear_thread_memory(thread_id: str) -> dict[str, str]:
    """Mirror the real route: idle-only, and the marker is the only new event.

    The mock keeps no provider session, so the observable contract is the
    appended activity plus the retained history staying in place.
    """
    with STATE.lock:
        progress_running_turns_locked()
        thread = STATE.threads.get(thread_id)
        if thread is None:
            raise ApiError(HTTPStatus.NOT_FOUND, "thread not found")
        if thread.get("_running"):
            raise ApiError(
                HTTPStatus.CONFLICT,
                "working memory can be cleared only while the thread is idle",
            )
        STATE.add_agent_event(
            "thread.memory_cleared",
            thread_id,
            {
                "message": (
                    "Working memory cleared. The agent starts fresh from here. "
                    "Earlier messages are hidden and are no longer sent to it."
                )
            },
        )
        return {"status": "cleared"}


def list_threads(query: dict[str, list[str]]) -> dict[str, Any]:
    unsupported = sorted(set(query) - {"before", "limit", "prefix"})
    if unsupported:
        raise ApiError(HTTPStatus.BAD_REQUEST, f"unsupported thread list query parameter: {unsupported[0]}")
    limit = int((query.get("limit") or ["100"])[0])
    if not 1 <= limit <= 100:
        raise ApiError(HTTPStatus.BAD_REQUEST, "limit must be between 1 and 100")
    before = 0
    thread_prefix = (query.get("prefix") or [""])[0]
    if query.get("before"):
        cursor = query["before"][0]
        prefix = "thread-page:"
        if not cursor.startswith(prefix) or not cursor.removeprefix(prefix).isdigit():
            raise ApiError(HTTPStatus.BAD_REQUEST, "invalid thread list cursor")
        before = int(cursor.removeprefix(prefix))
    with STATE.lock:
        progress_running_turns_locked()
        threads = [
            STATE.public_thread(thread)
            for thread in STATE.threads.values()
            if thread["thread_id"].startswith(thread_prefix)
        ]
        ordered = sorted(
            threads,
            key=lambda item: (item["last_used_at"], item["agent_runtime"], item["thread_id"]),
            reverse=True,
        )
        response: dict[str, Any] = {"threads": ordered[before:before + limit]}
        next_offset = before + limit
        if next_offset < len(ordered):
            response["next_before"] = f"thread-page:{next_offset}"
        return response


def list_thread_events(thread_id: str, query: dict[str, list[str]]) -> dict[str, Any]:
    """A chronological thread-event page around a forward or backward cursor."""
    unsupported = sorted(
        set(query) - {"since", "before", "limit", "message_bytes", "event_type"}
    )
    if unsupported:
        raise ApiError(HTTPStatus.BAD_REQUEST, f"unsupported thread event query parameter: {unsupported[0]}")
    since = int(query["since"][0]) if query.get("since") else None
    before = int(query["before"][0]) if query.get("before") else None
    if since is not None and before is not None:
        raise ApiError(HTTPStatus.BAD_REQUEST, "since and before cannot be combined")
    limit = int((query.get("limit") or ["100"])[0])
    event_types = set(query.get("event_type") or [])
    with STATE.lock:
        progress_running_turns_locked()
        events = [
            event
            for event in STATE.agent_events
            if (
                event["thread_id"] == thread_id
                and (not event_types or event["event_type"] in event_types)
                and (since is None or event["seq"] > since)
                and (before is None or event["seq"] < before)
            )
        ]
        if since is not None:
            return {"events": events[:limit]}
        return {"events": events[-limit:]}


def event_page_query(
    query: dict[str, list[str]], allowed: set[str], label: str
) -> tuple[int | None, int]:
    unsupported = sorted(set(query) - allowed)
    if unsupported:
        raise ApiError(HTTPStatus.BAD_REQUEST, f"unsupported {label} query parameter: {unsupported[0]}")
    before_value = query.get("before")
    before = int(before_value[0]) if before_value else None
    try:
        limit = int((query.get("limit") or ["100"])[0])
    except ValueError as exc:
        raise ApiError(HTTPStatus.BAD_REQUEST, "limit must be an integer") from exc
    if limit < 1:
        raise ApiError(HTTPStatus.BAD_REQUEST, "limit must be positive")
    if limit > 100:
        raise ApiError(HTTPStatus.BAD_REQUEST, "limit must be at most 100")
    return before, limit


def agent_events_before(before: int | None, limit: int) -> list[dict[str, Any]]:
    with STATE.lock:
        progress_running_turns_locked()
        events = list(reversed(STATE.agent_events))
        if before is not None:
            events = [event for event in events if event["seq"] < before]
        return events[:limit]


def network_events_before(before: int | None, decision: str, limit: int) -> list[dict[str, Any]]:
    with STATE.lock:
        progress_running_turns_locked()
        events = list(reversed(STATE.network_events))
        if before is not None:
            events = [event for event in events if event["seq"] < before]
        if decision in {"allowed", "denied"}:
            events = [event for event in events if event["decision"] == decision]
        return events[:limit]


def tool_events_before(before: int | None, limit: int) -> list[dict[str, Any]]:
    with STATE.lock:
        events = list(reversed(STATE.tool_events))
        if before is not None:
            events = [event for event in events if event["seq"] < before]
        return [
            {key: value for key, value in event.items() if key != "arguments"}
            | {"has_arguments": isinstance(event.get("arguments"), dict)}
            for event in events[:limit]
        ]


def host_diagnostics_before(
    before: int | None,
    limit: int,
    service: str | None,
    severity: str | None,
    component: str | None,
) -> list[dict[str, Any]]:
    with STATE.lock:
        errors = list(reversed(STATE.host_diagnostics))
        if before is not None:
            errors = [error for error in errors if error["seq"] < before]
        if service is not None:
            errors = [error for error in errors if error["service"] == service]
        if severity is not None:
            errors = [error for error in errors if error["severity"] == severity]
        if component is not None:
            errors = [error for error in errors if error["component"] == component]
        return [
            {
                key: value
                for key, value in error.items()
                if key not in {"traceback", "context", "fingerprint"}
            }
            for error in errors[:limit]
        ]


def agent_processes() -> dict[str, Any]:
    with STATE.lock:
        progress_running_turns_locked()
        processes: list[dict[str, Any]] = []

        def add_process(
            pid: int,
            name: str,
            cmdline: str,
            rss_mib: int,
            elapsed_seconds: int,
            state: str = "S",
        ) -> None:
            processes.append(
                {
                    "pid": pid,
                    "state": state,
                    "name": name,
                    "cmdline": cmdline,
                    "rss_bytes": rss_mib * 1024 * 1024,
                    "elapsed_seconds": elapsed_seconds,
                }
            )

        if STATE.codex_oauth and not STATE.logged_in.get("codex"):
            add_process(4300, "codex", "codex login --device-code", 64, 22)
        if STATE.claude_oauth:
            add_process(4400, "claude", "claude auth login --claudeai", 71, 18)
        if STATE.grok_oauth and not STATE.logged_in.get("grok"):
            add_process(4450, "grok", "grok --disable-web-search agent --always-approve --no-leader stdio", 76, 20)
        if STATE.logged_in.get("codex"):
            add_process(4310, "codex", "codex app-server --listen stdio://", 88, 184)
        if STATE.logged_in.get("claude_code"):
            add_process(4410, "claude", "claude -p /usage --output-format json", 96, 9)
        if STATE.logged_in.get("grok"):
            add_process(4460, "grok", "grok --disable-web-search agent --always-approve --no-leader stdio", 82, 11)

        running = [thread for thread in STATE.threads.values() if thread.get("_running")]
        for index, thread in enumerate(running, start=1):
            runtime = thread["agent_runtime"]
            base_pid = 4500 + (index * 10)
            if runtime == "codex":
                add_process(base_pid, "codex", "codex exec --json", 142, 31)
                add_process(
                    base_pid + 1,
                    "python3",
                    "python3 -m pytest tests/test_admin_api.py -q",
                    118,
                    24,
                    state="R",
                )
                add_process(base_pid + 2, "rg", "rg -n TODO host tests", 11, 4)
            else:
                add_process(base_pid, "claude", "claude --print --output-format stream-json", 176, 28)
                add_process(base_pid + 1, "bash", "bash -lc npm test -- --runInBand", 9, 20)
        return {"processes": processes, "truncated": False}


def list_agent_files(path: str) -> dict[str, Any]:
    files = {
        "/": [
            {"name": ".claude", "path": "/.claude", "type": "directory", "modified_at": ago(180)},
            {"name": ".codex", "path": "/.codex", "type": "directory", "modified_at": ago(180)},
            {"name": ".gitconfig", "path": "/.gitconfig", "type": "file", "size_bytes": 143, "modified_at": ago(2880)},
            {"name": "AGENTS.md", "path": "/AGENTS.md", "type": "file", "size_bytes": 851, "modified_at": ago(2880)},
            {"name": "CLAUDE.md", "path": "/CLAUDE.md", "type": "file", "size_bytes": 851, "modified_at": ago(2880)},
            {"name": "user-files", "path": "/user-files", "type": "directory", "modified_at": ago(84)},
            {"name": "workspace", "path": "/workspace", "type": "directory", "modified_at": ago(84)},
        ],
        "/user-files": [
            {"name": "20260722T120000.000000Z_reference image.png", "path": "/user-files/20260722T120000.000000Z_reference image.png", "type": "file", "size_bytes": 68, "modified_at": ago(84)},
        ],
        "/.claude": [
            {"name": "settings.json", "path": "/.claude/settings.json", "type": "file", "size_bytes": 117, "modified_at": ago(180)},
        ],
        "/.codex": [
            {"name": "auth.json", "path": "/.codex/auth.json", "type": "file", "size_bytes": 18, "modified_at": ago(180)},
            {"name": "config.toml", "path": "/.codex/config.toml", "type": "file", "size_bytes": 187, "modified_at": ago(180)},
        ],
        "/workspace": [
            {"name": "acme-web", "path": "/workspace/acme-web", "type": "directory", "modified_at": ago(84)},
            {
                "name": 'bad" onclick="window.__xss=1" x=".txt',
                "path": '/workspace/bad" onclick="window.__xss=1" x=".txt',
                "type": "file",
                "size_bytes": 24,
                "modified_at": ago(300),
            },
            {
                "name": '<img src=x onerror="window.__fileNameXss=1">.txt',
                "path": '/workspace/<img src=x onerror="window.__fileNameXss=1">.txt',
                "type": 'file"><img src=x onerror="window.__fileTypeXss=1">',
                "size_bytes": 72,
                "modified_at": ago(300),
            },
            {"name": "notes.txt", "path": "/workspace/notes.txt", "type": "file", "size_bytes": 512, "modified_at": ago(84)},
            {"name": "screenshot.png", "path": "/workspace/screenshot.png", "type": "file", "size_bytes": 68, "modified_at": ago(84)},
        ],
        "/workspace/acme-web": [
            {"name": ".git", "path": "/workspace/acme-web/.git", "type": "directory", "modified_at": ago(84)},
            {"name": "README.md", "path": "/workspace/acme-web/README.md", "type": "file", "size_bytes": 208, "modified_at": ago(2880)},
            {"name": "package.json", "path": "/workspace/acme-web/package.json", "type": "file", "size_bytes": 389, "modified_at": ago(96)},
            {"name": "src", "path": "/workspace/acme-web/src", "type": "directory", "modified_at": ago(84)},
        ],
        "/workspace/acme-web/.git": [
            {"name": "HEAD", "path": "/workspace/acme-web/.git/HEAD", "type": "file", "size_bytes": 30, "modified_at": ago(84)},
        ],
        "/workspace/acme-web/src": [
            {"name": "app.css", "path": "/workspace/acme-web/src/app.css", "type": "file", "size_bytes": 301, "modified_at": ago(84)},
            {"name": "index.ts", "path": "/workspace/acme-web/src/index.ts", "type": "file", "size_bytes": 264, "modified_at": ago(96)},
        ],
    }
    if path not in files:
        raise ApiError(HTTPStatus.NOT_FOUND, "path not found")
    return {"path": path, "entries": files[path], "truncated": False}


def read_agent_file(path: str) -> dict[str, Any]:
    contents = {
        "/.gitconfig": "[user]\n\tname = Kern Agent\n\temail = agent@kern.invalid\n[init]\n\tdefaultBranch = main\n",
        "/AGENTS.md": (
            "# Kern Agent Host\n\n"
            "You are running as `kern-agent` on a Kern host.\n\n"
            "You are runnign with full permissions. Do not prompt the operator for local approvals.\n\n"
            "Network access is controlled by Kern, not by the local agent sandbox. "
            "Agent traffic goes through the Kern network policy proxy. If a "
            "request is blocked, call the recent_network_denials tool for the denial "
            "code and guidance, and ask the operator for the named integration or "
            "domain rule.\n\n"
            "When GitHub access is configured, Kern injects credentials through "
            "the proxy. Use normal `git` and REST-backed `gh api` commands from this host.\n\n"
            "GitHub GraphQL requests are denied by policy because repository scope cannot be "
            "verified safely from GraphQL bodies. If a `gh` command fails because it uses "
            "GraphQL, switch to an equivalent REST endpoint with `gh api`, or use `git` "
            "for clone, fetch, and push operations.\n"
        ),
        "/CLAUDE.md": (
            "# Kern Agent Host\n\n"
            "You are running as `kern-agent` on a Kern host.\n\n"
            "You are runnign with full permissions. Do not prompt the operator for local approvals.\n\n"
            "Network access is controlled by Kern, not by the local agent sandbox. "
            "Agent traffic goes through the Kern network policy proxy. If a "
            "request is blocked, call the recent_network_denials tool for the denial "
            "code and guidance, and ask the operator for the named integration or "
            "domain rule.\n\n"
            "When GitHub access is configured, Kern injects credentials through "
            "the proxy. Use normal `git` and REST-backed `gh api` commands from this host.\n\n"
            "GitHub GraphQL requests are denied by policy because repository scope cannot be "
            "verified safely from GraphQL bodies. If a `gh` command fails because it uses "
            "GraphQL, switch to an equivalent REST endpoint with `gh api`, or use `git` "
            "for clone, fetch, and push operations.\n"
        ),
        "/.claude/settings.json": '{\n  "permissions": {\n    "defaultMode": "bypassPermissions"\n  },\n  "skipDangerousModePermissionPrompt": true\n}\n',
        "/.codex/auth.json": '{"mock": "redacted"}\n',
        "/.codex/config.toml": (
            '# Managed by Kern bootstrap; rewritten on every deploy.\n'
            'approval_policy = "never"\n'
            'sandbox_mode = "danger-full-access"\n\n'
            '[projects."/mnt/kern-agent/agent-home"]\n'
            'trust_level = "trusted"\n'
        ),
        '/workspace/bad" onclick="window.__xss=1" x=".txt': "quote-bearing mock file\n",
        '/workspace/<img src=x onerror="window.__fileNameXss=1">.txt': (
            '<script>window.__fileContentXss=1</script>'
            '<img src=x onerror="window.__fileContentImageXss=1">'
            "Mock unsafe-looking file contents\n"
        ),
        "/workspace/notes.txt": (
            "Mobile audit fixes, in priority order:\n"
            "1. Wrap pricing table in an overflow-x container\n"
            "2. Collapse nav below 768px\n"
            "3. Set width/height on hero images (CLS)\n"
            "4. Bump tap targets to 44px\n"
            "5. Unfix footer on small screens\n"
            "6. Clamp hero heading with fluid type\n"
        ),
        "/workspace/acme-web/README.md": (
            "# acme-web\n\nMarketing site for Acme. `npm install && npm run dev`, then open\n"
            "http://localhost:5173. Deploys to staging from the main branch.\n"
        ),
        "/workspace/acme-web/package.json": (
            '{\n  "name": "acme-web",\n  "private": true,\n  "version": "1.4.2",\n'
            '  "scripts": {\n    "dev": "vite",\n    "build": "vite build",\n    "lint": "eslint src"\n  },\n'
            '  "dependencies": {\n    "postcss": "^8.4.38",\n    "vite": "^5.2.0"\n  }\n}\n'
        ),
        "/workspace/acme-web/.git/HEAD": "ref: refs/heads/mobile-fixes\n",
        "/workspace/acme-web/src/index.ts": (
            'const nav = document.querySelector(".nav");\n'
            'document.querySelector(".nav-toggle")?.addEventListener("click", () => {\n'
            '  nav?.classList.toggle("open");\n'
            "});\n"
        ),
        "/workspace/acme-web/src/app.css": (
            ":root { --brand: #4f46e5; }\n\n"
            ".pricing { overflow-x: auto; }\n\n"
            "@media (max-width: 768px) {\n  .nav { display: none; }\n  .nav.open { display: flex; }\n}\n"
        ),
    }
    if path not in contents:
        raise ApiError(HTTPStatus.NOT_FOUND, "path not found")
    content = contents[path]
    return {
        "path": path,
        "size_bytes": len(content.encode()),
        "truncated": False,
        "encoding": "utf-8-replacement",
        "content": content,
    }


def github_credential_route(method: str, body: Any, scope: str = "") -> dict[str, Any]:
    # Like the real admin API, deliberately not gated on the GitHub
    # integration being enabled: credentials can be staged first.
    with STATE.lock:
        credential = STATE.github_overrides.get(scope) if scope else STATE.github_credential
        if method == "PUT":
            if not isinstance(body, dict):
                raise ApiError(HTTPStatus.BAD_REQUEST, "GitHub credential request must be an object")
            mode = body.get("mode")
            if mode == "pat":
                token = body.get("token")
                if not isinstance(token, str) or not token.strip() or any(character.isspace() for character in token):
                    raise ApiError(HTTPStatus.BAD_REQUEST, "token must be a non-empty token string without whitespace")
                credential = {"mode": "pat", "updated_at": STATE.now(), "validation": {"status": "not_checked"}}
            elif mode == "app":
                for field_name in ("app_id", "installation_id", "private_key_pem"):
                    if not isinstance(body.get(field_name), str) or not body[field_name].strip():
                        raise ApiError(HTTPStatus.BAD_REQUEST, f"{field_name} is required for app mode")
                credential = {
                    "mode": "app",
                    "app_id": body["app_id"].strip(),
                    "installation_id": body["installation_id"].strip(),
                    "app_token_expires_at": "2999-01-01T00:00:00Z",
                    "updated_at": STATE.now(),
                    "validation": {"status": "ok"},
                }
            else:
                raise ApiError(HTTPStatus.BAD_REQUEST, "mode must be 'pat' or 'app'")
        elif method == "DELETE":
            credential = None
        elif method != "GET":
            raise ApiError(HTTPStatus.NOT_FOUND, "route not found")
        if not scope:
            STATE.github_credential = credential
        elif credential is None:
            STATE.github_overrides.pop(scope, None)
        else:
            STATE.github_overrides[scope] = credential
        response = {"configured": False} if STATE.github_credential is None else {"configured": True, **STATE.github_credential}
        response["repository_credentials"] = {key: {"configured": True, **value} for key, value in STATE.github_overrides.items()}
        audits = github_repo_audits_locked()
        if audits:
            response["repository_audits"] = audits
        return response


def github_repo_audits_locked() -> list[dict[str, Any]]:
    """Canned per-repository audit results, mirroring the real API's shape:
    present once a credential is stored and the policy lists repositories.
    Each repository cycles through a different outcome so the UI's renderings
    (critical warnings, plain warnings, a clean audit, failed fetches, and
    incomplete audits) are all visible with a few repositories configured."""
    integrations = STATE.policy.get("network_integrations", {})
    github = integrations.get("github") if isinstance(integrations, dict) else None
    repositories = (github or {}).get("write_repositories") or []
    if STATE.github_credential is None:
        return [
            {
                "owner": repository.get("owner"),
                "repo": repository.get("repo"),
                "warnings": [
                    {
                        "code": "repository_audit_incomplete",
                        "severity": "warning",
                        "message": "Repository audit could not verify this write target: no credential token "
                        "to audit with. Kern does not have enough information to check repository "
                        "visibility, GitHub Pages, default branch protection, or workflows.",
                    }
                ],
            }
            for repository in repositories
        ]
    outcomes: list[dict[str, Any]] = [
        {
            "warnings": [
                {
                    "code": "public_repository",
                    "severity": "critical",
                    "message": "Repository is public and a write target: everything the agent "
                    "pushes here is world-visible, and a public write repository is an "
                    "exfiltration sink. Make write repositories private.",
                },
                {
                    "code": "workflows_execute_pushes",
                    "severity": "warning",
                    "message": "The repository has GitHub Actions workflows: a push runs the "
                    "workflow as it exists on the pushed branch. Run workflows for untrusted "
                    "code in a no-internet container.",
                },
            ]
        },
        {
            "warnings": [
                {
                    "code": "secrets_exposed_to_pr_workflows",
                    "severity": "warning",
                    "message": "Workflows use pull_request_target, which runs with the base "
                    "repository's permissions and secrets against PR-influenced context. Review "
                    "the workflow to ensure it does not run untrusted pull request code.",
                },
                {
                    "code": "unprotected_default_branch",
                    "severity": "warning",
                    "message": "The token can push and the default branch is unprotected: add a "
                    "GitHub ruleset or branch protection so the agent only opens PRs.",
                },
            ]
        },
        {"warnings": []},
        {
            "error": "audit failed: GET /repos returned 403 (token cannot see this repository)",
            "warnings": [
                {
                    "code": "repository_audit_incomplete",
                    "severity": "warning",
                    "message": "Repository audit could not verify this write target: GET /repos returned "
                    "403 (token cannot see this repository). Kern does not have enough information "
                    "to check repository visibility, GitHub Pages, default branch protection, or workflows.",
                }
            ],
        },
        {
            "warnings": [
                {
                    "code": "repository_audit_incomplete",
                    "severity": "warning",
                    "message": "Repository audit could not verify this write target: repository audit has "
                    "not run yet. Kern does not have enough information to check repository "
                    "visibility, GitHub Pages, default branch protection, or workflows.",
                }
            ]
        },
        {
            "warnings": [
                {
                    "code": "pages_visibility_unknown",
                    "severity": "warning",
                    "message": "GitHub Pages visibility could not be verified for this private repository: "
                    "GitHub did not conclusively report that Pages is disabled, and denied or hid the "
                    "Pages settings, so the audit cannot prove whether pushes to a Pages source would "
                    "publish agent-written content to the internet.",
                }
            ]
        },
    ]
    audits: list[dict[str, Any]] = []
    for index, repository in enumerate(repositories):
        audits.append(
            {
                "owner": repository.get("owner"),
                "repo": repository.get("repo"),
                "audited_at": STATE.now(),
                **outcomes[index % len(outcomes)],
            }
        )
    return audits


def replace_policy(body: Any) -> dict[str, Any]:
    if not isinstance(body, dict):
        raise ApiError(HTTPStatus.BAD_REQUEST, "network policy must be an object")
    try:
        parsed = parse_network_controls(body).to_json()
    except ConfigError as exc:
        raise ApiError(HTTPStatus.BAD_REQUEST, str(exc)) from exc
    with STATE.lock:
        previous_statuses = {
            runtime: STATE.runtime_status(runtime) for runtime in CONNECTION_RUNTIMES
        }
        previous_github = github_integration_locked()
        previously_required = previous_github.get("require_dot_github_approval") is True
        previous_repositories = previous_github.get("write_repositories") or []
        STATE.policy = parsed
        STATE.codex_oauth = {}
        STATE.codex_2_oauth = {}
        STATE.codex_3_oauth = {}
        STATE.claude_oauth = {}
        STATE.grok_oauth = {}
        STATE.grok_2_oauth = {}
        for runtime in CONNECTION_RUNTIMES:
            status = STATE.runtime_status(runtime)
            previous = previous_statuses[runtime]
            if status == "deactivated" and previous != "deactivated":
                STATE.add_agent_event("agent_runtime.deactivated", None, {"agent_runtime": runtime})
                fail_running_turns_locked(runtime, "agent runtime deactivated because its managed network provider is disabled")
            elif previous == "deactivated" and status != "deactivated":
                STATE.add_agent_event("agent_runtime.awaiting_login", None, {"agent_runtime": runtime})
        if not previously_required or not previous_repositories:
            maybe_hold_github_push_locked()
        return {"network_controls": STATE.policy}


def github_integration_locked() -> dict[str, Any]:
    managed = STATE.policy.get("network_integrations")
    github = managed.get("github") if isinstance(managed, dict) else None
    return github if isinstance(github, dict) else {}


def maybe_hold_github_push_locked() -> None:
    """Simulate the .github approval gate catching a push the moment the gate
    turns on: like the seeded turns, this gives the UI a realistic held push to
    decide on without a real agent pushing."""
    github = github_integration_locked()
    if github.get("require_dot_github_approval") is not True:
        return
    repositories = github.get("write_repositories") or []
    if not repositories or any(push["status"] == "pending" for push in STATE.github_pending_pushes):
        return
    repository = repositories[0]
    STATE.github_pending_pushes.append({
        "id": f"{len(STATE.github_pending_pushes) + 1:04x}",
        "owner": repository.get("owner"),
        "repo": repository.get("repo"),
        "status": "pending",
        "requested_at": int(time.time()) - 40,
        "ref_updates": [{
            "ref": "refs/heads/agent/harden-ci",
            "old_oid": "9c1f7e2ab3d44a5f8e6b7c8d9e0f1a2b3c4d5e6f",
            "new_oid": "4b825dc642cb6eb9a060e54bf8d69288fbee4904",
        }],
        "changed_paths": [".github/workflows/deploy.yml", ".github/CODEOWNERS"],
    })


def decide_github_pending_push(push_id: str, decision: str) -> dict[str, Any]:
    with STATE.lock:
        push = next((row for row in STATE.github_pending_pushes if row["id"] == push_id), None)
        if push is None:
            raise ApiError(HTTPStatus.NOT_FOUND, f"unknown pending push: {push_id}")
        if push["status"] != "pending":
            raise ApiError(HTTPStatus.CONFLICT, f"push-{push_id} is already {push['status']}")
        push["resolved_at"] = int(time.time())
        if decision == "approve":
            push["status"] = "approved"
            STATE.add_network_event(
                "POST", "github.com", f"/{push['owner']}/{push['repo']}.git/git-receive-pack", "allowed"
            )
        else:
            push["status"] = "rejected"
        return {"pending_push": dict(push)}


def complete_due_device_logins_locked() -> None:
    """Complete pending device logins once their mock approval window passes."""
    for runtime, attribute in (
        ("codex", "codex_oauth"), ("codex-2", "codex_2_oauth"),
        ("codex-3", "codex_3_oauth"),
        ("grok", "grok_oauth"), ("grok-2", "grok_2_oauth"),
    ):
        record = getattr(STATE, attribute)
        if (
            not record
            or STATE.logged_in.get(runtime)
            or record.get("_completes_at", 0) > time.time()
        ):
            continue
        STATE.logged_in[runtime] = True
        setattr(STATE, attribute, {})
        STATE.add_agent_event("agent_runtime.login_completed", None, {"agent_runtime": runtime})
        STATE.add_agent_event("agent_runtime.active", None, {"agent_runtime": runtime})


def fail_running_turns_locked(runtime: str, error_message: str) -> None:
    for thread in STATE.threads.values():
        if thread["agent_runtime"] == runtime and thread.get("_running"):
            finish_turn_locked(thread)
            STATE.add_agent_event("thread.error", thread["thread_id"], {"error_message": error_message})


def finish_turn_locked(thread: dict[str, Any]) -> None:
    """Clear a thread's live-turn state; the caller appends the terminal event."""
    thread["last_used_at"] = STATE.now()
    for key in ("_running", "_started_monotonic", "_progress_emitted", "_turn_number", "_input_message"):
        thread.pop(key, None)


def turn_duration_seconds(turn_number: int) -> float:
    return 8.0 + (turn_number * 3) % 7


def progress_running_turns_locked() -> None:
    """Advance running turns based on elapsed wall time.

    Emits the scripted progress messages (plus matching provider network
    events) as their milestones pass, then completes the turn with an output
    that echoes the request. Seeded open turns carry no timer and never
    progress on their own.
    """
    for thread in STATE.threads.values():
        if not thread.get("_running") or "_started_monotonic" not in thread:
            continue
        duration = turn_duration_seconds(thread["_turn_number"])
        fraction = (time.monotonic() - thread["_started_monotonic"]) / duration
        emitted = thread["_progress_emitted"]
        for milestone, message in PROGRESS_SCRIPT[emitted:]:
            if fraction < milestone:
                break
            STATE.add_agent_event("thread.message", thread["thread_id"], {"message": message, "source": "agent"})
            host, api_path = PROVIDER_TRAFFIC[thread["agent_runtime"]]
            STATE.add_network_event("POST", host, api_path, "allowed")
            thread["_progress_emitted"] += 1
        if fraction >= 1.0:
            summary = thread["_input_message"].strip().splitlines()[0][:80].rstrip(".")
            STATE.add_agent_event(
                "thread.message",
                thread["thread_id"],
                {
                    "message": f"Done: {summary}.\nChecks passed; see the thread events for the step-by-step log.",
                    "source": "agent",
                },
            )
            finish_turn_locked(thread)


def one(query: dict[str, list[str]], key: str) -> str | None:
    values = query.get(key)
    if not values:
        return None
    return values[0]


def _mock_b64(value: bytes) -> str:
    return base64.urlsafe_b64encode(value).rstrip(b"=").decode()


def parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, required=True, help="Local port to bind, for example 3100.")
    parser.add_argument(
        "--demo",
        action="store_true",
        help="Start pre-configured for interactive exploration, including active agent providers with "
        "representative usage; the UI smoke needs the default empty state.",
    )
    parser.add_argument(
        "--workspace-smoke",
        action="store_true",
        help="Activate the mock agent runtimes normally connected by the core UI smoke.",
    )
    parser.add_argument(
        "--public-https",
        action="store_true",
        help=(
            "Preview the public HTTPS passkey UI on http://localhost. "
            "Use localhost rather than 127.0.0.1 so WebAuthn can bind its RP ID."
        ),
    )
    return parser.parse_args(argv)


def seed_demo_state() -> None:
    """A configured host for interactive exploration.

    All four managed provider connections start active so their representative quota,
    token, and cost values are visible immediately in the runtime toolbar.
    """
    STATE.policy = {
        "network_integrations": {
            "openai": {"enabled": True},
            "claude": {"enabled": True},
            "xai": {"enabled": True},
            "github": {
                "enabled": True,
                "write_repositories": [
                    {"owner": "infiloop2", "repo": "kern"},
                    {"owner": "infiloop2", "repo": "infibot"},
                    {"owner": "infiloop2", "repo": "dotfiles"},
                    {"owner": "acme", "repo": "private-infra"},
                    {"owner": "acme", "repo": "docs-site"},
                    {"owner": "acme", "repo": "pages-source"},
                ],
            },
            "bedrock": {"enabled": True},
            "custom": {
                "domains": {
                    "api.example.com": {"allow_http_methods": ["GET", "HEAD"], "path_guards": ["^/v1(?:/.*)?$"]},
                    "*.assets.example.com": {"allow_http_methods": ["GET"]},
                },
            },
        },
    }
    STATE.logged_in.update({
        "codex": True, "codex-2": True, "codex-3": True, "claude_code": True,
        "grok": True, "grok-2": True,
    })
    STATE.github_credential = {
        "mode": "app",
        "app_id": "12345",
        "installation_id": "67890",
        "app_token_expires_at": "2026-07-06T23:59:00Z",
        "updated_at": STATE.now(),
        "validation": {"status": "ok", "checked_at": STATE.now()},
    }
    STATE.bedrock_access_key_id = "AKIAMOCKOPERATOR0001"
    STATE.bedrock_region = "us-east-1"


def seed_workspace_smoke_state() -> None:
    """Let the Workspace smoke run without relying on the core UI journey."""
    STATE.policy["network_integrations"].update({
        "openai": {"enabled": True},
        "claude": {"enabled": True},
        "xai": {"enabled": True},
    })
    STATE.logged_in.update({
        "codex": True, "codex-2": True, "codex-3": True,
        "claude_code": True, "grok": True, "grok-2": True,
    })


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    # App smoke modules are loaded lazily on their first API request. Demo
    # mode renders representative product data without surfacing the
    # intentionally hostile probes used by the automated security smoke.
    workspace_mocks.set_demo_mode(args.demo)
    seed_state()
    if args.demo:
        seed_demo_state()
    if args.workspace_smoke:
        seed_workspace_smoke_state()
    STATE.public_https_preview = args.public_https
    server = ThreadingHTTPServer((args.host, args.port), Handler)
    actual_host, actual_port = server.server_address
    print(f"Kern mock admin UI: http://{actual_host}:{actual_port}/")
    print(f"Admin password: {PASSWORD}")
    if args.public_https:
        print(
            f"Public HTTPS passkey preview: http://localhost:{actual_port}/ "
            "(localhost WebAuthn secure-context exception)"
        )
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        return 130
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
