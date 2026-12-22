"""Agent Chat smoke-test backend and UI checks."""

from __future__ import annotations

from http import HTTPStatus
from pathlib import Path
import re
import sys
import tempfile
from threading import Lock
from typing import Any, Callable

from host.session_options import public_session_options


ApiErrorFactory = Callable[[HTTPStatus, str], Exception]
HostApi = Callable[[str, str, dict[str, list[str]], Any], dict[str, Any]]
AGENT_CHAT_EVENT_PAGE = 6
WEBSITE_THREAD_ID = "thread-4"
ACTIVITY_THREAD_ID = "thread-5"
# Agent Chat surfaces a curated set of the host's seeded threads, a lived-in mix
# of runtimes and turn states: a shipped infra fix (codex, two completed turns),
# a design audit with a failed deploy (claude_code), an active incident (codex,
# running), a cancelled dependency audit (codex), and a finished docs cleanup
# (claude_code). The app-facing thread id must equal the host thread id, since
# event and archive routes query the host by it directly.
AGENT_CHAT_THREADS: dict[str, dict[str, Any]] = {
    thread_id: {"thread_id": thread_id, "name": name, "archived": False}
    for thread_id, name in (
        (WEBSITE_THREAD_ID, "website-redesign"),
        ("thread-1", "thread-1"),
        ("thread-2", "thread-2"),
        ("thread-3", "thread-3"),
        (ACTIVITY_THREAD_ID, "activity-heavy"),
        ("thread-6", "delegated-research"),
    )
}
AGENT_CHAT_THREADS["thread-6"]["spawned_by_thread_id"] = "thread-1"
SEEN_MESSAGE_SEQS: dict[str, int] = {}
SEEN_INITIALIZED = False
SEEN_LOCK = Lock()


DEMO_MODE = False


def configure_mock(*, demo_mode: bool) -> None:
    global DEMO_MODE
    DEMO_MODE = demo_mode


def _active_runtimes() -> list[str]:
    # Hermes is deliberately left deactivated so the smoke covers the gated
    # rendering for real; no journey selects it. Grok is active because a
    # journey does select it, and the composer disables options for runtimes
    # this list omits. Demo mode narrows further.
    return ["codex"] if DEMO_MODE else ["claude_code", "codex", "grok"]


def route_workspace_api(
    method: str,
    relative: str,
    query: dict[str, list[str]],
    body: Any,
    api_error: ApiErrorFactory,
    host_api: HostApi,
) -> dict[str, Any]:
    if method == "GET" and relative == "session-options":
        return {
            "session_options": dict(sorted(public_session_options().items())),
            "active_runtimes": _active_runtimes(),
        }
    if method == "GET" and relative == "threads":
        archived = (query.get("archived") or ["false"])[0] == "true"
        spawned = (query.get("spawned") or ["false"])[0] == "true"
        return {"threads": _list_threads(host_api, archived=archived, scheduled=False, spawned=spawned)}
    if method == "GET" and relative == "scheduled-agents":
        return {"threads": _list_threads(host_api, archived=False, scheduled=True)}
    match = re.fullmatch(r"threads/([^/]+)/seen", relative)
    if method == "POST" and match:
        thread_id = match.group(1)
        _require_agent_chat_thread(thread_id, api_error, include_archived=True)
        requested = body.get("message_seq") if isinstance(body, dict) else None
        if isinstance(requested, bool) or not isinstance(requested, int) or requested < 0:
            raise api_error(HTTPStatus.BAD_REQUEST, "invalid message_seq")
        detail = host_api("GET", f"/v1/threads/{thread_id}", {}, None)["thread"]
        with SEEN_LOCK:
            stored = max(
                SEEN_MESSAGE_SEQS.get(thread_id, 0),
                min(requested, int(detail.get("latest_message_seq") or 0)),
            )
            SEEN_MESSAGE_SEQS[thread_id] = stored
        return {"seen": {"message_seq": stored, "revision": 0}}
    match = re.fullmatch(r"threads/([^/]+)/events", relative)
    if method == "GET" and match:
        thread_id = match.group(1)
        _require_agent_chat_thread(thread_id, api_error, include_archived=True)
        if thread_id in _scheduled_threads():
            return {"events": []}
        include_activity = (query.get("activity") or ["true"])[0] == "true"
        event_types = [
            "thread.message",
            "thread.error",
            "thread.stopped",
            # Outside the activity filter, like the real backend.
            "thread.memory_cleared",
            "thread.notice",
        ]
        if include_activity:
            event_types.insert(1, "thread.activity")
        host_query = {
            "limit": [str(AGENT_CHAT_EVENT_PAGE)],
            "event_type": event_types,
        }
        host_query.update({
            key: query[key]
            for key in ("since", "before")
            if key in query
        })
        return host_api("GET", f"/v1/threads/{thread_id}/events", host_query, None)
    match = re.fullmatch(r"threads/([^/]+)/(archive|unarchive)", relative)
    if method == "POST" and match:
        thread_id, action = match.groups()
        _require_agent_chat_thread(thread_id, api_error, include_archived=True)
        AGENT_CHAT_THREADS[thread_id]["archived"] = action == "archive"
        return {"thread": dict(AGENT_CHAT_THREADS[thread_id])}
    match = re.fullmatch(r"threads/([^/]+)/name", relative)
    if method == "PUT" and match:
        thread_id = match.group(1)
        _require_agent_chat_thread(thread_id, api_error, include_archived=True)
        name = body.get("name", "").strip() if isinstance(body, dict) else ""
        if not name or len(name) > 100:
            raise api_error(HTTPStatus.BAD_REQUEST, "invalid thread name")
        scheduled = _scheduled_threads(include_deleted=True)
        if thread_id in scheduled:
            scheduled[thread_id]["name"] = name
            return {"thread": {"thread_id": thread_id, "name": name}}
        AGENT_CHAT_THREADS[thread_id]["name"] = name
        return {"thread": dict(AGENT_CHAT_THREADS[thread_id])}
    if method == "POST" and relative == "messages":
        scheduled = _scheduled_threads()
        if isinstance(body, dict) and (
            body.get("thread_id") in AGENT_CHAT_THREADS
            or body.get("thread_id") in scheduled
        ):
            thread_id = body["thread_id"]
            _require_agent_chat_thread(thread_id, api_error)
        elif isinstance(body, dict) and "thread_id" not in body:
            # Mirror the real backend: no thread_id means a new thread with
            # the next successive generated name.
            thread_id = _generate_thread_id()
        else:
            raise api_error(HTTPStatus.NOT_FOUND, "thread not found")
        host_request: dict[str, Any] = {"message": body.get("input_message", "")}
        for field in ("agent_runtime", "model", "effort"):
            if field in body:
                host_request[field] = body[field]
        if thread_id in scheduled and not all(field in host_request for field in ("agent_runtime", "model", "effort")):
            host_request.update({
                field: scheduled[thread_id][field]
                for field in ("agent_runtime", "model", "effort")
            })
        response = host_api("POST", f"/v1/threads/{thread_id}/messages", {}, host_request)
        if thread_id not in scheduled:
            AGENT_CHAT_THREADS.setdefault(
                thread_id,
                {"thread_id": thread_id, "name": thread_id, "archived": False},
            )
        return {"action": response["status"], "thread_id": thread_id}
    match = re.fullmatch(r"threads/([^/]+)/stop", relative)
    if method == "POST" and match:
        thread_id = match.group(1)
        _require_agent_chat_thread(thread_id, api_error, include_archived=True)
        return host_api("POST", f"/v1/threads/{thread_id}/stop", {}, body)
    match = re.fullmatch(r"threads/([^/]+)/clear-memory", relative)
    if method == "POST" and match:
        thread_id = match.group(1)
        # Clearing is a write, so an archived thread is refused here.
        _require_agent_chat_thread(thread_id, api_error)
        return host_api("POST", f"/v1/threads/{thread_id}/clear-memory", {}, body)
    raise api_error(HTTPStatus.NOT_FOUND, "mock app route not found")


