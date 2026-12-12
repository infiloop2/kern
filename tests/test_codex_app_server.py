from __future__ import annotations

import io
import json
from pathlib import Path
import re
import subprocess
import sys
import threading
import tempfile
import time
from typing import Any
import unittest
from unittest.mock import MagicMock, patch

from host.constants import WORKSPACE_ADMIN_API_TIMEOUT_SECONDS
from host.runtime.admin_api import workspace_proxy
from host.runtime.agent_runtime import codex_app_server as codex_app_server_module
from host.runtime.agent_runtime import thread_scope
from host.runtime.agent_runtime.codex_app_server import (
    CodexAppServer,
    CodexAppServerError,
    CodexTurnFinishing,
    read_codex_account_id,
    run_turn,
)


# A scripted stand-in for the Codex app-server speaking the stdio JSON-RPC
# protocol. It interleaves notifications with responses: the first message
# delta is emitted BEFORE the turn/start response, which regression-tests that
# call() keeps notifications instead of dropping them.
FAKE_APP_SERVER = r"""
import json, sys

def send(obj):
    sys.stdout.write(json.dumps(obj) + "\n")
    sys.stdout.flush()

for line in sys.stdin:
    msg = json.loads(line)
    method = msg.get("method")
    if method == "initialize":
        send({"id": msg["id"], "result": {}})
    elif method == "thread/start":
        assert msg["params"]["model"] == "gpt-6.2-sol"
        assert "effort" not in msg["params"]
        send({"id": msg["id"], "result": {"thread": {"id": "thread_1"}}})
    elif method == "thread/resume":
        assert msg["params"]["threadId"] == "thread_existing"
        assert msg["params"]["excludeTurns"] is True
        assert msg["params"]["model"] == "gpt-6.2-sol"
        assert msg["params"]["developerInstructions"].startswith(
            "You are running inside Kern."
        )
        assert "effort" not in msg["params"]
        send({"id": msg["id"], "result": {"thread": {"id": "thread_existing", "turns": []}}})
    elif method == "turn/start":
        assert msg["params"]["model"] == "gpt-6.2-sol"
        assert msg["params"]["effort"] == "ultra"
        assert "serviceTier" not in msg["params"]
        send({"method": "item/agentMessage/delta", "params": {"delta": "Hel"}})
        send({"id": msg["id"], "result": {"turn": {"id": "turn_1"}}})
        send({"method": "item/agentMessage/delta", "params": {"delta": "lo"}})
        send({"method": "item/completed", "params": {"item": {"type": "agentMessage", "text": "Hello"}}})
        send({"method": "item/completed", "params": {"item": {"type": "agentMessage", "text": "Final answer"}}})
        send({"method": "turn/completed", "params": {"turn": {"status": "completed"}}})
"""


# A turn whose final answer streams only as deltas and ends with turn/completed,
# with no terminating item/completed — run_turn must still return the deltas
# rather than the "Task completed." placeholder.
FAKE_DELTA_ONLY_SERVER = r"""
import json, sys

def send(obj):
    sys.stdout.write(json.dumps(obj) + "\n")
    sys.stdout.flush()

for line in sys.stdin:
    msg = json.loads(line)
    method = msg.get("method")
    if method == "initialize":
        send({"id": msg["id"], "result": {}})
    elif method == "thread/start":
        send({"id": msg["id"], "result": {"thread": {"id": "thread_1"}}})
    elif method == "turn/start":
        send({"id": msg["id"], "result": {"turn": {"id": "turn_1"}}})
        send({"method": "item/agentMessage/delta", "params": {"delta": "partial "}})
        send({"method": "item/agentMessage/delta", "params": {"delta": "answer"}})
        send({"method": "turn/completed", "params": {"turn": {"status": "completed"}}})
"""


FAKE_MESSAGELESS_SERVER = r"""
import json, sys

def send(obj):
    sys.stdout.write(json.dumps(obj) + "\n")
    sys.stdout.flush()

for line in sys.stdin:
    msg = json.loads(line)
    method = msg.get("method")
    if method == "initialize":
        send({"id": msg["id"], "result": {}})
    elif method == "thread/start":
        send({"id": msg["id"], "result": {"thread": {"id": "thread_1"}}})
    elif method == "turn/start":
        send({"id": msg["id"], "result": {"turn": {"id": "turn_1"}}})
        send({"method": "item/completed", "params": {"item": {
            "type": "agentMessage", "text": "I'll run the tests."
        }}})
        send({"method": "item/started", "params": {"item": {
            "id": "command_1", "type": "commandExecution", "command": "pytest"
        }}})
        send({"method": "item/completed", "params": {"item": {
            "id": "command_1", "type": "commandExecution", "command": "pytest",
            "aggregatedOutput": "1 passed", "exitCode": 0
        }}})
        send({"method": "turn/completed", "params": {"turn": {"status": "completed"}}})
"""


FAKE_TEXTLESS_FINAL_SERVER = r"""
import json, sys

def send(obj):
    sys.stdout.write(json.dumps(obj) + "\n")
    sys.stdout.flush()

for line in sys.stdin:
    msg = json.loads(line)
    method = msg.get("method")
    if method == "initialize":
        send({"id": msg["id"], "result": {}})
    elif method == "thread/start":
        send({"id": msg["id"], "result": {"thread": {"id": "thread_1"}}})
    elif method == "turn/start":
        send({"id": msg["id"], "result": {"turn": {"id": "turn_1"}}})
        send({"method": "item/completed", "params": {"item": {
            "type": "agentMessage", "phase": "final_answer",
            "text": "First final answer."
        }}})
        send({"method": "item/started", "params": {"item": {
            "id": "message_2", "type": "agentMessage", "phase": "final_answer"
        }}})
        send({"method": "turn/completed", "params": {"turn": {"status": "completed"}}})
"""


FAKE_COMMENTARY_ONLY_SERVER = r"""
import json, sys

def send(obj):
    sys.stdout.write(json.dumps(obj) + "\n")
    sys.stdout.flush()

for line in sys.stdin:
    msg = json.loads(line)
    method = msg.get("method")
    if method == "initialize":
        send({"id": msg["id"], "result": {}})
    elif method == "thread/start":
        send({"id": msg["id"], "result": {"thread": {"id": "thread_1"}}})
    elif method == "turn/start":
        send({"id": msg["id"], "result": {"turn": {"id": "turn_1"}}})
        send({"method": "item/completed", "params": {"item": {
            "type": "agentMessage", "phase": "commentary",
            "text": "I'll run the tests."
        }}})
        send({"method": "turn/completed", "params": {"turn": {"status": "completed"}}})
"""


FAKE_FINAL_THEN_ACTIVITY_SERVER = r"""
import json, sys

def send(obj):
    sys.stdout.write(json.dumps(obj) + "\n")
    sys.stdout.flush()

for line in sys.stdin:
    msg = json.loads(line)
    method = msg.get("method")
    if method == "initialize":
        send({"id": msg["id"], "result": {}})
    elif method == "thread/start":
        send({"id": msg["id"], "result": {"thread": {"id": "thread_1"}}})
    elif method == "turn/start":
        send({"id": msg["id"], "result": {"turn": {"id": "turn_1"}}})
        send({"method": "item/completed", "params": {"item": {
            "type": "agentMessage", "phase": "final_answer", "text": "Done"
        }}})
        send({"method": "item/started", "params": {"item": {
            "id": "subagent-completed-1", "type": "subAgentActivity",
            "kind": "completed", "agentThreadId": "agent-1"
        }}})
        send({"method": "item/completed", "params": {"item": {
            "id": "subagent-completed-1", "type": "subAgentActivity",
            "kind": "completed", "agentThreadId": "agent-1"
        }}})
        send({"method": "turn/completed", "params": {"turn": {"status": "completed"}}})
"""


FAKE_FINAL_THEN_COMMAND_SERVER = r"""
import json, sys

def send(obj):
    sys.stdout.write(json.dumps(obj) + "\n")
    sys.stdout.flush()

for line in sys.stdin:
    msg = json.loads(line)
    method = msg.get("method")
    if method == "initialize":
        send({"id": msg["id"], "result": {}})
    elif method == "thread/start":
        send({"id": msg["id"], "result": {"thread": {"id": "thread_1"}}})
    elif method == "turn/start":
        send({"id": msg["id"], "result": {"turn": {"id": "turn_1"}}})
        send({"method": "item/completed", "params": {"item": {
            "type": "agentMessage", "phase": "final_answer", "text": "Done"
        }}})
        send({"method": "item/started", "params": {"item": {
            "id": "command_1", "type": "commandExecution", "command": "pytest"
        }}})
        send({"method": "item/completed", "params": {"item": {
            "id": "command_1", "type": "commandExecution", "command": "pytest",
            "aggregatedOutput": "1 passed", "exitCode": 0
        }}})
        send({"method": "turn/completed", "params": {"turn": {"status": "completed"}}})
"""


FAKE_ACTIVITY_SERVER = r"""
import json, sys

def send(obj):
    sys.stdout.write(json.dumps(obj) + "\n")
    sys.stdout.flush()

for line in sys.stdin:
    msg = json.loads(line)
    method = msg.get("method")
    if method == "initialize":
        send({"id": msg["id"], "result": {}})
    elif method == "thread/start":
        send({"id": msg["id"], "result": {"thread": {"id": "thread_1"}}})
    elif method == "turn/start":
        send({"id": msg["id"], "result": {"turn": {"id": "turn_1"}}})
        send({"method": "item/started", "params": {"item": {
            "type": "commandExecution", "id": "cmd-1", "command": "pytest -q"
        }}})
        send({"method": "item/commandExecution/outputDelta", "params": {
            "itemId": "cmd-1", "delta": "test is running\n"
        }})
        send({"method": "item/completed", "params": {"item": {
            "type": "commandExecution", "id": "cmd-1", "command": "pytest -q",
            "aggregatedOutput": "1 passed\n", "exitCode": 0
        }}})
        send({"method": "item/completed", "params": {"item": {
            "type": "agentMessage", "text": "Done"
        }}})
        send({"method": "turn/completed", "params": {"turn": {"status": "completed"}}})
"""


FAKE_CAPPED_OUTPUT_SERVER = r"""
import json, sys

def send(obj):
    sys.stdout.write(json.dumps(obj) + "\n")
    sys.stdout.flush()

for line in sys.stdin:
    msg = json.loads(line)
    method = msg.get("method")
    if method == "initialize":
        send({"id": msg["id"], "result": {}})
    elif method == "thread/start":
        send({"id": msg["id"], "result": {"thread": {"id": "thread_1"}}})
    elif method == "turn/start":
        send({"id": msg["id"], "result": {"turn": {"id": "turn_1"}}})
        for delta in ("first chunk\n", "second chunk\n", "ignored chunk\n"):
            send({"method": "item/commandExecution/outputDelta", "params": {
                "itemId": "cmd-capped", "delta": delta
            }})
        send({"method": "item/completed", "params": {"item": {
            "type": "commandExecution", "id": "cmd-capped", "command": "yes",
            "aggregatedOutput": "duplicated final output\n", "exitCode": 0
        }}})
        send({"method": "item/completed", "params": {"item": {
            "type": "agentMessage", "text": "Done"
        }}})
        send({"method": "turn/completed", "params": {"turn": {"status": "completed"}}})
"""


