#!/usr/bin/env python3
"""Playwright smoke test for the admin UI against the local mock backend."""

from __future__ import annotations

import argparse
from contextlib import closing
import json
import os
from pathlib import Path
import re
import socket
import subprocess
import sys
import time
from typing import TypedDict
import urllib.request

import workspace_smokes
import approval_smokes
from timing import timed_group


REPO_ROOT = Path(__file__).resolve().parents[2]
SERVER = REPO_ROOT / "tests/smoke-ui/run_admin_ui_mock.py"
VERSION = (REPO_ROOT / "VERSION").read_text().strip()
PASSWORD = "dev"
PLAYWRIGHT_CACHE = Path.home() / ".cache/ms-playwright"
CHROMIUM_EXECUTABLE_ENV = "PLAYWRIGHT_CHROMIUM_EXECUTABLE"
IPHONE_VIEWPORT = {"width": 390, "height": 844}
IPHONE_USER_AGENT = (
    "Mozilla/5.0 (iPhone; CPU iPhone OS 18_0 like Mac OS X) "
    "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/18.0 "
    "Mobile/15E148 Safari/604.1"
)
# Derived from the catalog the Home page actually renders, not restated here.
# The bundled-tool half below has always been derived; leaving the managed half
# hardcoded meant every new integration silently failed this smoke on a count
# rather than on anything about the integration. Parsing the top-level keys
# keeps the assertion exactly as strong and self-maintaining.
_CATALOG_SOURCE = (
    REPO_ROOT / "host/runtime/admin_api/admin_ui/integration_catalog.js"
).read_text()
_MANAGED_CATALOG_BLOCK = _CATALOG_SOURCE.split("export const MANAGED_INTEGRATIONS = {", 1)[1].split("\n};", 1)[0]
MANAGED_INTEGRATION_IDS = frozenset(
    re.findall(r"^  ([a-z][a-z0-9_]*): \{$", _MANAGED_CATALOG_BLOCK, re.MULTILINE)
)
_HOST_INFERENCE_CATALOG_BLOCK = _CATALOG_SOURCE.split("export const HOST_INFERENCE_INTEGRATIONS = {", 1)[1].split("\n};", 1)[0]
HOST_INFERENCE_INTEGRATION_IDS = frozenset(
    re.findall(r"^  ([a-z][a-z0-9_]*): \{$", _HOST_INFERENCE_CATALOG_BLOCK, re.MULTILINE)
)
# A silent parse failure would weaken the count into a tautology, so fail loudly
# on the shape instead.
assert {"openai", "claude", "bedrock"} <= MANAGED_INTEGRATION_IDS, (
    f"could not parse MANAGED_INTEGRATIONS keys: {sorted(MANAGED_INTEGRATION_IDS)}"
)
# `custom_domain` is the Home card for operator-defined domains; it comes from
# CUSTOM_DOMAIN_GUIDE rather than the managed catalog.
STATIC_HOME_INTEGRATION_IDS = MANAGED_INTEGRATION_IDS | HOST_INFERENCE_INTEGRATION_IDS | {"custom_domain"}
BUNDLED_TOOL_IDS = frozenset(
    path.parent.name
    for path in (REPO_ROOT / "host/tools").glob("*/__init__.py")
    if path.parent.name != "shared"
)
EXPECTED_HOME_INTEGRATION_IDS = STATIC_HOME_INTEGRATION_IDS | {
    f"tool:{tool_id}" for tool_id in BUNDLED_TOOL_IDS
}


@timed_group("ui-runner-including-mock-setup")
def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    port = args.port or free_port()
    server_command = [sys.executable, str(SERVER), "--port", str(port)]
    if args.scope == "workspaces":
        server_command.append("--workspace-smoke")
    server = subprocess.Popen(
        server_command,
        cwd=REPO_ROOT,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    try:
        wait_for_server(port, server)
        run_browser_smoke(
            f"http://127.0.0.1:{port}/",
            headed=args.headed,
            scope=args.scope,
            webkit=args.webkit,
        )
    finally:
        server.terminate()
        try:
            server.wait(timeout=5)
        except subprocess.TimeoutExpired:
            server.kill()
            server.wait()
    return 0


def parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=0, help="Local port to use; defaults to a free ephemeral port.")
    parser.add_argument("--headed", action="store_true", help="Run the browser visibly.")
    parser.add_argument(
        "--webkit",
        action="store_true",
        help="Also run the focused generated Web App worker-startup canary in Playwright WebKit.",
    )
    parser.add_argument(
        "--scope",
        choices=("all", "core", "admin-layout", "workspaces", "database-storage", "overload", "oauth-poll", "runtime-accounts", "training-privacy", "reminders", "navigation-order", "swarm", "notices", "google-ads", "x-ads", "instagram-ads", "chat-images"),
        default="all",
        help="Run all smoke tests, the host core, workspaces, or a focused feature (admin-layout covers desktop, phone and PWA).",
    )
    return parser.parse_args(argv)


def free_port() -> int:
    with closing(socket.socket(socket.AF_INET, socket.SOCK_STREAM)) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def wait_for_server(port: int, proc: subprocess.Popen[str]) -> None:
    # Interpreter startup plus mock boot on a cold, loaded CI runner does not
    # reliably fit in ten seconds; the loop exits early anyway once the server
    # answers, and on process death immediately.
    deadline = time.time() + 30
    url = f"http://127.0.0.1:{port}/"
    while time.time() < deadline:
        if proc.poll() is not None:
            output = proc.stdout.read() if proc.stdout else ""
            raise RuntimeError(f"mock server exited early with {proc.returncode}\n{output}")
        try:
            with urllib.request.urlopen(url, timeout=0.5) as response:
                if response.status == 200:
                    return
        except OSError:
            pass
        # Outside the handler: a non-200 answer must back off too, not spin.
        time.sleep(0.1)
    raise TimeoutError(f"mock server did not become ready at {url}")


def run_browser_smoke(url: str, *, headed: bool, scope: str, webkit: bool = False) -> None:
    try:
        from playwright.sync_api import Error as PlaywrightError
        from playwright.sync_api import sync_playwright
    except ModuleNotFoundError as exc:
        raise SystemExit(
            "Playwright is not installed. Run:\n"
            "  python3 -m pip install -r .github/ci/requirements.txt\n"
            "  python3 -m playwright install chromium webkit"
        ) from exc

    with sync_playwright() as playwright:
        executable_path = chromium_executable_path()
        launch_options = {"headless": not headed}
        if executable_path:
            launch_options["executable_path"] = executable_path
        try:
            browser = playwright.chromium.launch(**launch_options)
        except PlaywrightError as exc:
            raise SystemExit(
                "Playwright Chromium is not installed. Run:\n"
                "  python3 -m playwright install chromium\n"
                f"or set {CHROMIUM_EXECUTABLE_ENV} to an existing Chromium/Chrome executable."
            ) from exc
        try:
            if scope in {"all", "core", "chat-images"}:
                import chat_image_smokes
                for mobile in (False, True):
                    image_context = browser.new_context(
                        viewport=IPHONE_VIEWPORT if mobile else {"width": 1280, "height": 900},
                        is_mobile=mobile, has_touch=mobile, service_workers="block",
                    )
                    chat_image_smokes.run(image_context.new_page(), url, log_in)
                    image_context.close()
            if scope in {"all", "core", "database-storage"}:
                import database_storage_smokes
                for mobile in (False, True):
                    storage_context = browser.new_context(
                        viewport=IPHONE_VIEWPORT if mobile else {"width": 1280, "height": 900},
                        is_mobile=mobile, has_touch=mobile, service_workers="block",
                    )
                    database_storage_smokes.run(storage_context.new_page(), url, log_in)
                    storage_context.close()
            if scope in {"all", "core", "overload"}:
                import overload_smokes
                overload_context = browser.new_context(service_workers="block")
                overload_smokes.run(overload_context.new_page(), url, log_in)
                overload_context.close()
            if scope in {"all", "core", "training-privacy"}:
                import training_privacy_smokes
                for mobile in (False, True):
                    privacy_context = browser.new_context(
                        viewport=IPHONE_VIEWPORT if mobile else {"width": 1280, "height": 900},
                        is_mobile=mobile, has_touch=mobile, service_workers="block",
                    )
                    training_privacy_smokes.run(privacy_context.new_page(), url, log_in, open_home_integration)
                    privacy_context.close()
            if scope in {"all", "core", "runtime-accounts"}:
                import runtime_account_smokes
                for mobile in (False, True):
                    account_context = browser.new_context(
                        viewport=IPHONE_VIEWPORT if mobile else {"width": 1280, "height": 900},
                        is_mobile=mobile, has_touch=mobile, service_workers="block",
                    )
                    runtime_account_smokes.run(account_context.new_page(), url, log_in, open_home_integration)
                    account_context.close()
            if scope in {"all", "core", "oauth-poll"}:
                import oauth_poll_smokes
                for runtime, provider in (("grok-2", "xai"), ("claude_code", "claude")):
                    oauth_context = browser.new_context(service_workers="block")
                    oauth_poll_smokes.run(
                        oauth_context.new_page(), url, log_in, open_home_integration, runtime, provider,
                    )
                    oauth_context.close()
            if scope in {"all", "core", "google-ads"}:
                import google_ads_smokes
                for mobile in (False, True):
                    ads_context = browser.new_context(
                        viewport=IPHONE_VIEWPORT if mobile else {"width": 1280, "height": 900},
                        is_mobile=mobile, has_touch=mobile, service_workers="block",
                    )
                    google_ads_smokes.run(ads_context.new_page(), url, log_in, open_home_integration)
                    ads_context.close()
            if scope in {"all", "core", "swarm"}:
                import swarm_smokes
                for mobile in (False, True):
                    swarm_context = browser.new_context(
                        viewport=IPHONE_VIEWPORT if mobile else {"width": 1280, "height": 900},
                        is_mobile=mobile, has_touch=mobile, service_workers="block",
                    )
                    swarm_smokes.run(swarm_context.new_page(), url, log_in, mobile=mobile)
                    swarm_context.close()
            if scope in {"all", "core", "x-ads"}:
                import x_ads_smokes
                for mobile in (False, True):
                    ads_context = browser.new_context(
                        viewport=IPHONE_VIEWPORT if mobile else {"width": 1280, "height": 900},
                        is_mobile=mobile, has_touch=mobile, service_workers="block",
                    )
                    x_ads_smokes.run(ads_context.new_page(), url, log_in, open_home_integration)
                    ads_context.close()
            if scope in {"all", "core", "instagram-ads"}:
                import instagram_ads_smokes
                for mobile in (False, True):
                    ads_context = browser.new_context(
                        viewport=IPHONE_VIEWPORT if mobile else {"width": 1280, "height": 900},
                        is_mobile=mobile, has_touch=mobile, service_workers="block",
                    )
                    instagram_ads_smokes.run(ads_context.new_page(), url, log_in, open_home_integration)
                    ads_context.close()
            if scope in {"all", "core"}:
                import file_preview_smokes
                files_context = browser.new_context(service_workers="block")
                file_preview_smokes.run(files_context.new_page(), url, log_in)
                files_context.close()
                import integration_config_smokes
                config_context = browser.new_context(service_workers="block")
                integration_config_smokes.run(config_context.new_page(), url, log_in, open_home_integration)
                config_context.close()
                import seo_tools_smokes
                for mobile in (False, True):
                    seo_context = browser.new_context(
                        viewport=IPHONE_VIEWPORT if mobile else {"width": 1280, "height": 900},
                        is_mobile=mobile, has_touch=mobile, service_workers="block",
                    )
                    seo_tools_smokes.run(seo_context.new_page(), url, log_in, open_home_integration)
                    seo_context.close()
                import analytics_smokes
                analytics_context = browser.new_context(service_workers="block")
                analytics_smokes.run(analytics_context.new_page(), url, log_in)
                analytics_context.close()
                vercel_context = browser.new_context()
                vercel_analytics_smoke(vercel_context.new_page(), url)
                vercel_context.close()
                runway_context = browser.new_context()
                runway_options_smoke(runway_context.new_page(), url)
                runway_context.close()
                grok_context = browser.new_context()
                grok_video_storage_smoke(grok_context.new_page(), url)
                grok_context.close()
                upwork_context = browser.new_context()
                upwork_smoke(upwork_context.new_page(), url)
                upwork_context.close()
                approval_smokes.approval_smoke(browser, url)
                approval_smokes.whatsapp_media_smoke(browser, url)
                approval_smokes.x_exact_request_smoke(browser, url)
                import auto_approval_smokes
                auto_approval_smokes.auto_approval_smoke(browser, url)
                route_restore = browser.new_context()
                route_restore_page = route_restore.new_page()
                report_page_errors(route_restore_page, "workspace route supersession")
                workspace_route_supersession_smoke(route_restore_page, url)
                route_restore.close()

            if scope in {"all", "core", "admin-layout"}:
                desktop = browser.new_context()
                desktop.grant_permissions(["clipboard-read", "clipboard-write"], origin=url.rstrip("/"))
                desktop_page = desktop.new_page()
                report_page_errors(desktop_page, "admin desktop")
                login_error_mapping_smoke(desktop_page, url)
                stale_password_smoke(desktop_page, url)
                desktop_smoke(desktop_page, url)
                if scope in {"all", "core"}:
                    import browser_smokes
                    browser_context = browser.new_context(viewport={"width": 1280, "height": 900})
                    browser_smokes.run(browser_context.new_page(), url, log_in, open_home_integration)
                    browser_context.close()
                desktop.close()

                narrow_desktop = browser.new_context(viewport={"width": 1220, "height": 800})
                narrow_desktop_page = narrow_desktop.new_page()
                report_page_errors(narrow_desktop_page, "admin narrow desktop")
                narrow_desktop_smoke(narrow_desktop_page, url)
                narrow_desktop.close()

                mobile = browser.new_context(
                    viewport=IPHONE_VIEWPORT, device_scale_factor=3, is_mobile=True,
                    has_touch=True, user_agent=IPHONE_USER_AGENT,
                )
                mobile_page = mobile.new_page()
                report_page_errors(mobile_page, "admin mobile")
                mobile_smoke(mobile_page, url)
                mobile.close()

                iphone_pwa = browser.new_context(
                    viewport=IPHONE_VIEWPORT, device_scale_factor=3, is_mobile=True,
                    has_touch=True, user_agent=IPHONE_USER_AGENT,
                )
                iphone_pwa.add_init_script(
                    "Object.defineProperty(navigator, 'standalone', {get: () => true})"
                )
                iphone_pwa_page = iphone_pwa.new_page()
                report_page_errors(iphone_pwa_page, "admin iPhone PWA swipe")
                iphone_pwa_swipe_smoke(iphone_pwa_page, url)
                iphone_pwa.close()

            if scope in {"all", "core"}:
                # The mobile journey deliberately exercises the hard-refresh
                # gesture, which advances the mock's provider-usage fixture.
                # Run it after the shared desktop/mobile journey has asserted
                # the fixture transition so this independent journey cannot
                # consume that transition first.
                import host_inference_usage_smokes
                import tool_cost_usage_smokes
                for mobile in (False, True):
                    usage_context = browser.new_context(
                        viewport=IPHONE_VIEWPORT if mobile else {"width": 1280, "height": 900},
                        is_mobile=mobile, has_touch=mobile, service_workers="block",
                    )
                    usage_page = usage_context.new_page()
                    report_page_errors(
                        usage_page,
                        f"host inference usage {'mobile' if mobile else 'desktop'}",
                    )
                    host_inference_usage_smokes.run(
                        usage_page, url, log_in, mobile=mobile,
                    )
                    usage_context.clear_cookies()
                    tool_cost_usage_smokes.run(usage_page, url, log_in, mobile=mobile)
                    usage_context.close()

            if scope in {"all", "workspaces"}:
                fallback_workspaces = browser.new_context()
                fallback_page = fallback_workspaces.new_page()
                report_page_errors(fallback_page, "workspaces stylesheet fallback")
                log_in(fallback_page, url)
                workspace_smokes.web_app_stylesheet_fallback_smoke(fallback_page)
                fallback_workspaces.close()

                desktop_workspaces = browser.new_context()
                workspace_page = desktop_workspaces.new_page()
                report_page_errors(workspace_page, "workspaces desktop")
                log_in(workspace_page, url)
                workspace_smokes.desktop_smoke(workspace_page)
                desktop_workspaces.close()

                mobile_workspaces = browser.new_context(
                    viewport=IPHONE_VIEWPORT, device_scale_factor=3, is_mobile=True,
                    has_touch=True,
                )
                workspace_mobile_page = mobile_workspaces.new_page()
                report_page_errors(workspace_mobile_page, "workspaces mobile")
                log_in(workspace_mobile_page, url)
                workspace_smokes.mobile_smoke(workspace_mobile_page)
                mobile_workspaces.close()

                budget_workspaces = browser.new_context()
                budget_page = budget_workspaces.new_page()
                report_page_errors(budget_page, "workspaces turn budget")
                log_in(budget_page, url)
                workspace_smokes.web_app_turn_budget_smoke(budget_page)
                budget_workspaces.close()

                import app_chat_review_smokes
                for mobile, short_transcript in ((False, False), (True, False), (False, True)):
                    app_chat_context = browser.new_context(
                        viewport=IPHONE_VIEWPORT if mobile else {"width": 1280, "height": 900},
                        is_mobile=mobile, has_touch=mobile, service_workers="block",
                    )
                    app_chat_review_smokes.run(
                        app_chat_context.new_page(), url, log_in,
                        scroll_during_load=not mobile and not short_transcript,
                        short_transcript=short_transcript,
                    )
                    app_chat_context.close()
                activity_only_context = browser.new_context(service_workers="block")
                app_chat_review_smokes.run_activity_only_paging(activity_only_context.new_page(), url, log_in)
                activity_only_context.close()

                import dictation_smokes
                voice_context = browser.new_context(service_workers="block")
                voice_page = voice_context.new_page()
                report_page_errors(voice_page, "dictation recovery")
                dictation_smokes.run(voice_page, url, log_in)
                voice_context.close()

            if scope in {"all", "workspaces", "reminders"}:
                import reminders_smokes
                for mobile in (False, True):
                    reminder_context = browser.new_context(
                        viewport=IPHONE_VIEWPORT if mobile else {"width": 1280, "height": 900},
                        is_mobile=mobile, has_touch=mobile, service_workers="block",
                    )
                    reminders_smokes.run(reminder_context.new_page(), url, log_in)
                    reminder_context.close()

            if scope in {"all", "workspaces", "notices"}:
                import context_notices_smokes
                for mobile in (False, True):
                    notices_context = browser.new_context(
                        viewport=IPHONE_VIEWPORT if mobile else {"width": 1280, "height": 900},
                        is_mobile=mobile, has_touch=mobile, service_workers="block",
                    )
                    context_notices_smokes.run(notices_context.new_page(), url, log_in)
                    notices_context.close()
                    notices_context = browser.new_context(
                        viewport=IPHONE_VIEWPORT if mobile else {"width": 1280, "height": 900},
                        is_mobile=mobile, has_touch=mobile, service_workers="block",
                    )
                    context_notices_smokes.run_kern_notices(notices_context.new_page(), url, log_in)
                    notices_context.close()
                    notices_context = browser.new_context(
                        viewport=IPHONE_VIEWPORT if mobile else {"width": 1280, "height": 900},
                        is_mobile=mobile, has_touch=mobile, service_workers="block",
                    )
                    context_notices_smokes.run_turn_retries(notices_context.new_page(), url, log_in)
                    notices_context.close()

            if scope in {"all", "workspaces", "navigation-order"}:
                import navigation_order_smokes
                for touch in (False, True):
                    order_context = browser.new_context(
                        viewport=IPHONE_VIEWPORT if touch else {"width": 1280, "height": 900},
                        has_touch=touch, is_mobile=touch, service_workers="block",
                    )
                    navigation_order_smokes.run_agent_status(
                        order_context.new_page(), url, log_in,
                    )
                    order_context.close()
                    order_context = browser.new_context(
                        viewport=IPHONE_VIEWPORT if touch else {"width": 1280, "height": 900},
                        has_touch=touch, is_mobile=touch, service_workers="block",
                    )
                    navigation_order_smokes.run(
                        order_context.new_page(), url, log_in, touch=touch,
                    )
                    order_context.close()

        finally:
            browser.close()
        if webkit and scope in {"all", "workspaces"}:
            run_webkit_worker_startup_canary(playwright, url, headed=headed)
        if webkit and scope in {"all", "workspaces", "chat-images"}:
            import chat_image_smokes
            webkit_browser = playwright.webkit.launch(headless=not headed)
            try:
                image_context = webkit_browser.new_context(
                    viewport=IPHONE_VIEWPORT, is_mobile=True, has_touch=True, service_workers="block",
                )
                chat_image_smokes.run(image_context.new_page(), url, log_in)
                image_context.close()
            finally:
                webkit_browser.close()