def desktop_smoke(page: Any) -> None:
    from playwright.sync_api import expect

    new_chat = page.get_by_role("button", name="New chat", exact=True)
    expect(new_chat).to_be_visible()
    new_chat.click()
    expect(page.locator("#panel-workspace-chat")).to_be_visible()
    page.get_by_role("button", name="Home", exact=True).click()
    new_chat.click()
    expect(page.locator("#panel-workspace-chat")).to_be_visible()
    expect(page).to_have_url(re.compile(r"#chat/new$"))
    frame = page.locator("#panel-workspace-chat")

    expect(frame.locator(".app-frame-title")).to_have_text("Agent Chat")
    expect(frame.locator("#status")).to_be_hidden()
    # The host sidebar owns the lived-in list across runtimes and turn states.
    expect(page.locator("#chat-nav-items")).to_contain_text("website-redesign")
    expect(page.locator("#chat-nav-items")).to_contain_text("thread-1")
    website_nav = page.locator(
        f"#chat-nav-items [data-action='open-chat'][data-item-id='{WEBSITE_THREAD_ID}']"
    )
    expect(website_nav.locator(".workspace-nav-meta")).to_have_text(
        "Claude Code · claude-opus-5-6 · high"
    )
    thread_nav = page.locator(
        "#chat-nav-items [data-action='open-chat'][data-item-id='thread-1']"
    )
    expect(thread_nav.locator(".workspace-nav-meta")).to_have_text(
        "Codex · gpt-6.3-astra · high"
    )
    expect(website_nav.locator(".workspace-nav-error[aria-label='Agent error']")).to_have_count(1)
    expect(thread_nav.locator(".workspace-nav-error")).to_have_count(0)
    expect(page.locator(
        "#chat-nav-items [data-action='open-chat'][data-item-id='thread-3'] .workspace-nav-error"
    )).to_have_count(0)
    expect(page.locator(
        "#chat-nav-items [data-action='open-chat'][data-item-id='thread-2'] .workspace-nav-running"
    )).to_have_count(1)
    expect(frame.locator(
        f".thread-item[data-thread-id='{WEBSITE_THREAD_ID}'] .thread-dot.error[aria-label='Agent error']"
    )).to_have_count(1)

    spawned_nav = page.locator(
        "#spawned-agents-nav-items [data-action='open-chat'][data-item-id='thread-6']"
    )
    spawned_toggle = page.locator('[data-action="toggle-spawned-agents"]')
    expect(spawned_toggle).to_have_text("Expand")
    expect(spawned_toggle).to_have_attribute("aria-expanded", "false")
    expect(spawned_nav).to_be_hidden()
    expect(page.locator('[data-action="show-spawned-archive"]')).to_have_count(0)
    spawned_toggle.click()
    expect(spawned_toggle).to_have_text("Collapse")
    expect(spawned_toggle).to_have_attribute("aria-expanded", "true")
    expect(spawned_nav).to_be_visible()
    expect(spawned_nav).to_contain_text("Spawned by thread-1")
    expect(spawned_nav).to_contain_text("delegated-research")
    expect(page.locator("#chat-nav-items [data-item-id='thread-6']")).to_have_count(0)
    spawned_toggle.click()
    expect(spawned_nav).to_be_hidden()
    spawned_toggle.click()
    page.evaluate("window.KernHost.api('POST', '/v1/workspace/chat/threads/thread-6/archive', {})")
    page.evaluate("window.KernHost.refreshNavigation()")
    expect(spawned_nav).to_have_count(0)
    page.evaluate("window.KernHost.api('POST', '/v1/workspace/chat/threads/thread-6/unarchive', {})")
    page.evaluate("window.KernHost.refreshNavigation()")
    expect(spawned_nav).to_be_visible()
    spawned_nav.click()
    expect(frame.locator(".thread-title")).to_have_text("delegated-research")
    expect(frame.locator("#new-thread")).to_be_hidden()
    expect(frame.locator("#thread-memory")).to_be_visible()
    expect(frame.locator("#clear-memory")).to_be_visible()
    expect(frame.locator("#archive-thread")).to_be_visible()
    expect(frame.get_by_role("switch", name="Activity", exact=True)).to_be_visible()

    _open_host_thread(page, WEBSITE_THREAD_ID)
    expect(frame.locator(".thread-title")).to_have_text("website-redesign")
    expect(page).to_have_url(re.compile(rf"#chat/{WEBSITE_THREAD_ID}$"))
    # Desktop uses the host sidebar, so the equivalent in-frame control is
    # hidden here; dispatch its registered action directly.
    frame.locator("#new-thread").evaluate("button => button.click()")
    expect(page).to_have_url(re.compile(r"#chat/new$"))
    page.go_back()
    expect(frame.locator(".thread-title")).to_have_text("website-redesign")
    page.reload(wait_until="domcontentloaded")
    expect(page.locator("#panel-workspace-chat")).to_be_visible()
    expect(frame.locator(".thread-title")).to_have_text("website-redesign")
    expect(page).to_have_url(re.compile(rf"#chat/{WEBSITE_THREAD_ID}$"))
    # Opening the thread acknowledges its activity asynchronously. Wait for
    # that write before archiving, so the archived-list assertion sees it.
    expect(website_nav.locator(".workspace-nav-unseen")).to_have_count(0)
    page.evaluate(
        f"""() => window.KernHost.api(
          "POST",
          "/v1/workspace/chat/threads/{WEBSITE_THREAD_ID}/archive",
          {{}},
        )"""
    )
    page.evaluate("window.KernChat.refresh()")
    expect(frame.locator(".thread-title")).to_have_text("New thread")
    expect(page).to_have_url(re.compile(r"#chat/new$"))
    page.locator('[data-action="show-chat-archive"]').click()
    archived_nav = page.locator(
        f"#chat-nav-items [data-action='open-chat'][data-item-id='{WEBSITE_THREAD_ID}']"
    )
    expect(archived_nav).to_be_visible()
    expect(archived_nav.locator(".workspace-nav-unseen")).to_have_count(0)
    page.locator('[data-action="show-chat-archive"]').click()
    expect(archived_nav).to_have_count(0)
    page.evaluate(
        f"""() => window.KernHost.api(
          "POST",
          "/v1/workspace/chat/threads/{WEBSITE_THREAD_ID}/unarchive",
          {{}},
        )"""
    )
    page.evaluate("window.KernHost.refreshNavigation()")
    _open_host_thread(page, WEBSITE_THREAD_ID)
    expect(page).to_have_url(re.compile(rf"#chat/{WEBSITE_THREAD_ID}$"))
    page.get_by_role("button", name="Home", exact=True).click()
    expect(page).to_have_url(re.compile(r"#home$"))
    page.go_back()
    expect(page.locator("#panel-workspace-chat")).to_be_visible()
    expect(frame.locator(".thread-title")).to_have_text("website-redesign")
    frame.locator("#archived-toggle").evaluate("button => button.click()")
    expect(frame.locator(".thread-title")).to_have_text("Archived threads")
    expect(page).to_have_url(re.compile(r"#chat/new$"))
    _open_host_thread(page, WEBSITE_THREAD_ID)
    expect(frame.get_by_role("switch", name="Activity", exact=True)).to_be_visible()
    expect(frame.locator("#new-task-runtime")).to_have_value("claude_code")
    expect(frame.locator("#new-task-runtime")).to_be_enabled()
    # A provider the operator has not activated is hidden and unusable.
    hermes = frame.locator("#new-task-runtime option[value='hermes']")
    expect(hermes).to_have_text("Hermes (not activated)")
    if not hermes.evaluate("option => option.hidden"):
        raise AssertionError("a deactivated runtime must be hidden")
    if not hermes.evaluate("option => option.disabled"):
        raise AssertionError("a deactivated runtime must not be selectable")
    expect(
        frame.locator("#new-task-runtime option[value='codex']")
    ).to_have_text("Codex")
    fable = frame.locator("#new-task-model option[value='claude-fable-5-2']")
    expect(fable).to_have_text("Fable 5.2")
    expect(frame.locator("#new-task-model option[value='claude-opus-5-6']")).to_have_text("Opus 5.6")
    expect(frame.locator("#new-task-model option[value='claude-opus-5']")).to_have_count(0)
    expect(frame.locator("#new-task-model option[value='claude-opus-5-5']")).to_have_count(0)
    frame.locator("#new-task-model").select_option("claude-fable-5-2")
    expect(frame.locator("#session-change-warning")).to_be_visible()
    expect(frame.locator("#session-change-warning")).to_contain_text(
        "provider cache reads will be invalidated"
    )
    frame.locator("#new-task-model").select_option("claude-opus-5-6")
    expect(frame.locator("#session-change-warning")).to_be_hidden()
    frame.get_by_role("button", name="Rename thread", exact=True).click()
    expect(frame.get_by_role("dialog", name="Rename thread")).to_be_visible()
    frame.locator("#rename-thread-input").fill("Website refresh")
    frame.locator("#rename-thread-form").get_by_role("button", name="Save").click()
    expect(frame.locator(".thread-title")).to_have_text("Website refresh")
    expect(page.locator("#chat-nav-items")).to_contain_text("Website refresh")
    frame.get_by_role("button", name="Rename thread", exact=True).click()
    frame.locator("#rename-thread-input").fill("website-redesign")
    frame.locator("#rename-thread-form").get_by_role("button", name="Save").click()
    expect(frame.locator(".thread-title")).to_have_text("website-redesign")
    # Clearing working memory makes the boundary the visible start of Chat.
    # Retained events still exist for audit/history APIs, but the prior
    # transcript and its older-history control must disappear from this UI.
    expect(frame.locator("#thread-detail")).to_contain_text("Audit the marketing site")
    frame.get_by_role("switch", name="Activity", exact=True).click()
    page.once("dialog", lambda dialog: dialog.accept())
    frame.get_by_role("button", name="Clear working memory", exact=True).click()
    expect(frame.locator("#thread-detail")).to_contain_text("Working memory cleared")
    expect(frame.locator("#thread-detail")).to_contain_text(
        "Earlier messages are hidden and are no longer sent to it"
    )
    expect(frame.locator("#thread-detail")).not_to_contain_text("Audit the marketing site")
    expect(frame.get_by_role("button", name="Load earlier messages")).to_be_hidden()

    # The desktop instruction line is centered beneath the composer instead
    # of following the prompt's asymmetric inner padding.
    composer_box = frame.locator("#composer").bounding_box()
    hint = frame.locator("#composer-hint")
    hint_box = hint.bounding_box()
    hint_alignment = hint.evaluate(
        "element => getComputedStyle(element).textAlign"
    )
    if not composer_box or not hint_box:
        raise AssertionError("composer or instruction line is not visible")
    composer_center = composer_box["x"] + composer_box["width"] / 2
    hint_center = hint_box["x"] + hint_box["width"] / 2
    if hint_alignment != "center" or abs(composer_center - hint_center) > 1:
        raise AssertionError(
            "composer instruction line is not centered beneath the composer: "
            f"composer={composer_box}, hint={hint_box}, text_align={hint_alignment}"
        )
    frame.get_by_role("switch", name="Activity", exact=True).click()
    expect(frame.locator("#thread-detail")).to_contain_text("Working memory cleared")
    expect(frame.locator("#thread-detail")).not_to_contain_text("Push the responsive fixes")

    # Unsent text belongs to its thread and returns when the operator switches
    # back, rather than leaking into whichever thread is selected next.
    frame.locator("#new-task").fill("Website-specific unsent draft")
    _open_host_thread(page, "thread-1")
    expect(frame.locator("#new-task")).to_have_value("")
    frame.locator("#new-task").fill("Thread-one unsent draft")
    _open_host_thread(page, WEBSITE_THREAD_ID)
    expect(frame.locator("#new-task")).to_have_value("Website-specific unsent draft")
    frame.locator("#new-task").fill("")
    _open_host_thread(page, "thread-1")
    expect(frame.locator("#new-task")).to_have_value("Thread-one unsent draft")
    frame.locator("#new-task").fill("")

    _start_host_chat(page)
    expect(frame.locator(".thread-title")).to_have_text("New thread")
    page.evaluate(
        """() => {
          const nativeApi = window.KernHost.api;
          window.KernHost.api = (method, path, body) => {
            if (method !== "POST" || path !== "/v1/workspace/chat/messages") {
              return nativeApi(method, path, body);
            }
            return new Promise((resolve, reject) => {
              window.__releaseSlowNewChat = () => {
                window.KernHost.api = nativeApi;
                return nativeApi(method, path, body).then(resolve, reject);
              };
            });
          };
        }"""
    )
    frame.locator("#new-task").fill("slow new thread")
    frame.get_by_role("button", name="Send").click()
    page.wait_for_function("() => typeof window.__releaseSlowNewChat === 'function'")
    page.get_by_role("button", name="Home", exact=True).click()
    page.evaluate("window.__releaseSlowNewChat()")
    page.wait_for_timeout(150)
    expect(page.locator("#panel-home")).to_be_visible()
    expect(page).to_have_url(re.compile(r"#home$"))
    _start_host_chat(page)
    expect(frame.locator(".thread-title")).to_have_text("New thread")
    page.evaluate(
        """() => {
          const nativeApi = window.KernHost.api;
          window.KernHost.api = (method, path, body) => {
            if (method !== "POST" || path !== "/v1/workspace/chat/messages") {
              return nativeApi(method, path, body);
            }
            return new Promise((resolve, reject) => {
              window.__releaseReplacedNewChat = () => {
                window.KernHost.api = nativeApi;
                return nativeApi(method, path, body).then(resolve, reject);
              };
            });
          };
        }"""
    )
    frame.locator("#new-task").fill("superseded new thread")
    frame.get_by_role("button", name="Send").click()
    page.wait_for_function("() => typeof window.__releaseReplacedNewChat === 'function'")
    _start_host_chat(page)
    expect(page).to_have_url(re.compile(r"#chat/new$"))
    page.evaluate("window.__releaseReplacedNewChat()")
    page.wait_for_timeout(150)
    expect(frame.locator(".thread-title")).to_have_text("New thread")
    expect(frame.locator("#new-task")).to_have_value("")
    expect(page).to_have_url(re.compile(r"#chat/new$"))
    # The operator never types a thread id: the composer has no thread field
    # and the backend generates the next successive name on send.
    expect(frame.locator("#new-task-thread")).to_have_count(0)
    upload_requests = []
    page.on(
        "request",
        lambda request: upload_requests.append(request.url)
        if "/v1/agent-files/upload?" in request.url
        else None,
    )
    with page.expect_file_chooser() as chooser:
        frame.get_by_role("button", name="Attach files").click()
    chooser.value.set_files([
        {
            "name": "reference image.png",
            "mimeType": "image/png",
            "buffer": b"mock-image-bytes",
        },
        {
            "name": "notes.txt",
            "mimeType": "text/plain",
            "buffer": b"remove me",
        },
        {
            "name": "brief.pdf",
            "mimeType": "application/pdf",
            "buffer": b"mock-pdf-bytes",
        },
    ])
    expect(frame.locator("#attachments .attachment")).to_have_count(3)
    expect(frame.locator("#attachments")).to_contain_text("reference image.png")
    expect(frame.locator("#attachments")).to_contain_text("brief.pdf")
    frame.get_by_role("button", name="Remove notes.txt").click()
    expect(frame.locator("#attachments .attachment")).to_have_count(2)
    expect(frame.locator("#attachments")).not_to_contain_text("notes.txt")
    assert upload_requests == [], "selecting and removing attachments must not upload them before Send"
    frame.locator("#new-task").fill("agent workspace smoke task")
    frame.locator("#new-task-runtime").select_option("grok")
    expect(frame.locator("#new-task-model")).to_have_value("grok-4.7")
    expect(frame.locator("#new-task-model option")).to_have_count(1)
    expect(frame.locator("#new-task-effort option")).to_have_count(2)
    expect(frame.locator("#new-task-effort")).to_contain_text("Xhigh")
    frame.locator("#new-task-runtime").select_option("codex")
    expect(frame.locator("#new-task-model option")).to_have_count(3)
    expect(frame.locator("#new-task-model option[value='gpt-6.2-sol']")).to_have_count(1)
    expect(frame.locator("#new-task-model option[value='gpt-6.2-astra']")).to_have_count(0)
    frame.locator("#new-task-model").select_option("gpt-6.3-astra")
    frame.locator("#new-task-effort").select_option("persistent")
    expect(frame.locator("#new-task-effort option:checked")).to_have_text("Persistent")
    frame.locator("#new-task-model").select_option("gpt-6.2-sol")
    expect(frame.locator("#new-task-effort option[value='persistent']")).to_have_count(0)
    frame.locator("#new-task-model").select_option("gpt-6-luna")
    expect(frame.locator("#new-task-effort option")).to_have_text(["High", "Max"])
    expect(frame.locator("#new-task-effort option[value=ultra]")).to_have_count(0)
    frame.locator("#new-task-effort").select_option("max")
    frame.get_by_role("button", name="Send").click()
    expect(frame.locator("#status")).to_contain_text("This request could not be completed. Please try again.")
    expect(frame.locator(".thread-title")).to_have_text("New thread")
    expect(frame.locator("#new-task")).to_have_value("agent workspace smoke task")
    assert len(upload_requests) == 2, "the first Send must stop after the second attachment fails"
    expect(page.locator("#overload-status")).to_be_hidden(timeout=15000)
    assert len(upload_requests) == 2, "recovery must not replay an upload or send"
    frame.get_by_role("button", name="Send").click()
    expect(frame.locator("#status")).to_be_hidden()
    expect(frame.locator(".thread-title")).to_have_text(re.compile(r"^thread-[0-9]+$"))
    assert len(upload_requests) == 3, "retry must upload only the unfinished attachment"
    assert sum("reference%20image.png" in url for url in upload_requests) == 1
    assert sum("brief.pdf" in url for url in upload_requests) == 2
    generated_thread = frame.locator(".thread-title").inner_text()
    expect(frame.locator("#thread-detail")).to_contain_text("agent workspace smoke task")
    expect(frame.locator("#thread-detail")).to_contain_text(
        "[User-uploaded file: user-files/20260722T120000.000000Z_reference image.png]"
    )
    expect(frame.locator("#thread-detail")).to_contain_text(
        "[User-uploaded file: user-files/20260722T120000.000000Z_brief.pdf]"
    )
    expect(frame.locator("#thread-detail")).not_to_contain_text("notes.txt")
    with tempfile.TemporaryDirectory() as temporary_directory:
        oversized = Path(temporary_directory) / "oversized.bin"
        with oversized.open("wb") as file:
            file.truncate(25 * 1024 * 1024 + 1)
        with page.expect_file_chooser() as chooser:
            frame.get_by_role("button", name="Attach files").click()
        chooser.value.set_files(str(oversized))
        expect(frame.locator("#attachments")).to_contain_text("25 MiB max")
        expect(frame.get_by_role("button", name="Send")).to_be_disabled()
        assert len(upload_requests) == 3, "an oversized selection must not start an upload"
        frame.get_by_role("button", name="Remove oversized.bin").click()
        expect(frame.locator("#attachments")).to_be_hidden()
        expect(frame.get_by_role("button", name="Send")).to_be_enabled()
    with page.expect_file_chooser() as chooser:
        frame.get_by_role("button", name="Attach files").click()
    chooser.value.set_files(
        [
            {
                "name": f"extra-{index}.txt",
                "mimeType": "text/plain",
                "buffer": b"extra",
            }
            for index in range(11)
        ]
    )
    expect(frame.locator("#status")).to_have_text("You can attach up to 10 files.")
    expect(frame.locator("#attachments")).to_be_hidden()
    assert len(upload_requests) == 3, "too many selections must not start an upload"
    # Let the turn the previous Send started finish before sending again. A
    # message delivered into a running turn only steers it and inherits its
    # remaining wall clock, which can run out midway through the archive
    # refusal below; sending into an idle thread starts a fresh turn whose full
    # duration covers the few round trips that follow.
    expect(frame.locator("#composer-running")).to_be_hidden(timeout=25_000)
    frame.locator(".thread-user .md-open-file").first.click()
    expect(page.locator("#panel-files")).to_be_visible()
    expect(page.locator("#file-viewer-title")).to_have_text(
        "/user-files/20260722T120000.000000Z_reference image.png"
    )
    expect(page.locator("#file-image")).to_be_visible()
    _open_host_thread(page, generated_thread)
    frame.locator("#new-task").fill("agent workspace smoke follow up")
    frame.get_by_role("button", name="Send").click()
    expect(frame.locator("#thread-detail")).to_contain_text("agent workspace smoke follow up")
    # A running thread cannot be archived (UX-014): archiving would hide it
    # while the turn kept going, with Stop out of reach. Stop it first. The
    # send above always starts a turn, so this is a state to wait for rather
    # than a condition to sample: an is_visible() branch here would skip the
    # refusal silently, or arm the dialog handler below for a Stop button that
    # is no longer there.
    expect(frame.locator("#composer-running")).to_be_visible()
    frame.get_by_role("button", name="Archive", exact=True).click()
    expect(frame.locator("#status")).to_have_text(
        "Stop the agent before archiving this thread."
    )
    page.once("dialog", lambda dialog: dialog.accept())
    frame.locator("#composer-running").get_by_role("button", name="Stop").click()
    expect(frame.locator("#composer-running")).to_be_hidden()
    page.evaluate(
        """threadId => {
          const nativeApi = window.KernHost.api;
          const archivePath = `/v1/workspace/chat/threads/${encodeURIComponent(threadId)}/archive`;
          window.KernHost.api = (method, path, body) => {
            if (method !== "POST" || path !== archivePath) return nativeApi(method, path, body);
            return new Promise((resolve, reject) => {
              window.__releaseSlowThreadArchive = () => {
                window.KernHost.api = nativeApi;
                return nativeApi(method, path, body).then(resolve, reject);
              };
            });
          };
        }""",
        generated_thread,
    )
    frame.get_by_role("button", name="Archive", exact=True).click()
    page.wait_for_function("() => typeof window.__releaseSlowThreadArchive === 'function'")
    page.get_by_role("button", name="Home", exact=True).click()
    page.evaluate("window.__releaseSlowThreadArchive()")
    expect(page.locator("#chat-nav-items")).not_to_contain_text(generated_thread)
    expect(page.locator("#panel-home")).to_be_visible()
    expect(page).to_have_url(re.compile(r"#home$"))
    _toggle_host_chat_archive(page)
    expect(page.locator("#chat-nav-items")).to_contain_text(generated_thread)
    _open_host_thread(page, generated_thread)
    expect(frame.locator("#composer")).to_be_hidden()
    expect(frame.get_by_role("button", name="Unarchive")).to_be_visible()
    frame.get_by_role("button", name="Unarchive").click()
    expect(page.locator("#chat-nav-items")).not_to_contain_text(generated_thread)
    _toggle_host_chat_archive(page)
    expect(page.locator("#chat-nav-items")).to_contain_text(generated_thread)
    _open_host_thread(page, generated_thread)
    # A new thread opens on the first active runtime's named default configuration,
    # however it was started. The thread open here runs gpt-6-luna at max, and neither its
    # model nor its effort may carry into a thread started from the host
    # navigation, which reaches the composer through a different control than
    # the in-frame button.
    expect(frame.locator("#new-task-model")).to_have_value("gpt-6-luna")
    expect(frame.locator("#new-task-effort")).to_have_value("max")
    _start_host_chat(page)
    expect(frame.locator("#new-task-runtime")).to_have_value("codex")
    expect(frame.locator("#new-task-model")).to_have_value("gpt-6.3-astra")
    expect(frame.locator("#new-task-effort")).to_have_value("high")
    expect(frame.locator("#new-task-effort option")).to_have_text([
        "High", "Max", "Ultra", "Persistent", "High Fast", "High Ultrafast",
    ])
    frame.locator("#new-task-effort").select_option("high-ultrafast")
    expect(frame.locator("#new-task-effort")).to_have_value("high-ultrafast")
    frame.locator("#new-task-effort").select_option("high-fast")
    expect(frame.locator("#new-task-effort")).to_have_value("high-fast")
    # A new thread uses the named default for its runtime.
    frame.locator("#new-task-runtime").select_option("claude_code")
    expect(frame.locator("#new-task-model")).to_have_value("claude-opus-5-6")
    expect(frame.locator("#new-task-effort")).to_have_value("high")
    _open_host_thread(page, generated_thread)
    _assert_single_scroll(page, frame, "Chat workspace (desktop)")