# Rejects the first turn/steer with the transient "no active turn" error the
# real app-server returns when a steer races turn startup; the retried steer
# is accepted and acknowledged in the final message.
FAKE_STEER_RETRY_SERVER = r"""
import json, sys

def send(obj):
    sys.stdout.write(json.dumps(obj) + "\n")
    sys.stdout.flush()

steers = 0
for line in sys.stdin:
    msg = json.loads(line)
    method = msg.get("method")
    if method == "initialize":
        send({"id": msg["id"], "result": {}})
    elif method == "thread/start":
        send({"id": msg["id"], "result": {"thread": {"id": "thread_1"}}})
    elif method == "turn/start":
        send({"id": msg["id"], "result": {"turn": {"id": "turn_1"}}})
    elif method == "turn/steer":
        steers += 1
        if steers == 1:
            send({"id": msg["id"], "error": {"message": "no active turn to steer"}})
        else:
            send({"id": msg["id"], "result": {}})
            send({"method": "item/completed", "params": {"item": {"type": "agentMessage", "text": "STEERED"}}})
            send({"method": "turn/completed", "params": {"turn": {"status": "completed"}}})
"""


# Rejects every steer with a non-transient error: the turn must fail loudly.
FAKE_STEER_REJECT_SERVER = r"""
import json, sys

def send(obj):
    sys.stdout.write(json.dumps(obj) + "\n")
    sys.stdout.flush()

for line in sys.stdin:
    msg = json.loads(line)
    method = msg.get("method")
    if method == "initialize":
        send({"id": msg["id"], "result": {}})
    elif method == "thread/start":
        send({"id": msg["id"], "result": {"thread": {"id": "thread_1"}}})
    elif method == "turn/start":
        send({"id": msg["id"], "result": {"turn": {"id": "turn_1"}}})
    elif method == "turn/steer":
        send({"id": msg["id"], "error": {"message": "steer rejected: malformed input"}})
"""


FAKE_DELAYED_STEER_ACK_SERVER = r"""
import json, sys, time

def send(obj):
    sys.stdout.write(json.dumps(obj) + "\n")
    sys.stdout.flush()

for line in sys.stdin:
    msg = json.loads(line)
    method = msg.get("method")
    if method == "initialize":
        send({"id": msg["id"], "result": {}})
    elif method == "turn/steer":
        time.sleep(0.25)
        send({"id": msg["id"], "result": {"turnId": "turn_1"}})
"""


def fake_account_server(
    result: dict[str, Any],
    rate_limits: dict[str, Any] | None = None,
    *,
    rate_limits_error: bool = False,
    refresh_error: str | None = None,
) -> str:
    result_json = json.dumps(result)
    rate_limits_json = json.dumps(rate_limits or {})
    rate_limits_error_json = json.dumps(rate_limits_error)
    refresh_error_json = json.dumps(refresh_error)
    return f"""
import json, sys

result = json.loads({result_json!r})
rate_limits = json.loads({rate_limits_json!r})
rate_limits_error = json.loads({rate_limits_error_json!r})
refresh_error = json.loads({refresh_error_json!r})
account_reads = 0

def send(obj):
    sys.stdout.write(json.dumps(obj) + "\\n")
    sys.stdout.flush()

for line in sys.stdin:
    msg = json.loads(line)
    method = msg.get("method")
    if method == "initialize":
        send({{"id": msg["id"], "result": {{}}}})
    elif method == "account/read":
        account_reads += 1
        assert msg["params"]["refreshToken"] is (account_reads > 1)
        if account_reads > 1 and refresh_error is not None:
            send({{"id": msg["id"], "error": {{"message": refresh_error}}}})
            break
        send({{"id": msg["id"], "result": result}})
    elif method == "account/rateLimits/read":
        if rate_limits_error:
            send({{"id": msg["id"], "error": {{"message": "denied by network policy"}}}})
        else:
            send({{"id": msg["id"], "result": rate_limits}})
            break
    """


def fake_login_server(
    result: dict[str, object],
    *,
    completed_login_id: str | None = None,
    completed_success: bool = True,
) -> str:
    # The real account/login/completed notification carries only loginId,
    # success, and error; it has no account id. The trusted id is read from the
    # login tokens through the root helper after completion.
    result_json = json.dumps(result)
    completed_json = json.dumps(
        {
            "loginId": completed_login_id,
            "success": completed_success,
            "error": None if completed_success else "failed",
        }
        if completed_login_id is not None
        else None
    )
    return f"""
import json, sys

result = json.loads({result_json!r})
completed = json.loads({completed_json!r})

def send(obj):
    sys.stdout.write(json.dumps(obj) + "\\n")
    sys.stdout.flush()

for line in sys.stdin:
    msg = json.loads(line)
    method = msg.get("method")
    if method == "initialize":
        send({{"id": msg["id"], "result": {{}}}})
    elif method == "account/login/start":
        send({{"id": msg["id"], "result": {{
            "type": "chatgptDeviceCode",
            "loginId": "login-1",
            "verificationUrl": "https://auth.openai.com/device",
            "userCode": "CODE-1"
        }}}})
    elif method == "account/read":
        if completed is not None:
            send({{"method": "account/login/completed", "params": completed}})
        send({{"id": msg["id"], "result": result}})
    elif method == "account/rateLimits/read":
        send({{"id": msg["id"], "result": {{}}}})
"""


def fake_login_server_with_delayed_account() -> str:
    return r"""
import json, sys

def send(obj):
    sys.stdout.write(json.dumps(obj) + "\n")
    sys.stdout.flush()

reads = 0
for line in sys.stdin:
    msg = json.loads(line)
    method = msg.get("method")
    if method == "initialize":
        send({"id": msg["id"], "result": {}})
    elif method == "account/login/start":
        send({"id": msg["id"], "result": {
            "type": "chatgptDeviceCode",
            "loginId": "login-1",
            "verificationUrl": "https://auth.openai.com/device",
            "userCode": "CODE-1"
        }})
    elif method == "account/read":
        reads += 1
        if reads == 1:
            send({"method": "account/login/completed", "params": {
                "loginId": "login-1",
                "success": True,
                "error": None
            }})
            send({"id": msg["id"], "result": {"account": None}})
        else:
            send({"id": msg["id"], "result": {"account": {"email": "dev@example.com"}}})
"""


class FakeLoginServer:
    def __init__(
        self,
        account: object,
        rate_limits: dict[str, Any] | None = None,
        account_error: str | None = None,
        completed: set[str] | None = None,
        alive: bool = True,
        runtime_type: str = "codex",
    ) -> None:
        self.runtime_type = runtime_type
        self.account = account
        self.account_error = account_error
        self.is_alive = alive
        self.rate_limits = rate_limits or {}
        self.completed = set(completed or set())
        self.calls: list[str] = []
        self.closed = False

    def alive(self) -> bool:
        return self.is_alive

    def call(self, method: str, params: dict[str, Any], *, timeout: float = 60.0) -> dict[str, Any]:
        self.calls.append(method)
        if method == "account/read":
            if self.account_error is not None:
                raise CodexAppServerError(self.account_error)
            return {"account": self.account}
        if method == "account/rateLimits/read":
            return self.rate_limits
        raise AssertionError(f"unexpected method: {method}")

    def collect_completed_logins(self) -> set[str]:
        # Destructive drain, like the real CodexAppServer: a completion is
        # surfaced once and the status poller records it.
        completed = set(self.completed)
        self.completed = set()
        return completed

    def close(self) -> None:
        self.closed = True

    def stderr_tail(self) -> str:
        return ""


def park_login(server: Any, login_id: str = "login-x") -> None:
    with codex_app_server_module._login_lock:
        codex_app_server_module._parked_logins["codex"] = codex_app_server_module._ParkedLogin(
            server=server, login_id=login_id  # type: ignore[arg-type]
        )


def parked_server() -> Any:
    with codex_app_server_module._login_lock:
        parked = codex_app_server_module._parked_logins.get("codex")
    return parked.server if parked is not None else None