@timed_group("webkit-worker-startup-and-browser-ui")
def run_webkit_worker_startup_canary(playwright, url: str, *, headed: bool) -> None:
    """Keep the engine-specific regression narrow; Chromium owns broad UI coverage."""
    try:
        browser = playwright.webkit.launch(headless=not headed)
    except Exception as exc:
        raise SystemExit(
            "Playwright WebKit is not installed. Run:\n"
            "  python3 -m playwright install webkit"
        ) from exc
    try:
        workspace = browser.new_context()
        workspace_page = workspace.new_page()
        report_page_errors(workspace_page, "WebKit worker-startup canary")
        log_in(workspace_page, url)
        workspace_smokes.web_app_worker_startup_smoke(workspace_page)
        workspace.close()
        import browser_smokes
        browser_context = browser.new_context(service_workers="block")
        browser_smokes.run(browser_context.new_page(), url, log_in, open_home_integration)
        browser_context.close()
    finally:
        browser.close()


def report_page_errors(page, label: str) -> None:
    page.on("pageerror", lambda error: print(f"[{label} page error] {error}", file=sys.stderr, flush=True))


def log_in(page, url: str) -> None:
    from playwright.sync_api import expect

    page.goto(url)
    expect(page.locator("#login")).to_be_visible()
    page.locator("#password").fill(PASSWORD)
    page.get_by_role("button", name="Log in").click()
    expect(page.locator("#app")).to_be_visible()
    # showApp() starts policy loading without awaiting it. Its render replaces
    # the integration cards, so a test opening one before this row exists can
    # lose its controls or OAuth content to that later render.
    expect(page.locator('#agent-runtime-integrations > section[data-integration="claude"]')).to_be_attached()


def grok_video_storage_smoke(page, url: str) -> None:
    """Operator credentials save as metadata only; reload/remove retain the UI contract."""
    from playwright.sync_api import expect
    log_in(page, url)
    page.locator('[data-action="open-home-integration"][data-guide="xai"]').click()
    expect(page.locator("#integration-detail-title")).to_have_text("Grok")
    enable = page.locator('[data-action="enable-integration"][data-integration="xai"]')
    was_enabled = enable.is_disabled()
    if not was_enabled:
        enable.click()
    # Enabling replaces the form; type only after that response rendered.
    expect(enable).to_be_disabled()
    expect(page.locator('[data-action="save-xai-video-storage"]')).to_be_enabled()
    page.locator("#xai-video-bucket").fill("my-test-videos")
    page.locator("#xai-video-access-key").fill("AKIA" + "A" * 16)
    page.locator("#xai-video-secret").fill("a" * 40)
    page.locator('[data-action="save-xai-video-storage"]').click()
    expect(page.locator("#xai-video-storage-message")).to_be_visible()
    expect(page.locator("#xai-video-storage-message")).to_contain_text("Saved.")
    expect(page.locator("#xai-video-secret")).to_have_value("")
    expect(page.locator("#xai-video-access-key")).to_have_value("")
    expect(page.locator("#xai-video-secret")).to_have_attribute("placeholder", "••••••••")
    expect(page.locator("#xai-video-access-key")).to_have_attribute("placeholder", "••••••••")
    page.reload(wait_until="domcontentloaded")
    expect(page.locator("#xai-video-bucket")).to_have_value("my-test-videos")
    expect(page.locator("#xai-video-secret")).to_have_value("")
    expect(page.locator("#xai-video-secret")).to_have_attribute("placeholder", "••••••••")
    expect(page.locator("#xai-video-access-key")).to_have_attribute("placeholder", "••••••••")
    page.locator('[data-action="delete-xai-video-storage"]').click()
    expect(page.locator("#xai-video-storage-message")).to_be_visible()
    expect(page.locator("#xai-video-storage-message")).to_contain_text("Removed.")
    expect(page.locator('[data-action="delete-xai-video-storage"]')).to_have_count(0)
    if not was_enabled:
        page.once("dialog", lambda dialog: dialog.accept())
        page.locator('[data-action="disable-integration"][data-integration="xai"]').click()
        expect(enable).to_be_enabled()


def workspace_route_supersession_smoke(page, url: str) -> None:
    """A delayed initial deep link must not undo a newer navigation, and a
    transient index failure must not poison later Workspace opens."""
    from playwright.sync_api import expect

    first_index = True

    def fail_first_workspace_index(route) -> None:
        nonlocal first_index
        if first_index:
            first_index = False
            route.fulfill(
                status=503,
                content_type="application/json",
                body='{"error":{"message":"temporary workspace index failure"}}',
            )
        else:
            route.continue_()

    page.route("**/v1/workspace/chat/threads*", fail_first_workspace_index)
    page.goto(f"{url}#chat/thread-1")
    page.evaluate(
        """() => {
          const nativeFetch = window.fetch.bind(window);
          const chatReady = new Promise(resolve => { window.__releaseChatMount = resolve; });
          window.fetch = (input, options) => String(input) === "/workspace/chat.html"
            ? chatReady.then(() => nativeFetch(input, options))
            : nativeFetch(input, options);
        }"""
    )
    page.locator("#password").fill(PASSWORD)
    page.get_by_role("button", name="Log in").click()
    expect(page.locator("#app")).to_be_visible()
    page.wait_for_function(
        "() => history.state?.kernWorkspaceRoute === 'chat' "
        "&& history.state?.itemId === 'thread-1'"
    )
    page.get_by_role("button", name="Home", exact=True).click()
    expect(page).to_have_url(re.compile(r"#home$"))
    page.evaluate("window.__releaseChatMount()")
    page.wait_for_function("() => Boolean(window.KernWorkspaceRoots.chat)")
    for _ in range(100):
        if not first_index:
            break
        page.wait_for_timeout(100)
    if first_index:
        raise AssertionError("the initial Workspace index request was not exercised")
    page.wait_for_timeout(100)
    expect(page.locator("#panel-home")).to_be_visible()
    expect(page).to_have_url(re.compile(r"#home$"))
    page.get_by_role("button", name="New chat", exact=True).click()
    expect(page.locator("#panel-workspace-chat")).to_be_visible()
    expect(page).to_have_url(re.compile(r"#chat/new$"))

    archived = page.request.post(
        f"{url.rstrip('/')}/v1/workspace/chat/threads/thread-1/archive",
        headers={"X-Kern-Csrf": "1"},
    )
    if not archived.ok:
        raise AssertionError(f"could not prepare archived route regression: {archived.status}")
    page.evaluate("window.KernHost.refreshNavigation()")
    page.get_by_role("button", name="Home", exact=True).click()
    page.get_by_role("button", name="Memory", exact=True).click()
    expect(page.locator("#panel-workspace-global")).to_be_visible()
    delayed_archived_routes = []

    def delay_archived_index(route) -> None:
        delayed_archived_routes.append(route)

    page.route("**/v1/workspace/chat/threads?spawned=false&archived=true", delay_archived_index)
    page.evaluate(
        """() => {
          history.pushState({ kernWorkspaceRoute: "chat", itemId: "thread-1" }, "", "#chat/thread-1");
          dispatchEvent(new PopStateEvent("popstate", { state: history.state }));
        }"""
    )
    for _ in range(100):
        if delayed_archived_routes:
            break
        page.wait_for_timeout(25)
    if not delayed_archived_routes:
        raise AssertionError("the archived thread lookup was not delayed")
    # Child-owned navigation must invalidate this older host restore even
    # though it does not pass through a host sidebar action.
    page.evaluate("window.KernHost.navigateWorkspace('memory')")
    delayed_archived_routes.pop().continue_()
    page.unroute("**/v1/workspace/chat/threads?spawned=false&archived=true", delay_archived_index)
    page.wait_for_timeout(150)
    expect(page.locator('[data-action="show-chat-archive"]')).to_have_attribute(
        "aria-pressed", "false"
    )
    expect(page.locator("#panel-workspace-global")).to_be_visible()
    expect(page).to_have_url(re.compile(r"#memory$"))
    restored = page.request.post(
        f"{url.rstrip('/')}/v1/workspace/chat/threads/thread-1/unarchive",
        headers={"X-Kern-Csrf": "1"},
    )
    if not restored.ok:
        raise AssertionError(f"could not clean up archived route regression: {restored.status}")

    # A sidebar index is best-effort context, not a prerequisite for an
    # unrelated global Workspace deep link.
    page.unroute("**/v1/workspace/chat/threads*", fail_first_workspace_index)

    def fail_chat_index(route) -> None:
        route.fulfill(
            status=503,
            content_type="application/json",
            body='{"error":{"message":"chat index unavailable"}}',
        )

    seeded_memory = page.request.put(
        f"{url.rstrip('/')}/v1/workspace/memory/pages/route-regression",
        headers={"X-Kern-Csrf": "1"},
        data={
            "description": "Use before planning a release",
            "content": "Keep release notes concise.",
            "expected_revision": 0,
        },
    )
    if not seeded_memory.ok:
        raise AssertionError(
            f"could not prepare global route regression: {seeded_memory.status}"
        )
    page.route("**/v1/workspace/chat/threads*", fail_chat_index)
    page.context.clear_cookies()
    page.goto(f"{url}#memory/route-regression")
    page.locator("#password").fill(PASSWORD)
    page.get_by_role("button", name="Log in").click()
    expect(page.locator("#panel-workspace-global")).to_be_visible()
    expect(page.locator("#memory-page-id")).to_have_value("route-regression")
    expect(page).to_have_url(re.compile(r"#memory/route-regression$"))
    page.unroute("**/v1/workspace/chat/threads*", fail_chat_index)


def login_error_mapping_smoke(page, url: str) -> None:
    """A post-password ceremony failure must not be mislabeled as a bad password."""
    from playwright.sync_api import expect

    recovery_message = "Public hostname changed; reset admin passkeys during reconfigure."

    def reject_passkey_start(route) -> None:
        route.fulfill(
            status=403,
            content_type="application/json",
            body=f'{{"error":{{"message":"{recovery_message}"}}}}',
        )

    page.route("**/v1/login", reject_passkey_start)
    try:
        page.goto(url)
        page.locator("#password").fill(PASSWORD)
        page.get_by_role("button", name="Log in").click()
        expect(page.locator("#login-error")).to_have_text(recovery_message)
        expect(page.locator("#login")).to_be_visible()
    finally:
        page.unroute("**/v1/login", reject_passkey_start)


def stale_password_smoke(page, url: str) -> None:
    from playwright.sync_api import expect

    page.context.add_cookies(
        [{"name": "tc_admin_session", "value": "stale", "url": url}]
    )
    page.goto(url)
    expect(page.locator("#login")).to_be_visible()
    expect(page.locator("#notice")).to_be_hidden()
    expect(page.locator("#notice")).not_to_contain_text("unauthorized")
    page.evaluate(
        "() => import('/admin_ui/helpers.js').then(({ notice }) => notice('Another error', 'error'))"
    )
    expect(page.locator("#notice")).to_have_text("Another error")
    expect(page.locator("#notice")).to_be_visible()
    page.evaluate(
        "() => import('/admin_ui/helpers.js').then(({ notice }) => notice('', ''))"
    )
    page.context.clear_cookies()


def session_activity_smoke(page) -> None:
    """Background calls do not refresh idle expiry; trusted UI activity does."""
    page.evaluate(
        """() => {
          window.__kernRealDateNow = Date.now;
          Date.now = () => window.__kernRealDateNow() + 61_000;
        }"""
    )
    try:
        inactive_path = "/v1/health?activity-smoke=inactive"
        with page.expect_request(lambda request: request.url.endswith(inactive_path)) as captured:
            page.evaluate(
                """path => import('/admin_ui/api.js')
                  .then(({ api }) => api("GET", path))""",
                inactive_path,
            )
        if "x-kern-session-activity" in captured.value.headers:
            raise AssertionError("background admin API call refreshed session activity")

        # Playwright generates trusted input events, unlike element.click() or
        # dispatchEvent(), so this exercises the same path as a real operator.
        page.keyboard.press("Shift")
        active_path = "/v1/health?activity-smoke=active"
        with page.expect_request(lambda request: request.url.endswith(active_path)) as captured:
            page.evaluate(
                """path => import('/admin_ui/api.js')
                  .then(({ api }) => api("GET", path))""",
                active_path,
            )
        if captured.value.headers.get("x-kern-session-activity") != "1":
            raise AssertionError("trusted operator input did not refresh session activity")
    finally:
        page.evaluate("() => { Date.now = window.__kernRealDateNow; delete window.__kernRealDateNow; }")


def github_override_smoke(page) -> None:
    from playwright.sync_api import expect

    scope = page.locator("#github-credential-scope")
    status = page.locator("#github-credential-status")
    scope.select_option("infiloop2/kern")
    expect(status).to_contain_text("Uses the default")
    expect(page.locator("#github-app-id")).to_have_value("")
    page.locator("#github-credential-mode").select_option("pat")
    page.locator("#github-token").fill("github_pat_scoped")
    page.get_by_role("button", name="Set credential").click()
    expect(status).to_contain_text("Configured: fine-grained token")
    expect(page.locator("#github-token")).to_have_value("")
    scope.select_option("")
    expect(status).to_contain_text("GitHub App 12345")
    scope.select_option("infiloop2/kern")
    page.get_by_role("button", name="Clear credential").click()
    expect(status).to_contain_text("Uses the default")
    scope.select_option("")
    expect(status).to_contain_text("GitHub App 12345")


def open_home_integration(page, guide_id: str) -> None:
    """Return to Home when needed and open one integration card."""
    from playwright.sync_api import expect

    if not page.locator("#panel-home").is_visible():
        back = page.locator(".home-back:visible")
        if back.count():
            back.click()
        else:
            page.get_by_role("button", name="Home", exact=True).click()
    card = page.locator(f"#panel-home .home-integration-card[data-guide='{guide_id}']")
    expect(card).to_be_visible()
    # Home also fetches /v1/tools, and response headers can arrive before JSON
    # parsing/rendering. Wait for the previous tool rows to be replaced by the
    # Integration refresh before letting callers edit their inputs.
    previous_row = page.query_selector("#tools [data-tool-row]")
    try:
        card.click()
        page.wait_for_function("""previous => {
            const current = document.querySelector('#tools [data-tool-row]');
            return current && current !== previous;
        }""", arg=previous_row)
    finally:
        if previous_row is not None:
            previous_row.dispose()
    expect(page.locator("#panel-network")).to_be_visible()
    expect(page.locator("#integration-detail-title")).not_to_have_text("Integration")


def focused_detail_scroll_smoke(page) -> None:
    """Opening another Home detail resets a deliberately scrolled document."""
    from playwright.sync_api import expect

    tools_responses = 0

    def guide_refresh_response(response):
        nonlocal tools_responses
        if response.url.endswith("/v1/tools"):
            tools_responses += 1
        # Network entry refreshes tool rows, then refreshes the guide separately.
        return response.url.endswith("/v1/tools") and tools_responses == 2

    # Test the panel's reset, not an unfinished setup animation or Playwright
    # scrolling the target into view. Other journeys exercise physical clicks.
    with page.expect_response(guide_refresh_response) as guide_response:
        page.locator("#runtime-overview .runtime-summary[data-runtime='codex']").evaluate(
            """button => {
              window.scrollTo({top: document.body.scrollHeight, behavior: "instant"});
              if (window.scrollY <= 24) throw new Error("integration guide is not scrollable");
              // Keep setup and navigation in one task: a prior panel refresh
              // must not reset the starting offset between the two operations.
              button.click();
            }"""
        )
    guide_response.value.body()
    expect(page.locator("#integration-detail-title")).to_have_text("OpenAI")
    # Let the completed refresh and resulting layout run before checking position.
    page.evaluate("() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)))")
    # Never repair the scroll in the test or relax the position contract.
    page.wait_for_function("() => window.scrollY <= 24", timeout=5000)


def runway_options_smoke(page, url: str) -> None:
    """Longer prompt allowance is visible beside inputs and in common notes."""
    from playwright.sync_api import expect

    log_in(page, url)
    open_home_integration(page, "tool:runway")
    guide = page.locator("[data-guide-section='tool:runway']")
    expect(guide.locator(".guide-technical-details")).to_contain_text("allow_longer_text")
    expect(guide.locator(".guide-technical-details")).to_contain_text("5,120 UTF-8 bytes")
    for action in ("generate_video", "edit_video", "generate_image"):
        capability = guide.locator(".guide-capability").filter(
            has=page.locator("h4 code", has_text=re.compile(f"^{action}$")))
        capability.locator(".guide-action-contract > summary").click()
        prompt = capability.locator("tr").filter(has=page.locator("td code", has_text=re.compile("^prompt$")))
        expect(prompt.locator(".guide-input-protection")).to_have_text(
            "Parameter guard applied (with allowed longer text up to 5 KB (5,120 UTF-8 bytes))")
        expect(prompt).to_contain_text("allow_longer_text")
    video = guide.locator(".guide-capability").filter(
        has=page.locator("h4 code", has_text=re.compile("^generate_video$")))
    image_url = video.locator("tr").filter(has=page.locator("td code", has_text=re.compile("^image_url$")))
    expect(image_url).to_have_count(0)
    image_asset = video.locator("tr").filter(has=page.locator("td code", has_text=re.compile("^image_asset_id$")))
    expect(image_asset.locator(".guide-input-protection")).to_contain_text("Validated:")
    expect(image_asset).to_contain_text("tool ownership, expiry")


def vercel_analytics_smoke(page, url: str) -> None:
    """The new tool uses the standard guide, disclosures and secret-config UI."""
    from playwright.sync_api import expect

    log_in(page, url)
    open_home_integration(page, "tool:vercel_analytics")
    expect(page.locator("#integration-detail-title")).to_have_text("Vercel Analytics")
    guide = page.locator("[data-guide-section='tool:vercel_analytics']")
    expect(guide).to_contain_text("query_visits")
    expect(guide).to_contain_text("list_teams")
    expect(guide).not_to_contain_text("query_events")
    expect(guide).to_contain_text("list_projects")
    expect(guide).to_contain_text("What leaves this host")
    expect(guide).to_contain_text("How long Vercel retains it")
    expect(guide).to_contain_text("not an analytics-only credential")
    expect(guide).to_contain_text("VERCEL_ACCESS_TOKEN")
    expect(guide).not_to_contain_text("VERCEL_ANALYTICS_PROJECTS")
    expect(guide.get_by_role("link", name="Vercel privacy notice").first).to_have_attribute("href", "https://vercel.com/legal/privacy-notice")
    assert_no_horizontal_overflow(page, "Vercel Analytics integration")