def mobile_smoke(page: Any) -> None:
    from playwright.sync_api import expect

    _start_host_chat(page)
    expect(page.locator("#panel-workspace-chat")).to_be_visible()
    frame = page.locator("#panel-workspace-chat")
    _open_mobile_host_navigation(page)
    expect(page.locator("#chat-nav-items")).to_contain_text("website-redesign")
    expect(page.locator("#chat-nav-items")).to_contain_text("thread-1")
    expect(page.locator("#chat-nav-items")).to_contain_text("thread-2")
    # The drawer intentionally sits above the full-screen backdrop. Click its
    # exposed right edge rather than Playwright's center point, which is under
    # the drawer on a 390px viewport.
    page.locator("#nav-backdrop").click(position={"x": 380, "y": 400})
    _open_host_thread(page, "thread-1")
    expect(frame.locator("#thread-detail")).to_contain_text("Document the theming setup")
    _assert_mobile_header_and_navigation(page, frame)
    _assert_frame_no_horizontal_overflow(frame, "Chat workspace")
    _assert_single_scroll(page, frame, "Chat workspace (mobile)")
    _assert_initial_tail(frame)
    _assert_older_history_survives_refresh(page, frame)
    _load_older_history(page, frame, expected_turns=5)
    _assert_full_message_stream(frame)
    _assert_mobile_chat_scrolling(page, frame)
    _assert_thread_switch_opens_latest(page, frame)
    _assert_rich_activity_stream(page, frame)
    _assert_mobile_composer_ergonomics(frame)
    _assert_mobile_keyboard_viewport_recovery(page, frame)
    _assert_mobile_running_message(page, frame)
    _assert_mobile_send_flow(page, frame)
    _assert_long_message_has_no_horizontal_overflow(frame)


