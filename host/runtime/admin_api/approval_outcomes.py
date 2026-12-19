"""Deliver an approval outcome with its typed transcript notice."""

from http import HTTPStatus
from time import sleep
from typing import Any

from host.agent_messages import approval_message, approval_notice
from host.runtime.admin_api import workspace_proxy
from host.runtime.admin_api.errors import AGENT_FINISHING, AGENT_STARTING, ApiError
from host.runtime.core import host_errors

TERMINAL_STATUSES = frozenset({"executed", "failed", "denied"})

_MAX_PHASE_RETRIES = 2


def notify(record: dict[str, Any]) -> None:
    thread_id = record.get("origin_thread_id")
    if not thread_id or record.get("status") not in TERMINAL_STATUSES:
        return
    try:
        message = approval_message(record)
        notice = approval_notice(record)
        for attempt in range(_MAX_PHASE_RETRIES + 1):
            try:
                workspace_proxy.send_message(thread_id, message, notice=notice)
                return
            except ApiError as exc:
                # A timeout or other failure could follow provider acceptance.
                if (attempt == _MAX_PHASE_RETRIES or exc.status != HTTPStatus.CONFLICT
                        or exc.message not in (AGENT_STARTING, AGENT_FINISHING)):
                    raise
                sleep(1)
    except Exception as exc:
        # Notification failure must not obscure the completed approval or
        # invite re-execution.
        host_errors.report_warning("admin_api.approval_outcome", exc,
                                   context={"thread_id": thread_id})


def notify_push(push: dict[str, Any]) -> None:
    if not push.get("origin_thread_id"):
        return
    status = {"approved": "executed", "rejected": "denied", "failed": "failed"}.get(push["status"])
    if status is None:
        return
    notify({
        "origin_thread_id": push.get("origin_thread_id"),
        "approval_id": f"push-{push['id']}",
        "summary": "Git push",
        "status": status,
        "result": push.get("detail") or ("The push failed." if status == "failed" else ""),
    })