def upwork_smoke(page, url: str) -> None:
    from playwright.sync_api import expect

    log_in(page, url)
    open_home_integration(page, "tool:upwork")
    expect(page.locator("#integration-detail-title")).to_have_text("Upwork")
    guide = page.locator("[data-guide-section='tool:upwork']")
    expect(guide).to_contain_text("search_jobs")
    expect(guide).not_to_contain_text("list_tools")
    expect(guide).to_contain_text("submit_proposal")
    expect(guide).not_to_contain_text("execute_tool")
    expect(guide).to_contain_text("What leaves this host")
    expect(guide).to_contain_text("How long Upwork retains it")
    expect(guide).to_contain_text("requires approval for submissions and messages")
    expect(guide).to_contain_text("get_account")
    expect(guide).not_to_contain_text("list_contracts")
    expect(guide.locator(".guide-capability")).to_have_count(13)
    expect(gmail_capability(guide, "get_proposal_requirements")).not_to_contain_text("approval required")
    expect(guide).not_to_contain_text("prepare_proposal")
    expect(guide).not_to_contain_text("save_job")
    expect(guide).not_to_contain_text("unsave_job")
    expect(gmail_capability(guide, "submit_proposal")).to_contain_text("approval required")
    expect(guide.get_by_role("link", name="Upwork privacy policy").first).to_have_attribute("href", "https://www.upwork.com/legal#privacy")
    row = page.locator('[data-tool-row="upwork"]')
    expect(row.locator('input[id^="tool-config-"]')).to_have_count(0)
    if row.get_by_role("button", name="Enable", exact=True).is_disabled():
        row.get_by_role("button", name="Disable", exact=True).click()
    row.get_by_role("button", name="Enable", exact=True).click()
    expect(row.get_by_role("button", name="Connect account", exact=True)).to_be_visible()
    connect_route = "**/v1/tools/upwork/oauth_connect/start"
    original_url = page.url
    for width in (1440, 390):
        page.set_viewport_size({"width": width, "height": 844})
        for status, body in ((403, "<html>Access denied</html>"), (502, ""), (200, "invalid")):
            page.route(connect_route, lambda route, request, status=status, body=body: route.fulfill(
                status=status, content_type="text/html", body=body,
            ))
            try:
                row.get_by_role("button", name="Connect account", exact=True).click()
                expect(row.locator("[data-tool-message]")).to_have_text(
                    "This request could not be completed. Please try again."
                    if status == 502 else f"Server returned an invalid JSON response (HTTP {status})."
                )
                assert page.url == original_url, "failed connect navigated away"
                assert_no_horizontal_overflow(page, "Upwork connection error")
            finally:
                page.unroute(connect_route)
            if status == 502:
                expect(page.locator("#overload-status")).to_be_hidden(timeout=15000)

        message = "Upwork Connect is currently only available through localhost. Open Kern through an SSH tunnel and try Connect again."
        page.route(connect_route, lambda route: route.fulfill(
            status=400, content_type="application/json", body=json.dumps({"error": {"message": message}}),
        ))
        try:
            row.get_by_role("button", name="Connect account", exact=True).click()
            expect(row.locator("[data-tool-message]")).to_have_text(message)
            assert page.url == original_url, "rejected callback navigated away"
            assert_no_horizontal_overflow(page, "Upwork localhost connection guidance")
        finally:
            page.unroute(connect_route)

    # A non-JSON 401 must still trigger session recovery. Reload afterwards
    # to restore the application's real unauthorized handler.
    page.route(connect_route, lambda route: route.fulfill(
        status=401, content_type="text/html", body="<html>Unauthorized</html>",
    ))
    try:
        result = page.evaluate("""async () => {
          const { api, setUnauthorizedHandler } = await import('/admin_ui/api.js');
          let handled = false;
          setUnauthorizedHandler(() => { handled = true; });
          try { await api('POST', '/v1/tools/upwork/oauth_connect/start', {}); }
          catch (error) { return { handled, message: error.message }; }
        }""")
        assert result == {"handled": True, "message": "unauthorized"}, result
    finally:
        page.unroute(connect_route)
    page.set_viewport_size({"width": 1440, "height": 844})
    page.reload()
    expect(page.locator("#app")).to_be_visible()
    open_home_integration(page, "tool:upwork")
    page.evaluate("""async () => {
      const { api } = await import('/admin_ui/api.js');
      await api('POST', '/v1/tools/upwork/oauth_connect/complete', {
        code: 'mock-auth-code', state: 'mock-state',
        redirect_uri: location.origin + '/oauth/callback', connection_id: 'default'
      });
      const { refreshTools } = await import('/admin_ui/tools.js');
      await refreshTools();
    }""")
    expect(row.get_by_role("button", name="Disconnect", exact=True)).to_be_visible()
    expect(row.get_by_role("button", name="Connect another account", exact=True)).to_have_count(0)
    expect(row.get_by_role("button", name="Reconnect", exact=True)).to_have_count(0)
    page.set_viewport_size({"width": 390, "height": 844})
    assert_no_horizontal_overflow(page, "Upwork integration")


def gmail_capability(guide, action_id: str):
    """One action card, addressed by its heading rather than any text in it."""
    return guide.locator(".guide-capability").filter(
        has=guide.page.locator(".guide-capability-head code", has_text=re.compile(rf"^{action_id}$"))
    )


class SidebarTaskStyle(TypedDict):
    lines: float
    clamp: str


def sidebar_task_style(page, selector: str) -> SidebarTaskStyle:
    return page.wait_for_function("""selector => {
      const element = document.querySelector(selector);
      if (!element || !element.isConnected) return false;
      const style = getComputedStyle(element);
      const height = element.getBoundingClientRect().height;
      const lineHeight = parseFloat(style.lineHeight);
      if (!Number.isFinite(lineHeight) || lineHeight <= 0 || height <= 0) return false;
      return {lines: height / lineHeight, clamp: style.webkitLineClamp};
    }""", arg=selector, timeout=5000).json_value()


def assert_sidebar_task_layout(task_style: SidebarTaskStyle) -> None:
    if task_style["clamp"] != "3" or not 1 < task_style["lines"] <= 3.1:
        raise AssertionError(f"sidebar task did not wrap within three lines: {task_style}")


def custom_domain_smoke(page) -> None:
    from playwright.sync_api import expect

    # Custom domain controls get the same focused integration page.
    open_home_integration(page, "custom_domain")
    expect(page.locator("#domain-rule-count")).to_have_text("0 domains enabled")
    expect(page.locator("#domain-rule-count")).to_have_class("status disabled")
    expect(page.locator("#custom-domain-details")).to_be_visible()
    expect(page.locator("#domain-rules")).to_contain_text("No custom domains configured")
    page.locator("#policy-domain").fill("api.example.com")
    methods = page.get_by_role("group", name="HTTP methods", exact=True)
    expect(methods.get_by_role("button")).to_have_count(6)
    expect(methods.locator('[aria-pressed="true"]')).to_have_count(0)
    page.get_by_role("button", name="Add domain rule", exact=True).click()
    expect(page.locator("[data-integration-message='custom_domain']")).to_contain_text("at least one HTTP method")
    for method in ("GET", "HEAD", "POST", "PUT", "PATCH", "DELETE"):
        button = methods.get_by_role("button", name=method, exact=True)
        button.click()
        expect(button).to_have_attribute("aria-pressed", "true")
        if method not in ("GET", "HEAD"):
            button.focus()
            page.keyboard.press("Space")
            expect(button).to_have_attribute("aria-pressed", "false")
    guard = page.locator("#policy-guard-request-content")
    expect(guard).not_to_be_checked()
    websocket = page.locator("#policy-allow-websocket")
    websocket.check()
    guard.check()
    expect(websocket).not_to_be_checked()
    expect(websocket).to_be_disabled()
    guard.uncheck()
    expect(websocket).to_be_enabled()
    expect(websocket).not_to_be_checked()
    guard.check()
    page.get_by_role("button", name="Add domain rule", exact=True).click()
    domain_message = page.locator("[data-integration-message='custom_domain']")
    expect(domain_message).to_contain_text("Domain rule for api.example.com saved")
    expect(page.locator("#domain-rule-count")).to_have_text("1 domain enabled")
    expect(page.locator("#domain-rule-count")).to_have_class("status enabled")
    expect(page.locator("#domain-rules")).to_contain_text("api.example.com")
    expect(page.locator("#domain-rules")).to_contain_text("GET, HEAD")
    expect(page.locator("#domain-rules tr").nth(1).locator("td").nth(2)).to_have_text("on")
    expect(methods.locator('[aria-pressed="true"]')).to_have_count(0)
    expect(guard).not_to_be_checked()
    expect(websocket).to_be_enabled()
    saved_policy = page.evaluate("async () => (await (await import('/admin_ui/api.js')).api('GET', '/v1/network/policy')).network_controls")
    assert saved_policy["network_integrations"]["custom"]["domains"]["api.example.com"] == {
        "allow_http_methods": ["GET", "HEAD"], "guard_request_content": True,
    }
    expect(page.locator("#domain-rules tr").nth(1).locator("td").nth(3)).to_have_text("off")
    page.once("dialog", lambda dialog: dialog.accept())
    page.locator("#domain-rules").get_by_role("button", name="Remove", exact=True).click()
    expect(domain_message).to_contain_text("Domain rule for api.example.com removed")
    expect(page.locator("#domain-rule-count")).to_have_text("0 domains enabled")
    expect(page.locator("#domain-rule-count")).to_have_class("status disabled")
    expect(page.locator("#domain-rules")).to_contain_text("No custom domains configured")