def _open_mobile_host_navigation(page: Any) -> None:
    from playwright.sync_api import expect

    toggle = page.locator("#mobile-nav-toggle")
    if not toggle.is_visible():
        return
    toggle.click()
    expect(page.locator("#sidebar")).to_have_class(re.compile(r"mobile-open"))


def _assert_mobile_header_and_navigation(page: Any, frame: Any) -> None:
    """Thread identity stays usable and the host drawer fills an app viewport."""
    from playwright.sync_api import expect

    original_viewport = page.viewport_size
    assert original_viewport is not None
    try:
        for width in (original_viewport["width"], 320):
            page.set_viewport_size({**original_viewport, "width": width})
            _assert_mobile_header_layout(frame)
    finally:
        page.set_viewport_size(original_viewport)

    frame.get_by_role("button", name="Rename thread", exact=True).click()
    rename_input = frame.locator("#rename-thread-input")
    expect(frame.get_by_role("dialog", name="Rename thread")).to_be_visible()
    if rename_input.evaluate("element => parseFloat(getComputedStyle(element).fontSize)") < 16:
        raise AssertionError("mobile thread rename input would trigger iOS focus zoom")
    frame.locator("#rename-thread-cancel").click()

    _open_mobile_host_navigation(page)
    drawer = page.locator("#sidebar").bounding_box()
    viewport_height = page.evaluate("() => window.innerHeight")
    if not drawer or abs(drawer["y"]) > 1 or abs(drawer["height"] - viewport_height) > 1:
        raise AssertionError(
            f"Chat host navigation does not fill the viewport: {drawer}, viewport={viewport_height}"
        )
    page.locator("#nav-backdrop").click(position={"x": 380, "y": 400})


def _assert_mobile_header_layout(frame: Any) -> None:
    from playwright.sync_api import expect

    expect(frame.locator(".thread-title")).to_be_visible()
    expect(frame.locator(".thread-title")).to_have_text("thread-1")
    expect(frame.get_by_role("button", name="Rename thread", exact=True)).to_be_visible()
    title = frame.locator(".thread-title")
    if title.evaluate("element => element.scrollWidth > element.clientWidth"):
        raise AssertionError("mobile Chat header clipped a short thread title")
    header_overflow = frame.locator(".chat-head").evaluate(
        "element => element.scrollWidth - element.clientWidth"
    )
    if header_overflow > 1:
        raise AssertionError(f"mobile Chat header overflows by {header_overflow}px")
    header_padding_top = frame.locator(".chat-head").evaluate(
        "element => parseFloat(getComputedStyle(element).paddingTop)"
    )
    if header_padding_top > 12:
        raise AssertionError(
            f"nested Chat header reapplied the device safe area: {header_padding_top}px"
        )
    header_box = frame.locator(".chat-head").bounding_box()
    title_box = frame.locator(".chat-head-title").bounding_box()
    actions_box = frame.locator(".chat-head-actions").bounding_box()
    if not header_box or not title_box or not actions_box:
        raise AssertionError("mobile Chat header controls are not visible")
    if header_box["height"] > 160:
        raise AssertionError(f"mobile Chat header is too tall: {header_box}")
    # The growing action list may wrap below the title, but must never cover
    # it or place controls outside the header, including on a 320px phone.
    separated = (
        title_box["x"] + title_box["width"] <= actions_box["x"] + 1
        or title_box["y"] + title_box["height"] <= actions_box["y"] + 1
    )
    if not separated:
        raise AssertionError(
            f"mobile Chat title overlaps actions: title={title_box}, actions={actions_box}"
        )
    for button in frame.locator(".chat-head-actions > button:visible").all():
        expect(button).to_be_in_viewport()
        box = button.bounding_box()
        if not box or box["height"] < 44:
            raise AssertionError(f"mobile Chat action lost its touch target: {box}")
        if (box["x"] < header_box["x"] - 1
                or box["x"] + box["width"] > header_box["x"] + header_box["width"] + 1
                or box["y"] + box["height"] > header_box["y"] + header_box["height"] + 1):
            raise AssertionError(f"mobile Chat action escaped the header: {box}")