class CodexAppServerTests(unittest.TestCase):
    def test_call_deadline_survives_unrelated_notifications(self) -> None:
        server = CodexAppServer()
        notifications = [{"method": "notice", "params": {"index": i}} for i in range(3)]
        now = 100.0

        def receive(*, timeout):
            nonlocal now
            now += 0.4
            return notifications.pop(0)

        expected = list(notifications)
        with (
            patch.object(server, "_write_request_locked", return_value=1),
            patch.object(server, "_require_proc"),
            patch.object(server._messages, "get", side_effect=receive),
            patch.object(codex_app_server_module.time, "monotonic", side_effect=lambda: now),
        ):
            with self.assertRaisesRegex(codex_app_server_module.CodexTimeout, "timed out"):
                server.call("account/read", {}, timeout=1.0)
            self.assertEqual([server.read_message() for _ in expected], expected)


    def test_session_size_uses_metadata_and_argv_in_the_matching_runtime(self) -> None:
        session_id = "01900000-0000-7000-8000-000000000001"
        for runtime in codex_app_server_module.CODEX_RUNTIME_TYPES:
            with self.subTest(runtime=runtime):
                server = MagicMock(runtime_type=runtime)
                path = f"{codex_app_server_module.AGENT_CWD}/.{runtime}/sessions/2026/09/28/rollout-date-{session_id}.jsonl"
                server.call.side_effect = [
                    {"thread": {"id": session_id, "path": path}},
                    {"exitCode": 0, "stdout": "104857600\n", "stderr": ""},
                ]
                self.assertEqual(codex_app_server_module.session_rollout_size(server, session_id), 104857600)
                self.assertEqual(server.call.call_args_list[0].args, (
                    "thread/read", {"threadId": session_id, "includeTurns": False},
                ))
                self.assertEqual(server.call.call_args_list[1].args[1]["command"], [
                    "/usr/bin/stat", "--format=%s", "--", path,
                ])
                server.call.reset_mock(side_effect=True)
                codex_app_server_module.delete_session(server, session_id)
                server.call.assert_called_once_with("thread/delete", {"threadId": session_id}, timeout=60)

    def test_delete_session_accepts_only_the_requested_missing_rollout(self) -> None:
        session_id = "01900000-0000-7000-8000-000000000001"
        for runtime in codex_app_server_module.CODEX_RUNTIME_TYPES:
            with self.subTest(runtime=runtime):
                server = MagicMock(runtime_type=runtime)
                server.call.side_effect = CodexAppServerError(
                    f"no rollout found for thread id {session_id}"
                )
                codex_app_server_module.delete_session(server, session_id)
                server.call.assert_called_once_with("thread/delete", {"threadId": session_id}, timeout=60)

        for error in (
            CodexAppServerError("no rollout found for thread id 01900000-0000-7000-8000-000000000002"),
            CodexAppServerError(f"no rollout found for thread id {session_id}: permission denied"),
            CodexAppServerError("failed to delete rollout: permission denied"),
            CodexAppServerError("Codex app-server request timed out"),
            codex_app_server_module.CodexTimeout("timed out waiting for Codex app-server"),
            TimeoutError(f"no rollout found for thread id {session_id}"),
        ):
            with self.subTest(error=error):
                server = MagicMock()
                server.call.side_effect = error
                with self.assertRaises(type(error)) as raised:
                    codex_app_server_module.delete_session(server, session_id)
                self.assertIs(raised.exception, error)
                self.assertEqual(server.call.call_count, 1)

    def test_session_size_accepts_a_provider_archived_rollout(self) -> None:
        session_id = "01900000-0000-7000-8000-000000000001"
        server = MagicMock(runtime_type="codex")
        path = f"{codex_app_server_module.AGENT_CWD}/.codex/archived_sessions/rollout-date-{session_id}.jsonl"
        server.call.side_effect = [
            {"thread": {"id": session_id, "path": path}},
            {"exitCode": 0, "stdout": "20971520\n"},
        ]
        self.assertEqual(codex_app_server_module.session_rollout_size(server, session_id), 20 * 1024 * 1024)
        self.assertEqual(server.call.call_args_list[1].args[1]["command"][-1], path)

    def test_measurement_errors_are_distinct_from_transport_errors(self) -> None:
        session_id = "01900000-0000-7000-8000-000000000001"
        path = f"{codex_app_server_module.AGENT_CWD}/.codex/sessions/rollout-date-{session_id}.jsonl"
        for output in ("not a size", "-1", None):
            with self.subTest(output=output):
                server = MagicMock(runtime_type="codex")
                server.call.side_effect = [
                    {"thread": {"id": session_id, "path": path}},
                    {"exitCode": 0, "stdout": output},
                ]
                with self.assertRaises(codex_app_server_module.CodexRolloutMeasurementError):
                    codex_app_server_module.session_rollout_size(server, session_id)
        for thread in ({"id": "other", "path": None}, {"id": session_id, "path": 42}, None):
            with self.subTest(thread=thread):
                server = MagicMock(runtime_type="codex")
                server.call.return_value = {"thread": thread}
                with self.assertRaises(codex_app_server_module.CodexRolloutMeasurementError):
                    codex_app_server_module.session_rollout_size(server, session_id)
                self.assertEqual(server.call.call_count, 1)
        server = MagicMock(runtime_type="codex")
        timeout = codex_app_server_module.CodexTimeout("transport timeout")
        server.call.side_effect = timeout
        with self.assertRaises(codex_app_server_module.CodexTimeout) as error:
            codex_app_server_module.session_rollout_size(server, session_id)
        self.assertIs(error.exception, timeout)

    def test_unloaded_read_is_a_contained_measurement_failure_only_for_exact_id(self) -> None:
        session_id = "01900000-0000-7000-8000-000000000001"
        for error in (CodexAppServerError(f"thread not loaded: {session_id}"),
                      CodexAppServerError("thread not loaded: another-id"),
                      codex_app_server_module.CodexTimeout(f"thread not loaded: {session_id}")):
            server = MagicMock(runtime_type="codex")
            server.call.side_effect = error
            expected = (codex_app_server_module.CodexRolloutMeasurementError
                        if type(error) is CodexAppServerError and str(error).endswith(session_id)
                        else type(error))
            with self.assertRaises(expected):
                codex_app_server_module.session_rollout_size(server, session_id)

    def test_rollout_presence_probe_checks_both_directories_and_refuses_uncertainty(self) -> None:
        session_id = "01900000-0000-7000-8000-000000000001"
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory) / ".codex"
            home.mkdir()
            server = MagicMock(runtime_type="codex")
            def execute(method, params, **kwargs):
                self.assertEqual(method, "command/exec")
                result = subprocess.run(params["command"], text=True, capture_output=True, timeout=5)
                return {"exitCode": result.returncode, "stdout": result.stdout}
            server.call.side_effect = execute
            with patch.object(codex_app_server_module, "AGENT_CWD", directory):
                self.assertFalse(codex_app_server_module.session_rollout_exists(server, session_id))
                for name in ("sessions", "archived_sessions"):
                    folder = home / name / "2026"
                    folder.mkdir(parents=True)
                    rollout = folder / f"rollout-date-{session_id}.jsonl"
                    rollout.touch()
                    self.assertTrue(codex_app_server_module.session_rollout_exists(server, session_id))
                    rollout.unlink()
                (home / "sessions" / "linked").symlink_to(home / "archived_sessions", target_is_directory=True)
                with self.assertRaises(codex_app_server_module.CodexRolloutMeasurementError):
                    codex_app_server_module.session_rollout_exists(server, session_id)

    def test_session_size_rejects_other_homes_and_unexpected_files(self) -> None:
        session_id = "01900000-0000-7000-8000-000000000001"
        home = codex_app_server_module.AGENT_CWD
        for path in (
            f"{home}/.codex-2/sessions/rollout-{session_id}.jsonl",
            f"{home}/.codex/sessions/../rollout-{session_id}.jsonl",
            f"{home}/.codex/sessions/auth.json",
        ):
            with self.subTest(path=path):
                server = MagicMock(runtime_type="codex")
                server.call.return_value = {"thread": {"id": session_id, "path": path}}
                with self.assertRaises(CodexAppServerError):
                    codex_app_server_module.session_rollout_size(server, session_id)
                self.assertEqual(server.call.call_count, 1)

    def test_session_size_handles_unmaterialized_and_failed_stat(self) -> None:
        session_id = "01900000-0000-7000-8000-000000000001"
        server = MagicMock(runtime_type="codex")
        server.call.return_value = {"thread": {"id": session_id, "path": None}}
        self.assertEqual(codex_app_server_module.session_rollout_size(server, session_id), 0)
        path = f"{codex_app_server_module.AGENT_CWD}/.codex/sessions/rollout-{session_id}.jsonl"
        server.call.side_effect = [
            {"thread": {"id": session_id, "path": path}},
            {"exitCode": 1, "stdout": "", "stderr": "unavailable"},
        ]
        with self.assertRaisesRegex(CodexAppServerError, "Could not measure"):
            codex_app_server_module.session_rollout_size(server, session_id)

    def test_steer_ack_deadline_precedes_workspace_backend_deadline(self) -> None:
        self.assertLess(
            codex_app_server_module.CODEX_STEER_TIMEOUT_SECONDS,
            WORKSPACE_ADMIN_API_TIMEOUT_SECONDS,
        )
        self.assertLess(
            WORKSPACE_ADMIN_API_TIMEOUT_SECONDS,
            workspace_proxy.PROXY_TIMEOUT_SECONDS,
        )
        repo_root = Path(__file__).resolve().parents[1]
        web_app_source = (
            repo_root / "host/runtime/workspace/web_apps/ui/personal_web_app_builder.js"
        ).read_text()
        match = re.search(
            r"const AGENT_DELIVERY_TIMEOUT_MS = ([0-9]+) \* 1000;",
            web_app_source,
        )
        self.assertIsNotNone(match)
        assert match is not None
        self.assertGreater(
            int(match.group(1)) * 1000,
            workspace_proxy.PROXY_TIMEOUT_SECONDS * 1000,
        )

        # Chat explicitly favors a short, retryable wait and warns that an
        # operator retry can duplicate a steer whose acknowledgement was late.
        chat_source = (
            repo_root / "host/runtime/workspace/chat/ui/agent_chat.js"
        ).read_text()
        chat_match = re.search(
            r"const MESSAGE_DELIVERY_TIMEOUT_MS = ([0-9]+) \* 1000;",
            chat_source,
        )
        self.assertIsNotNone(chat_match)
        assert chat_match is not None
        self.assertEqual(int(chat_match.group(1)), 15)
        self.assertIn("the message may be submitted twice", chat_source)

    def setUp(self) -> None:
        # The live-validation verdict is a process-global memo; isolate tests.
        for runtime in ("codex", "codex-2", "codex-3"):
            codex_app_server_module.clear_live_validation_failure(runtime)
            self.addCleanup(codex_app_server_module.clear_live_validation_failure, runtime)

    def tearDown(self) -> None:
        for runtime in ("codex", "codex-2", "codex-3"):
            codex_app_server_module.close_login_server(runtime)

    def account_status_with_result(
        self,
        result: dict[str, Any],
        rate_limits: dict[str, Any] | None = None,
        *,
        rate_limits_error: bool = False,
        refresh_error: str | None = None,
        force_provider_probe: bool = False,
    ) -> tuple[str, str | None, dict[str, Any] | None]:
        previous = codex_app_server_module.DEFAULT_COMMAND
        codex_app_server_module.DEFAULT_COMMAND = [
            sys.executable,
            "-u",
            "-c",
            fake_account_server(
                result,
                rate_limits,
                rate_limits_error=rate_limits_error,
                refresh_error=refresh_error,
            ),
        ]
        try:
            return codex_app_server_module.account_status(force_provider_probe=force_provider_probe)
        finally:
            codex_app_server_module.DEFAULT_COMMAND = previous

    def test_thread_id_becomes_a_thread_scope_argument_pair(self) -> None:
        # The helper consumes the pair and names the systemd scope after the
        # host thread; non-task servers (status probes, logins) add nothing.
        server = codex_app_server_module.CodexAppServer(
            command=["/bin/echo"], thread_id="sample_app__ws-3"
        )
        self.assertEqual(
            server._command,
            ["/bin/echo", "--thread-scope", "sample_app__ws-3"],
        )
        self.assertEqual(
            codex_app_server_module.CodexAppServer(command=["/bin/echo"])._command, ["/bin/echo"]
        )

    def test_additional_runtimes_select_their_separate_codex_homes(self) -> None:
        for runtime, thread_id in (("codex-2", "thread-2"), ("codex-3", "thread-3")):
            with self.subTest(runtime=runtime):
                server = codex_app_server_module.CodexAppServer(
                    runtime_type=runtime, thread_id=thread_id
                )
                self.assertEqual(
                    server._command,
                    [
                        *codex_app_server_module.DEFAULT_COMMAND,
                        "--runtime",
                        runtime,
                        "--thread-scope",
                        thread_id,
                    ],
                )

    def test_close_stops_the_thread_scope_under_the_production_launcher(self) -> None:
        # A killed turn's scope keeps the thread name until its whole cgroup is
        # gone, so close() must stop the scope by name; the launcher folds
        # --thread-scope into _command, so the id is matched by prefix.
        server = codex_app_server_module.CodexAppServer(
            command=codex_app_server_module.DEFAULT_COMMAND, thread_id="stage-1-smoke-kill-codex"
        )
        with patch.object(thread_scope.subprocess, "run", return_value=MagicMock(returncode=0)) as run:
            server.close()
        run.assert_called_once()
        self.assertEqual(
            run.call_args.args[0],
            [*thread_scope.STOP_COMMAND, "stage-1-smoke-kill-codex"],
        )

    def test_close_stops_the_scope_when_the_app_server_outlives_stdin_eof(self) -> None:
        # The production launcher runs as root, so the unprivileged kill fails
        # with EPERM and a process that ignored stdin EOF is still alive here.
        # close() must not touch its pipes: the reader threads hold each
        # buffer's lock across their blocking read, so closing from this thread
        # would block until that process next writes — never, for a silent
        # stderr — and a close that never returns leaves the orchestrator's
        # thread fence up for good and never reaches the real kill below.
        script = "import sys, time\nfor line in sys.stdin:\n    pass\ntime.sleep(120)\n"
        server = codex_app_server_module.CodexAppServer(
            command=codex_app_server_module.DEFAULT_COMMAND, thread_id="stage-1-outlives-eof"
        )
        proc = subprocess.Popen(
            [sys.executable, "-c", script],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        self.addCleanup(proc.wait)
        self.addCleanup(proc.kill)
        server._proc = proc
        assert proc.stdout is not None and proc.stderr is not None
        threading.Thread(target=server._read_stdout, args=(proc.stdout,), daemon=True).start()
        threading.Thread(target=server._read_stderr, args=(proc.stderr,), daemon=True).start()

        returned = threading.Event()
        with patch.object(thread_scope.subprocess, "run", return_value=MagicMock(returncode=0)) as run, patch.object(
            proc, "kill", side_effect=PermissionError(1, "Operation not permitted")
        ):
            closer = threading.Thread(
                target=lambda: (server.close(), returned.set()), daemon=True
            )
            closer.start()
            self.assertTrue(returned.wait(timeout=30), "close() blocked on the app-server's pipes")
            closer.join(timeout=5)
        run.assert_called_once()
        self.assertEqual(
            run.call_args.args[0],
            [*thread_scope.STOP_COMMAND, "stage-1-outlives-eof"],
        )

    def test_close_does_not_stop_a_scope_for_a_test_command_or_threadless_turn(self) -> None:
        for server in (
            codex_app_server_module.CodexAppServer(command=["/bin/echo"], thread_id="ws-3"),
            codex_app_server_module.CodexAppServer(
                command=codex_app_server_module.DEFAULT_COMMAND, thread_id=None
            ),
        ):
            with patch.object(thread_scope.subprocess, "run", return_value=MagicMock(returncode=0)) as run:
                server.close()
            run.assert_not_called()

    def test_initialize_sends_client_name_and_version(self) -> None:
        self.assertEqual(
            codex_app_server_module._client_info(),
            {"clientInfo": {"name": "kern-host", "version": "v1.0"}},
        )

    def test_account_status_reads_account_id_from_helper_for_active_chatgpt_account(self) -> None:
        # Real Codex 0.124.0 account/read returns email/plan/type, not the
        # account id. Kern stores only the public identity fields it uses.
        result = {"account": {"email": "dev@example.com", "planType": "pro", "type": "chatgpt"}}
        with patch("host.runtime.agent_runtime.codex_app_server.read_codex_account_id", return_value="acct_123"):
            self.assertEqual(
                self.account_status_with_result(result),
                (
                    "active",
                    None,
                    {"account_id": "acct_123", "email": "dev@example.com", "plan_type": "pro"},
                ),
            )

    def test_account_status_refreshes_credentials_after_rate_limit_read_failure(self) -> None:
        # A pinned account whose live usage read fails may hold stale cached
        # credentials. account/read with refreshToken=true validates the
        # credential through the auth endpoint without weakening the
        # data-plane guard.
        result = {"account": {"email": "dev@example.com", "planType": "pro", "type": "chatgpt"}}
        with (
            patch("host.runtime.agent_runtime.codex_app_server.read_codex_account_id", return_value="acct_123"),
            patch("host.runtime.agent_runtime.codex_app_server.read_proxy_openai_account_id", return_value="acct_123"),
        ):
            self.assertEqual(
                self.account_status_with_result(result, rate_limits_error=True),
                (
                    "active",
                    None,
                    {"account_id": "acct_123", "email": "dev@example.com", "plan_type": "pro"},
                ),
            )

    def test_account_status_never_forces_a_refresh_before_the_first_pin(self) -> None:
        # An unapproved account has no proxy pin, so the guarded usage probe is
        # always denied; that is routine, not a credential problem. The account
        # classifies as readable (without usage) so the refresh settles it as
        # awaiting operator approval, and its refresh token is never rotated:
        # the refresh_error would fail this test if the fallback ran.
        result = {"account": {"email": "dev@example.com", "planType": "pro", "type": "chatgpt"}}
        with (
            patch("host.runtime.agent_runtime.codex_app_server.read_codex_account_id", return_value="acct_123"),
            patch("host.runtime.agent_runtime.codex_app_server.read_proxy_openai_account_id", return_value=None),
        ):
            self.assertEqual(
                self.account_status_with_result(
                    result,
                    rate_limits_error=True,
                    refresh_error="401 Invalid authentication credentials",
                ),
                (
                    "active",
                    None,
                    {"account_id": "acct_123", "email": "dev@example.com", "plan_type": "pro"},
                ),
            )

    def test_account_status_maps_failed_credential_refresh_to_awaiting_login(self) -> None:
        result = {"account": {"email": "dev@example.com", "planType": "pro", "type": "chatgpt"}}
        with (
            patch("host.runtime.agent_runtime.codex_app_server.read_codex_account_id", return_value="acct_123"),
            patch("host.runtime.agent_runtime.codex_app_server.read_proxy_openai_account_id", return_value="acct_123"),
        ):
            self.assertEqual(
                self.account_status_with_result(
                    result,
                    rate_limits_error=True,
                    refresh_error="401 Invalid authentication credentials",
                ),
                ("awaiting_login", None, None),
            )

    def test_failed_credential_refresh_is_not_retried_until_a_new_login(self) -> None:
        # The verdict about a rejected credential is final: later polls repeat
        # it without provider traffic (a successful-refresh fake would flip the
        # status back to active if the fallback ran again). An operator login
        # or account reset clears the verdict and revalidates from scratch.
        result = {"account": {"email": "dev@example.com", "planType": "pro", "type": "chatgpt"}}
        with (
            patch("host.runtime.agent_runtime.codex_app_server.read_codex_account_id", return_value="acct_123"),
            patch("host.runtime.agent_runtime.codex_app_server.read_proxy_openai_account_id", return_value="acct_123"),
        ):
            self.assertEqual(
                self.account_status_with_result(
                    result,
                    rate_limits_error=True,
                    refresh_error="401 Invalid authentication credentials",
                ),
                ("awaiting_login", None, None),
            )
            self.assertEqual(
                self.account_status_with_result(result, rate_limits_error=True),
                ("awaiting_login", None, None),
            )
            codex_app_server_module.clear_live_validation_failure()
            self.assertEqual(
                self.account_status_with_result(result, rate_limits_error=True),
                (
                    "active",
                    None,
                    {"account_id": "acct_123", "email": "dev@example.com", "plan_type": "pro"},
                ),
            )

    def test_explicit_refresh_bypasses_failed_credential_refresh_memo(self) -> None:
        result = {"account": {"email": "dev@example.com", "planType": "pro", "type": "chatgpt"}}
        with (
            patch("host.runtime.agent_runtime.codex_app_server.read_codex_account_id", return_value="acct_123"),
            patch("host.runtime.agent_runtime.codex_app_server.read_proxy_openai_account_id", return_value="acct_123"),
        ):
            self.assertEqual(
                self.account_status_with_result(
                    result,
                    rate_limits_error=True,
                    refresh_error="401 Invalid authentication credentials",
                ),
                ("awaiting_login", None, None),
            )
            self.assertEqual(
                self.account_status_with_result(
                    result,
                    rate_limits_error=True,
                    force_provider_probe=True,
                ),
                (
                    "active",
                    None,
                    {"account_id": "acct_123", "email": "dev@example.com", "plan_type": "pro"},
                ),
            )

    def test_failed_credential_refresh_error_is_retried_after_the_window(self) -> None:
        # A non-authentication failure (network, app-server) is remembered too,
        # but only for LIVE_VALIDATION_RETRY_SECONDS: infrastructure recovers
        # on its own, so the next scheduled recheck revalidates.
        result = {"account": {"email": "dev@example.com", "planType": "pro", "type": "chatgpt"}}
        with (
            patch("host.runtime.agent_runtime.codex_app_server.read_codex_account_id", return_value="acct_123"),
            patch("host.runtime.agent_runtime.codex_app_server.read_proxy_openai_account_id", return_value="acct_123"),
        ):
            status, error_message, account = self.account_status_with_result(
                result, rate_limits_error=True, refresh_error="app-server unreachable"
            )
            self.assertEqual((status, account), ("error", None))
            assert error_message is not None
            self.assertIn("app-server unreachable", error_message)
            self.assertEqual(
                self.account_status_with_result(result, rate_limits_error=True),
                (status, error_message, None),
            )
            failure = codex_app_server_module._live_validation_failures.get("codex")
            assert failure is not None
            codex_app_server_module._live_validation_failures["codex"] = (
                failure[0],
                failure[1],
                failure[2] - codex_app_server_module.LIVE_VALIDATION_RETRY_SECONDS - 1,
            )
            self.assertEqual(
                self.account_status_with_result(result, rate_limits_error=True),
                (
                    "active",
                    None,
                    {"account_id": "acct_123", "email": "dev@example.com", "plan_type": "pro"},
                ),
            )

    def test_account_status_reads_rate_limits_from_app_server(self) -> None:
        result = {
            "account": {
                "email": "dev@example.com",
                "planType": "pro",
                "refresh_token": "secret",
            }
        }
        rate_limits = {
            "rateLimits": {
                "limitId": "codex",
                "planType": "pro",
                "primary": {"usedPercent": 8, "windowDurationMins": 300, "resetsAt": 1782788897},
                "secondary": {"usedPercent": 11, "windowDurationMins": 10080, "resetsAt": 1783296254},
                "credits": {"hasCredits": False, "unlimited": False, "balance": "0"},
            },
            "rateLimitsByLimitId": {
                "codex": {
                    "limitId": "codex",
                    "planType": "pro",
                    "primary": {"usedPercent": 8, "windowDurationMins": 300, "resetsAt": 1782788897},
                    "secondary": {"usedPercent": 11, "windowDurationMins": 10080, "resetsAt": 1783296254},
                    "credits": {"hasCredits": False, "unlimited": False, "balance": "0"},
                },
                "codex_bengalfox": {
                    "limitId": "codex_bengalfox",
                    "limitName": "GPT-5.3-Codex-Spark",
                    "planType": "pro",
                    "primary": {"usedPercent": 0, "windowDurationMins": 300, "resetsAt": 1782790263},
                    "secondary": {"usedPercent": 0, "windowDurationMins": 10080, "resetsAt": 1783377063},
                },
            },
        }
        with patch("host.runtime.agent_runtime.codex_app_server.read_codex_account_id", return_value="acct_123"):
            self.assertEqual(
                self.account_status_with_result(result, rate_limits),
                (
                    "active",
                    None,
                    {
                        "account_id": "acct_123",
                        "email": "dev@example.com",
                        "plan_type": "pro",
                        "codex_usage": {
                            "rate_limits": {
                                "primary": {
                                    "used_percent": 8,
                                    "window_duration_mins": 300,
                                    "resets_at": 1782788897,
                                },
                                "secondary": {
                                    "used_percent": 11,
                                    "window_duration_mins": 10080,
                                    "resets_at": 1783296254,
                                },
                                "credits": {"has_credits": False, "unlimited": False, "balance": "0"},
                            },
                        },
                    },
                ),
            )

    def test_account_status_polls_parked_device_login_server_until_active_without_closing_it(self) -> None:
        login_server = FakeLoginServer({"email": "dev@example.com", "planType": "pro", "type": "chatgpt"})
        park_login(login_server)

        with (
            patch("host.runtime.agent_runtime.codex_app_server.CodexAppServer", side_effect=AssertionError("started new server")),
            patch("host.runtime.agent_runtime.codex_app_server.read_codex_account_id", return_value="acct_123"),
        ):
            self.assertEqual(
                codex_app_server_module.account_status(),
                (
                    "active",
                    None,
                    {"account_id": "acct_123", "email": "dev@example.com", "plan_type": "pro"},
                ),
            )

        self.assertEqual(login_server.calls, ["account/read", "account/rateLimits/read"])
        self.assertFalse(login_server.closed)

    def test_account_status_discards_only_the_same_dead_parked_login_server(self) -> None:
        login_server = FakeLoginServer(None, alive=False)
        park_login(login_server)

        self.assertIsNone(codex_app_server_module._current_login_server())

        self.assertIsNone(parked_server())
        self.assertTrue(login_server.closed)

    def test_login_server_pop_ignores_stale_server_reference(self) -> None:
        old_server = FakeLoginServer(None, alive=False)
        new_server = FakeLoginServer(None)
        park_login(new_server)

        self.assertIsNone(
            codex_app_server_module._pop_parked(
                "codex", lambda parked: parked.server is old_server
            )
        )

        self.assertIs(parked_server(), new_server)
        self.assertFalse(old_server.closed)
        self.assertFalse(new_server.closed)

    def test_close_login_server_closes_whatever_is_parked(self) -> None:
        server = FakeLoginServer(None)
        park_login(server)

        codex_app_server_module.close_login_server()

        self.assertTrue(server.closed)
        self.assertIsNone(parked_server())

    def test_close_login_server_is_scoped_to_one_codex_runtime(self) -> None:
        first = FakeLoginServer(None)
        second = FakeLoginServer(None)
        with codex_app_server_module._login_lock:
            codex_app_server_module._parked_logins.update({
                "codex": codex_app_server_module._ParkedLogin(first, "login-1"),
                "codex-2": codex_app_server_module._ParkedLogin(second, "login-2"),
            })

        codex_app_server_module.close_login_server("codex-2")

        self.assertFalse(first.closed)
        self.assertTrue(second.closed)
        self.assertIs(parked_server(), first)

    def test_close_completed_login_server_ignores_a_newer_login_id(self) -> None:
        new_login = FakeLoginServer(None)
        park_login(new_login, "login-2")

        codex_app_server_module.close_completed_login_server("login-1")

        self.assertFalse(new_login.closed)
        self.assertIs(parked_server(), new_login)

    def test_close_completed_login_server_closes_the_matching_login(self) -> None:
        server = FakeLoginServer(None)
        park_login(server, "login-1")

        codex_app_server_module.close_completed_login_server("login-1")

        self.assertTrue(server.closed)
        self.assertIsNone(parked_server())

    def test_account_status_keeps_parked_device_login_server_while_awaiting_login(self) -> None:
        login_server = FakeLoginServer(None)
        park_login(login_server)

        with patch("host.runtime.agent_runtime.codex_app_server.CodexAppServer", side_effect=AssertionError("started new server")):
            self.assertEqual(codex_app_server_module.account_status(), ("awaiting_login", None, None))

        self.assertEqual(login_server.calls, ["account/read"])
        self.assertFalse(login_server.closed)

    def test_account_status_keeps_parked_device_login_server_for_login_required_error(self) -> None:
        login_server = FakeLoginServer(None, account_error="not logged in")
        park_login(login_server)

        with patch("host.runtime.agent_runtime.codex_app_server.CodexAppServer", side_effect=AssertionError("started new server")):
            self.assertEqual(codex_app_server_module.account_status(), ("awaiting_login", None, None))

        self.assertEqual(login_server.calls, ["account/read"])
        self.assertFalse(login_server.closed)

    def test_account_status_persists_login_completion_for_capture(self) -> None:
        # The status poller is the sole reader of the parked login server: reading
        # it must drain the completion notification so read_completed_device_login_account_id
        # can later look it up, even while the account itself still reads empty.
        login_server = FakeLoginServer(None, completed={"login-1"})
        park_login(login_server, "login-1")

        # The poller captures the trusted account id from the login tokens the
        # instant it observes the completion, so patch the helper around the poll.
        with (
            patch("host.runtime.agent_runtime.codex_app_server.CodexAppServer", side_effect=AssertionError("started new server")),
            patch("host.runtime.agent_runtime.codex_app_server.read_codex_account_id", return_value="acct_123"),
        ):
            self.assertEqual(codex_app_server_module.account_status(), ("awaiting_login", None, None))

        self.assertEqual(login_server.calls, ["account/read"])
        self.assertFalse(login_server.closed)
        # Capture is a pure lookup of the id recorded at completion.
        self.assertEqual(codex_app_server_module.read_completed_device_login_account_id("login-1"), "acct_123")

    def test_account_status_treats_empty_account_as_awaiting_login(self) -> None:
        for account in (None, {}, False):
            with self.subTest(account=account):
                self.assertEqual(
                    self.account_status_with_result({"account": account}),
                    ("awaiting_login", None, None),
                )

    def test_account_status_reports_fast_app_server_exit_and_stderr(self) -> None:
        previous = codex_app_server_module.DEFAULT_COMMAND
        codex_app_server_module.DEFAULT_COMMAND = [
            sys.executable,
            "-u",
            "-c",
            "import sys; sys.stderr.write('startup failed\\n'); sys.exit(7)",
        ]
        try:
            status, detail, account = codex_app_server_module.account_status()
        finally:
            codex_app_server_module.DEFAULT_COMMAND = previous
        self.assertEqual(status, "error")
        self.assertIn("exited with status 7", detail or "")
        self.assertIn("startup failed", detail or "")
        self.assertIsNone(account)

    def test_account_status_errors_for_account_when_helper_cannot_find_id(self) -> None:
        result = {"account": {"email": "dev@example.com", "planType": "pro", "type": "chatgpt"}}
        with patch("host.runtime.agent_runtime.codex_app_server.read_codex_account_id", return_value=None):
            status, detail, account_id = self.account_status_with_result(result)
        self.assertEqual(status, "error")
        self.assertIn("without a supported account id", detail or "")
        self.assertIsNone(account_id)

    def test_read_codex_account_id_reads_helper_stdout(self) -> None:
        self.assertEqual(read_codex_account_id([sys.executable, "-c", "print(' acct_123 ')"]), "acct_123")
        self.assertIsNone(read_codex_account_id([sys.executable, "-c", "import sys; sys.exit(1)"]))

    def test_completed_device_login_account_id_requires_matching_completion_notification(self) -> None:
        previous = codex_app_server_module.DEFAULT_COMMAND
        codex_app_server_module.DEFAULT_COMMAND = [
            sys.executable,
            "-u",
            "-c",
            fake_login_server(
                {"account": {"email": "dev@example.com"}},
                completed_login_id="login-1",
            ),
        ]
        try:
            login = codex_app_server_module.start_device_login()
            with patch("host.runtime.agent_runtime.codex_app_server.read_codex_account_id", return_value="acct_123"):
                self.assertIsNone(codex_app_server_module.read_completed_device_login_account_id("other-login"))
                # Once the completion notification for this login is recorded, capture
                # reads the trusted account id from the login tokens (root helper).
                codex_app_server_module.account_status()
                self.assertEqual(
                    codex_app_server_module.read_completed_device_login_account_id(login.login_id),
                    "acct_123",
                )
        finally:
            codex_app_server_module.close_login_server()
            codex_app_server_module.DEFAULT_COMMAND = previous

    def test_completed_device_login_account_id_preserves_completion_before_account_appears(self) -> None:
        previous = codex_app_server_module.DEFAULT_COMMAND
        codex_app_server_module.DEFAULT_COMMAND = [sys.executable, "-u", "-c", fake_login_server_with_delayed_account()]
        try:
            login = codex_app_server_module.start_device_login()
            with patch("host.runtime.agent_runtime.codex_app_server.read_codex_account_id", return_value="acct_123"):
                self.assertIsNone(codex_app_server_module.read_completed_device_login_account_id(login.login_id))
                # The first status read surfaces the completion notification before the
                # account itself reads back; the poller records it so capture succeeds.
                self.assertEqual(codex_app_server_module.account_status(), ("awaiting_login", None, None))
                self.assertEqual(
                    codex_app_server_module.read_completed_device_login_account_id(login.login_id),
                    "acct_123",
                )
        finally:
            codex_app_server_module.close_login_server()
            codex_app_server_module.DEFAULT_COMMAND = previous

    def test_completed_device_login_account_id_fails_closed_when_helper_has_no_id(self) -> None:
        previous = codex_app_server_module.DEFAULT_COMMAND
        codex_app_server_module.DEFAULT_COMMAND = [
            sys.executable,
            "-u",
            "-c",
            fake_login_server({"account": {"email": "dev@example.com"}}, completed_login_id="login-1"),
        ]
        try:
            login = codex_app_server_module.start_device_login()
            # Completion is recorded, but the helper cannot read a supported id: fail
            # closed rather than anchor an empty account.
            with patch("host.runtime.agent_runtime.codex_app_server.read_codex_account_id", return_value=None):
                codex_app_server_module.account_status()
                with self.assertRaises(CodexAppServerError) as error:
                    codex_app_server_module.read_completed_device_login_account_id(login.login_id)
            self.assertIn("completed login did not include", str(error.exception))
        finally:
            codex_app_server_module.close_login_server()
            codex_app_server_module.DEFAULT_COMMAND = previous

    def test_completed_device_login_account_id_ignores_active_account_without_completion(self) -> None:
        previous = codex_app_server_module.DEFAULT_COMMAND
        codex_app_server_module.DEFAULT_COMMAND = [
            sys.executable,
            "-u",
            "-c",
            fake_login_server({"account": {"email": "attacker@example.com"}}),
        ]
        try:
            login = codex_app_server_module.start_device_login()
            # An active account with no completion notification for this login (an
            # attacker-swapped auth file) must never be captured as the anchor: with
            # no recorded completion, the helper id is never even read.
            with patch("host.runtime.agent_runtime.codex_app_server.read_codex_account_id", return_value="auth_file_acct"):
                codex_app_server_module.account_status()
                self.assertIsNone(codex_app_server_module.read_completed_device_login_account_id(login.login_id))
        finally:
            codex_app_server_module.close_login_server()
            codex_app_server_module.DEFAULT_COMMAND = previous

    def test_completed_device_login_account_id_ignores_wrong_login_completion(self) -> None:
        previous = codex_app_server_module.DEFAULT_COMMAND
        codex_app_server_module.DEFAULT_COMMAND = [
            sys.executable,
            "-u",
            "-c",
            fake_login_server({"account": {"email": "attacker@example.com"}}, completed_login_id="other-login"),
        ]
        try:
            login = codex_app_server_module.start_device_login()
            # A completion notification for a different login id must not satisfy
            # capture for this login.
            with patch("host.runtime.agent_runtime.codex_app_server.read_codex_account_id", return_value="auth_file_acct"):
                codex_app_server_module.account_status()
                self.assertIsNone(codex_app_server_module.read_completed_device_login_account_id(login.login_id))
        finally:
            codex_app_server_module.close_login_server()
            codex_app_server_module.DEFAULT_COMMAND = previous

    def test_run_turn_emits_each_message_and_returns_the_last_one(self) -> None:
        messages: list[str] = []
        with CodexAppServer([sys.executable, "-u", "-c", FAKE_APP_SERVER]) as server:
            thread_id, output = run_turn(
                server,
                "do the task",
                None,
                "gpt-6.2-sol",
                "ultra",
                messages.append,
            )

        self.assertEqual(thread_id, "thread_1")
        self.assertEqual(messages, ["Hello", "Final answer"])
        self.assertEqual(output, "Final answer")

    def test_speed_presets_on_new_and_resumed_turns(self) -> None:
        # Kern keeps the same preset when resuming. Choosing another preset
        # rotates the provider session before this adapter is called.
        for preset, tier in (("high-fast", "fast"), ("high-ultrafast", "ultrafast")):
            script = FAKE_APP_SERVER.replace(
                'assert msg["params"]["effort"] == "ultra"',
                'assert msg["params"]["effort"] == "high"',
            ).replace(
                'assert "serviceTier" not in msg["params"]',
                f'assert msg["params"]["serviceTier"] == {tier!r}',
            )
            for existing in (None, "thread_existing"):
                with self.subTest(preset=preset, existing=existing):
                    with CodexAppServer([sys.executable, "-u", "-c", script]) as server:
                        _, output = run_turn(server, "do the task", existing, "gpt-6.2-sol", preset, lambda _: None)
                        self.assertEqual(output, "Final answer")

    def test_sol_and_astra_presets_on_new_and_resumed_turns(self) -> None:
        for model in ("gpt-6.2-sol", "gpt-6.3-astra"):
            presets = ["high", "max", "ultra", "high-fast", "high-ultrafast"]
            if model == "gpt-6.3-astra":
                presets.append("persistent")
            for preset in presets:
                script = FAKE_APP_SERVER.replace("gpt-6.2-sol", model)
                effort = "high" if preset.startswith("high-") else preset
                script = script.replace('assert msg["params"]["effort"] == "ultra"',
                                        f'assert msg["params"]["effort"] == {effort!r}')
                if preset.startswith("high-"):
                    script = script.replace('assert "serviceTier" not in msg["params"]',
                                            f'assert msg["params"]["serviceTier"] == {preset.removeprefix("high-")!r}')
                for existing in (None, "thread_existing"):
                    with self.subTest(model=model, preset=preset, existing=existing):
                        with CodexAppServer([sys.executable, "-u", "-c", script]) as server:
                            _, output = run_turn(server, "do the task", existing, model, preset, lambda _: None)
                            self.assertEqual(output, "Final answer")

    def test_unavailable_speed_tier_surfaces_provider_error_without_fallback(self) -> None:
        server = MagicMock()
        server.call.side_effect = [
            {"thread": {"id": "thread_existing"}},
            CodexAppServerError("Ultrafast is not available for this plan"),
        ]
        with self.assertRaisesRegex(CodexAppServerError, "Ultrafast is not available for this plan"):
            run_turn(server, "do the task", "thread_existing", "gpt-6.2-sol", "high-ultrafast", lambda _: None)
        self.assertEqual(server.call.call_count, 2)
        self.assertEqual(server.call.call_args.args[1]["serviceTier"], "ultrafast")

    def test_silent_turn_uses_provider_completion_status(self) -> None:
        # thread-394 received a routine agent update, emitted an explicitly
        # empty final, and completed successfully. Silence must not turn that
        # provider success into a host error (and an automatic retry).
        for status in ("completed", "failed", "interrupted"):
            for empty_final in (False, True):
                with self.subTest(status=status, empty_final=empty_final):
                    server = MagicMock()
                    server.call.side_effect = [
                        {"thread": {"id": "thread_existing"}},
                        {"turn": {"id": "turn_1"}},
                    ]
                    server.is_memory_suggestion.return_value = False
                    notifications = []
                    if empty_final:
                        item = {"type": "agentMessage", "phase": "final_answer", "text": ""}
                        notifications.extend([
                            {"method": "item/started", "params": {"item": item}},
                            {"method": "item/completed", "params": {"item": item}},
                        ])
                    notifications.append({
                        "method": "turn/completed",
                        "params": {"turn": {
                            "status": status,
                            **({"error": {"message": "Provider failed"}} if status == "failed" else {}),
                        }},
                    })
                    server.read_message.side_effect = notifications
                    messages = []
                    if status == "completed":
                        result = run_turn(server, "Status update", "thread_existing", "gpt-6.2-sol", "high", messages.append)
                        self.assertEqual(result, ("thread_existing", ""))
                    else:
                        expected = "Provider failed" if status == "failed" else "Codex turn failed"
                        with self.assertRaisesRegex(CodexAppServerError, expected):
                            run_turn(server, "Status update", "thread_existing", "gpt-6.2-sol", "high", messages.append)
                    self.assertEqual(messages, [])
                    server.clear_active_turn.assert_called_once_with()

    def test_run_turn_accepts_completion_after_only_an_intermediate_message(self) -> None:
        messages: list[str | dict[str, object]] = []
        with CodexAppServer(
            [sys.executable, "-u", "-c", FAKE_MESSAGELESS_SERVER]
        ) as server:
            thread_id, output = run_turn(
                server,
                "do the task",
                None,
                "gpt-6.2-sol",
                "high",
                messages.append,
            )

        self.assertEqual(thread_id, "thread_1")
        self.assertEqual(output, "")

        self.assertEqual(messages[0], "I'll run the tests.")
        self.assertEqual(len(messages), 3)
        self.assertTrue(all(isinstance(message, dict) for message in messages[1:]))

    def test_run_turn_accepts_textless_final_message_item(self) -> None:
        messages: list[str | dict[str, object]] = []
        with CodexAppServer(
            [sys.executable, "-u", "-c", FAKE_TEXTLESS_FINAL_SERVER]
        ) as server:
            thread_id, output = run_turn(
                server,
                "do the task",
                None,
                "gpt-6.2-sol",
                "high",
                messages.append,
            )

        self.assertEqual(thread_id, "thread_1")
        self.assertEqual(output, "")

        self.assertEqual(messages, ["First final answer."])

    def test_run_turn_accepts_commentary_only_without_returning_it_as_final(self) -> None:
        messages: list[str | dict[str, object]] = []
        with CodexAppServer(
            [sys.executable, "-u", "-c", FAKE_COMMENTARY_ONLY_SERVER]
        ) as server:
            thread_id, output = run_turn(
                server,
                "do the task",
                None,
                "gpt-6.2-sol",
                "high",
                messages.append,
            )

        self.assertEqual(thread_id, "thread_1")
        self.assertEqual(output, "")

        self.assertEqual(messages, ["I'll run the tests."])

    def test_late_host_memory_does_not_erase_a_completed_answer(self) -> None:
        def event(method, item):
            return {"method": method, "params": {"item": item}}

        final = {"type": "agentMessage", "phase": "final_answer", "text": "Saved thesis."}
        suggestion = "Optional memory context"
        memory = {"type": "userMessage", "content": [{"type": "text", "text": suggestion}]}
        empty_start = event("item/started", {"type": "agentMessage", "phase": "final_answer"})
        empty_end = event("item/completed", {"type": "agentMessage", "phase": "final_answer", "text": ""})
        command = event("item/started", {"type": "commandExecution", "id": "cmd", "command": "pytest"})
        operator = event("item/completed", {"type": "userMessage", "content": [{"type": "text", "text": "New task"}]})
        reasoning_item = {"type": "reasoning", "id": "late-reasoning", "summary": []}
        reasoning = [event("item/started", reasoning_item), event("item/completed", reasoning_item)]
        tool = event("item/completed", {"type": "mcpToolCall", "id": "tool"})
        commentary = event("item/completed", {**final, "phase": "commentary", "text": "More work."})
        replacement = event("item/completed", {**final, "text": "Updated."})
        cases = [
            ("late memory and empty final", True, "final_answer", [], [empty_start, empty_end], "Saved thesis."),
            ("late memory reasoning and empty final", True, "final_answer", [], [*reasoning, empty_start, empty_end], "Saved thesis."),
            ("reasoning completion without start", True, "final_answer", [], [reasoning[-1], empty_end], "Saved thesis."),
            ("reasoning without follow-up response", True, "final_answer", [], reasoning, "Saved thesis."),
            ("reasoning and replacement final", True, "final_answer", [], [*reasoning, empty_start, replacement], "Updated."),
            ("ordinary input and reasoning", False, "final_answer", [], [*reasoning, empty_start, empty_end], ""),
            ("reasoning before suggestion", True, "final_answer", reasoning, [empty_start, empty_end], ""),
            ("command after memory reasoning", True, "final_answer", [], [*reasoning, command, empty_start, empty_end], ""),
            ("tool completion after memory reasoning", True, "final_answer", [], [*reasoning, tool, empty_start, empty_end], ""),
            ("operator after memory reasoning", True, "final_answer", [], [*reasoning, operator, empty_start, empty_end], ""),
            ("commentary after memory reasoning", True, "final_answer", [], [*reasoning, commentary, empty_start, empty_end], ""),
            ("reasoning after empty reply", True, "final_answer", [], [*reasoning, empty_start, empty_end, *reasoning], ""),
            ("no follow-up response", True, "final_answer", [], [], "Saved thesis."),
            ("completion without start", True, "final_answer", [], [empty_end], "Saved thesis."),
            ("new final replaces old", True, "final_answer", [], [empty_start, event("item/completed", {**final, "text": "Updated."})], "Updated."),
            ("same text from operator", False, "final_answer", [], [empty_start, empty_end], ""),
            ("commentary is not final", True, "commentary", [], [empty_start, empty_end], ""),
            ("work before suggestion", True, "final_answer", [command], [empty_start, empty_end], ""),
            ("work after suggestion", True, "final_answer", [], [command, empty_start, empty_end], ""),
            ("request after suggestion", True, "final_answer", [], [operator, empty_start, empty_end], ""),
            ("consumed suggestion cannot mask repeated text", True, "final_answer", [], [event("item/completed", memory), empty_start, empty_end], ""),
        ]
        for name, trusted, phase, before, after, expected in cases:
            with self.subTest(name=name):
                notifications = [event("item/completed", {**final, "phase": phase}), *before,
                                 event("item/started", memory), event("item/completed", memory), *after,
                                 {"method": "turn/completed", "params": {"turn": {"status": "completed"}}}]
                # Acknowledge the steer BEFORE emitting the final, but consume
                # its input AFTER the final: the production ThesisBot race.
                script = r'''
import json, sys
def send(value):
    print(json.dumps(value), flush=True)
for line in sys.stdin:
    msg = json.loads(line)
    method = msg.get("method")
    if method == "initialize":
        send({"id": msg["id"], "result": {}})
    elif method == "thread/start":
        send({"id": msg["id"], "result": {"thread": {"id": "thread_1"}}})
    elif method == "turn/start":
        send({"id": msg["id"], "result": {"turn": {"id": "turn_1"}}})
    elif method == "turn/steer":
        send({"id": msg["id"], "result": {}})
        for notification in NOTIFICATIONS:
            send(notification)
'''.replace("NOTIFICATIONS", repr(notifications))
                messages = []
                with CodexAppServer([sys.executable, "-u", "-c", script]) as server:
                    def ready():
                        server.steer(suggestion, memory_suggestion=trusted)
                        return True
                    server._on_ready = ready
                    _, output = run_turn(server, "research", None, "gpt-6.2-sol", "high", messages.append)
                    self.assertEqual(output, expected)
                self.assertEqual(messages[0], "Saved thesis.")
                self.assertNotIn("", messages)

    def test_run_turn_keeps_explicit_final_before_trailing_activity(self) -> None:
        messages: list[str | dict[str, object]] = []
        with CodexAppServer(
            [sys.executable, "-u", "-c", FAKE_FINAL_THEN_ACTIVITY_SERVER]
        ) as server:
            thread_id, output = run_turn(
                server,
                "do the task",
                None,
                "gpt-6.2-sol",
                "high",
                messages.append,
            )

        self.assertEqual(thread_id, "thread_1")
        self.assertEqual(output, "Done")
        self.assertEqual(messages[0], "Done")
        self.assertEqual(len(messages), 3)
        self.assertTrue(all(isinstance(message, dict) for message in messages[1:]))

    def test_run_turn_invalidates_explicit_final_before_later_command(self) -> None:
        messages: list[str | dict[str, object]] = []
        with CodexAppServer(
            [sys.executable, "-u", "-c", FAKE_FINAL_THEN_COMMAND_SERVER]
        ) as server:
            thread_id, output = run_turn(
                server,
                "do the task",
                None,
                "gpt-6.2-sol",
                "high",
                messages.append,
            )

        self.assertEqual(thread_id, "thread_1")
        self.assertEqual(output, "")

        self.assertEqual(messages[0], "Done")
        self.assertEqual(len(messages), 3)
        self.assertTrue(all(isinstance(message, dict) for message in messages[1:]))

    def test_killed_turn_still_exposes_the_last_known_thread_id(self) -> None:
        # Regression test: run_turn's local thread_id is known immediately
        # after thread/start or thread/resume, long before turn/completed —
        # but a kill mid-turn used to discard it along with every other local
        # when the next call()/read_message() surfaces the dead process as an
        # exception. Exposing it as an attribute lets the orchestrator persist
        # a killed turn's Codex thread mapping instead of silently starting a
        # fresh thread on the next task.
        script = r"""
import json, sys, time

def send(obj):
    sys.stdout.write(json.dumps(obj) + "\n")
    sys.stdout.flush()

for line in sys.stdin:
    msg = json.loads(line)
    method = msg.get("method")
    if method == "initialize":
        send({"id": msg["id"], "result": {}})
    elif method == "thread/start":
        send({"id": msg["id"], "result": {"thread": {"id": "thread_1"}}})
    elif method == "turn/start":
        send({"id": msg["id"], "result": {"turn": {"id": "turn_1"}}})
        time.sleep(30)
"""
        ready = threading.Event()
        accepted_sessions: list[str] = []
        server = CodexAppServer(
            [sys.executable, "-u", "-c", script],
            on_ready=lambda: (ready.set() or True),
            on_session_id=accepted_sessions.append,
        )
        server.start()
        self.assertIsNone(server.last_known_session_id)
        errors: list[BaseException] = []

        def run_it() -> None:
            try:
                run_turn(
                    server,
                    "do the task",
                    None,
                    "gpt-6.2-sol",
                    "ultra",
                    lambda _m: None,
                )
            except BaseException as exc:  # noqa: BLE001 - captured for the assertion below
                errors.append(exc)

        worker = threading.Thread(target=run_it)
        worker.start()
        deadline = time.monotonic() + 10
        while server.last_known_session_id is None and time.monotonic() < deadline:
            time.sleep(0.05)
        self.assertEqual(server.last_known_session_id, "thread_1")
        self.assertTrue(ready.is_set())
        self.assertEqual(accepted_sessions, ["thread_1"])
        server.close()  # the kill path: tear the process down mid-turn
        worker.join(timeout=10)
        self.assertEqual(len(errors), 1)
        self.assertIsInstance(errors[0], CodexAppServerError)
        self.assertEqual(server.last_known_session_id, "thread_1")

    def test_codex_thread_items_are_normalized_as_rich_activity(self) -> None:
        started = codex_app_server_module._codex_item_activity(
            {
                "type": "commandExecution",
                "id": "cmd-1",
                "command": "pytest -q",
                "cwd": "/workspace",
                "status": "inProgress",
            },
            "started",
        )
        completed = codex_app_server_module._codex_item_activity(
            {
                "type": "commandExecution",
                "id": "cmd-1",
                "command": "pytest -q",
                "aggregatedOutput": "passed",
                "exitCode": 0,
            },
            "completed",
        )

        self.assertEqual(started["activity_id"], "cmd-1")
        self.assertEqual(started["kind"], "command")
        self.assertEqual(started["detail"], "Working directory: /workspace")
        self.assertEqual(completed["output"], "passed")
        self.assertEqual(completed["status"], "exit 0")

    def test_all_codex_thread_item_activity_types_are_normalized(self) -> None:
        cases = (
            (
                {"type": "reasoning", "summary": "Inspect the code"},
                "reasoning",
                "Reasoning",
                {"detail": "Inspect the code"},
            ),
            (
                {"type": "plan", "text": "Run the tests"},
                "plan",
                "Plan",
                {"detail": "Run the tests"},
            ),
            (
                {"type": "fileChange", "changes": [{"path": "app.py"}]},
                "file_change",
                "File changes",
                {"detail": "app.py"},
            ),
            (
                {"type": "mcpToolCall", "tool": "calendar", "arguments": {"day": "Monday"}},
                "tool",
                "Tool: calendar",
                {"detail": "Monday"},
            ),
            (
                {"type": "dynamicToolCall", "name": "browser", "input": {"url": "https://example.com"}},
                "tool",
                "Tool: browser",
                {"detail": "example.com"},
            ),
            (
                {"type": "collabAgentToolCall", "prompt": "review this"},
                "agent",
                "Sub-agent activity",
                {"detail": "review this"},
            ),
            (
                {"type": "subAgentActivity", "agents": ["reviewer"]},
                "agent",
                "Sub-agent activity",
                {"detail": "reviewer"},
            ),
            (
                {"type": "webSearch", "query": "Codex docs"},
                "search",
                "Web search",
                {"detail": "Codex docs"},
            ),
            (
                {"type": "imageView", "path": "/workspace/a.png"},
                "image",
                "Viewed image",
                {"detail": "a.png"},
            ),
            (
                {"type": "imageGeneration", "prompt": "diagram", "path": "/workspace/generated.png"},
                "image",
                "Generated image",
                {"detail": "diagram", "output": "generated.png"},
            ),
            ({"type": "sleep", "duration": "5s"}, "wait", "Waiting", {"detail": "5s"}),
            ({"type": "contextCompaction"}, "status", "Compacted context", {}),
            ({"type": "enteredReviewMode"}, "status", "Entered review mode", {}),
            ({"type": "exitedReviewMode"}, "status", "Exited review mode", {}),
            (
                {"type": "futureItem", "value": "preserved"},
                "status",
                "Future item",
                {"detail": "preserved"},
            ),
        )
        for item, expected_kind, expected_title, expected_fields in cases:
            with self.subTest(item_type=item["type"]):
                activity = codex_app_server_module._codex_item_activity(
                    {"id": f"{item['type']}-1", **item},
                    "completed",
                )
                self.assertIsNotNone(activity)
                self.assertEqual(activity["kind"], expected_kind)
                self.assertEqual(activity["title"], expected_title)
                self.assertEqual(activity["phase"], "completed")
                for field, fragment in expected_fields.items():
                    self.assertIn(fragment, activity[field])

    def test_codex_thread_item_ignore_and_fallback_paths(self) -> None:
        for item in (
            None,
            "not an item",
            {},
            {"type": "userMessage"},
            {"type": "hookPrompt"},
            {"type": "agentMessage"},
        ):
            with self.subTest(item=item):
                self.assertIsNone(
                    codex_app_server_module._codex_item_activity(item, "started")
                )

        activity = codex_app_server_module._codex_item_activity(
            {"type": "reasoning", "content": ["fallback detail"], "status": 3},
            "started",
        )
        self.assertTrue(activity["activity_id"].startswith("reasoning:"))
        self.assertIn("fallback detail", activity["detail"])
        self.assertEqual(activity["status"], "3")

    def test_codex_activity_normalization_skips_parser_failures(self) -> None:
        with patch(
            "host.runtime.agent_runtime.codex_app_server.agent_activity.activity",
            side_effect=ValueError("malformed provider item"),
        ):
            self.assertIsNone(
                codex_app_server_module._codex_item_activity(
                    {"type": "reasoning", "summary": "bad"},
                    "completed",
                )
            )

    def test_codex_large_activity_output_is_stored_with_explicit_marker(self) -> None:
        activity = codex_app_server_module._codex_item_activity(
            {
                "type": "commandExecution",
                "id": "cmd-large",
                "command": "large-output",
                "aggregatedOutput": "x" * (300 * 1024),
            },
            "completed",
        )

        self.assertLessEqual(
            len(activity["output"].encode()),
            codex_app_server_module.agent_activity.ACTIVITY_TEXT_BYTES,
        )
        self.assertTrue(activity["output"].endswith("… (truncated)"))

    def test_run_turn_emits_started_live_output_and_completed_activity(self) -> None:
        events = []
        with CodexAppServer(
            [sys.executable, "-u", "-c", FAKE_ACTIVITY_SERVER],
            runtime_type="codex-2",
        ) as server:
            _, output = run_turn(
                server,
                "test it",
                None,
                "gpt-6.2-sol",
                "high",
                events.append,
            )

        activity = [event for event in events if isinstance(event, dict)]
        self.assertEqual([event["phase"] for event in activity], ["started", "started", "completed"])
        self.assertEqual({event["provider"] for event in activity}, {"codex-2"})
        self.assertTrue(activity[1]["append_output"])
        self.assertEqual(activity[1]["output"], "test is running\n")
        self.assertEqual(activity[2]["status"], "exit 0")
        self.assertEqual(events[-1], "Done")
        self.assertEqual(output, "Done")

    def test_persistent_sleep_survives_idle_poll_and_completes_in_same_turn(self) -> None:
        server = MagicMock(runtime_type="codex", _on_ready=None, _on_session_id=None)
        server.is_memory_suggestion.return_value = False
        server.call.side_effect = [{"thread": {"id": "thread"}}, {"turn": {"id": "turn"}}]
        sleep = {"id": "wait", "type": "sleep", "startedAtMs": 1797061416951, "durationMs": 65000}
        server.read_message.side_effect = [
            {"method": "item/started", "params": {"item": sleep}},
            codex_app_server_module.CodexTimeout("idle poll"),
            {"method": "item/completed", "params": {"item": {**sleep, "completedAtMs": 1797061481953}}},
            {"method": "item/completed", "params": {"item": {"type": "agentMessage", "text": "Awake"}}},
            {"method": "turn/completed", "params": {"turn": {"status": "completed"}}},
        ]
        events = []
        result = run_turn(server, "wait", None, "gpt-6.3-astra", "persistent", events.append)
        self.assertEqual(result, ("thread", "Awake"))
        self.assertEqual(server.call.call_count, 2)
        self.assertEqual(events[0]["title"], "Waiting until 2026-12-12 07:44:41 UTC")
        self.assertEqual([event["phase"] for event in events[:-1]], ["started", "completed"])
        self.assertEqual(events[1]["title"], "Waiting")
        self.assertEqual(events[-1], "Awake")

    def test_invalid_sleep_timestamp_keeps_generic_wait(self) -> None:
        item = {"type": "sleep", "startedAtMs": 10**30, "durationMs": 1000}
        activity = codex_app_server_module._codex_item_activity(item, "started")
        self.assertEqual(activity["title"], "Waiting")

    def test_run_turn_caps_persisted_output_events_per_command(self) -> None:
        events = []
        with (
            patch.object(codex_app_server_module, "COMMAND_OUTPUT_MAX_EVENTS", 1),
            CodexAppServer(
                [sys.executable, "-u", "-c", FAKE_CAPPED_OUTPUT_SERVER]
            ) as server,
        ):
            _, output = run_turn(
                server,
                "run it",
                None,
                "gpt-6.2-sol",
                "high",
                events.append,
            )

        activity = [event for event in events if isinstance(event, dict)]
        streamed = [
            event
            for event in activity
            if event.get("append_output")
        ]
        self.assertEqual(
            [event["output"] for event in streamed],
            ["first chunk\n", codex_app_server_module.agent_activity.TRUNCATION_SUFFIX],
        )
        completed = [
            event
            for event in activity
            if event["activity_id"] == "cmd-capped"
            and event["phase"] == "completed"
        ][0]
        self.assertNotIn("output", completed)
        self.assertEqual(output, "Done")

    def test_new_thread_receives_host_developer_instructions(self) -> None:
        calls: list[tuple[str, dict[str, Any]]] = []

        class RecordingServer:
            def call(self, method: str, params: dict[str, Any], timeout: float) -> dict[str, Any]:
                calls.append((method, params))
                return {"thread": {"id": "thread_1"}}

        thread = codex_app_server_module._start_thread(RecordingServer(), "gpt-6.2-sol")  # type: ignore[arg-type]

        self.assertEqual(thread["id"], "thread_1")
        self.assertEqual(calls[0][0], "thread/start")
        instructions = calls[0][1]["developerInstructions"]
        self.assertIn("You are running inside Kern", instructions)
        self.assertNotIn("workspace instructions", instructions)

    def test_run_turn_refreshes_instructions_and_model_when_resuming_a_thread(self) -> None:
        with CodexAppServer([sys.executable, "-u", "-c", FAKE_APP_SERVER]) as server:
            thread_id, output = run_turn(
                server,
                "continue",
                "thread_existing",
                "gpt-6.2-sol",
                "ultra",
                lambda _m: None,
            )

        self.assertEqual(thread_id, "thread_existing")
        self.assertEqual(output, "Final answer")

    def test_a_turn_that_never_started_does_not_publish_its_empty_thread(self) -> None:
        # A first-turn rate limit must not publish an empty session id.
        calls: list[str] = []
        accepted_sessions: list[str] = []

        class NewThreadServer:
            last_known_session_id: str | None = None
            _on_ready = None
            _on_session_id = accepted_sessions.append

            def call(self, method: str, params: dict[str, Any], timeout: float = 60.0) -> dict[str, Any]:
                calls.append(method)
                if method == "thread/start":
                    return {"thread": {"id": "thread_empty"}}
                raise codex_app_server_module.CodexAppServerError("usage limit reached")

        server = NewThreadServer()
        with self.assertRaises(codex_app_server_module.CodexAppServerError):
            run_turn(
                server,  # type: ignore[arg-type]
                "continue",
                None,
                "gpt-6.2-sol",
                "high",
                lambda _m: None,
            )

        self.assertEqual(calls, ["thread/start", "turn/start"])
        self.assertIsNone(server.last_known_session_id)
        self.assertEqual(accepted_sessions, [])

    def test_missing_session_uses_the_shared_recovery_path_without_starting_a_turn(self) -> None:
        session_id = "00000000-0000-4000-8000-000000000000"
        server = MagicMock(last_known_session_id=None)
        # Verified against the pinned Codex CLI 0.153.3 thread/resume response.
        server.call.side_effect = CodexAppServerError(f"no rollout found for thread id {session_id}")

        with self.assertRaisesRegex(
            codex_app_server_module.ProviderSessionLost, "send the message again"
        ):
            run_turn(server, "continue", session_id, "gpt-6.2-sol", "high", lambda _m: None)

        self.assertEqual([call.args[0] for call in server.call.call_args_list], ["thread/resume"])
        self.assertIsNone(server.last_known_session_id)
        server._on_session_id.assert_not_called()

    def test_other_resume_errors_preserve_the_saved_session(self) -> None:
        for error in (
            CodexAppServerError("authentication required"),
            CodexAppServerError("usage limit reached"),
            codex_app_server_module.CodexTimeout("Codex app-server request timed out"),
            CodexAppServerError("failed to read rollout: permission denied"),
            CodexAppServerError("no rollout found for thread id another-session"),
        ):
            with self.subTest(error=str(error)):
                server = MagicMock(last_known_session_id=None)
                server.call.side_effect = error
                with self.assertRaises(CodexAppServerError) as raised:
                    run_turn(server, "continue", "saved-session", "gpt-6.2-sol", "high", lambda _m: None)
                self.assertIs(raised.exception, error)
                self.assertNotIsInstance(raised.exception, codex_app_server_module.ProviderSessionLost)
                self.assertEqual([call.args[0] for call in server.call.call_args_list], ["thread/resume"])
                self.assertIsNone(server.last_known_session_id)
                server._on_session_id.assert_not_called()

    def test_run_turn_emits_unflushed_deltas_on_completion(self) -> None:
        messages: list[str] = []
        with CodexAppServer([sys.executable, "-u", "-c", FAKE_DELTA_ONLY_SERVER]) as server:
            _, output = run_turn(
                server,
                "do the task",
                None,
                "gpt-6.3-astra",
                "high",
                messages.append,
            )
        self.assertEqual(messages, ["partial answer"])
        self.assertEqual(output, "partial answer")

    def test_synchronous_steer_surfaces_a_startup_race_for_caller_retry(self) -> None:
        with CodexAppServer([sys.executable, "-u", "-c", FAKE_STEER_RETRY_SERVER]) as server:
            server.set_active_turn("thread_1", "turn_1")
            with self.assertRaisesRegex(CodexAppServerError, "no active turn"):
                server.steer("redirect")
            # No host mailbox retries automatically. The caller's explicit
            # retry receives the provider acknowledgement.
            server.steer("redirect")

    def test_synchronous_steer_surfaces_a_provider_rejection(self) -> None:
        with CodexAppServer([sys.executable, "-u", "-c", FAKE_STEER_REJECT_SERVER]) as server:
            server.set_active_turn("thread_1", "turn_1")
            with self.assertRaises(CodexAppServerError) as error:
                server.steer("redirect")
        self.assertIn("malformed input", str(error.exception))

    def test_failed_memory_steer_does_not_tag_a_later_ordinary_message(self) -> None:
        item = {"type": "userMessage", "content": [{"type": "text", "text": "context"}]}
        failures = [
            ("write", OSError("closed stdin")),
            ("write", CodexAppServerError("server exited")),
            ("ack", codex_app_server_module.CodexTimeout("late acknowledgement")),
            ("ack", {"error": {"message": "steer rejected"}}),
        ]
        for stage, failure in failures:
            with self.subTest(stage=stage, failure=failure):
                server = CodexAppServer(["unused"])
                server.set_active_turn("thread_1", "turn_1")
                with (
                    patch.object(server, "_write_request_with_id_locked") as write,
                    patch.object(server, "_wait_for_direct_response", return_value={}) as ack,
                ):
                    if stage == "write":
                        write.side_effect = failure
                    elif isinstance(failure, Exception):
                        ack.side_effect = failure
                    else:
                        ack.return_value = failure
                    with self.assertRaises(CodexAppServerError):
                        server.steer("context", memory_suggestion=True)
                    write.side_effect = ack.side_effect = None
                    ack.return_value = {}
                    server.steer("context")
                self.assertFalse(server.is_memory_suggestion(item, completed=True))
                self.assertEqual(server._response_waiters, {})

    def test_identical_ordinary_input_is_never_treated_as_optional_memory(self) -> None:
        item = {"type": "userMessage", "content": [{"type": "text", "text": "context"}]}
        for order in ((True, False), (False, True)):
            with self.subTest(memory_flags=order):
                server = CodexAppServer(["unused"])
                server.set_active_turn("thread_1", "turn_1")
                with (
                    patch.object(server, "_write_request_with_id_locked"),
                    patch.object(server, "_wait_for_direct_response", return_value={}) as ack,
                ):
                    for memory_suggestion in order:
                        server.steer("context", memory_suggestion=memory_suggestion)
                    # Both notifications require an answer, in either delivery
                    # order. Content alone cannot establish which is optional.
                    for _ in order:
                        self.assertFalse(server.is_memory_suggestion(item, completed=False))
                        self.assertFalse(server.is_memory_suggestion(item, completed=True))
                    # Failed optional delivery must not remove that decision.
                    ack.return_value = {"error": {"message": "rejected"}}
                    with self.assertRaises(CodexAppServerError):
                        server.steer("context", memory_suggestion=True)
                    ack.return_value = {}
                    server.steer("context", memory_suggestion=True)
                    self.assertFalse(server.is_memory_suggestion(item, completed=True))

    def test_identical_memory_deliveries_are_consumed_independently(self) -> None:
        item = {"type": "userMessage", "content": [{"type": "text", "text": "context"}]}
        for failure in (None, "write", "ack", "timeout"):
            with self.subTest(failed_extra_delivery=failure):
                server = CodexAppServer(["unused"])
                server.set_active_turn("thread_1", "turn_1")
                with (
                    patch.object(server, "_write_request_with_id_locked") as write,
                    patch.object(server, "_wait_for_direct_response", return_value={}) as ack,
                ):
                    # Content-only page revisions can render the same suggestion.
                    server.steer("context", memory_suggestion=True)
                    server.steer("context", memory_suggestion=True)
                    if failure:
                        if failure == "write":
                            write.side_effect = OSError("closed stdin")
                        elif failure == "ack":
                            ack.return_value = {"error": {"message": "rejected"}}
                        else:
                            ack.side_effect = codex_app_server_module.CodexTimeout("timeout")
                        with self.assertRaises(CodexAppServerError):
                            server.steer("context", memory_suggestion=True)
                for _ in range(2):
                    self.assertTrue(server.is_memory_suggestion(item, completed=False))
                    self.assertTrue(server.is_memory_suggestion(item, completed=True))
                self.assertFalse(server.is_memory_suggestion(item, completed=True))

    def test_notification_wait_cannot_delay_synchronous_steer_ack(self) -> None:
        with CodexAppServer([sys.executable, "-u", "-c", FAKE_STEER_REJECT_SERVER]) as server:
            server.set_active_turn("thread_1", "turn_1")
            waiting = threading.Event()
            original_next_message = server._next_message

            def observed_next_message(timeout: float) -> dict[str, Any]:
                waiting.set()
                return original_next_message(timeout)

            server._next_message = observed_next_message  # type: ignore[method-assign]
            reader_error: list[Exception] = []

            def read_notification() -> None:
                try:
                    server.read_message(timeout=1)
                except Exception as exc:
                    reader_error.append(exc)

            reader = threading.Thread(target=read_notification)
            reader.start()
            self.assertTrue(waiting.wait(timeout=1), "notification reader did not start")
            started = time.monotonic()
            with self.assertRaisesRegex(CodexAppServerError, "malformed input"):
                server.steer("redirect")
            elapsed = time.monotonic() - started
            reader.join(timeout=5)

        self.assertLess(elapsed, 0.5)
        self.assertEqual(len(reader_error), 1)
        self.assertIsInstance(reader_error[0], codex_app_server_module.CodexTimeout)

    def test_completion_waits_for_synchronous_steer_ack(self) -> None:
        with CodexAppServer(
            [sys.executable, "-u", "-c", FAKE_DELAYED_STEER_ACK_SERVER]
        ) as server:
            server.set_active_turn("thread_1", "turn_1")
            steer_error: list[Exception] = []

            def steer() -> None:
                try:
                    server.steer("redirect")
                except Exception as exc:
                    steer_error.append(exc)

            steering = threading.Thread(target=steer)
            steering.start()
            deadline = time.monotonic() + 2
            while time.monotonic() < deadline:
                with server._response_waiters_lock:
                    if server._response_waiters:
                        break
                time.sleep(0.005)
            else:
                self.fail("steer response waiter was not registered")

            cleared = threading.Event()
            clearing = threading.Thread(
                target=lambda: (server.clear_active_turn(), cleared.set())
            )
            clearing.start()
            self.assertFalse(cleared.wait(timeout=0.05))
            steering.join(timeout=5)
            clearing.join(timeout=5)

        self.assertFalse(steering.is_alive())
        self.assertFalse(clearing.is_alive())
        self.assertEqual(steer_error, [])
        self.assertTrue(cleared.is_set())

    def test_completion_notification_fences_later_steers(self) -> None:
        with CodexAppServer(
            [sys.executable, "-u", "-c", FAKE_DELAYED_STEER_ACK_SERVER]
        ) as server:
            server.set_active_turn("thread_1", "turn_1")
            server._read_stdout(
                io.StringIO(
                    json.dumps(
                        {
                            "method": "turn/completed",
                            "params": {"turn": {"status": "completed"}},
                        }
                    )
                    + "\n"
                )
            )
            server.clear_active_turn()

            with self.assertRaisesRegex(CodexTurnFinishing, "is finishing"):
                server.steer("too late")

    def test_synchronous_steers_are_serialized_until_each_ack(self) -> None:
        with CodexAppServer(
            [sys.executable, "-u", "-c", FAKE_DELAYED_STEER_ACK_SERVER]
        ) as server:
            server.set_active_turn("thread_1", "turn_1")
            errors: list[Exception] = []

            def steer(message: str) -> None:
                try:
                    server.steer(message)
                except Exception as exc:
                    errors.append(exc)

            first = threading.Thread(target=steer, args=("first",))
            first.start()
            deadline = time.monotonic() + 2
            while time.monotonic() < deadline:
                with server._response_waiters_lock:
                    if server._response_waiters:
                        break
                time.sleep(0.005)
            else:
                self.fail("first steer response waiter was not registered")

            second = threading.Thread(target=steer, args=("second",))
            second.start()
            time.sleep(0.05)
            with server._response_waiters_lock:
                self.assertEqual(len(server._response_waiters), 1)
            first.join(timeout=5)
            second.join(timeout=5)

        self.assertFalse(first.is_alive())
        self.assertFalse(second.is_alive())
        self.assertEqual(errors, [])

    def test_steer_timeout_removes_its_direct_response_waiter(self) -> None:
        with CodexAppServer(
            [sys.executable, "-u", "-c", FAKE_DELAYED_STEER_ACK_SERVER]
        ) as server:
            server.set_active_turn("thread_1", "turn_1")
            with (
                patch.object(
                    codex_app_server_module,
                    "CODEX_STEER_TIMEOUT_SECONDS",
                    0.05,
                ),
                self.assertRaises(codex_app_server_module.CodexTimeout),
            ):
                server.steer("redirect")
            with server._response_waiters_lock:
                self.assertEqual(server._response_waiters, {})
            server.clear_active_turn()


if __name__ == "__main__":
    unittest.main()