def desktop_smoke(page, url: str) -> None:
    from playwright.sync_api import expect

    log_in(page, url)
    session_activity_smoke(page)
    page.evaluate(
        "() => import('/admin_ui/helpers.js').then(({ notice }) => notice('unauthorized', 'error'))"
    )
    expect(page.locator("#notice")).to_have_text("unauthorized")
    expect(page.locator("#notice")).to_be_visible()
    page.evaluate(
        "() => import('/admin_ui/helpers.js').then(({ notice }) => notice('', ''))"
    )
    expect(page.locator("body")).to_contain_text("kern-mock")
    expect(page.locator("#agent-name")).to_have_text("Host: kern-mock")
    expect(page.locator("#mobile-nav-toggle")).to_be_hidden()
    expect(page.locator("#upgrade-notice")).to_have_count(0)
    expect(page.locator("#panel-home")).to_be_visible()
    home_sidebar_box = page.locator("#sidebar").bounding_box()
    if not home_sidebar_box:
        raise AssertionError("desktop sidebar is not visible on Home")
    expect(page.locator("#health")).to_contain_text("ok")
    version_tile = page.locator("#health .version-tile")
    expect(version_tile).to_contain_text(VERSION)
    expect(version_tile).not_to_contain_text("runtime")
    expect(version_tile).not_to_contain_text("state")
    expect(version_tile).not_to_contain_text("ok")
    expect(version_tile).not_to_contain_text("Upgrade available")
    upgrade_notice = page.locator("#health .home-upgrade-notice")
    expect(upgrade_notice).to_contain_text("Upgrade available: version 99.0.0")
    expect(upgrade_notice).to_contain_text("Use your operator plane to upgrade.")
    expect(page.locator("#health")).to_contain_text("Memory")
    expect(page.locator("#health")).to_contain_text("Admin volume")
    expect(page.locator("#health")).to_contain_text("Agent volume")
    stats = page.locator("#health .stat-history")
    expect(stats).to_have_attribute("aria-label", "Agent stats")
    expect(stats.locator(".stat-history-title")).to_have_text("Stats")
    expect(stats.locator(".stat-history-grid").first.locator(".history-stat-value")).to_have_text(["24", "1,286", "9,431"])
    expect(stats.locator(".stat-history-grid").first.locator(".history-stat-label")).to_have_text(
        ["Threads", "Inbound messages", "Agent activity"]
    )
    expect(page.locator("#panel-home").get_by_role("button", name="Reboot host")).to_be_visible()
    expect(page.locator("#home-hero")).to_have_count(0)
    expect(page.get_by_role("button", name="New chat", exact=True)).to_be_visible()
    expect(page.get_by_role("button", name="New app", exact=True)).to_be_visible()
    # Home is the single administration destination. Agent types remain
    # visible as first-class workspace sections.
    headings = page.locator("#sidebar .sidebar-section-title:visible")
    expect(headings).to_have_count(4)
    expect(headings.nth(0)).to_have_text("Chat")
    expect(headings.nth(1)).to_have_text("Apps")
    expect(headings.nth(2)).to_have_text("Standing agents")
    expect(headings.nth(3)).to_have_text("Spawned agents")
    # Home, Swarm, Approvals, Memory, and Analytics are tabs; Schedules is a section heading.
    expect(page.locator("#sidebar .tab-button")).to_have_count(5)
    expect(
        page.locator("#chat-nav-items [data-action='open-chat'][data-item-id='thread-1']")
    ).to_be_visible()
    original_viewport = page.viewport_size
    page.set_viewport_size({"width": 1000, "height": 420})
    sidebar_scroll = page.locator("#sidebar").evaluate(
        """element => ({
          overflowY: getComputedStyle(element).overflowY,
          clientHeight: element.clientHeight,
          scrollHeight: element.scrollHeight,
          scrollTop: (element.scrollTop = element.scrollHeight),
        })"""
    )
    if sidebar_scroll["overflowY"] != "auto":
        raise AssertionError(f"Home sidebar is not scrollable: {sidebar_scroll}")
    if sidebar_scroll["scrollHeight"] <= sidebar_scroll["clientHeight"]:
        raise AssertionError(f"Home sidebar did not overflow the short viewport: {sidebar_scroll}")
    if sidebar_scroll["scrollTop"] <= 0:
        raise AssertionError(f"Home sidebar could not scroll to its lower controls: {sidebar_scroll}")
    if original_viewport:
        page.set_viewport_size(original_viewport)
    # The mock starts this thread behind its current backend marker. Opening it
    # clears the dot only after the current event stream has rendered; reload
    # then proves the cleared state is durable and not browser-local.
    thread_one_nav = page.locator(
        "#chat-nav-items [data-action='open-chat'][data-item-id='thread-1']"
    )
    task_line = thread_one_nav.locator(".workspace-nav-task")
    expect(task_line).to_have_text(
        "Document the theming setup and open a pull request with the implementation and test evidence"
    )
    task_selector = "#chat-nav-items [data-item-id='thread-1'] .workspace-nav-task"
    # A sidebar refresh replaces its rows. Exercise the detached interval that
    # used to produce NaN and an empty clamp on a one-shot style read.
    page.evaluate("""selector => {
      const element = document.querySelector(selector);
      const marker = document.createComment('sidebar refresh');
      element.replaceWith(marker);
      setTimeout(() => marker.replaceWith(element), 75);
    }""", task_selector)
    task_style = sidebar_task_style(page, task_selector)
    assert_sidebar_task_layout(task_style)
    # Check that the assertion rejects a missing clamp without injecting an
    # inline stylesheet, which the admin UI Content Security Policy blocks.
    try:
        assert_sidebar_task_layout({**task_style, "clamp": "none"})
    except AssertionError:
        pass
    else:
        raise AssertionError("broken sidebar clamp passed the layout assertion")
    short_task_fits = task_line.evaluate("""element => {
      const original = element.textContent;
      try {
        element.textContent = 'Document theming, add tests, and open the pull PR';
        return element.scrollHeight <= element.clientHeight;
      } finally {
        element.textContent = original;
      }
    }""")
    if not short_task_fits:
        raise AssertionError("49-character sidebar task was clipped")
    name_line = thread_one_nav.locator(".workspace-nav-label")
    # Keep the fixture, measurement and cleanup in one browser task. A sidebar
    # refresh between evaluate calls can replace the long name with the real one.
    name_style = name_line.evaluate("""element => {
      const original = element.textContent;
      try {
        element.textContent = 'A very long agent name '.repeat(12);
        return {
          overflowed: element.scrollWidth > element.clientWidth,
          ellipsis: getComputedStyle(element).textOverflow,
        };
      } finally {
        element.textContent = original;
      }
    }""")
    if name_style != {"overflowed": True, "ellipsis": "ellipsis"}:
        raise AssertionError(f"sidebar name did not truncate: {name_style}")
    expect(task_line).to_be_visible()
    expect(thread_one_nav).to_have_attribute("title", re.compile(r"Document the theming setup.*New activity$", re.S))
    expect(page.locator("#chat-nav-items [data-item-id='thread-2'] .workspace-nav-task")).to_have_count(0)
    expect(thread_one_nav.locator(".workspace-nav-unseen")).to_be_visible()
    expect(thread_one_nav).to_have_attribute("title", re.compile(r"New activity$"))
    thread_one_nav.click()
    expect(thread_one_nav.locator(".workspace-nav-unseen")).to_have_count(0)
    page.get_by_role("button", name="Home", exact=True).click()
    page.reload(wait_until="domcontentloaded")
    expect(thread_one_nav.locator(".workspace-nav-unseen")).to_have_count(0)
    if page.evaluate("() => Object.keys(localStorage).some(key => key.includes('last-seen'))"):
        raise AssertionError("workspace read markers must not be stored in localStorage")
    page.get_by_role("button", name="New chat", exact=True).click()
    expect(page.locator("#panel-workspace-chat")).to_be_visible()
    expect(page.locator("#panel-workspace-chat").locator(".chat-app")).to_be_visible()
    expect(page.locator("#panel-home")).to_be_hidden()
    page.get_by_role("button", name="Home", exact=True).click()
    expect(page.locator("#panel-home")).to_be_visible()
    runtime_toggle = page.locator('[data-overview-group="runtimes"] .runtime-overview-toggle')
    host_ai_toggle = page.locator('[data-overview-group="host-ai"] .runtime-overview-toggle')
    tools_toggle = page.locator('[data-overview-group="tools"] .runtime-overview-toggle')
    runtime_refreshes = []
    page.on("request", lambda request: runtime_refreshes.append(request.url)
            if "/v1/agent-runtime/refresh" in request.url else None)
    expect(page.locator(".runtime-overview-toggle")).to_have_count(3)
    expect(runtime_toggle).to_be_visible()
    expect(host_ai_toggle).to_be_visible()
    expect(runtime_toggle).to_contain_text("Agent runtimes")
    expect(host_ai_toggle).to_contain_text("Host AI")
    expect(runtime_toggle).to_have_attribute("aria-expanded", "false")
    expect(host_ai_toggle).to_have_attribute("aria-expanded", "false")
    expect(page.locator("#runtime-overview .runtime-summary").first).to_be_hidden()
    expect(page.locator("#runtime-overview")).to_contain_text("Codex")
    expect(page.locator("#runtime-overview")).to_contain_text("Claude Code")
    expect(page.locator("#runtime-overview")).to_contain_text("Grok")
    expect(page.locator("#runtime-overview")).to_contain_text("Grok 2")
    expect(page.locator("#runtime-overview")).to_contain_text("Hermes")
    expect(page.locator("#runtime-overview")).to_contain_text("OpenAI host")
    expect(page.locator("#runtime-overview")).to_contain_text("TypeSafe")
    expect(page.locator("#runtime-overview")).to_contain_text("deactivated")
    with page.expect_request(re.compile(r"/v1/agent-runtime/refresh")):
        runtime_toggle.click()
    expect(runtime_toggle).to_have_attribute("aria-expanded", "true")
    expect(page.locator('[data-overview-group="runtimes"] .runtime-summary').first).to_be_visible()
    expect(page.locator('[data-overview-group="host-ai"] .runtime-summary').first).to_be_hidden()
    # Before any subscription login there is no quota usage, so those runtime
    # statuses stand alone. Hermes retains its real metered usage, but there
    # are no empty quota rings, unavailable notes, or stat placeholders.
    expect(page.locator("#runtime-overview .usage-ring")).to_have_count(0)
    expect(page.locator('#runtime-overview .runtime-overview-group:not([data-overview-group="tools"]) .runtime-usage')).to_have_count(3)
    expect(page.locator("#runtime-overview .runtime-summary-bedrock .runtime-usage")).to_have_count(1)
    expect(page.locator("#runtime-overview")).not_to_contain_text("--")
    expect(page.locator("#runtime-overview .runtime-summary-host-inference")).to_have_count(2)
    expect(page.locator("#runtime-overview .runtime-summary-host-inference").nth(0)).to_contain_text(
        "$0.0012"
    )
    expect(page.locator("#runtime-overview .runtime-summary-host-inference").nth(1)).to_contain_text(
        "$0.0001"
    )
    expect(page.locator('[data-overview-group="runtimes"] .runtime-stat-cost')).to_have_count(1)
    assert_runtime_summaries_do_not_magnify(page)
    host_ai_toggle.click()
    expect(runtime_toggle).to_have_attribute("aria-expanded", "false")
    expect(host_ai_toggle).to_have_attribute("aria-expanded", "true")
    expect(page.locator('[data-overview-group="runtimes"] .runtime-summary').first).to_be_hidden()
    expect(page.locator('[data-overview-group="host-ai"] .runtime-summary').first).to_be_visible()
    expect(host_ai_toggle).to_contain_text("$0.0013 MTD")
    expect(tools_toggle).to_have_attribute("aria-expanded", "false")
    tools_toggle.click()
    expect(tools_toggle).to_have_attribute("aria-expanded", "true")
    assert len(runtime_refreshes) == 1, "Host AI and Tools must not probe agent runtimes"
    expect(page.locator("#panel-home").get_by_role("heading", name="Agent runtimes")).to_have_count(1)
    expect(page.locator("#panel-home").get_by_text("Provider usage")).to_have_count(0)
    expect(page.get_by_role("button", name="Start Codex login")).to_have_count(0)
    expect(page.get_by_role("button", name="Start Claude login")).to_have_count(0)
    expect(page.get_by_role("button", name="Start Grok login")).to_have_count(0)
    expect(page.get_by_role("button", name="Start Grok 2 login")).to_have_count(0)
    runtime_toggle.click()
    page.locator("#runtime-overview .runtime-summary[data-runtime='codex']").click()
    expect(page.locator("#panel-network")).to_be_visible()
    disabled_openai_row = page.locator('.integration-row[data-integration="openai"]')
    expect(disabled_openai_row.locator(".integration-details")).to_be_visible()
    # Navigation can move the row between two separate bounding-box reads.
    # Check both boxes in one layout snapshot and wait for the route to settle.
    page.wait_for_function("""() => {
      const row = document.querySelector('.integration-row[data-integration="openai"]');
      const title = row?.querySelector('.integration-title')?.getBoundingClientRect();
      const card = row?.querySelector('.integration-details .detail-card')?.getBoundingClientRect();
      return title?.width > 0 && card?.width > 0 && Math.abs(title.x - card.x) <= 2;
    }""", timeout=5000)
    expect(disabled_openai_row).not_to_contain_text("No account linked yet")
    expect(disabled_openai_row).not_to_contain_text("deactivated")
    page.locator("#panel-network .home-back").click()
    expect(page.locator("#panel-home")).to_be_visible()

    # Workspace actions that return to Home must also update the route. A
    # reload must not resurrect the integration that was open before the chat.
    runtime_toggle.click()
    page.locator("#runtime-overview .runtime-summary[data-runtime='codex']").click()
    page.locator("#chat-nav-items [data-action='open-chat'][data-item-id='thread-1']").click()
    expect(page.locator("#panel-workspace-chat")).to_be_visible()
    expect(page).to_have_url(re.compile(r"#chat/thread-1$"))
    runtime_toggle.click()
    page.locator("#runtime-overview .runtime-summary[data-runtime='codex']").click()
    expect(page.locator("#integration-detail-title")).to_have_text("OpenAI")
    page.go_back()
    expect(page.locator("#panel-workspace-chat")).to_be_visible()
    expect(page).to_have_url(re.compile(r"#chat/thread-1$"))
    page.locator("#panel-workspace-chat #archive-thread").click()
    expect(page.locator("#chat-nav-items")).not_to_contain_text("First chat")
    page.get_by_role("button", name="Home", exact=True).click()
    expect(page.locator("#panel-home")).to_be_visible()
    expect(page).to_have_url(re.compile(r"#home$"))
    page.reload(wait_until="domcontentloaded")
    expect(page.locator("#panel-home")).to_be_visible()
    page.locator('[data-action="show-chat-archive"]').click()
    page.locator("#chat-nav-items [data-action='unarchive-chat'][data-item-id='thread-1']").click()
    page.locator('[data-action="show-chat-archive"]').click()

    page.locator("#chat-nav-items [data-action='open-chat'][data-item-id='thread-1']").click()
    workspace_link = page.locator("#panel-workspace-chat").get_by_role("button", name="README.md")
    expect(workspace_link).to_be_visible()
    workspace_link.click()
    expect(page.locator("#panel-files")).to_be_visible()
    expect(page.locator("#file-path")).to_have_value("/workspace/acme-web")
    expect(page.locator("#file-viewer-title")).to_contain_text("/workspace/acme-web/README.md")
    expect(page.locator("#file-content")).to_contain_text("Marketing site for Acme")
    page.locator("#panel-files .home-back").click()
    expect(page.locator("#panel-home")).to_be_visible()

    with page.expect_response(lambda response: "/v1/events" in response.url):
        page.locator("#panel-home").get_by_role("button", name=re.compile(r"Agent audit")).click()
    expect(page.locator("#panel-agent-log")).to_be_visible()
    expect(page.locator("#panel-agent-log")).to_have_css("opacity", "1")
    expect(page.locator("#events tr").nth(1)).to_be_visible()
    expect(page.locator("#events")).to_contain_text("thread.message")
    expect(page.locator("#events")).to_contain_text("agent_runtime.deactivated")
    expect(page.locator("#agent-page-summary")).to_contain_text("Page 1")
    expect(page.locator("#agent-page-summary")).to_contain_text("live")
    expect(page.locator("#agent-event-pager")).to_contain_text("Next")

    page.locator("#panel-agent-log .home-back").click()
    page.locator("#panel-home").get_by_role("button", name=re.compile(r"Agent workspace")).click()
    expect(page.locator("#panel-files")).to_be_visible()
    expect(page.locator("#file-path")).to_have_value("/workspace/acme-web")
    page.locator("#file-path").fill("/")
    page.locator("#file-path").press("Enter")
    expect(page.locator("#file-list th").nth(0)).to_have_text("name")
    expect(page.locator("#file-list th").nth(1)).to_have_text("type")
    expect(page.locator("#file-list")).to_contain_text(".codex")
    page.locator("#file-list").get_by_role("button", name="workspace", exact=True).click()
    expect(page.locator("#file-path")).to_have_value("/workspace")
    page.locator("#file-list").get_by_role("button", name='bad" onclick="window.__xss=1" x=".txt').click()
    expect(page.locator("#file-content")).to_contain_text("quote-bearing mock file")
    if page.evaluate("() => window.__xss") is not None:
        raise AssertionError("quote-bearing filename executed as inline script")
    hostile_name = '<img src=x onerror="window.__fileNameXss=1">.txt'
    page.locator("#file-list").get_by_role("button", name=hostile_name).click()
    expect(page.locator("#file-viewer-title")).to_contain_text(hostile_name)
    expect(page.locator("#file-content")).to_contain_text("<script>window.__fileContentXss=1</script>")
    expect(page.locator("#file-content")).to_contain_text("Mock unsafe-looking file contents")
    # count() takes one sample and returns 0 for a list that is merely still
    # rendering, which would pass these escaping checks without ever looking at
    # the hostile row; to_have_count retries against the settled DOM.
    expect(page.locator("#file-list img")).to_have_count(0)
    expect(page.locator("#file-content img")).to_have_count(0)
    executed = page.evaluate(
        "() => [window.__fileNameXss, window.__fileTypeXss, "
        "window.__fileContentXss, window.__fileContentImageXss]"
    )
    if any(value is not None for value in executed):
        raise AssertionError(f"hostile file explorer value executed script: {executed}")
    page.locator("#file-list").get_by_role("button", name="notes.txt").click()
    expect(page.locator("#file-viewer-title")).to_contain_text("/workspace/notes.txt")
    expect(page.locator("#file-content")).to_contain_text("Mobile audit fixes")
    with page.expect_download() as download_info:
        page.locator("#file-download").click()
    if download_info.value.suggested_filename != "notes.txt":
        raise AssertionError(
            f"unexpected workspace download name: {download_info.value.suggested_filename}"
        )
    page.locator("#file-list").get_by_role("button", name="screenshot.png").click()
    expect(page.locator("#file-viewer-title")).to_contain_text("/workspace/screenshot.png")
    expect(page.locator("#file-image")).to_be_visible()
    expect(page.locator("#file-content")).to_be_hidden()
    # Visible does not mean decoded: wait for the load to settle before reading
    # naturalWidth, which is 0 on an image that is still in flight.
    expect(page.locator("#file-image")).to_have_js_property("naturalWidth", 1)

    page.locator("#panel-files .home-back").click()
    with page.expect_response(lambda response: "/v1/network/events" in response.url):
        page.locator("#panel-home").get_by_role("button", name=re.compile(r"Network audit")).click()
    expect(page.locator("#panel-net-log")).to_be_visible()
    expect(page.locator("#panel-net-log")).to_have_css("opacity", "1")
    expect(page.locator("#net-events tr").nth(1)).to_be_visible()
    expect(page.locator("#net-events")).to_contain_text("deploy.acme.dev")
    expect(page.locator("#net-events")).to_contain_text("denied")
    expect(page.locator("#net-events")).to_contain_text("Host not allowed")
    expect(page.locator("#net-page-summary")).to_contain_text("Page 1")
    expect(page.locator("#net-event-pager")).to_contain_text("Next")
    expect(page.locator("#net-events")).to_contain_text("https://api.github.com:443/repos/acme/infra/actions/runs?status=failure")
    page.get_by_role("button", name="Show denied").click()
    expect(page.get_by_role("button", name="Show all")).to_be_visible()
    expect(page.locator("#net-page-summary")).to_contain_text("denied only")
    expect(page.locator("#net-events")).to_contain_text("Host not allowed")
    expect(page.locator("#net-events")).not_to_contain_text("api.openai.com")

    # Home is the only static administration destination in the sidebar. Its
    # grouped cards expose every runtime, integration, and diagnostic view.
    page.locator("#panel-net-log .home-back").click()
    expect(page.locator("#panel-home")).to_be_visible()
    expect(page.locator("#sidebar .active-tab")).to_have_text("Home")
    expect(page.locator("#sidebar-configuration, #sidebar-audit")).to_have_count(0)
    expect(page.locator("#home-runtimes-title")).to_have_text("Agent runtimes")
    expect(page.locator("#home-integrations-title")).to_have_text("Integrations")
    expect(page.locator("#home-host-inference-title")).to_have_text("Host AI inference")
    for guide_id in HOST_INFERENCE_INTEGRATION_IDS:
        expect(page.locator(f"#home-host-inference-groups [data-guide='{guide_id}']")).to_be_visible()
        expect(page.locator(f"#home-integration-groups [data-guide='{guide_id}']")).to_have_count(0)
    expect(page.locator("#home-integration-groups .home-integration-group h3")).to_have_text(
        ["Tools", "Manual"]
    )
    expect(page.locator("#tools-cross-access-notice")).to_have_count(0)
    expect(page.get_by_text("Review combined tool access")).to_have_count(0)
    for guide_id in ("openai", "claude", "xai", "bedrock"):
        expect(page.locator(f"#home-runtime-groups [data-guide='{guide_id}']")).to_be_visible()
        expect(page.locator(f"#home-integration-groups [data-guide='{guide_id}']")).to_have_count(0)
    expect(page.locator("#home-integration-groups [data-guide='github']")).to_be_visible()
    integration_cards = page.locator(
        "#panel-home .home-integration-card"
    )
    integration_count = len(EXPECTED_HOME_INTEGRATION_IDS)
    expect(integration_cards).to_have_count(integration_count)
    rendered_integration_ids = set(
        integration_cards.evaluate_all("cards => cards.map(card => card.dataset.guide)")
    )
    if rendered_integration_ids != EXPECTED_HOME_INTEGRATION_IDS:
        raise AssertionError(
            "Home integration cards do not match the bundled and static integrations: "
            f"missing={sorted(EXPECTED_HOME_INTEGRATION_IDS - rendered_integration_ids)}, "
            f"extra={sorted(rendered_integration_ids - EXPECTED_HOME_INTEGRATION_IDS)}"
        )
    expect(integration_cards.locator(".integration-logo")).to_have_count(integration_count)
    expect(integration_cards.locator(".integration-logo[data-logo-source='brand']")).to_have_count(
        integration_count
    )
    if integration_cards.locator(".integration-logo:not([aria-hidden='true'])").count():
        raise AssertionError("integration logos must remain decorative inside their labelled card buttons")
    grouped_ordering = page.locator(
        "#home-runtime-groups, #home-host-inference-groups, #home-integration-groups .home-integration-group"
    ).evaluate_all("""groups =>
      groups.map(group => [...group.querySelectorAll('.home-integration-card')].map(card => ({
        enabled: card.querySelector('[data-home-integration-status]').classList.contains('active'),
        label: card.querySelector('.home-card-copy strong').textContent,
      })))""")
    for ordering in grouped_ordering:
        assert ordering == sorted(ordering, key=lambda item: (not item["enabled"], item["label"].casefold()))
    expect(page.locator("#panel-home").get_by_role("button", name=re.compile(r"Agent processes"))).to_be_visible()
    expect(page.locator("#panel-home").get_by_role("button", name=re.compile(r"Host diagnostics"))).to_be_visible()

    open_home_integration(page, "openai")
    expect(page.locator("#integration-detail-title")).to_have_text("OpenAI")
    expect(page.locator("#integration-detail-nav-section")).to_have_text("Agent runtimes")
    page.locator("#panel-network .home-back").click()
    expect(page.locator("#panel-home")).to_be_visible()

    open_home_integration(page, "host_openai")
    expect(page.locator("#integration-detail-title")).to_have_text("OpenAI API")
    expect(page.locator("#integration-detail-nav-section")).to_have_text("Host AI inference")
    expect(page.locator(".integration-row[data-integration='host_openai']")).to_be_visible()
    expect(page.locator("#host-inference-model-openai")).to_have_count(0)
    openai_key_label = page.locator("label[for='host-inference-key-openai']")
    expect(openai_key_label).to_contain_text("not set")
    page.locator("#host-inference-key-openai").fill("sk-mock-host-key")
    page.get_by_role("button", name="Save API key").click()
    expect(page.locator('[data-integration-message="host_openai"]')).to_contain_text("saved")
    # A saved key reads like a saved tool secret: a set chip and masked placeholder.
    expect(openai_key_label.locator(".status")).to_have_text("set")
    expect(page.locator("#host-inference-key-openai")).to_have_attribute("placeholder", "••••••••")
    page.get_by_role("button", name="Enable", exact=True).click()
    expect(page.locator('[data-integration-message="host_openai"]')).to_contain_text("enabled")
    expect(page.locator("[data-guide-section='host_openai']")).to_contain_text("Swarm task titles")
    expect(page.locator("[data-guide-section='host_openai']")).to_contain_text("OpenAI privacy settings still apply")
    page.locator("#panel-network .home-back").click()
    expect(page.locator("#panel-home")).to_be_visible()
    page.evaluate(
        "() => import('/admin_ui/connection_guide.js').then(module => module.refreshConnectionGuide())"
    )
    expect(page.locator('[data-home-integration-status="host_openai"]')).to_have_text("enabled")

    open_home_integration(page, "host_typesafe")
    expect(page.locator("#integration-detail-title")).to_have_text("TypeSafe Jev")
    # Like tools, enablement does not wait for the key.
    typesafe_row = page.locator(".integration-row[data-integration='host_typesafe']")
    typesafe_row.get_by_role("button", name="Enable", exact=True).click()
    expect(page.locator('[data-integration-message="host_typesafe"]')).to_contain_text(
        "Save the TypeSafe API key"
    )
    expect(typesafe_row.locator(".status-chips")).to_contain_text("API key not set")
    typesafe_row.get_by_role("button", name="Disable", exact=True).click()
    expect(page.locator('[data-integration-message="host_typesafe"]')).to_contain_text("disabled")
    expect(page.locator("#host-inference-model-typesafe")).to_have_count(0)
    expect(page.locator("[data-guide-section='host_typesafe']")).to_contain_text("POST /v1/systemone")
    expect(page.locator("[data-guide-section='host_typesafe']")).to_contain_text(
        "Memory recall reranking"
    )
    expect(page.locator("[data-guide-section='host_typesafe']")).to_contain_text(
        "up to 20 candidate descriptions with local ids"
    )
    expect(page.locator("[data-guide-section='host_typesafe']")).to_contain_text(
        "bounded user and assistant messages, peer messages, scheduled requests and "
        "approval-outcome summaries (up to 1,500 UTF-8 bytes total)"
    )
    page.locator("#panel-network .home-back").click()

    open_home_integration(page, "github")
    expect(page.locator("#panel-network")).to_be_visible()
    expect(page.locator("#tab-home")).to_have_class(re.compile(r"active-tab"))
    expect(page.locator("#integration-detail-title")).to_have_text("GitHub")
    expect(page.locator("#integration-detail-nav-section")).to_have_text("Integrations")
    expect(page.locator("#integration-detail-logo [data-integration-logo='github']")).to_be_visible()
    expect(page.locator("#panel-network .integration-row:visible")).to_have_count(1)
    github_row = page.locator(".integration-row[data-integration='github']")
    expect(github_row).to_be_visible()
    expect(github_row.locator(".integration-details")).to_be_visible()
    expect(page.locator(".connection-guide-entry")).to_have_count(1)
    expect(page.locator("[data-guide-section='github']")).to_contain_text("Exact network boundary")
    expect(page.locator("[data-guide-section='github']")).to_contain_text(
        "results-receiver.actions.githubusercontent.com"
    )
    for accounts in ("0..19", "30..49", "100..199"):
        expect(page.locator("[data-guide-section='github']")).to_contain_text(
            f"productionresultssa{{{accounts}}}.blob.core.windows.net"
        )
    expect(page.locator("#integration-detail-kind")).to_have_text("Direct network integration")
    expect(page.locator("[data-guide-section='github'] .guide-network-scope")).to_be_visible()
    expect(page.locator("[data-guide-section='github'] details.guide-network-scope")).to_have_count(0)
    expect(page.locator(".guide-network-scope .table-scroll")).to_have_count(0)
    github_guide = page.locator("[data-guide-section='github']")
    expect(github_guide.locator(".guide-capabilities")).not_to_contain_text(".github push approvals")
    expect(github_guide.locator(".guide-data-section")).to_contain_text("exposed to the entire internet")
    expect(github_guide.locator(".guide-data-section")).to_contain_text("holds .github pushes for your approval")
    expect(github_guide.locator(".guide-technical-details")).to_contain_text(
        "Disabling GitHub clears the write-repository list"
    )
    expect(github_guide.locator(".guide-technical-details")).not_to_contain_text(
        "GitHub Actions run arbitrary code"
    )
    open_home_integration(page, "openai")
    expect(page.locator("[data-guide-section='openai']")).to_contain_text("What happens to your data")
    openai_guide = page.locator("[data-guide-section='openai']")
    openai_section_headings = openai_guide.locator("h3").all_text_contents()
    if openai_section_headings.index("What it enables") > openai_section_headings.index("Connection"):
        raise AssertionError("integration capabilities should appear before connection instructions")
    expect(openai_guide.get_by_role("heading", name="Connection", exact=True)).to_have_count(1)
    expect(openai_guide.locator(":scope > .guide-section").nth(1).locator(":scope > p")).to_have_count(0)
    expect(openai_guide).not_to_contain_text("Connection steps")
    expect(openai_guide).to_contain_text("displayed device code")
    expect(openai_guide).to_contain_text("Enable account")
    expect(openai_guide).to_contain_text("any host data available to Codex can go to OpenAI")
    expect(openai_guide).to_contain_text("Cached web search keeps the search query and surrounding context within OpenAI")
    expect(openai_guide).to_contain_text("What OpenAI can do with it")
    expect(openai_guide.locator(".guide-policy-point span", has_text="Before connecting")).to_have_count(1)
    expect(openai_guide).to_contain_text("OpenAI may use new conversations")
    expect(openai_guide).to_contain_text("OpenAI says new conversations are not used for model training")
    expect(openai_guide).to_contain_text("abuse or security investigations")
    expect(openai_guide).to_contain_text("How long OpenAI retains it")
    expect(openai_guide).to_contain_text("permanent deletion within 30 days")
    expect(openai_guide).not_to_contain_text("Personal subscription data settings")
    expect(openai_guide).not_to_contain_text("Third-party policies and promises")
    expect(openai_guide).not_to_contain_text("OpenAI login")
    expect(openai_guide.locator(".guide-data-flow")).to_have_count(0)
    expect(openai_guide.get_by_role("link", name="OpenAI Data Controls instructions")).to_have_attribute("href", "https://help.openai.com/en/articles/7730893-chatgpt-data-usage-for-model-training")
    expect(openai_guide.get_by_role("link", name="OpenAI consumer data usage FAQ")).to_have_attribute("href", "https://help.openai.com/en/articles/7039943")
    expect(openai_guide.get_by_role("link", name="OpenAI Codex retention and deletion")).to_have_attribute("href", "https://help.openai.com/en/articles/20001333-how-to-archive-and-delete-codex-chats-in-the-chatgpt-app")
    expect(openai_guide.get_by_role("link", name="OpenAI Privacy Policy")).to_have_attribute("href", "https://openai.com/policies/privacy-policy/")
    expect(openai_guide.locator(":scope > .guide-section > h3")).to_have_text([
        "What it enables",
        "Connection",
        "What happens to your data",
        "Technical notes",
    ])
    expect(openai_guide.get_by_role("heading", name="Protections and sensitive controls", exact=True)).to_have_count(0)
    expect(openai_guide.locator(".guide-protections li").first).to_be_visible()
    expect(openai_guide.get_by_role("heading", name="Exact network boundary", exact=True)).to_have_count(1)
    open_home_integration(page, "claude")
    claude_guide = page.locator("[data-guide-section='claude']")
    expect(claude_guide).to_contain_text("paste the authorization result when prompted")
    expect(claude_guide).to_contain_text("any host data available to Claude Code can go to Anthropic")
    expect(claude_guide).to_contain_text("Web search (optional, off by default)")
    expect(claude_guide).to_contain_text("Anthropic runs the search server-side")
    expect(claude_guide).to_contain_text("Anthropic's search partners")
    expect(claude_guide).to_contain_text("Anthropic may use new personal chats")
    expect(claude_guide).to_contain_text("past and new chats")
    expect(claude_guide).to_contain_text("improve Anthropic's safeguards")
    expect(claude_guide).to_contain_text("anonymized or de-identified data may be kept longer")
    expect(claude_guide).to_contain_text("Turn off Help Improve Claude")
    expect(claude_guide).not_to_contain_text("Third-party policies and promises")
    expect(claude_guide).to_contain_text("How long Anthropic retains it")
    expect(claude_guide).to_contain_text("up to 2 years")
    expect(claude_guide).to_contain_text("up to 7 years")
    expect(claude_guide).to_contain_text("Feedback may be kept for 5 years")
    expect(claude_guide.locator(".guide-data-flow")).to_have_count(0)
    expect(claude_guide.get_by_role("link", name="Anthropic Covered Models retention").first).to_have_attribute("href", "https://support.claude.com/en/articles/15425695-covered-models")
    expect(claude_guide.get_by_role("link", name="Anthropic consumer training policy").first).to_have_attribute("href", "https://privacy.claude.com/en/articles/10023580-is-my-data-used-for-model-training")
    open_home_integration(page, "tool:gmail")
    gmail_guide = page.locator("[data-guide-section='tool:gmail']")
    expect(page.locator("#integration-detail-kind")).to_have_text("Bundled MCP tool")
    expect(gmail_guide.locator(":scope > .guide-section > h3")).to_have_text([
        "What it enables",
        "Connection",
        "What happens to your data",
        "Technical notes",
    ])
    expect(gmail_guide.locator(".guide-technical-details")).to_contain_text("Parameter guard")
    expect(gmail_guide.locator(":scope > .guide-section").nth(1).locator(":scope > p")).to_have_count(0)
    expect(gmail_guide).to_contain_text("send_email")
    expect(gmail_guide).to_contain_text("approval required")
    # An approval-gated action returns a message, not data fields, so it
    # declares no outputs and the guide says why.
    # Filter on the action's own heading: an action's description may name
    # another action, which a plain has_text match would also pick up.
    send_email = gmail_capability(gmail_guide, "send_email")
    expect(send_email.locator(".guide-action-contract > summary")).to_have_text(
        "Parameters: 3 inputs · 0 declared outputs"
    )
    send_email.locator(".guide-action-contract > summary").click()
    expect(send_email.locator(".guide-action-parameters").first).to_contain_text("blocks")
    expect(send_email.locator(".guide-action-parameters").first).to_contain_text("array of object or object")
    expect(send_email.locator(".guide-action-parameters").first).to_contain_text("required")
    expect(send_email.locator(".guide-action-parameters").last).to_contain_text(
        "This action queues an approval; the outcome is a message, not data fields."
    )
    expect(send_email).not_to_contain_text("permits additional output fields")
    expect(send_email.locator(".guide-action-json")).to_have_count(0)
    expect(send_email.locator(".guide-input-protection")).to_have_count(0)
    # A read describes what comes back, field by field, for the operator.
    search_messages = gmail_capability(gmail_guide, "search_messages")
    expect(search_messages.locator(".guide-action-contract > summary")).to_have_text(
        "Parameters: 3 inputs · 3 declared outputs"
    )
    search_messages.locator(".guide-action-contract > summary").click()
    expect(search_messages.locator(".guide-input-protection")).to_have_count(3)
    expect(search_messages.locator(".guide-input-protection").first).to_have_text(
        "Parameter guard applied (with allowed identifiers)"
    )
    expect(search_messages.locator(".guide-input-protection").nth(1)).to_contain_text("Validated: ISO 8601")
    expect(gmail_guide.locator(".guide-technical-details")).to_contain_text("allow_machine_tokens")
    expect(search_messages.locator(".guide-action-parameters").last).to_contain_text("messages")
    expect(search_messages.locator(".guide-action-parameters").last).to_contain_text(
        "matching messages, newest first"
    )
    # Collapse it again: the scroll-reset check below reads this page's height,
    # so this assertion must not leave the guide taller than it found it.
    search_messages.locator(".guide-action-contract > summary").click()
    expect(search_messages.locator(".guide-action-parameters").first).to_be_hidden()
    expect(gmail_guide).to_contain_text("GOOGLE_OAUTH_CLIENT_ID")
    expect(gmail_guide).to_contain_text(f"{url.rstrip('/')}/oauth/callback")
    # The callback URI and config keys render inside the setup step that needs them.
    callback = gmail_guide.locator(".guide-steps .guide-callback")
    expect(callback).to_have_count(1)
    copy_button = callback.get_by_role("button", name="Copy callback URI")
    expect(copy_button).to_be_visible()
    copy_button.click()
    copy_feedback = callback.locator("[data-callback-copy-feedback]")
    expect(copy_feedback).to_have_text("Copied")
    expect(copy_feedback).to_be_visible()
    copied_callback = page.evaluate("navigator.clipboard.readText()")
    assert copied_callback == f"{url.rstrip('/')}/oauth/callback"
    page.locator("#integration-detail-title").click()
    expect(copy_feedback).to_be_hidden()
    expect(gmail_guide.locator(".guide-steps .guide-config")).to_have_count(1)
    expect(gmail_guide).to_contain_text("Gmail search query")
    expect(gmail_guide).to_contain_text("What Google can do with it")
    expect(gmail_guide).to_contain_text("How long Google retains it")
    expect(gmail_guide.locator(".guide-data-summary article")).to_have_count(4)
    expect(gmail_guide.locator(".guide-data-flow")).to_have_count(0)
    expect(gmail_guide).to_contain_text("Google Privacy Policy")
    consent_image = gmail_guide.locator("img[alt*='App name']")
    expect(consent_image).to_have_count(1)
    consent_image.scroll_into_view_if_needed()
    page.wait_for_function("""() => {
      const image = document.querySelector('[data-guide-section="tool:gmail"] img[alt*="App name"]');
      return image?.complete && image.naturalWidth > 0;
    }""", timeout=5000)

    # Moving straight from one focused detail to another must not change what
    # the explicit Home controls mean. They always open Home; only the browser
    # Back button follows the detail-to-detail history.
    focused_detail_scroll_smoke(page)
    page.locator("#panel-network .home-back").click()
    expect(page.locator("#panel-home")).to_be_visible()
    expect(page).to_have_url(re.compile(r"#home$"))
    page.go_back()
    expect(page.locator("#integration-detail-title")).to_have_text("OpenAI")
    page.get_by_role("button", name="Home", exact=True).click()
    expect(page.locator("#panel-home")).to_be_visible()

    open_home_integration(page, "custom_domain")
    custom_guide = page.locator("[data-guide-section='custom_domain']")
    expect(custom_guide).to_contain_text("complete HTTPS request")
    expect(custom_guide).to_contain_text("What the third party can do with it")
    expect(custom_guide).to_contain_text("How long the third party retains it")
    expect(custom_guide.locator(".guide-data-summary article")).to_have_count(4)
    for guide_label in (
        "OpenAI",
        "Claude",
        "GitHub",
        "Python packages",
        "NPM Packages",
        "Brave Search",
        "Gmail",
        "Google Calendar",
        "Google Search Console",
        "Custom Domain Access",
    ):
        guide_id = {
            "OpenAI": "openai", "Claude": "claude", "GitHub": "github",
            "Python packages": "python_packages", "NPM Packages": "npm_packages",
            "Brave Search": "tool:brave_search", "Gmail": "tool:gmail",
            "Google Calendar": "tool:google_calendar", "Custom Domain Access": "custom_domain",
            "Google Search Console": "tool:google_search_console",
        }[guide_label]
        open_home_integration(page, guide_id)
        current_guide = page.locator(".connection-guide-entry")
        expect(current_guide.get_by_role("heading", name="What happens to your data", exact=True)).to_have_count(1)
        expect(current_guide.locator(".guide-data-summary article")).to_have_count(4)
    open_home_integration(page, "npm_packages")
    expect(page.locator("[data-guide-section='npm_packages']")).not_to_contain_text("Review packages before use")
    expect(page.locator(".connection-guide-entry")).to_have_count(1)
    open_home_integration(page, "xai")
    xai_guide = page.locator("[data-guide-section='xai']")
    expect(xai_guide.locator("a[href='https://console.x.ai/']")).to_have_count(1)
    expect(xai_guide.locator("a[href='https://grok.com/?_s=data']")).to_have_count(1)
    expect(xai_guide.locator("a[href='https://x.com/settings/grok_settings']")).to_have_count(1)
    expect(xai_guide).to_contain_text("Help improve Grok")
    expect(xai_guide).to_contain_text("Opt out")
    expect(xai_guide).to_contain_text("Kern does not change it")
    expect(xai_guide).to_contain_text("s3:PutObject")
    expect(xai_guide).to_contain_text("s3:GetObject")
    open_home_integration(page, "github")
    github_row = page.locator(".integration-row[data-integration='github']")
    # Credentials can be staged before the integration is enabled.
    expect(page.locator("#github-credential-status")).to_contain_text("No credential configured")

    # Repository controls share the GitHub detail page and activate only when
    # the integration is enabled.
    expect(page.locator("#github-expansion")).to_be_hidden()
    expect(github_row).to_contain_text("disabled")
    expect(github_row).to_contain_text("All GitHub reads are allowed")
    expect(github_row).to_contain_text("scoped to the write repositories")
    expect(page.locator("#github-expansion")).to_be_hidden()
    expect(page.locator("#github-repo")).to_be_disabled()

    # Each integration enables on its own and applies immediately.
    open_home_integration(page, "openai")
    openai_row = page.locator(".integration-row[data-integration='openai']")
    openai_row.get_by_role("button", name="Enable", exact=True).click()
    expect(page.locator("[data-integration-message='openai']")).to_contain_text("OpenAI enabled")
    expect(openai_row).to_contain_text("enabled")
    expect(openai_row).to_contain_text("No account linked yet")
    expect(openai_row.get_by_role("button", name="Disconnect")).to_have_count(0)
    open_home_integration(page, "claude")
    claude_row = page.locator(".integration-row[data-integration='claude']")
    claude_row.get_by_role("button", name="Enable", exact=True).click()
    expect(page.locator("[data-integration-message='claude']")).to_contain_text("Claude enabled")
    expect(claude_row).to_contain_text("No account linked yet")
    # Bedrock is one provider row and one validated credential, region, account,
    # and billing record for Hermes.
    open_home_integration(page, "bedrock")
    bedrock_row = page.locator(".integration-row[data-integration='bedrock']")
    expect(bedrock_row).to_have_count(1)
    expect(page.locator(".integration-row[data-integration='hermes']")).to_have_count(0)
    expect(bedrock_row).to_contain_text("No AWS credential stored yet")
    expect(bedrock_row).to_contain_text("required IAM policy")
    page.locator("#bedrock-access-key-id-bedrock").fill("AKIAMOCKOPERATOR0001")
    page.locator("#bedrock-secret-access-key-bedrock").fill("S" * 40)
    page.locator("#bedrock-region-bedrock").select_option("us-west-2")
    bedrock_row.get_by_role("button", name="Connect", exact=True).click()
    expect(page.locator("[data-integration-message='bedrock']")).to_contain_text(
        "AWS credential accepted."
    )
    expect(page.locator("#bedrock-access-key-id-bedrock")).to_have_value("")
    expect(page.locator("#bedrock-secret-access-key-bedrock")).to_have_value("")
    expect(page.locator("#bedrock-access-key-id-bedrock")).to_have_attribute("placeholder", "••••••••")
    expect(page.locator("#bedrock-secret-access-key-bedrock")).to_have_attribute("placeholder", "••••••••")
    expect(bedrock_row).to_contain_text("AKIAMOCKOPERATOR0001")
    bedrock_row.get_by_role("button", name="Enable", exact=True).click()
    expect(page.locator("[data-integration-message='bedrock']")).to_contain_text(
        "Hermes (AWS Bedrock) enabled"
    )
    expect(bedrock_row).to_contain_text("enabled")
    expect(bedrock_row).to_contain_text("arn:aws:iam::123456789012:user/kern-bedrock")
    # One live month-to-date estimate is metered from Hermes's Bedrock responses.
    expect(bedrock_row.locator(".bedrock-usage-box")).to_have_count(1)
    expect(bedrock_row.locator(".bedrock-usage-box")).to_contain_text("MTD est. $12.75")
    expect(bedrock_row.locator(".bedrock-usage-box")).to_contain_text("2.6M input tokens (of which cached: 600.0k)")
    expect(bedrock_row.locator(".bedrock-usage-box")).to_contain_text("2 of 210 requests unmetered")
    expect(bedrock_row.locator(".bedrock-usage-box")).not_to_contain_text("Hermes")
    expect(bedrock_row).not_to_contain_text("Cost Explorer")
    expect(page.locator("#bedrock-region-bedrock")).to_have_value("us-west-2")
    # Hermes has one live month-to-date estimate, labelled "MTD est." to flag
    # it is an estimate rather than the authoritative AWS bill.
    hermes_box = page.locator("#runtime-overview .runtime-summary", has_text="Hermes")
    expect(hermes_box).to_contain_text("MTD est.")
    expect(hermes_box).to_contain_text("$12.75")
    expect(hermes_box).to_contain_text("2.6M")
    expect(page.locator("#runtime-overview .bedrock-toolbar-lag")).to_have_count(0)
    expect(hermes_box).to_contain_text("active")
    expect(hermes_box.locator(".runtime-running-badge")).to_have_count(0)
    counter_turn_response = page.request.post(
        f"{url.rstrip('/')}/v1/threads/thread-toolbar-hermes-counter/messages",
        headers={"X-Kern-Csrf": "1"},
        data={
            "agent_runtime": "hermes",
            "model": "deepseek.v3.2",
            "effort": "high",
            "message": "Exercise the Hermes toolbar running counter.",
        },
    )
    if not counter_turn_response.ok:
        raise AssertionError(
            f"could not start Hermes toolbar counter turn: {counter_turn_response.status} "
            f"{counter_turn_response.text()}"
        )
    counter_turn = counter_turn_response.json()
    if counter_turn.get("status") != "accepted" or counter_turn.get("thread", {}).get("status") != "running":
        raise AssertionError(f"unexpected thread message response: {counter_turn}")
    # Same five-second toolbar poll as the clearing assertion below: budget a
    # full cycle plus render, not most of one.
    expect(hermes_box).to_contain_text("1 running", timeout=12000)
    stopped = page.request.post(
        f"{url.rstrip('/')}/v1/threads/thread-toolbar-hermes-counter/stop",
        headers={"X-Kern-Csrf": "1"},
    )
    if not stopped.ok:
        raise AssertionError(f"could not stop Hermes toolbar counter turn: {stopped.status} {stopped.text()}")
    # The toolbar refreshes on a five-second poll, after the other dashboard
    # sections in the same tick. Allow a full poll cycle under CI load.
    expect(hermes_box.locator(".runtime-running-badge")).to_have_count(0, timeout=12000)
    # Disconnect and reconnect operate on the one Bedrock resource.
    page.once("dialog", lambda dialog: dialog.accept())
    bedrock_row.get_by_role("button", name="Disconnect AWS", exact=True).click()
    expect(page.locator("[data-integration-message='bedrock']")).to_contain_text(
        "AWS Bedrock account disconnected"
    )
    expect(bedrock_row).to_contain_text("No AWS credential stored yet")
    expect(bedrock_row.locator(".provider-error")).to_have_count(0)
    expect(bedrock_row.get_by_role("button", name="Disconnect AWS", exact=True)).to_have_count(0)
    expect(page.locator("#bedrock-access-key-id-bedrock")).to_have_attribute("placeholder", "Access key id (AKIA...)")
    expect(page.locator("#bedrock-secret-access-key-bedrock")).to_have_attribute("placeholder", "Secret access key")
    expect(hermes_box).to_contain_text("awaiting login")
    page.locator("#bedrock-access-key-id-bedrock").fill("AKIAMOCKOPERATOR0003")
    page.locator("#bedrock-secret-access-key-bedrock").fill("S" * 40)
    page.locator("#bedrock-region-bedrock").select_option("us-east-2")
    bedrock_row.get_by_role("button", name="Connect", exact=True).click()
    expect(page.locator("[data-integration-message='bedrock']")).to_contain_text(
        "AWS credential accepted."
    )
    expect(bedrock_row).to_contain_text("arn:aws:iam::123456789012:user/kern-bedrock")
    open_home_integration(page, "github")
    github_row = page.locator(".integration-row[data-integration='github']")
    github_row.get_by_role("button", name="Enable", exact=True).click()
    github_message = github_row.locator("[data-integration-message='github']")
    expect(github_message).to_contain_text("GitHub enabled")
    expect(page.locator("#github-block-main-pushes-status")).to_contain_text("direct pushes to main are blocked")
    main_block_enable = page.locator("[data-action='enable-github-block-main-pushes']")
    main_block_disable = page.locator("[data-action='disable-github-block-main-pushes']")
    expect(main_block_enable).to_be_disabled()
    expect(main_block_enable).to_have_text("Enabled")
    expect(main_block_disable).to_be_enabled()
    main_block_disable.click()
    expect(github_message).to_contain_text("Direct pushes to main allowed")
    expect(page.locator("#github-block-main-pushes-status")).to_contain_text("can reach GitHub")
    expect(main_block_enable).to_be_enabled()
    expect(main_block_disable).to_be_disabled()
    main_block_enable.click()
    expect(github_message).to_contain_text("Direct pushes to main blocked")
    expect(page.locator("#github-block-main-pushes-status")).to_contain_text("direct pushes to main are blocked")
    expect(page.locator("#github-require-approval-status")).to_contain_text("held for approval")
    approval_enable = page.locator("[data-action='enable-github-require-approval']")
    approval_disable = page.locator("[data-action='disable-github-require-approval']")
    expect(approval_enable).to_be_disabled()
    expect(approval_enable).to_have_text("Enabled")
    expect(approval_disable).to_be_enabled()
    expect(approval_disable).to_have_text("Disable")
    # Enabling expands the row with the repository controls.
    expect(page.locator("#github-expansion")).to_be_visible()
    github_access_notice = page.locator("#github-expansion .access-notice")
    expect(github_access_notice.locator(".access-notice-icon")).to_be_visible()
    expect(github_access_notice).to_contain_text("Additional integrations connected to your repositories")
    expect(github_access_notice).to_contain_text("Vercel")
    expect(github_access_notice).to_contain_text("may expose it publicly")
    expect(page.locator("#github-repos")).to_contain_text("No write repositories configured")
    page.locator("#github-repo").fill("infiloop2/kern")
    page.get_by_role("button", name="Add write repository", exact=True).click()
    expect(github_message).to_contain_text("Write repository infiloop2/kern saved")
    repo_entry = page.locator(".repo-entry", has_text="infiloop2/kern")
    expect(repo_entry).to_contain_text("infiloop2/kern")
    expect(repo_entry).not_to_contain_text("read-write")
    expect(repo_entry).to_contain_text("1 warning")
    expect(repo_entry).not_to_contain_text("Repository audit could not verify this write target")
    repo_entry.get_by_label("Toggle repository audit details for infiloop2/kern").click()
    expect(repo_entry).to_contain_text("Repository audit could not verify this write target")
    expect(repo_entry).to_contain_text("no credential token to audit with")
    # A rejected repository input reports an error-styled message and keeps
    # the confirmation styling for ordinary feedback.
    page.locator("#github-repo").fill("not a repo")
    page.get_by_role("button", name="Add write repository", exact=True).click()
    expect(github_message).to_have_class(re.compile(r"inline-message.*error"))
    expect(github_message).to_contain_text("owner/repo")
    # The .github approval gate is on from the first GitHub enable. The mock
    # simulates the agent pushing after its first write repository is added.
    expect(page.locator("#github-require-approval-status")).to_contain_text("held for approval")
    page.locator("#tab-approvals").click()
    pending_push = page.locator(".approval-card", has_text="Push to infiloop2/kern")
    expect(pending_push).to_contain_text("pending")
    pending_push.locator("summary").click()
    expect(pending_push).to_contain_text(".github/workflows/deploy.yml")
    pending_push.get_by_role("button", name="Approve", exact=True).click()
    expect(page.locator("#approval-feedback")).to_contain_text("1 approved")
    expect(pending_push).to_have_count(0)
    open_home_integration(page, "github")
    page.locator("[data-action='disable-github-require-approval']").click()
    expect(github_message).to_contain_text(".github push approval disabled")
    expect(approval_enable).to_be_enabled()
    expect(approval_enable).to_have_text("Enable")
    expect(approval_disable).to_be_disabled()
    expect(approval_disable).to_have_text("Disabled")
    # Disabling asks for confirmation and applies immediately.
    open_home_integration(page, "npm_packages")
    npm_row = page.locator(".integration-row[data-integration='npm_packages']")
    npm_row.get_by_role("button", name="Enable", exact=True).click()
    expect(page.locator("[data-integration-message='npm_packages']")).to_contain_text("NPM Packages enabled")
    page.once("dialog", lambda dialog: dialog.accept())
    npm_row.get_by_role("button", name="Disable", exact=True).click()
    expect(page.locator("[data-integration-message='npm_packages']")).to_contain_text("NPM Packages disabled")
    expect(npm_row).to_contain_text("disabled")

    custom_domain_smoke(page)

    open_home_integration(page, "github")
    github_row = page.locator(".integration-row[data-integration='github']")
    github_message = github_row.locator("[data-integration-message='github']")
    # The credential card: no Clear button until something is configured,
    # then the configured type is stated and Clear appears next to it.
    expect(page.locator("#github-credential-status")).to_contain_text("No credential configured")
    expect(page.locator("#github-credential-form-label")).to_have_text("Set a new credential")
    expect(page.locator("#github-credential-clear")).to_be_hidden()
    page.locator("#github-token").fill("github_pat_mock")
    page.get_by_role("button", name="Set credential").click()
    expect(github_message).to_contain_text("GitHub credential stored")
    expect(page.locator("#github-credential-status")).to_contain_text("Configured: fine-grained token (PAT)")
    expect(page.locator("#github-credential-form-label")).to_have_text("Replace credential")
    # PAT mode surfaces the validation status just like app mode does.
    expect(page.locator("#github-credential-status")).to_contain_text("validation: not_checked")
    # Per-repository audits render next to each repository once a credential
    # is stored, and the re-check action refreshes them.
    expect(page.locator("#github-repos")).to_contain_text("infiloop2/kern")
    expect(page.locator("#github-repos")).to_contain_text("GitHub Actions workflows")
    page.get_by_role("button", name="Re-check repository audits").click()
    expect(github_message).to_contain_text("Repository audits refreshed")
    page.get_by_role("button", name="Clear credential").click()
    expect(page.locator("#github-credential-status")).to_contain_text("No credential configured")
    expect(page.locator("#github-credential-form-label")).to_have_text("Set a new credential")
    expect(page.locator("#github-credential-clear")).to_be_hidden()

    page.locator("#github-credential-mode").select_option("app")
    expect(page.locator("#github-app-fields")).to_be_visible()
    page.locator("#github-app-id").fill("12345")
    page.locator("#github-app-installation-id").fill("67890")
    page.locator("#github-app-private-key").fill("-----BEGIN RSA PRIVATE KEY-----\nMIIB\n-----END RSA PRIVATE KEY-----")
    page.get_by_role("button", name="Set credential").click()
    expect(github_message).to_contain_text("GitHub credential stored")
    expect(page.locator("#github-credential-status")).to_contain_text("Configured: GitHub App 12345, installation 67890")
    expect(page.locator("#github-credential-clear")).to_be_visible()
    github_override_smoke(page)
    page.get_by_role("button", name="Clear credential").click()
    expect(page.locator("#github-credential-status")).to_contain_text("No credential configured")

    tools_smoke(page, url)

    # The tool OAuth callback reloads the page; return through Home to the
    # provider detail pages before exercising provider login.
    open_home_integration(page, "openai")
    openai_row = page.locator(".integration-row[data-integration='openai']")
    codex_card = openai_row.locator(
        ".detail-card:has(.integration-account[data-runtime='codex'])"
    )
    codex_2_card = openai_row.locator(
        ".detail-card:has(.integration-account[data-runtime='codex-2'])"
    )
    codex_3_card = openai_row.locator(
        ".detail-card:has(.integration-account[data-runtime='codex-3'])"
    )
    expect(codex_card.get_by_role("button", name="Start Codex login", exact=True)).to_be_visible()
    expect(codex_card.get_by_role("button", name="Start Codex login", exact=True)).to_be_enabled()
    codex_card.get_by_role("button", name="Start Codex login", exact=True).click()
    expect(codex_card.locator("[data-provider-oauth='codex']")).to_contain_text("MOCK-CODEX")
    # The mock completes the device login out of band a couple of seconds
    # after it starts, like the real flow; the dashboard notices on its own
    # 5-second poll, so allow two poll rounds for the flip to render.
    with page.expect_response(
        lambda response: "/v1/agent-runtime/account" in response.url and response.request.method == "GET",
        # Nothing here triggers the request: it is purely the dashboard's own
        # 5s poll noticing the out-of-band login. Two rounds is 10s, so 8s was
        # under the budget this wait was written for.
        timeout=12000,
    ):
        pass
    expect(
        codex_card.get_by_role("button", name="Start Codex login", exact=True)
    ).to_have_count(0, timeout=12000)
    expect(openai_row.locator("[data-provider-status='openai']")).to_contain_text(
        "1 of 3 connected · login required"
    )
    expect(codex_card).to_contain_text("Connected account")
    expect(codex_card).to_contain_text("akshay@infiloop.io")
    expect(codex_card.locator(".connection-summary")).to_be_visible()
    expect(codex_card.locator(".connection-summary b")).to_have_count(0)
    expect(codex_card.get_by_role("button", name="Disconnect", exact=True)).to_be_visible()
    codex_summary = page.locator("#runtime-overview .runtime-summary[data-runtime='codex']")
    expect(codex_summary).to_contain_text("active")
    expect(codex_summary.locator(".usage-ring text")).to_have_text(["8", "84"])
    # A healthy 5h window (no threshold class) beside a near-full weekly window
    # (warning), so the mock exercises both ring states at once.
    expect(codex_summary.locator(".usage-ring").nth(0)).not_to_have_class(re.compile(r"usage-(warning|critical)"))
    expect(codex_summary.locator(".usage-ring").nth(1)).to_have_class(re.compile(r"usage-warning"))
    # The reset countdown shares the single window-label line, so a summary
    # with countdowns is exactly as tall as one without.
    expect(codex_summary.locator(".usage-window")).to_have_text(["5h · 40m", "wk · 6d"])
    # Every runtime box links to its provider's Home integration page in any
    # state — active included.
    expect(codex_summary).to_have_attribute("data-action", "open-provider")
    expect(codex_summary).to_have_attribute("data-provider", "openai")

    # Codex 2 has its own login and account while sharing the OpenAI card and
    # network integration with Codex.
    expect(codex_2_card.get_by_role("button", name="Start Codex 2 login", exact=True)).to_be_visible()
    codex_2_card.get_by_role("button", name="Start Codex 2 login", exact=True).click()
    expect(codex_2_card.locator("[data-provider-oauth='codex-2']")).to_contain_text(
        "MOCK-CODEX-2"
    )
    expect(
        codex_2_card.get_by_role("button", name="Start Codex 2 login", exact=True)
    ).to_have_count(0, timeout=12000)
    expect(openai_row).to_contain_text("2 of 3 connected")
    expect(openai_row).to_contain_text("codex_2@example.invalid")
    codex_2_summary = page.locator(
        "#runtime-overview .runtime-summary[data-runtime='codex-2']"
    )
    expect(codex_2_summary).to_contain_text("active")
    expect(codex_2_summary.locator(".usage-ring text")).to_have_text(["8", "84"])

    # Codex 3 is a third independently linked account on the same integration.
    expect(codex_3_card.get_by_role("button", name="Start Codex 3 login", exact=True)).to_be_visible()
    codex_3_card.get_by_role("button", name="Start Codex 3 login", exact=True).click()
    expect(codex_3_card.locator("[data-provider-oauth='codex-3']")).to_contain_text(
        "MOCK-CODEX-3"
    )
    expect(
        codex_3_card.get_by_role("button", name="Start Codex 3 login", exact=True)
    ).to_have_count(0, timeout=12000)
    expect(openai_row).to_contain_text("3 connected")
    expect(openai_row).to_contain_text("codex_3@example.invalid")
    codex_3_summary = page.locator(
        "#runtime-overview .runtime-summary[data-runtime='codex-3']"
    )
    expect(codex_3_summary).to_contain_text("active")
    # Codex can omit a rate-limit window. Only its available weekly balance is
    # shown; the absent 5h balance does not become an empty ring.
    expect(codex_3_summary.locator(".usage-ring text")).to_have_text(["84"])
    expect(codex_3_summary.locator(".usage-window")).to_have_text(["wk · 6d"])

    page.locator("#panel-network .home-back").click()
    with page.expect_response(lambda response: "/v1/agent-processes" in response.url):
        page.locator("#panel-home").get_by_role("button", name=re.compile(r"Agent processes")).click()
    expect(page.locator("#panel-processes")).to_be_visible()
    expect(page.locator("#processes")).to_contain_text("codex")
    expect(page.locator("#processes")).to_contain_text("app-server")
    expect(page.locator("#processes")).not_to_contain_text("scope")
    expect(page.locator("#processes")).not_to_contain_text("run-mock-")
    open_home_integration(page, "claude")
    claude_row = page.locator(".integration-row[data-integration='claude']")
    expect(claude_row.get_by_role("button", name="Start Claude Code login")).to_be_visible()
    expect(claude_row.get_by_role("button", name="Start Claude Code login")).to_be_enabled()
    claude_row.get_by_role("button", name="Start Claude Code login").click()
    expect(claude_row.locator(".provider-oauth")).to_contain_text("Claude Code login")
    # A reload must not lose the pending login: the next health poll re-shows
    # the login card inside the expanded provider card without starting a new
    # login. Clear history.state first so this also exercises a copied detail
    # URL opened in a new browser tab, where only the hash route survives.
    page.evaluate("history.replaceState(null, '', location.href)")
    page.reload(wait_until="domcontentloaded")
    expect(page.locator("#panel-network")).to_be_visible()
    expect(page.locator("#integration-detail-title")).to_have_text("Claude")
    claude_row = page.locator(".integration-row[data-integration='claude']")
    expect(claude_row.locator(".provider-oauth")).to_contain_text("Claude Code login", timeout=12000)
    page.once("dialog", lambda dialog: dialog.accept("mock-code"))
    page.get_by_role("button", name="Submit code").click()
    expect(claude_row.locator("[data-integration-message='claude']")).to_contain_text("Claude Code login submitted")
    with page.expect_response(
        lambda response: "/v1/agent-runtime/account" in response.url and response.request.method == "GET",
        # Nothing here triggers the request: it is purely the dashboard's own
        # 5s poll noticing the out-of-band login. Two rounds is 10s, so 8s was
        # under the budget this wait was written for.
        timeout=12000,
    ):
        pass
    expect(claude_row.get_by_role("button", name="Start Claude Code login")).to_have_count(0)
    expect(claude_row).to_contain_text("connected: claude@example.invalid")
    expect(claude_row).to_contain_text("Connected account")
    expect(claude_row.locator(".connection-summary b")).to_have_count(0)
    expect(claude_row.get_by_role("button", name="Disconnect")).to_be_visible()
    claude_summary = page.locator("#runtime-overview .runtime-summary", has_text="Claude Code")
    # The Fable weekly window rides along as a third ring labeled "fable".
    expect(claude_summary.locator(".usage-ring text")).to_have_text(["63", "46", "88"])
    # Healthy session/weekly windows and a warning Fable week remain distinct
    # after the menu's open gesture has hard-refreshed provider usage.
    expect(claude_summary.locator(".usage-ring").nth(0)).not_to_have_class(re.compile(r"usage-(warning|critical)"))
    expect(claude_summary.locator(".usage-ring").nth(1)).not_to_have_class(re.compile(r"usage-(warning|critical)"))
    expect(claude_summary.locator(".usage-ring").nth(2)).to_have_class(re.compile(r"usage-warning"))
    expect(claude_summary.locator(".usage-window")).to_have_text(["5h · 2h", "wk · 5d", "fable · 5d"])
    expect(claude_summary).to_have_attribute("data-action", "open-provider")
    expect(claude_summary).to_have_attribute("data-provider", "claude")