def _open_host_thread(page: Any, thread_id: str) -> None:
    from playwright.sync_api import expect

    _open_mobile_host_navigation(page)
    thread = page.locator(
        f"#chat-nav-items .workspace-nav-item[data-item-id='{thread_id}']"
    )
    expect(thread).to_be_visible()
    thread.click()
    expect(page.locator("#panel-workspace-chat")).to_be_visible()


def _start_host_chat(page: Any) -> None:
    from playwright.sync_api import expect

    _open_mobile_host_navigation(page)
    page.get_by_role("button", name="New chat", exact=True).click()
    expect(page.locator("#panel-workspace-chat")).to_be_visible()


def _toggle_host_chat_archive(page: Any) -> None:
    from playwright.sync_api import expect

    _open_mobile_host_navigation(page)
    toggle = page.locator('[data-action="show-chat-archive"]')
    expect(toggle).to_be_visible()
    toggle.click()
    expect(page.locator("#panel-home")).to_be_visible()


def _assert_initial_tail(frame: Any) -> None:
    """Opening a long thread preloads three bounded pages at the bottom."""
    from playwright.sync_api import expect

    expect(frame.get_by_role("button", name="Load earlier messages")).to_be_visible()
    metrics = frame.locator("#chat-scroll").evaluate(
        "element => [element.scrollHeight, element.clientHeight, element.scrollTop]"
    )
    scroll_height, client_height, scroll_top = metrics
    # A mounted surface can be tall enough for the preloaded tail to fit
    # exactly. The earlier-history button above proves a cursor remains; only
    # assert that the current tail is positioned at its newest edge.
    if scroll_top < max(0, scroll_height - client_height) - 2:
        raise AssertionError(f"opening a thread did not land at the newest preloaded history: {metrics}")


def _assert_older_history_survives_refresh(page: Any, frame: Any) -> None:
    """A periodic refresh must not discard an in-flight backward page."""
    from playwright.sync_api import expect

    loader = frame.locator("#history-loader")
    button = frame.locator("#load-earlier")
    expect(button).to_be_enabled()
    before = loader.get_attribute("data-oldest-seq")
    page.evaluate("""() => {
      const original = window.KernHost.api;
      const race = { original, release: null, intercepted: false };
      window.__olderPageRace = race;
      window.KernHost.api = (method, path, body) => {
        if (method === 'GET' && path.includes('/events?')
            && path.includes('before=') && !race.intercepted) {
          race.intercepted = true;
          return new Promise((resolve, reject) => {
            race.release = () => original(method, path, body).then(resolve, reject);
          });
        }
        return original(method, path, body);
      };
    }""")
    button.click()
    page.wait_for_function("() => typeof window.__olderPageRace?.release === 'function'")
    page.evaluate("""async () => {
      const race = window.__olderPageRace;
      try {
        await window.KernChat.refresh();
        await race.release();
      } finally {
        window.KernHost.api = race.original;
        delete window.__olderPageRace;
      }
    }""")
    expect(loader).not_to_have_attribute("data-oldest-seq", before)


def _load_older_history(page: Any, frame: Any, *, expected_turns: int) -> None:
    """Exercise backward pagination until the seeded thread is fully loaded."""
    from playwright.sync_api import TimeoutError as PlaywrightTimeoutError, expect

    button = frame.locator("#load-earlier")
    loader = frame.locator("#history-loader")
    # Selecting a thread updates its title before the initial event requests
    # complete. Wait for a real cursor so a hidden loader means the three-page
    # preload exhausted history, rather than merely not having started yet.
    expect(loader).to_have_attribute("data-oldest-seq", re.compile(r"\d+"))
    for _ in range(100):
        # Automatic loading can be in flight as the scroll position settles.
        # Wait for it to finish, then capture the cursor and click atomically.
        ready = page.wait_for_function("""() => {
          const root = document.querySelector('#panel-workspace-chat')?.shadowRoot;
          const loader = root?.querySelector('#history-loader');
          const button = root?.querySelector('#load-earlier');
          if (!loader || !button) return false;
          if (loader.hidden) return {done: true};
          return !button.disabled && loader.dataset.oldestSeq
            ? {before: loader.dataset.oldestSeq} : false;
        }""").json_value()
        if ready.get("done"):
            break
        before = ready["before"]
        clicked = button.evaluate("""(button, before) => {
          const loader = button.closest('#history-loader');
          if (loader.hidden || button.disabled || loader.dataset.oldestSeq !== before) return false;
          button.click();
          return true;
        }""", before)
        if not clicked:
            continue
        try:
            page.wait_for_function("""before => {
              const root = document.querySelector('#panel-workspace-chat')?.shadowRoot;
              const loader = root?.querySelector('#history-loader');
              const button = root?.querySelector('#load-earlier');
              if (!loader || !button) return false;
              return loader.hidden || (loader.dataset.oldestSeq !== before && !button.disabled);
            }""", arg=before, timeout=15000)
        except PlaywrightTimeoutError as exc:
            status = frame.locator("#status").inner_text()
            raise AssertionError(
                f"older history did not advance from cursor {before}; "
                f"now {loader.get_attribute('data-oldest-seq')}; status: {status}"
            ) from exc
    expect(button).to_be_hidden()
    # count() is a point-in-time sample and the history pane is patched entry
    # by entry, so wait for the last expected entry to exist before counting.
    expect(frame.locator("#thread-detail .thread-entry").nth(expected_turns - 1)).to_be_attached()
    entry_count = frame.locator("#thread-detail .thread-entry").count()
    if entry_count < expected_turns:
        raise AssertionError(
            f"fully loaded history has only {entry_count} entries; expected at least {expected_turns}"
        )


def _assert_full_message_stream(frame: Any) -> None:
    """The flat thread renders every message in chronological order."""
    from playwright.sync_api import expect

    history = frame.locator("#thread-detail")
    # Interim agent progress from the seeded stream.
    expect(history).to_contain_text("Reproduced the flash with CPU throttling")
    expect(history.locator(".thread-user", has_text="scrollbar matches")).to_have_count(1)
    # Identical accepted messages remain distinct chronological entries; the
    # flat renderer must not deduplicate a later live message against the
    # original request.
    expect(history.locator(
        ".thread-user",
        has_text="The toggle still flashes light theme for a frame on a cold load. Fix the flash.",
    )).to_have_count(2)
    # The final answer still lands after the interim stream.
    expect(history).to_contain_text("no flash in 20 cold loads")


def _assert_rich_activity_stream(page: Any, frame: Any) -> None:
    """Every provider-neutral activity kind receives its distinct rich card."""
    from playwright.sync_api import expect

    history = frame.locator("#thread-detail")
    toggle = frame.get_by_role("switch", name="Activity", exact=True)
    expect(toggle).to_have_attribute("aria-checked", "false")
    expect(toggle).to_have_attribute("title", "Show agent activity")
    toggle.click()
    expect(toggle).to_have_attribute("aria-checked", "true")
    expect(toggle).to_have_attribute("title", "Hide agent activity")
    expected = {
        "reasoning": ("Reasoning", "Reasoning"),
        "plan": ("Fix first-paint ordering", "Plan"),
        "command": ("npm test", "Command"),
        "file_change": ("File changes", "File change"),
        "tool": ("Tool: browser", "Tool"),
        "agent": ("Sub-agent activity", "Sub-agent"),
        "search": ("Web search", "Search"),
        "image": ("Viewed image", "Image"),
        "wait": ("Waiting for cold load", "Wait"),
        "status": ("Browser session initialized", "Status"),
    }
    for kind, (title, label) in expected.items():
        card = history.locator(f".activity-{kind}", has_text=title)
        expect(card).to_have_count(1)
        expect(card.locator(".activity-kind")).to_have_text(label)
    command = history.locator(".activity-command", has_text="npm test")
    command.locator("summary").click()
    expect(command).to_contain_text("Terminal output")
    expect(command).to_contain_text("6 passed")
    expect(command.locator(".activity-status")).to_have_text("exit 0")
    expect(history.locator(".activity-status", has_text="completed")).to_have_count(0)
    failed = history.locator(".activity-status.failed")
    expect(failed).to_have_count(1)
    expect(failed).to_have_text("failed")
    expect(
        history.locator(".activity-card.activity-static", has_text="Browser session initialized")
    ).to_have_count(1)
    _assert_activity_visibility_toggle(page, frame, history)