def assert_runtime_usage_type(page, minimum_number_px: float) -> None:
    """Quota and Hermes values share readable type in the fixed-height rings."""
    from playwright.sync_api import expect

    # Resolve every live node in the same browser task; provider polling can
    # replace the summaries between separate locator reads.
    sizes = page.wait_for_function("""() => {
      const selectors = ['.usage-ring text', '.usage-window',
        '.runtime-summary-bedrock .runtime-stat-value', '.runtime-summary-bedrock .runtime-stat-label'];
      const elements = selectors.map(selector => document.querySelector('#runtime-overview ' + selector));
      if (elements.some(element => !element || element.getBoundingClientRect().height <= 0)) return false;
      return elements.map(element => getComputedStyle(element).fontSize);
    }""", timeout=5000).json_value()
    quota_size, quota_label_size, hermes_size, hermes_label_size = sizes
    if quota_size != hermes_size:
        raise AssertionError(f"quota number size {quota_size} does not match Hermes {hermes_size}")
    if float(quota_size.removesuffix("px")) < minimum_number_px:
        raise AssertionError(f"runtime usage number is too small: {quota_size}")
    if quota_label_size != hermes_label_size:
        raise AssertionError(
            f"quota label size {quota_label_size} does not match Hermes {hermes_label_size}"
        )
    expect(page.locator("#runtime-overview .usage-ring svg").first).to_have_css("height", "20px")


def assert_runtime_summaries_do_not_magnify(page) -> None:
    """Provider summaries retain their size when a desktop pointer hovers."""
    from playwright.sync_api import expect

    for runtime in ("codex", "codex-2", "codex-3", "claude_code", "grok", "grok-2", "hermes"):
        summary = page.locator(
            f"#runtime-overview .runtime-summary[data-runtime='{runtime}']"
        )
        expect(summary).to_have_css("transform", "none")
        summary.hover()
        expect(summary).to_have_css("transform", "none")
        page.mouse.move(0, 0)


def tools_smoke(page, url: str) -> None:
    """Every bundled tool is discoverable from Home and opens one focused,
    fully configured detail page with its manifest-backed guide."""
    from playwright.sync_api import expect

    if not page.locator("#panel-home").is_visible():
        page.locator(".home-back:visible").click()
    expected_tool_ids = sorted(
        path.parent.name
        for path in (REPO_ROOT / "host/tools").glob("*/__init__.py")
        if path.parent.name != "shared"
    )
    tool_cards = page.locator("#home-integration-groups [data-guide^='tool:']")
    expect(tool_cards).to_have_count(len(expected_tool_ids))
    rendered_ids = sorted(tool_cards.evaluate_all(
        "cards => cards.map(card => card.dataset.guide.slice(5))"
    ))
    assert rendered_ids == expected_tool_ids

    for tool_id in expected_tool_ids:
        open_home_integration(page, f"tool:{tool_id}")
        row = page.locator(f"#tools [data-tool-row='{tool_id}']")
        expect(row).to_be_visible()
        expect(page.locator("#panel-network .integration-row:visible")).to_have_count(1)
        expect(row.locator("[data-tool-details]")).to_be_visible()
        guide = page.locator(f"[data-guide-section='tool:{tool_id}']")
        expect(guide).to_be_visible()
        expect(guide.get_by_role("heading", name="What happens to your data", exact=True)).to_have_count(1)
        expect(guide.locator(".guide-data-summary article")).to_have_count(4)
        if tool_id == "cloudwatch_logs":
            policy_blocks = guide.locator(".guide-step-code")
            expect(policy_blocks).to_have_count(1)
            expect(policy_blocks.nth(0)).to_contain_text('"Action": "logs:FilterLogEvents"')
            expect(policy_blocks.nth(0)).to_contain_text('"Resource": "*"')
            expect(guide).not_to_contain_text("kms:Decrypt")
        if tool_id == "aurora_postgres":
            from host.tools.aurora_postgres.setup import SETUP_COMMAND
            setup = guide.locator(".guide-steps > li").filter(
                has=page.get_by_role("heading", name="Copy and run the setup command", exact=True)
            )
            expect(setup.locator("code")).to_have_text(SETUP_COMMAND)
            setup.get_by_role("button", name="Copy setup code", exact=True).click()
            expect(setup.locator("[data-code-copy-feedback]")).to_have_text("Copied")
            assert page.evaluate("navigator.clipboard.readText()") == SETUP_COMMAND
        if tool_id == "instagram":
            # A field the provider may withhold is declared as a union, and the
            # operator must read it as one rather than as "unspecified".
            profile = page.locator(f"[data-guide-section='tool:{tool_id}'] .guide-capability").filter(
                has=page.locator(".guide-capability-head code", has_text=re.compile(r"^get_profile$"))
            )
            profile.locator(".guide-action-contract > summary").click()
            expect(profile.locator(".guide-action-parameters").last).to_contain_text("integer or null")
            profile.locator(".guide-action-contract > summary").click()

    open_home_integration(page, "tool:whatsapp")
    whatsapp_row = page.locator("#tools [data-tool-row='whatsapp']")
    whatsapp_row.get_by_role("button", name="Enable", exact=True).click()
    # The enable action refreshes the row before reporting completion.
    expect(whatsapp_row.locator("[data-tool-message='whatsapp']")).to_contain_text("enabled.")
    connect_url = "**/v1/tools/whatsapp/service/connect"
    page.route(
        connect_url,
        lambda route: route.fulfill(
            status=502,
            content_type="application/json",
            body='{"error":{"message":"mock WhatsApp link failure"}}',
        ),
    )
    # A tool status refresh can replace the row immediately after the error is
    # shown. Observe the message mutation so the test checks that the user saw
    # the error without depending on how long this inline status survives.
    page.evaluate("""() => {
      window.__whatsappLinkErrorSeen = false;
      const expected = 'mock WhatsApp link failure';
      const containsError = node => node.textContent?.includes(expected);
      new MutationObserver(records => {
        if (records.some(record => containsError(record.target)
          || [...record.addedNodes].some(containsError))) {
          window.__whatsappLinkErrorSeen = true;
        }
      }).observe(document.querySelector('#tools'), {
        subtree: true, childList: true, characterData: true,
      });
    }""")
    whatsapp_row.get_by_role("button", name="Link device", exact=True).click()
    page.wait_for_function("() => window.__whatsappLinkErrorSeen", timeout=5000)
    expect(whatsapp_row.get_by_role("button", name="Link device", exact=True)).to_be_enabled()
    page.unroute(connect_url)
    whatsapp_row.get_by_role("button", name="Link device", exact=True).click()
    # Refreshes can clear the inline success message; the QR is the durable result.
    expect(whatsapp_row.get_by_alt_text("WhatsApp linked-device QR code")).to_be_visible()
    whatsapp_row.get_by_role("button", name="Check status / refresh QR", exact=True).click()
    expect(whatsapp_row).to_contain_text("scan this QR code")
    page.once("dialog", lambda dialog: dialog.accept())
    whatsapp_row.get_by_role("button", name="Disconnect", exact=True).click()
    expect(whatsapp_row).to_contain_text("No WhatsApp account is linked")

    open_home_integration(page, "tool:gmail")
    gmail_row = page.locator("#tools [data-tool-row='gmail']")
    expect(gmail_row).to_contain_text("1 account connected")
    expect(gmail_row).to_contain_text("akshay@infiloop.io")
    expect(gmail_row).to_contain_text("GOOGLE_OAUTH_CLIENT_ID")
    expect(gmail_row.locator(".tool-approvals")).to_have_count(0)
    page.locator("#tab-approvals").click()
    # Re-entering the queue refreshes and replaces its previous cards.
    expect(page.locator("#panel-approvals [data-action='approval-refresh']")).to_be_enabled()
    pending_row = page.locator(".approval-card", has_text="Invoice follow-up")
    pending_row.get_by_text("View exact request").click()
    expect(pending_row.locator("pre")).to_contain_text("billing@acme.dev")
    pending_row.get_by_role("button", name="Approve", exact=True).click()
    expect(page.locator("#approval-feedback")).to_contain_text("1 approved")
    open_home_integration(page, "tool:gmail")

    # A cancelled provider callback reloads the shell. The focused row is
    # rendered first so its callback result cannot be erased by tab refresh.
    page.evaluate("sessionStorage.setItem('kern_tool_connect', 'gmail')")
    page.evaluate("sessionStorage.setItem('kern_tool_connection', 'default')")
    page.goto(f"{url.rstrip('/')}/oauth/callback?error=access_denied", wait_until="domcontentloaded")
    expect(page.locator("#panel-network")).to_be_visible()
    expect(page.locator("#integration-detail-title")).to_have_text("Gmail")
    expect(page.locator("[data-tool-message='gmail']")).to_contain_text(
        "Connect cancelled: access_denied."
    )

    open_home_integration(page, "tool:brave_search")
    brave_row = page.locator("#tools [data-tool-row='brave_search']")
    config_input = page.locator("#tool-config-brave_search-BRAVE_SEARCH_API_KEY")
    config_status = brave_row.locator(".config-key .status")
    config_input.fill("mock-brave-key")
    brave_row.locator("[data-action='save-tool-config'][data-key='BRAVE_SEARCH_API_KEY']").click()
    expect(config_status).to_have_text("set")
    expect(config_input).to_have_value("")
    expect(config_input).to_have_attribute("placeholder", "••••••••")
    config_input.fill("")
    brave_row.locator("[data-action='save-tool-config'][data-key='BRAVE_SEARCH_API_KEY']").click()
    expect(config_status).to_have_text("not set")
    expect(config_input).to_have_attribute("placeholder", "Not configured")

    page.locator("#panel-network .home-back").click()
    with page.expect_response(lambda response: "/v1/tools/events" in response.url):
        page.locator("#panel-home").get_by_role("button", name=re.compile(r"Tool audit")).click()
    expect(page.locator("#tool-events")).to_contain_text("brave_search")
    expect(page.locator("#tool-events")).to_contain_text("oauth_connect")