def _assert_activity_visibility_toggle(page: Any, frame: Any, turn: Any) -> None:
    """Activity reflows as complete rows without moving the reading anchor."""
    from playwright.sync_api import expect

    cards = turn.locator(".activity-card")
    card_count = cards.count()
    if card_count < 1:
        raise AssertionError("activity visibility toggle has no seeded cards to exercise")
    activity_rows = turn.locator(".thread-activity")
    expect(activity_rows).to_have_count(card_count)
    anchor = turn.locator(".thread-agent", has_text="Root cause:").last
    anchor.evaluate("element => element.scrollIntoView({ block: 'start' })")
    anchor_before = anchor.bounding_box()
    if not anchor_before:
        raise AssertionError("activity toggle reading anchor is not visible")
    toggle = frame.get_by_role("switch", name="Activity", exact=True)
    expect(toggle).to_have_attribute("aria-checked", "true")
    toggle.click()
    expect(toggle).to_have_attribute("aria-checked", "false")
    expect(toggle).to_have_attribute("title", "Show agent activity")
    expect(turn.locator(".activity-card:visible")).to_have_count(0)
    expect(turn.locator(".thread-activity:visible")).to_have_count(0)
    anchor_hidden = anchor.bounding_box()
    if not anchor_hidden or abs(anchor_hidden["y"] - anchor_before["y"]) > 1:
        raise AssertionError(
            "hiding activity moved the reading anchor: "
            f"{anchor_before} -> {anchor_hidden}"
        )
    max_gap, grid_gap = turn.evaluate(
        """element => {
          const visible = [...element.children].filter(
            child => getComputedStyle(child).display !== "none",
          );
          const gaps = visible.slice(1).map((child, index) => (
            child.getBoundingClientRect().top
              - visible[index].getBoundingClientRect().bottom
          ));
          return [
            gaps.length ? Math.max(...gaps) : 0,
            parseFloat(getComputedStyle(element).rowGap),
          ];
        }"""
    )
    if max_gap > grid_gap + 1:
        raise AssertionError(
            f"hidden activity left a blank conversation row: gap={max_gap}, grid={grid_gap}"
        )
    # Conversation messages remain visible; this is not a whole-turn filter.
    expect(turn.get_by_text("no flash in 20 cold loads", exact=False)).to_be_visible()
    toggle.click()
    expect(toggle).to_have_attribute("aria-checked", "true")
    expect(toggle).to_have_attribute("title", "Hide agent activity")
    expect(turn.locator(".activity-card:visible")).to_have_count(card_count)
    anchor_shown = anchor.bounding_box()
    if not anchor_shown or abs(anchor_shown["y"] - anchor_before["y"]) > 1:
        raise AssertionError(
            "showing activity moved the reading anchor: "
            f"{anchor_before} -> {anchor_shown}"
        )
    scroller = frame.locator("#chat-scroll")
    scroller.evaluate("element => { element.scrollTop = element.scrollHeight; }")
    for expected_state in ("false", "true"):
        toggle.click()
        expect(toggle).to_have_attribute("aria-checked", expected_state)
        distance_from_bottom = scroller.evaluate(
            "element => element.scrollHeight - element.scrollTop - element.clientHeight"
        )
        if distance_from_bottom > 1:
            raise AssertionError(
                "activity reflow detached the newest message from the viewport: "
                f"{distance_from_bottom}px"
            )

    # Opening a different thread while activity is hidden must page the
    # conversation lane. Its latest forty raw events are activity, so the old
    # prompt can appear in the initial view only when filtering happens before
    # the backend applies its six-event page limit.
    toggle.click()
    _open_host_thread(page, ACTIVITY_THREAD_ID)
    expect(frame.locator("#thread-detail")).to_contain_text(
        "Conversation marker before dense activity"
    )
    expect(frame.locator("#thread-detail")).to_contain_text(
        "Conversation marker after dense activity"
    )
    toggle.click()
    _open_host_thread(page, "thread-1")


def _assert_mobile_chat_scrolling(page: Any, frame: Any) -> None:
    """The long seeded thread must scroll freely on a phone and a background
    poll must not touch the DOM under the reader's finger."""
    from playwright.sync_api import expect

    scroller = frame.locator("#chat-scroll")
    expect(frame.locator("#thread-detail .thread-entry").nth(4)).to_be_attached()
    if frame.locator("#thread-detail .thread-entry").count() < 5:
        raise AssertionError("thread-1 did not render enough flat history entries")
    metrics = scroller.evaluate(
        "element => [element.scrollHeight, element.clientHeight, element.scrollTop]"
    )
    scroll_height, client_height, scroll_top = metrics
    if scroll_height - client_height < client_height:
        raise AssertionError(
            f"seeded thread-1 is not long enough to exercise scrolling: {metrics}"
        )
    # The whole history is reachable: jump to the top and read the first entry.
    scroller.evaluate("element => { element.scrollTop = 0; }")
    expect(frame.locator("#thread-detail .thread-entry").nth(0)).to_be_in_viewport()
    # Park mid-history, mark the first rendered entry, and sit through a full
    # 5-second poll: the scroll position must hold and the DOM node must be
    # the same object (an innerHTML rebuild would kill touch momentum).
    scroller.evaluate("element => { element.scrollTop = Math.floor(element.scrollHeight / 2); }")
    parked = scroller.evaluate("element => element.scrollTop")
    frame.locator("#thread-detail .thread-entry").nth(0).evaluate("element => { element.dataset.smokeProbe = 'kept'; }")
    page.wait_for_timeout(6000)
    after = scroller.evaluate("element => element.scrollTop")
    if after != parked:
        raise AssertionError(f"a background poll moved the reading position: {parked} -> {after}")
    probe = frame.locator("#thread-detail .thread-entry").nth(0).evaluate("element => element.dataset.smokeProbe")
    if probe != "kept":
        raise AssertionError("a background poll rebuilt the chat history DOM while reading")


def _assert_thread_switch_opens_latest(page: Any, frame: Any) -> None:
    """A thread switch retains its loaded window but opens at the latest message."""
    from playwright.sync_api import expect

    scroller = frame.locator("#chat-scroll")
    _open_host_thread(page, "thread-2")
    expect(frame.locator(".thread-title")).to_have_text("thread-2")
    expect(frame.locator("#thread-detail")).to_contain_text("Draft a launch blog post")

    _open_host_thread(page, "thread-1")
    expect(frame.locator(".thread-title")).to_have_text("thread-1")
    # Selecting a thread swaps the title before its cached history renders, so
    # gate the raw count() and the scroll read below on the loaded window being
    # back rather than on the title alone.
    expect(frame.locator("#thread-detail .thread-entry").nth(4)).to_be_attached()
    if frame.locator("#thread-detail .thread-entry").count() < 5:
        raise AssertionError("restored thread lost its loaded history entries")
    expect(frame.get_by_role("button", name="Load earlier messages")).to_be_hidden()
    distance_from_bottom = scroller.evaluate(
        "element => element.scrollHeight - element.scrollTop - element.clientHeight"
    )
    if distance_from_bottom > 1:
        raise AssertionError(
            "returning to a thread did not open on its latest message: "
            f"{distance_from_bottom}px from bottom"
        )
    scroller.evaluate("element => { element.scrollTop = 0; }")
    _open_host_thread(page, "thread-1")
    reopened_distance = scroller.evaluate(
        "element => element.scrollHeight - element.scrollTop - element.clientHeight"
    )
    if reopened_distance > 1:
        raise AssertionError(
            "reopening the selected thread did not jump to its latest message: "
            f"{reopened_distance}px from bottom"
        )


def _assert_mobile_composer_ergonomics(frame: Any) -> None:
    """iOS-critical input ergonomics: 16px fields so focus does not zoom the
    page, and thumb-sized controls share one compact settings row."""
    composer_font = frame.locator("#new-task").evaluate(
        "element => parseFloat(getComputedStyle(element).fontSize)"
    )
    if composer_font < 16:
        raise AssertionError(f"composer font below 16px zooms iOS on focus: {composer_font}px")
    send_box = frame.locator("#create-task").bounding_box()
    if not send_box or send_box["height"] < 43 or send_box["width"] < 43:
        raise AssertionError(f"send button is below thumb size on a phone: {send_box}")
    attach_box = frame.locator("#attach-file").bounding_box()
    if not attach_box or attach_box["height"] < 43 or attach_box["width"] < 43:
        raise AssertionError(f"attach button is below thumb size on a phone: {attach_box}")
    mic_box = frame.locator(".dictation-mic").bounding_box()
    if not mic_box or mic_box["height"] < 43 or mic_box["width"] < 43:
        raise AssertionError(f"microphone button is below thumb size: {mic_box}")
    options_box = frame.locator("#composer-options").bounding_box()
    bar_box = frame.locator(".composer-bar").bounding_box()
    if not options_box or not bar_box:
        raise AssertionError("composer settings row is not visible on a phone")
    centers = [
        box["y"] + box["height"] / 2
        for box in (attach_box, options_box, mic_box, send_box)
    ]
    if max(centers) - min(centers) > 2 or bar_box["height"] > 45:
        raise AssertionError(
            "attach, runtime settings, and Send are not on one compact row: "
            f"attach={attach_box}, settings={options_box}, send={send_box}, bar={bar_box}"
        )
    clipped = frame.locator(".composer").evaluate(
        "element => element.getBoundingClientRect().bottom > window.innerHeight + 1"
    )
    if clipped:
        raise AssertionError("composer is clipped below the app frame viewport")


def _resize_chat_viewport(page: Any, width: int, height: int) -> None:
    size = {"width": width, "height": height}
    if page.viewport_size == size:
        return
    # set_viewport_size can return before visualViewport dispatches resize.
    # In particular, the usage row is visible both before and after rotation,
    # so its visibility cannot acknowledge the new keyboard baseline. Wait for
    # the event handlers and layout before issuing another viewport change.
    page.evaluate("""() => {
      window.__chatViewportResized = false;
      window.visualViewport.addEventListener('resize', () => {
        requestAnimationFrame(() => { window.__chatViewportResized = true; });
      }, {once: true});
    }""")
    page.set_viewport_size(size)
    page.wait_for_function("() => window.__chatViewportResized === true", timeout=5000)
    page.evaluate("delete window.__chatViewportResized")