def narrow_desktop_smoke(page, url: str) -> None:
    """A narrow desktop uses the same three compact usage menus as a phone."""
    from playwright.sync_api import expect

    log_in(page, url)
    runtime_toggle = page.locator('[data-overview-group="runtimes"] .runtime-overview-toggle')
    host_ai_toggle = page.locator('[data-overview-group="host-ai"] .runtime-overview-toggle')
    expect(page.locator(".runtime-overview-toggle")).to_have_count(3)
    expect(runtime_toggle).to_be_visible()
    expect(host_ai_toggle).to_be_visible()
    expect(page.locator("#runtime-overview .runtime-summary").first).to_be_hidden()
    with page.expect_request(re.compile(r"/v1/agent-runtime/refresh")):
        runtime_toggle.click()
    expect(runtime_toggle).to_have_attribute("aria-expanded", "true")
    expect(host_ai_toggle).to_have_attribute("aria-expanded", "false")
    runtime_panel = page.locator("#runtime-overview-runtimes-panel")
    expect(runtime_panel).to_have_css("position", "absolute")
    expect(runtime_panel.locator(".runtime-summary")).to_have_count(7)
    expect(runtime_panel.locator(".runtime-summary").first).to_be_visible()
    expect(page.locator("#runtime-overview-host-ai-panel .runtime-summary").first).to_be_hidden()
    geometry = page.evaluate(
        """() => {
          const cards = [...document.querySelectorAll('#runtime-overview-runtimes-panel .runtime-summary')]
            .map(element => element.getBoundingClientRect());
          return {
            cardsLeft: Math.min(...cards.map(rect => rect.left)),
            cardsRight: Math.max(...cards.map(rect => rect.right)),
            viewportWidth: window.innerWidth,
          };
        }"""
    )
    if geometry["cardsLeft"] < 0 or geometry["cardsRight"] > geometry["viewportWidth"]:
        raise AssertionError(f"narrow-desktop runtime menu leaves the viewport: {geometry}")
    host_ai_toggle.click()
    expect(runtime_toggle).to_have_attribute("aria-expanded", "false")
    expect(host_ai_toggle).to_have_attribute("aria-expanded", "true")
    expect(runtime_panel.locator(".runtime-summary").first).to_be_hidden()
    expect(page.locator("#runtime-overview-host-ai-panel .runtime-summary").first).to_be_visible()
    assert_no_horizontal_overflow(page, "narrow desktop home")
    page.keyboard.press("Escape")
    expect(host_ai_toggle).to_have_attribute("aria-expanded", "false")
    expect(page.locator("#runtime-overview .runtime-summary").first).to_be_hidden()


def mobile_smoke(page, url: str) -> None:
    """iPhone-sized pass: layout must not overflow and core flows must work."""
    from playwright.sync_api import expect

    log_in(page, url)
    expect(page.locator("#panel-home")).to_be_visible()
    expect(page.locator("#health")).to_contain_text("ok")
    expect(page.locator("#agent-name")).to_be_visible()
    expect(page.locator("#agent-name")).to_have_text("Host: kern-mock")
    expect(page.locator("#mobile-nav-toggle")).to_be_visible()
    expect(page.locator("#mobile-nav-toggle")).to_have_attribute("aria-expanded", "false")
    edge_swipe = perform_iphone_edge_swipe(page)
    if edge_swipe != {"startAllowed": True, "moveAllowed": True}:
        raise AssertionError(f"ordinary iPhone Safari claimed the PWA-only swipe: {edge_swipe}")
    expect(page.locator("#mobile-nav-toggle")).to_have_attribute("aria-expanded", "false")
    expect(page.locator("#upgrade-notice")).to_have_count(0)
    expect(page.locator("#nav-backdrop")).to_be_hidden()
    expect(page.locator('link[rel="manifest"]')).to_have_attribute("href", "/manifest.webmanifest")
    expect(page.locator('link[rel="apple-touch-icon"]')).to_have_attribute(
        "href", "/icons/kern-180.png"
    )
    manifest = page.evaluate("() => fetch('/manifest.webmanifest').then(response => response.json())")
    if manifest.get("display") != "standalone" or manifest.get("short_name") != "Kern":
        raise AssertionError(f"unexpected PWA manifest: {manifest}")
    page.wait_for_function("() => !document.querySelector('#ios-install-coach').hidden", timeout=6_000)
    install_coach = page.locator("#ios-install-coach")
    expect(install_coach).to_be_visible()
    expect(install_coach.locator("img")).to_have_attribute("src", "/icons/kern-180.png")
    show_install_guide = install_coach.get_by_role("button", name="Show me how")
    show_install_guide.click()
    install_dialog = page.get_by_role("dialog", name="Run your agent from your phone")
    expect(install_dialog).to_be_visible()
    close_install_guide = install_dialog.get_by_role("button", name="Close install instructions")
    expect(close_install_guide).to_be_focused()
    expect(install_dialog.locator(".ios-install-visual")).to_be_visible()
    expect(install_dialog).to_contain_text("Tap Share in your browser")
    expect(install_dialog).to_contain_text("Add to Home Screen")
    close_install_guide.press("Enter")
    expect(install_dialog).to_be_hidden()
    expect(install_coach).to_be_visible()
    expect(show_install_guide).to_be_focused()
    show_install_guide.click()
    expect(install_dialog).to_be_visible()
    install_dialog.get_by_role("button", name="Got it").click()
    expect(install_coach).to_be_hidden()
    # Phone and desktop share three compact usage menus. Their cards remain a
    # floating layer, so opening one does not resize the workspace below.
    runtime_toggle = page.locator('[data-overview-group="runtimes"] .runtime-overview-toggle')
    host_ai_toggle = page.locator('[data-overview-group="host-ai"] .runtime-overview-toggle')
    expect(page.locator(".runtime-overview-toggle")).to_have_count(3)
    expect(runtime_toggle).to_be_visible()
    expect(host_ai_toggle).to_be_visible()
    expect(runtime_toggle).to_contain_text("Agent runtimes")
    expect(host_ai_toggle).to_contain_text("Host AI")
    expect(runtime_toggle).to_have_attribute("aria-expanded", "false")
    expect(host_ai_toggle).to_have_attribute("aria-expanded", "false")
    expect(page.locator("#runtime-overview .runtime-summary").first).to_be_hidden()
    with page.expect_request(re.compile(r"/v1/agent-runtime/refresh")):
        runtime_toggle.click()
    expect(runtime_toggle).to_have_attribute("aria-expanded", "true")
    expect(host_ai_toggle).to_have_attribute("aria-expanded", "false")
    runtime_panel = page.locator("#runtime-overview-runtimes-panel")
    expect(runtime_panel).to_have_css("position", "absolute")
    # All three subscription runtimes are active by now (the desktop pass logged them in);
    # Claude Code carries the extra model-week ring.
    for runtime, rings in (
        ("codex", 2), ("codex-2", 2), ("codex-3", 1), ("claude_code", 3)
    ):
        summary = page.locator(f"#runtime-overview .runtime-summary[data-runtime='{runtime}']")
        expect(summary).to_be_visible()
        expect(summary.locator(".usage-ring")).to_have_count(rings)
        for index in range(rings):
            expect(summary.locator(".usage-ring").nth(index)).to_be_visible()
    hermes_box = page.locator("#runtime-overview .runtime-summary", has_text="Hermes")
    expect(hermes_box).to_be_visible()
    expect(page.locator("#runtime-overview .runtime-summary-bedrock")).to_have_count(1)
    expect(page.locator("#runtime-overview .runtime-summary-host-inference")).to_have_count(2)
    expect(page.locator('#runtime-overview .runtime-overview-group:not([data-overview-group="tools"]) .runtime-stat-cost')).to_have_count(3)
    assert_runtime_usage_type(page, minimum_number_px=10)
    panel_widths = runtime_panel.evaluate(
        "element => ({client: element.clientWidth, scroll: element.scrollWidth})"
    )
    if panel_widths["scroll"] > panel_widths["client"]:
        raise AssertionError(f"mobile runtime panel overflows horizontally: {panel_widths}")
    # Long provider names and three-part usage readouts must occupy separate
    # space, even when every item is technically inside the overlay width.
    for runtime in ("claude_code", "hermes"):
        spacing = runtime_panel.locator(f".runtime-summary[data-runtime='{runtime}']").evaluate("""card => {
            const title = card.querySelector('.runtime-summary-copy > span:first-child');
            const usage = card.querySelector('.runtime-usage');
            const text = document.createRange();
            text.selectNodeContents(title);
            return {
                titleRight: text.getBoundingClientRect().right,
                usageLeft: usage.getBoundingClientRect().left,
                usageRight: usage.getBoundingClientRect().right,
                cardRight: card.getBoundingClientRect().right,
            };
        }""")
        if spacing["titleRight"] >= spacing["usageLeft"] or spacing["usageRight"] > spacing["cardRight"]:
            raise AssertionError(f"{runtime} runtime label and usage overlap on a phone: {spacing}")
    summary_heights = page.locator("#runtime-overview .runtime-summary").evaluate_all(
        "elements => elements.map(element => element.getBoundingClientRect().height)"
    )
    if any(height > 41 for height in summary_heights):
        raise AssertionError(f"mobile runtime rows grew beyond the 40px design: {summary_heights}")
    host_ai_toggle.click()
    expect(runtime_toggle).to_have_attribute("aria-expanded", "false")
    expect(host_ai_toggle).to_have_attribute("aria-expanded", "true")
    expect(runtime_panel.locator(".runtime-summary").first).to_be_hidden()
    expect(page.locator("#runtime-overview-host-ai-panel .runtime-summary").first).to_be_visible()
    expect(host_ai_toggle).to_contain_text("$0.0013 MTD")
    page.keyboard.press("Escape")
    expect(host_ai_toggle).to_have_attribute("aria-expanded", "false")
    expect(page.locator("#runtime-overview .runtime-summary").first).to_be_hidden()
    # Chat and Apps remain in the navigation drawer; Home has no duplicate
    # hero action on mobile.
    expect(page.locator("#home-hero")).to_have_count(0)
    expect(page.locator("#panel-home .home-integration-card .integration-logo")).to_have_count(
        len(EXPECTED_HOME_INTEGRATION_IDS)
    )
    assert_no_horizontal_overflow(page, "home")

    # The drawer closes on backdrop click, Escape, and destination selection.
    open_mobile_navigation(page)
    expect(page.get_by_role("button", name="New chat", exact=True)).to_be_visible()
    expect(page.get_by_role("button", name="New app", exact=True)).to_be_visible()
    page.locator("#nav-backdrop").click(position={"x": 380, "y": 400})
    expect(page.locator("#nav-backdrop")).to_be_hidden()
    open_mobile_navigation(page)
    page.keyboard.press("Escape")
    expect(page.locator("#nav-backdrop")).to_be_hidden()

    page.locator("#panel-home").get_by_role("button", name=re.compile(r"Agent audit")).click()
    expect(page.locator("#events")).to_contain_text("thread.message")
    assert_no_horizontal_overflow(page, "agent event log")

    page.locator("#panel-agent-log .home-back").click()
    page.locator("#panel-home").get_by_role("button", name=re.compile(r"Agent processes")).click()
    expect(page.locator("#panel-processes")).to_be_visible()
    assert_no_horizontal_overflow(page, "agent processes")

    page.locator("#panel-processes .home-back").click()
    page.locator("#panel-home").get_by_role("button", name=re.compile(r"Agent workspace")).click()
    expect(page.locator("#file-list")).to_contain_text("workspace")
    assert_no_horizontal_overflow(page, "agent workspace")

    page.locator("#panel-files .home-back").click()
    open_home_integration(page, "tool:google_calendar")
    expect(page.locator("#panel-network")).to_be_visible()
    expect(page.locator("#integration-detail-title")).to_have_text("Google Calendar")
    expect(page.locator("#integration-detail-logo [data-integration-logo='tool:google_calendar']")).to_be_visible()
    expect(page.locator("#panel-network .integration-row:visible")).to_have_count(1)
    assert_no_horizontal_overflow(page, "integration detail")
    # Wide status chips (a connected account) must not crush the row name:
    # the title keeps a readable width on a phone.
    calendar_title = page.locator(".integration-row[data-tool-row='google_calendar'] h2")
    title_box = calendar_title.bounding_box()
    if not title_box or title_box["width"] < 60:
        raise AssertionError(f"tool row title is crushed on a phone viewport: {title_box}")

    # Exercise all three summary states on a phone: managed disabled,
    # enabled-only, and enabled plus a connected OAuth identity. Status owns a
    # full line above the action pair so the account cannot be squeezed.
    connected_row = page.locator(".integration-row[data-tool-row='google_calendar']")
    # text_content() waits for attachment but not for content, and the tools
    # list is rebuilt on the 5s poll, so a read can land on a freshly attached
    # empty chip row. Wait for the chips to actually say something first, then
    # confirm the click landed rather than letting the assertions below be the
    # synchronization.
    expect(connected_row.locator(".status-chips")).to_contain_text("enabled")
    expect(connected_row.locator(".status-chips")).to_contain_text("1 account connected")
    # Measure both parts of one rendered row, rather than mixing two refreshes.
    status_layout = page.wait_for_function("""() => {
      const row = document.querySelector('.integration-row[data-tool-row="google_calendar"]');
      const chips = row?.querySelector('.status-chips')?.getBoundingClientRect();
      const actions = row?.querySelector('.integration-actions')?.getBoundingClientRect();
      if (!chips?.height || !actions?.height) return false;
      return {statusBottom: chips.bottom, actionsTop: actions.top};
    }""", timeout=5000).json_value()
    if status_layout['statusBottom'] > status_layout['actionsTop'] + 1:
        raise AssertionError(f"phone integration status overlaps or competes with its actions: {status_layout}")
    connected_label = connected_row.locator(".connection-identity")
    if connected_label.evaluate("element => element.scrollWidth > element.clientWidth + 1"):
        raise AssertionError("connected account identity is truncated on a phone")

    open_home_integration(page, "claude")
    claude_subtitle = page.locator(".integration-row[data-integration='claude'] .integration-subtitle")
    expect(claude_subtitle).to_be_hidden()
    expect(page.locator("#integration-detail-summary")).to_have_text(
        "Connect your Anthropic subscription and let your agent use Claude Code for tasks. Web search is optional and off by default."
    )

    open_home_integration(page, "tool:gmail")
    expect(page.locator(".connection-guide-entry")).to_have_count(1)
    gmail_guide = page.locator("[data-guide-section='tool:gmail']")
    expect(gmail_guide.get_by_role("heading", name="Connection", exact=True)).to_have_count(1)
    expect(gmail_guide).not_to_contain_text("Connection steps")
    expect(page.locator("[data-guide-section='tool:gmail']")).to_contain_text("What happens to your data")
    expect(page.locator("#panel-network .home-back")).to_be_visible()
    assert_no_horizontal_overflow(page, "Gmail integration")

    page.locator("#panel-network .home-back").click()
    page.locator("#panel-home").get_by_role("button", name=re.compile(r"Network audit")).click()
    expect(page.locator("#net-events")).to_contain_text("deploy.acme.dev")
    expect(page.locator("#net-events")).to_contain_text("Host not allowed")
    expect(page.locator("#net-event-pager")).to_contain_text("1")
    expect(page.locator("#net-event-pager")).to_contain_text("Next")
    assert_no_horizontal_overflow(page, "network audit log")

    page.locator("#panel-net-log .home-back").click()
    page.locator("#panel-home").get_by_role("button", name=re.compile(r"Tool audit")).click()
    expect(page.locator("#tool-events")).to_contain_text("oauth_connect")
    assert_no_horizontal_overflow(page, "tool audit log")

    page.locator("#panel-tool-log .home-back").click()
    page.locator("#panel-home").get_by_role("button", name=re.compile(r"Host diagnostics")).click()
    host_diagnostics_smoke(page)