def _assert_mobile_keyboard_viewport_recovery(page: Any, frame: Any) -> None:
    """The host shell follows a contracting mobile viewport and fully recovers.

    iOS keeps ``vh`` tied to the large viewport while the software keyboard
    reduces ``dvh``. Exercise modern and compact iPhone dimensions and pin the
    critical CSS override so the host cannot retain its large-viewport minimum
    and pan the focused workspace underneath the usage toolbar.
    """
    from playwright.sync_api import expect

    body = page.locator("body")
    expect(body).to_have_class(re.compile(r"\bviewport-panel-open\b"))
    expect(body).to_have_css("display", "grid")
    expect(body).to_have_css("min-height", "0px")
    _assert_mobile_usage_overlay_over_app(page)
    composer = frame.locator("#new-task")
    for width, full_height, keyboard_height in (
        (390, 844, 500),
        (375, 667, 360),
    ):
        _resize_chat_viewport(page, width, full_height)
        # Each device size starts with the reader at the latest message; a
        # resize between devices while blurred may preserve an older anchor.
        frame.locator("#chat-scroll").evaluate("element => { element.scrollTop = element.scrollHeight; }")
        composer.focus()
        composer.fill("keyboard viewport probe")
        expect(body).to_have_class(re.compile(r"\bworkspace-input-focused\b"))
        expect(page.locator("#runtime-overview")).to_be_visible()
        _resize_chat_viewport(page, width, keyboard_height)
        expect(page.locator("#runtime-overview")).to_be_hidden()
        _assert_mobile_app_owns_viewport(page, frame, f"{width}x{full_height} keyboard")

        # ResizeObserver and scroll anchoring settle on animation frames after
        # the viewport changes. Assert the final position, not the first frame.
        frame.locator("#chat-scroll").evaluate("""element => new Promise((resolve, reject) => {
          const deadline = performance.now() + 5000;
          const check = () => {
            const distance = element.scrollHeight - element.scrollTop - element.clientHeight;
            if (distance <= 1) resolve();
            else if (performance.now() >= deadline) {
              reject(new Error(`keyboard detached the latest message from the composer: ${distance}px`));
            } else requestAnimationFrame(check);
          };
          requestAnimationFrame(check);
        })""")

        # iOS can dismiss the keyboard without blurring the composer. The
        # usage row must return without navigating away from the thread.
        _resize_chat_viewport(page, width, full_height)
        expect(composer).to_be_focused()
        expect(page.locator("#runtime-overview")).to_be_visible()
        if width == 390:
            # Safari outside standalone mode must distinguish rotation from
            # keyboard contraction while the dismissed composer keeps focus.
            _resize_chat_viewport(page, 844, 390)
            expect(composer).to_be_focused()
            expect(page.locator("#runtime-overview")).to_be_visible()
            _resize_chat_viewport(page, 844, 230)
            expect(page.locator("#runtime-overview")).to_be_hidden()
            _resize_chat_viewport(page, 844, 390)
            expect(page.locator("#runtime-overview")).to_be_visible()
            _resize_chat_viewport(page, width, full_height)
            expect(page.locator("#runtime-overview")).to_be_visible()
            # Let the final portrait layout pin the transcript before blur
            # cancels the composer's pending animation frame.
            page.wait_for_function("""() => {
              const element = window.KernWorkspaceRoots.chat.getElementById('chat-scroll');
              return element.scrollHeight - element.scrollTop - element.clientHeight <= 1;
            }""")
        composer.evaluate("element => element.blur()")
        expect(body).not_to_have_class(re.compile(r"\bworkspace-input-focused\b"))
        expect(page.locator("#runtime-overview")).to_be_visible()
        _assert_mobile_app_owns_viewport(page, frame, f"{width}x{full_height} restored")

    composer.fill("")
    _resize_chat_viewport(page, 390, 844)

    # Leaving a viewport-owned surface tears the shell mode down; reopening it
    # establishes the mode again without retaining keyboard geometry or
    # placing the surface beneath the toolbar.
    page.locator("#mobile-nav-toggle").click()
    page.get_by_role("button", name="Home", exact=True).click()
    expect(body).not_to_have_class(re.compile(r"\bviewport-panel-open\b"))
    expect(page.locator("#panel-home")).to_be_visible()
    _open_mobile_host_navigation(page)
    page.get_by_role("button", name="New chat", exact=True).click()
    expect(body).to_have_class(re.compile(r"\bviewport-panel-open\b"))
    composer.focus()
    expect(page.locator("#runtime-overview")).to_be_visible()
    _assert_mobile_app_owns_viewport(page, frame, "390x844 app reopened")


def _assert_mobile_usage_overlay_over_app(page: Any) -> None:
    """The host usage panel floats over the workspace without reflowing it."""
    from playwright.sync_api import expect

    surface = page.locator("#panel-workspace-chat")
    surface_before = surface.bounding_box()
    overview_toggle = page.locator(
        '[data-overview-group="runtimes"] .runtime-overview-toggle'
    )
    expect(overview_toggle).to_have_attribute("aria-expanded", "false")
    with page.expect_request(re.compile(r"/v1/agent-runtime/refresh")):
        overview_toggle.click()
    expect(overview_toggle).to_have_attribute("aria-expanded", "true")
    panel = page.locator("#runtime-overview-runtimes-panel")
    expect(panel).to_be_visible()
    expect(panel).to_have_css("position", "absolute")
    surface_expanded = surface.bounding_box()
    if not surface_before or not surface_expanded:
        raise AssertionError("Chat workspace disappeared while opening the usage overlay")
    if (
        abs(surface_expanded["y"] - surface_before["y"]) > 1
        or abs(surface_expanded["height"] - surface_before["height"]) > 1
    ):
        raise AssertionError(
            "opening the usage overlay reflowed Agent Chat: "
            f"before={surface_before}, expanded={surface_expanded}"
        )

    overview_toggle.click()
    expect(overview_toggle).to_have_attribute("aria-expanded", "false")
    expect(panel).to_be_hidden()
    surface_collapsed = surface.bounding_box()
    if not surface_collapsed or (
        abs(surface_collapsed["y"] - surface_before["y"]) > 1
        or abs(surface_collapsed["height"] - surface_before["height"]) > 1
    ):
        raise AssertionError(
            "closing the usage overlay changed Agent Chat geometry: "
            f"before={surface_before}, collapsed={surface_collapsed}"
        )


def _assert_mobile_app_owns_viewport(page: Any, frame: Any, label: str) -> None:
    metrics = page.evaluate(
        """() => {
          const rect = element => {
            const box = element.getBoundingClientRect();
            return {top: box.top, bottom: box.bottom, height: box.height};
          };
          return {
            viewportHeight: window.innerHeight,
            scrollY: window.scrollY,
            documentOverflow:
              document.documentElement.scrollHeight - document.documentElement.clientHeight,
            body: rect(document.body),
            topbar: rect(document.querySelector(".topbar")),
            app: rect(document.querySelector("#app")),
            surface: rect(document.querySelector('#panel-workspace-chat')),
          };
        }"""
    )
    viewport_height = metrics["viewportHeight"]
    if abs(metrics["body"]["height"] - viewport_height) > 1:
        raise AssertionError(f"{label}: host body does not match the viewport: {metrics}")
    if abs(metrics["body"]["top"]) > 1 or metrics["body"]["bottom"] > viewport_height + 1:
        raise AssertionError(f"{label}: host body shifted outside the viewport: {metrics}")
    if metrics["scrollY"] > 1 or metrics["documentOverflow"] > 1:
        raise AssertionError(f"{label}: outer host page became scrollable: {metrics}")
    if metrics["app"]["top"] < metrics["topbar"]["bottom"] - 1:
        raise AssertionError(f"{label}: host usage toolbar overlaps the app: {metrics}")
    if metrics["surface"]["bottom"] > viewport_height + 1:
        raise AssertionError(f"{label}: Chat workspace extends below the viewport: {metrics}")

    surface_box = page.locator("#panel-workspace-chat").bounding_box()
    chat_head_box = frame.locator(".chat-head").bounding_box()
    if not surface_box or not chat_head_box:
        raise AssertionError(f"{label}: Chat workspace or header is not visible")
    surface_top = surface_box["y"]
    surface_bottom = surface_top + surface_box["height"]
    head_top = chat_head_box["y"]
    head_bottom = head_top + chat_head_box["height"]
    if head_top < surface_top - 1 or head_bottom > surface_bottom + 1:
        raise AssertionError(
            f"{label}: chat header is clipped by the host toolbar: "
            f"surface={surface_box}, header={chat_head_box}"
        )


def _assert_mobile_running_message(page: Any, frame: Any) -> None:
    """The one composer sends another message into running work."""
    from playwright.sync_api import expect

    _open_host_thread(page, "thread-2")
    expect(frame.locator("#thread-detail")).to_contain_text("Tighten the intro")
    history = frame.locator("#thread-detail")
    expect(history.locator(".status")).to_have_count(0)
    expect(frame.locator(".task-steer-input")).to_have_count(0)
    expect(history.get_by_role("button", name="Stop")).to_have_count(0)
    expect(frame.locator("#composer-running")).to_be_visible()
    expect(frame.locator("#composer-running")).to_contain_text("Agent is working")
    expect(frame.locator("#composer-running").get_by_role("button", name="Stop")).to_be_visible()
    expect(frame.locator("#new-task-runtime")).to_be_disabled()
    frame.locator("#composer-options").hover()
    expect(frame.locator("#session-options-note")).to_be_visible()
    expect(frame.locator("#session-options-note")).to_contain_text(
        "Stop this thread first"
    )
    live_command = history.locator(
        ".activity-command.started",
        has_text="python word_count.py",
    )
    expect(live_command).to_have_count(1)
    expect(live_command).not_to_have_attribute("open", "")
    expect(live_command.locator(".activity-phase")).to_have_text("Started")
    activity_animation = live_command.locator(".activity-icon").evaluate(
        "element => getComputedStyle(element).animationName"
    )
    if activity_animation != "none":
        raise AssertionError(
            f"started activity still implies live work with animation {activity_animation!r}"
        )
    composer = frame.locator("#new-task")
    expect(composer).to_have_attribute(
        "placeholder",
        "Send another message",
    )
    composer.fill("keep the beta tester thank-you")
    composer.press("Enter")
    expect(composer).to_have_value("")
    expect(
        history.locator(
            ".thread-user",
            has_text="keep the beta tester thank-you",
        )
    ).to_have_count(1)


def _assert_mobile_send_flow(page: Any, frame: Any) -> None:
    """Starting a thread from a phone: no thread-id typing, generated name,
    the sent message lands in view at the bottom."""
    from playwright.sync_api import expect

    _start_host_chat(page)
    expect(frame.locator(".thread-title")).to_have_text("New thread")
    expect(frame.locator("#new-task-thread")).to_have_count(0)
    frame.locator("#new-task").fill("mobile smoke: check the deploy status")
    frame.get_by_role("button", name="Send").click()
    expect(frame.locator(".thread-title")).to_have_text(re.compile(r"^thread-[0-9]+$"))
    expect(frame.locator("#thread-detail")).to_contain_text("mobile smoke: check the deploy status")
    _assert_mobile_app_owns_viewport(page, frame, "first mobile message sent")
    # Re-focus after the New thread -> named thread transition, then model the
    # iPhone keyboard closing. The host page must return to its original anchor
    # instead of leaving the entire App shifted upward.
    composer = frame.locator("#new-task")
    composer.focus()
    page.set_viewport_size({"width": 390, "height": 500})
    composer.evaluate("element => element.blur()")
    page.set_viewport_size({"width": 390, "height": 844})
    page.wait_for_timeout(220)
    _assert_mobile_app_owns_viewport(page, frame, "first message keyboard dismissed")
    sent_bubble = frame.locator("#thread-detail .thread-user").last
    expect(sent_bubble).to_be_in_viewport()
    # A running thread cannot be archived (UX-014), so stop the turn first.
    # The send above started this brand-new thread's first turn, so the running
    # composer is a state to wait for, not one to sample: an is_visible() race
    # would either skip the Stop and hit the archive refusal, or leave the
    # dialog handler below armed for a later unrelated dialog.
    expect(frame.locator("#composer-running")).to_be_visible()
    page.once("dialog", lambda dialog: dialog.accept())
    frame.locator("#composer-running").get_by_role("button", name="Stop").click()
    expect(frame.locator("#composer-running")).to_be_hidden()
    frame.get_by_role("button", name="Archive", exact=True).click()
    expect(frame.locator(".thread-title")).to_have_text("New thread")
    expect(page).to_have_url(re.compile(r"#chat/new$"))


def _generate_thread_id() -> str:
    numbers = [
        int(match.group(1))
        for thread_id in AGENT_CHAT_THREADS
        if (match := re.fullmatch(r"thread-([1-9][0-9]*)", thread_id)) is not None
    ]
    return f"thread-{max(numbers, default=0) + 1}"


def _list_threads(
    host_api: HostApi, *, archived: bool = False, scheduled: bool = False,
    spawned: bool = False,
) -> list[dict[str, Any]]:
    """Mirror the real backend's paged host-summary join.

    The host contributes session config and live status; the app contributes
    names, archive state, and the ownership set.
    """
    recorded = {} if scheduled else {
        thread_id: thread
        for thread_id, thread in AGENT_CHAT_THREADS.items()
        if thread["archived"] == archived and bool(thread.get("spawned_by_thread_id")) == spawned
    }
    summaries = []
    seen_before: set[str] = set()
    before: str | None = None
    while True:
        query = {
            "limit": ["100"],
            "prefix": ["schedule-" if scheduled else "thread-"],
        }
        if before is not None:
            query["before"] = [before]
        page = host_api("GET", "/v1/threads", query, None)
        summaries.extend(page.get("threads") or [])
        next_before = page.get("next_before")
        if not isinstance(next_before, str) or not next_before:
            break
        if next_before in seen_before:
            raise AssertionError("thread list pagination returned a repeated cursor")
        seen_before.add(next_before)
        before = next_before
    threads = [
        {
            **summary,
            "name": recorded[summary["thread_id"]]["name"],
            "archived": archived,
            "spawned_by_thread_id": recorded[summary["thread_id"]].get("spawned_by_thread_id"),
            "schedule_id": None,
            "next_run_at": None,
            "has_session": True,
        }
        for summary in summaries
        if summary["thread_id"] in recorded
    ]
    summaries_by_id = {summary["thread_id"]: summary for summary in summaries}
    if scheduled:
        for thread_id, schedule in _scheduled_threads().items():
            summary = summaries_by_id.get(thread_id)
            has_session = summary is not None
            threads.append({
                **(summary or {
                    "thread_id": thread_id,
                    "agent_runtime": schedule["agent_runtime"],
                    "model": schedule["model"],
                    "effort": schedule["effort"],
                    "status": "idle",
                    "last_used_at": schedule["created_at"],
                    "latest_event_seq": 0,
                    "latest_message_seq": 0,
                }),
                "name": schedule["name"],
                "archived": False,
                "schedule_id": schedule["id"],
                "next_run_at": schedule["next_run_at"],
                "has_session": has_session,
            })
    global SEEN_INITIALIZED
    # Navigation fetches active, archived, and scheduled lists concurrently.
    # The first chat request seeds every chat thread from the host summary,
    # regardless of which archive view happened to finish first.
    with SEEN_LOCK:
        if scheduled:
            for thread in threads:
                SEEN_MESSAGE_SEQS.setdefault(
                    thread["thread_id"], int(thread.get("latest_message_seq") or 0)
                )
        if not SEEN_INITIALIZED and not scheduled:
            for summary in summaries:
                thread_id = summary["thread_id"]
                if thread_id in AGENT_CHAT_THREADS:
                    SEEN_MESSAGE_SEQS[thread_id] = int(
                        summary.get("latest_message_seq") or 0
                    )
            # One seeded thread stays unread for the host-shell flow.
            SEEN_MESSAGE_SEQS["thread-1"] = 0
            SEEN_INITIALIZED = True
        for thread in threads:
            thread["seen_message_seq"] = SEEN_MESSAGE_SEQS.get(thread["thread_id"], 0)
    return sorted(threads, key=lambda item: item["last_used_at"], reverse=True)


def _scheduled_threads(*, include_deleted: bool = False) -> dict[str, dict[str, Any]]:
    module = sys.modules.get("kern_smoke_global")
    schedules = getattr(module, "SCHEDULES", {}) if module is not None else {}
    return {
        schedule["thread_id"]: schedule
        for schedule in schedules.values()
        if schedule.get("thread_id")
        and (include_deleted or not schedule.get("deleted"))
    }


def _require_agent_chat_thread(
    thread_id: str,
    api_error: ApiErrorFactory,
    *,
    include_archived: bool = False,
) -> None:
    thread = AGENT_CHAT_THREADS.get(thread_id)
    if thread is None and thread_id in _scheduled_threads(include_deleted=True):
        return
    if thread is None or (thread["archived"] and not include_archived):
        raise api_error(HTTPStatus.NOT_FOUND, "thread not found")


def _assert_single_scroll(page: Any, frame: Any, label: str) -> None:
    """With a workspace open, only its internal panes may scroll vertically."""
    outer = page.evaluate(
        "() => document.documentElement.scrollHeight - document.documentElement.clientHeight"
    )
    if outer > 1:
        raise AssertionError(f"{label}: outer page scrolls vertically by {outer}px")
    inner = frame.locator(".chat-app").evaluate(
        "element => element.scrollHeight - element.clientHeight"
    )
    if inner > 1:
        raise AssertionError(f"{label}: workspace scrolls vertically by {inner}px")


def _assert_frame_no_horizontal_overflow(frame: Any, label: str) -> None:
    overflow = frame.locator(".chat-app").evaluate(
        "element => element.scrollWidth - element.clientWidth"
    )
    if overflow > 1:
        raise AssertionError(f"{label} frame overflows horizontally by {overflow}px")


def _assert_long_message_has_no_horizontal_overflow(frame: Any) -> None:
    """Assistant messages, including long inline values, wrap in the chat pane."""
    message = (
        "I’m keeping the guidance exactly where it is under Tools, but making it operational: "
        "name the common GraphQL-backed commands, show REST replacements, and tell the agent "
        "how to derive the repository without `gh repo view`. The shim will add the same hint "
        "only when it detects a failed `/graphql` request, preserving normal `gh` output and "
        "exit codes.\n\n"
        f"Long inline value: `{'x' * 1_024}`."
    )
    frame.locator("#thread-detail").evaluate(
        """(element, content) => {
          const turn = document.createElement("article");
          turn.className = "thread-entry";
          const rendered = document.createElement("div");
          rendered.className = "thread-agent md-content";
          rendered.innerHTML = window.KernRichText.renderMarkdown(content);
          turn.append(rendered);
          element.append(turn);
        }""",
        message,
    )
    overflow = frame.locator("#chat-scroll").evaluate(
        "element => element.scrollWidth - element.clientWidth"
    )
    if overflow > 1:
        raise AssertionError(
            "agent_chat long assistant message is clipped by the chat pane "
            f"by {overflow}px"
        )
    _assert_frame_no_horizontal_overflow(frame, "agent_chat long assistant message")