def host_diagnostics_smoke(page) -> None:
    """Filter across the whole log and copy a full lazy-loaded diagnostic."""
    from playwright.sync_api import expect
    expect(page.locator("#host-diagnostics")).to_contain_text("agentic_web_app.request")
    expect(page.locator("#host-diagnostics")).to_contain_text("orchestrator.execution")
    maintenance = page.locator("#host-diagnostics tr").filter(has_text="admin_api.codex_session_sweep")
    expect(maintenance).to_contain_text("info")
    maintenance.locator("summary").click()
    expect(maintenance.locator("pre.metadata")).to_contain_text("skip_referenced")
    # Changing filters must work even with expanded details.
    page.locator("#host-diagnostic-severity").select_option("error")
    expect(maintenance).to_have_count(0)
    expect(page.locator("#host-diagnostics")).to_contain_text("orchestrator.execution")
    page.locator("#host-diagnostic-severity").select_option("warning")
    expect(page.locator("#host-diagnostics")).to_contain_text("agentic_web_app.request")
    page.locator("#host-diagnostic-component").select_option("admin_api.codex_session_sweep")
    expect(page.locator("#host-diagnostics")).to_contain_text("No host diagnostics match")
    page.locator("#host-diagnostic-severity").select_option("info")
    expect(maintenance).to_have_count(1)
    # Stub only the OS clipboard; use real detail fetch, formatting and button.
    page.evaluate("""() => {
      window.__diagnosticCopy = null;
      Object.defineProperty(navigator, 'clipboard', { configurable: true, value: {
        write: async items => { window.__diagnosticCopy = await (await items[0].getType('text/plain')).text(); },
        writeText: async text => { window.__diagnosticCopy = text; }
      }});
    }""")
    maintenance.get_by_role("button", name="Copy complete diagnostic").click()
    expect(maintenance.locator("[data-copy-feedback]")).to_have_text("Copied to clipboard")
    copied = json.loads(page.evaluate("window.__diagnosticCopy"))
    assert copied["component"] == "admin_api.codex_session_sweep"
    assert copied["context"]["skip_referenced"] == 5
    assert copied["fingerprint"] == "3" * 64
    assert copied["boot_id"] and copied["host_version"] and copied["first_seen_at"]
    assert "traceback" in copied
    page.locator("#host-diagnostic-component").select_option("agentic_web_app.request")
    page.locator("#host-diagnostic-severity").select_option("warning")
    provider = page.locator("#host-diagnostics tr").filter(has_text="agentic_web_app.request")
    provider.get_by_role("button", name="Copy complete diagnostic").click()
    expect(provider.locator("[data-copy-feedback]")).to_have_text("Copied saved diagnostic (capture was truncated)")
    copied = json.loads(page.evaluate("window.__diagnosticCopy"))
    assert len(copied["context"]["provider_response"]) > 512
    assert json.loads(copied["context"]["provider_response"])["payment_options"] == ["fixture-mode"]
    assert copied["context"]["provider_response_truncated"] is True
    page.locator("#host-diagnostic-component").select_option("admin_api.codex_session_sweep")
    page.locator("#host-diagnostic-severity").select_option("info")
    page.evaluate("""() => {
      navigator.clipboard.write = async () => { throw new Error('clipboard unavailable'); };
      navigator.clipboard.writeText = navigator.clipboard.write;
    }""")
    maintenance.get_by_role("button", name="Copy complete diagnostic").click()
    expect(maintenance.locator("[data-copy-feedback]")).to_contain_text("Copy failed")
    page.locator("#host-diagnostic-component").select_option("")
    page.locator("#host-diagnostic-severity").select_option("")
    expect(page.locator("#host-diagnostics tr")).to_have_count(4)
    assert_no_horizontal_overflow(page, "host diagnostics")


def iphone_pwa_swipe_smoke(page, url: str) -> None:
    """The installed iPhone app owns both browser-history edge gestures."""
    from playwright.sync_api import expect

    log_in(page, url)
    expect(page.locator("#mobile-nav-toggle")).to_have_attribute("aria-expanded", "false")
    expect(page.locator("#ios-install-coach")).to_be_hidden()
    vertical_result = page.evaluate(
        """() => {
          const target = document.elementFromPoint(12, 300) || document.body;
          const send = (type, x, y, active) => {
            const touch = new Touch({
              identifier: 9, target, clientX: x, clientY: y,
              screenX: x, screenY: y, pageX: x, pageY: y,
            });
            return target.dispatchEvent(new TouchEvent(type, {
              bubbles: true, cancelable: true,
              touches: active ? [touch] : [], targetTouches: active ? [touch] : [],
              changedTouches: [touch],
            }));
          };
          const startAllowed = send("touchstart", 12, 300, true);
          const moveAllowed = send("touchmove", 15, 350, true);
          send("touchend", 15, 350, false);
          return { startAllowed, moveAllowed };
        }"""
    )
    if vertical_result != {"startAllowed": True, "moveAllowed": True}:
        raise AssertionError(f"iPhone PWA blocked a vertical edge scroll: {vertical_result}")
    expect(page.locator("#mobile-nav-toggle")).to_have_attribute("aria-expanded", "false")
    result = perform_iphone_edge_swipe(page)
    if result != {"startAllowed": True, "moveAllowed": False}:
        raise AssertionError(f"iPhone PWA did not claim its edge swipe: {result}")
    expect(page.locator("#mobile-nav-toggle")).to_have_attribute("aria-expanded", "true")
    expect(page.locator("#sidebar")).to_have_class(re.compile(r"mobile-open"))
    expect(page.locator("#nav-backdrop")).to_be_visible()
    expect(page.locator("#mobile-nav-close")).to_be_focused()

    page.locator("#mobile-nav-close").click()
    right_result = perform_iphone_edge_swipe(page, edge="right")
    if right_result != {"startAllowed": True, "moveAllowed": False}:
        raise AssertionError(f"iPhone PWA did not claim its forward edge: {right_result}")
    expect(page.locator("#mobile-nav-toggle")).to_have_attribute("aria-expanded", "false")
    expect(page.locator("#sidebar")).not_to_have_class(re.compile(r"mobile-open"))

    toggle_touch_allowed = page.locator("#mobile-nav-toggle").evaluate(
        """target => {
          const touch = new Touch({
            identifier: 2, target, clientX: 16, clientY: 24,
            screenX: 16, screenY: 24, pageX: 16, pageY: 24,
          });
          return target.dispatchEvent(new TouchEvent("touchstart", {
            bubbles: true, cancelable: true, touches: [touch],
            targetTouches: [touch], changedTouches: [touch],
          }));
        }"""
    )
    if not toggle_touch_allowed:
        raise AssertionError("iPhone PWA edge handling swallowed a navigation control tap")
    label_touch_allowed = page.evaluate(
        """() => {
          const label = document.createElement("label");
          label.textContent = "Edge label";
          document.body.append(label);
          const touch = new Touch({
            identifier: 3, target: label, clientX: 16, clientY: 100,
            screenX: 16, screenY: 100, pageX: 16, pageY: 100,
          });
          const allowed = label.dispatchEvent(new TouchEvent("touchstart", {
            bubbles: true, cancelable: true, touches: [touch],
            targetTouches: [touch], changedTouches: [touch],
          }));
          label.remove();
          return allowed;
        }"""
    )
    if not label_touch_allowed:
        raise AssertionError("iPhone PWA edge handling swallowed a form label tap")
    status_result = page.evaluate(
        """() => {
          const target = document.createElement("div");
          target.setAttribute("role", "status");
          document.body.append(target);
          const send = (type, x, y, active) => {
            const touch = new Touch({
              identifier: 4, target, clientX: x, clientY: y,
              screenX: x, screenY: y, pageX: x, pageY: y,
            });
            return target.dispatchEvent(new TouchEvent(type, {
              bubbles: true, cancelable: true,
              touches: active ? [touch] : [], targetTouches: active ? [touch] : [],
              changedTouches: [touch],
            }));
          };
          const startAllowed = send("touchstart", 12, 180, true);
          const moveAllowed = send("touchmove", 90, 184, true);
          send("touchend", 90, 184, false);
          target.remove();
          return { startAllowed, moveAllowed };
        }"""
    )
    if status_result != {"startAllowed": True, "moveAllowed": False}:
        raise AssertionError(f"ARIA status disabled the PWA edge swipe: {status_result}")
    expect(page.locator("#sidebar")).to_have_class(re.compile(r"mobile-open"))
    page.locator("#mobile-nav-close").click()
    page.locator("#mobile-nav-toggle").click()
    expect(page.locator("#sidebar")).to_have_class(re.compile(r"mobile-open"))

    page.get_by_role("button", name="New chat", exact=True).click()
    expect(page.locator("body")).to_have_class(re.compile(r"\bviewport-panel-open\b"))
    page.set_viewport_size(IPHONE_VIEWPORT)
    page.wait_for_function(
        "() => getComputedStyle(document.documentElement)"
        ".getPropertyValue('--kern-viewport-height').trim() === "
        "`${visualViewport?.height || innerHeight}px`"
    )
    full_viewport_height = page.evaluate(
        "() => getComputedStyle(document.documentElement)"
        ".getPropertyValue('--kern-viewport-height').trim()"
    )
    composer = page.locator("#new-task")
    composer.focus()
    expect(page.locator("body")).to_have_class(re.compile(r"\bworkspace-input-focused\b"))
    expect(page.locator("#runtime-overview")).to_be_visible()
    page.set_viewport_size({"width": IPHONE_VIEWPORT["width"], "height": 500})
    expect(page.locator("#runtime-overview")).to_be_hidden()
    frozen_keyboard_height = page.evaluate(
        "() => getComputedStyle(document.documentElement)"
        ".getPropertyValue('--kern-viewport-height').trim()"
    )
    if frozen_keyboard_height != full_viewport_height:
        raise AssertionError(
            "iPhone PWA resized the host while its keyboard owned the viewport: "
            f"before={full_viewport_height}, keyboard={frozen_keyboard_height}"
        )
    page.set_viewport_size(IPHONE_VIEWPORT)
    expect(composer).to_be_focused()
    expect(page.locator("#runtime-overview")).to_be_visible()
    # A restored/backgrounded page may resume at full height without a resize
    # notification. Reconcile the row from the live viewport on each wake path.
    for wake_event in ("pageshow", "visibilitychange"):
        page.evaluate("""() => {
          Object.defineProperty(visualViewport, 'height', {configurable: true, value: 500});
          visualViewport.dispatchEvent(new Event('resize'));
        }""")
        expect(page.locator("#runtime-overview")).to_be_hidden()
        page.evaluate("""eventName => {
          delete visualViewport.height;
          (eventName === 'pageshow' ? window : document).dispatchEvent(new Event(eventName));
        }""", wake_event)
        expect(composer).to_be_focused()
        expect(page.locator("#runtime-overview")).to_be_visible()
    # Pinch zoom changes CSS viewport height without opening the keyboard.
    # Normalize by scale while still detecting a keyboard when zoomed.
    page.evaluate("""() => {
      Object.defineProperty(visualViewport, 'height', {configurable: true, value: 422});
      Object.defineProperty(visualViewport, 'scale', {configurable: true, value: 2});
      visualViewport.dispatchEvent(new Event('resize'));
    }""")
    expect(page.locator("#runtime-overview")).to_be_visible()
    page.evaluate("""() => {
      Object.defineProperty(visualViewport, 'height', {configurable: true, value: 250});
      visualViewport.dispatchEvent(new Event('resize'));
    }""")
    expect(page.locator("#runtime-overview")).to_be_hidden()
    page.evaluate("""() => {
      delete visualViewport.height;
      delete visualViewport.scale;
      visualViewport.dispatchEvent(new Event('resize'));
    }""")
    expect(composer).to_be_focused()
    expect(page.locator("#runtime-overview")).to_be_visible()
    page.set_viewport_size({"width": IPHONE_VIEWPORT["width"], "height": 500})
    expect(page.locator("#runtime-overview")).to_be_hidden()
    page.set_viewport_size({"width": 844, "height": 390})
    page.wait_for_function(
        "() => getComputedStyle(document.documentElement)"
        ".getPropertyValue('--kern-viewport-height').trim() === "
        "`${document.documentElement.clientHeight}px`"
    )
    landscape_height = page.evaluate(
        "() => getComputedStyle(document.documentElement)"
        ".getPropertyValue('--kern-viewport-height').trim()"
    )
    page.set_viewport_size({"width": 844, "height": 230})
    if page.evaluate(
        "() => getComputedStyle(document.documentElement)"
        ".getPropertyValue('--kern-viewport-height').trim()"
    ) != landscape_height:
        raise AssertionError("iPhone PWA did not freeze the rotated keyboard viewport")
    composer.evaluate("element => element.blur()")
    page.set_viewport_size(IPHONE_VIEWPORT)
    expect(page.locator("body")).not_to_have_class(re.compile(r"\bworkspace-input-focused\b"))

    for height in (500, IPHONE_VIEWPORT["height"]):
        page.set_viewport_size({"width": IPHONE_VIEWPORT["width"], "height": height})
        page.wait_for_function(
            "() => getComputedStyle(document.documentElement)"
            ".getPropertyValue('--kern-viewport-height').trim() === "
            "`${visualViewport?.height || innerHeight}px`"
        )
        body_height = page.locator("body").evaluate(
            "element => element.getBoundingClientRect().height"
        )
        viewport_height = page.evaluate("() => visualViewport?.height || innerHeight")
        if abs(body_height - viewport_height) > 1:
            raise AssertionError(
                f"iPhone PWA left unused viewport space: body={body_height}, "
                f"viewport={viewport_height}"
            )


def perform_iphone_edge_swipe(page, *, edge: str = "left"):
    return page.evaluate(
        """edge => {
          const startX = edge === "left" ? 12 : innerWidth - 12;
          const finishX = edge === "left" ? 90 : innerWidth - 90;
          const target = document.elementFromPoint(startX, 300) || document.body;
          const send = (type, x, y, active) => {
            const touch = new Touch({
              identifier: 1, target, clientX: x, clientY: y,
              screenX: x, screenY: y, pageX: x, pageY: y,
            });
            const event = new TouchEvent(type, {
              bubbles: true, cancelable: true,
              touches: active ? [touch] : [],
              targetTouches: active ? [touch] : [],
              changedTouches: [touch],
            });
            return target.dispatchEvent(event);
          };
          const startAllowed = send("touchstart", startX, 300, true);
          const moveAllowed = send("touchmove", finishX, 304, true);
          send("touchend", finishX, 304, false);
          return { startAllowed, moveAllowed };
        }""",
        edge,
    )


def open_mobile_navigation(page) -> None:
    from playwright.sync_api import expect

    page.locator("#mobile-nav-toggle").click()
    expect(page.locator("#mobile-nav-toggle")).to_have_attribute("aria-expanded", "true")
    expect(page.locator("#sidebar")).to_have_class(re.compile(r"mobile-open"))
    expect(page.locator("#nav-backdrop")).to_be_visible()
    expect(page.locator("#mobile-nav-close")).to_be_focused()
    if page.locator(".topbar").evaluate("element => element.inert") is not True:
        raise AssertionError("the top bar must be inert behind the open navigation drawer")
    if page.locator("#app > .shell > main").evaluate("element => element.inert") is not True:
        raise AssertionError("the active page must be inert behind the open navigation drawer")


def mobile_go_to(page, name: str, *, exact: bool = False) -> None:
    from playwright.sync_api import expect

    open_mobile_navigation(page)
    page.locator("#sidebar").get_by_role("button", name=name, exact=exact).click()
    expect(page.locator("#nav-backdrop")).to_be_hidden()
    expect(page.locator("#mobile-nav-toggle")).to_have_attribute("aria-expanded", "false")
    if page.locator(".topbar").evaluate("element => element.inert") is not False:
        raise AssertionError("the top bar must leave inert state after the drawer closes")
    if page.locator("#app > .shell > main").evaluate("element => element.inert") is not False:
        raise AssertionError("the active page must leave inert state after the drawer closes")


def assert_no_horizontal_overflow(page, panel: str) -> None:
    overflow = page.evaluate(
        "() => document.documentElement.scrollWidth - document.documentElement.clientWidth"
    )
    if overflow > 1:
        offenders = page.evaluate(
            """() => [...document.querySelectorAll('body *')]
              .map(element => {
                const rect = element.getBoundingClientRect();
                return { tag: element.tagName, id: element.id, className: String(element.className),
                  left: Math.round(rect.left), right: Math.round(rect.right), width: Math.round(rect.width) };
              })
              .filter(item => item.right > document.documentElement.clientWidth + 1)
              .sort((left, right) => right.right - left.right)
              .slice(0, 8)"""
        )
        raise AssertionError(
            f"{panel} panel overflows horizontally by {overflow}px on a phone viewport: {offenders}"
        )


def chromium_executable_path() -> str | None:
    configured = os.environ.get(CHROMIUM_EXECUTABLE_ENV)
    if configured:
        configured_path = Path(configured)
        if configured_path.is_file():
            return str(configured_path)
        raise SystemExit(f"{CHROMIUM_EXECUTABLE_ENV} does not point to a file: {configured}")

    for pattern in (
        "chromium-*/chrome-linux/chrome",
        "chromium_headless_shell-*/chrome-linux/headless_shell",
    ):
        for candidate in sorted(PLAYWRIGHT_CACHE.glob(pattern), reverse=True):
            if candidate.is_file():
                return str(candidate)
    return None


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
