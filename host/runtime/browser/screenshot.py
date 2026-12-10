"""One anonymous, bounded page capture. No saved account or session state."""
from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
import base64
import math
from pathlib import Path
import threading
from typing import Any
from urllib.parse import urlsplit

from host.runtime.browser.browser import permitted_url
from host.runtime.browser.client import BrowserError, Screenshot, MAX_SCREENSHOT_BYTES, MAX_SCREENSHOT_HEIGHT, MAX_SCREENSHOT_WIDTH

CAPTURE_SECONDS = 60


@contextmanager
def rendered_document(browser: Any, url: str, redirect_hosts: list[str] | None = None) -> Iterator[tuple[Any, Any]]:
    # Playwright/CDP timeouts alone do not bound a wedged renderer. Kill only
    # this temporary Chromium process group if the whole capture overruns.
    expired = threading.Event()

    def timeout() -> None:
        expired.set()
        browser.process.kill()

    timer = threading.Timer(CAPTURE_SECONDS, timeout)
    timer.start()
    try:
        page = browser.page
        # Popups must not replace the requested page or become extra captures.
        browser.context.remove_listener("page", browser.adopt_page)
        browser.context.on("page", lambda popup: popup.close())
        session = browser.context.new_cdp_session(page)
        try:
            def check_document(event: dict[str, Any]) -> None:
                # Chromium pauses each document request, including redirect hops.
                args = {"requestId": event["requestId"]}
                if permitted_url(event["request"]["url"]):
                    session.send("Fetch.continueRequest", args)
                else:
                    session.send("Fetch.failRequest", {**args, "errorReason": "BlockedByClient"})

            session.on("Fetch.requestPaused", check_document)
            session.send("Fetch.enable", {"patterns": [{"resourceType": "Document", "requestStage": "Request"}]})
            response = page.goto(url, wait_until="domcontentloaded", timeout=30000)
            if redirect_hosts is not None and response is not None:
                request = response.request
                while request.redirected_from is not None:
                    redirect_hosts.append(urlsplit(request.url).hostname or "")
                    request = request.redirected_from
                redirect_hosts.reverse()
            page.wait_for_timeout(1500)
            yield page, session
            if not permitted_url(page.url):
                raise BrowserError("Browser navigation left the public HTTPS page.")
            if expired.is_set():
                raise BrowserError("Browser page render timed out.")
        finally:
            try:
                session.detach()
            except Exception:
                pass  # Renderer teardown must not mask the capture failure.
    finally:
        timer.cancel()
        timer.join()


def size(session: Any) -> tuple[int, int]:
    content = session.send("Page.getLayoutMetrics")["cssContentSize"]
    values = (content["width"], content["height"])
    if any(type(v) not in (int, float) or not math.isfinite(v) or v <= 0 for v in values):
        raise BrowserError("Browser returned invalid page dimensions.")
    return math.ceil(values[0]), math.ceil(values[1])



def prepare(page: Any, session: Any) -> None:
    def scroll(y: int) -> None:
        result = session.send("Runtime.evaluate", {
            "expression": f"window.scrollTo(0, {y})", "timeout": 500,
        })
        if "exceptionDetails" in result:
            raise BrowserError("The page could not be prepared for a screenshot.")
        page.wait_for_timeout(150)

    for y in range(760, MAX_SCREENSHOT_HEIGHT, 760):
        _, height = size(session)
        if y >= height:
            break
        scroll(y)
    scroll(0)


_SCAN_SCRIPT = Path(__file__).with_name("rendered_scan.js").read_text(encoding="utf-8")


def scan_page(page: Any, session: Any, *, screenshot: bool) -> Any:
    frame = session.send("Page.getFrameTree")["frameTree"]["frame"]["id"]
    world = session.send("Page.createIsolatedWorld", {"frameId": frame, "worldName": "kern-reader"})

    def evaluate(expression: str) -> Any:
        result = session.send("Runtime.evaluate", {
            "contextId": world["executionContextId"], "returnByValue": True,
            "timeout": 3000, "expression": expression,
        })
        if "exceptionDetails" in result:
            raise BrowserError("Could not scan the rendered page.")
        return result["result"].get("value")

    evaluate(_SCAN_SCRIPT)
    # All panes and the document share one distance, step and watchdog budget.
    remaining = 2 * MAX_SCREENSHOT_HEIGHT
    panes = "false" if screenshot else "true"
    for step in range(43):
        distance = evaluate(f"scan.next({panes}, {remaining if step < 42 else 0})")
        if not distance:
            break
        remaining -= distance
        page.wait_for_timeout(600)
    if screenshot:
        evaluate("window.scrollTo({top: 0, behavior: 'instant'})")
        page.wait_for_timeout(600)
        evaluate("scan.sample()")
        return evaluate("scan.imagePartial()")
    return evaluate("scan.result()")


def capture(browser: Any, url: str, full_scroll: bool = False) -> Screenshot:
    with rendered_document(browser, url) as (page, session):
        height_limit = MAX_SCREENSHOT_HEIGHT
        partial = False
        if full_scroll:
            height_limit *= 2
            partial = scan_page(page, session, screenshot=True)
        else:
            prepare(page, session)
        width, height = size(session)
        clipped = partial or width > MAX_SCREENSHOT_WIDTH or height > height_limit
        width, height = min(width, MAX_SCREENSHOT_WIDTH), min(height, height_limit)
        scale = 0.5 if height > MAX_SCREENSHOT_HEIGHT else 1
        result = session.send("Page.captureScreenshot", {
            "format": "png", "captureBeyondViewport": True,
            "clip": {"x": 0, "y": 0, "width": width, "height": height, "scale": scale},
        })
        data = result.get("data")
        if not isinstance(data, str) or len(data) > 4 * ((MAX_SCREENSHOT_BYTES + 2) // 3):
            raise BrowserError("Screenshot exceeds the image byte limit.")
        png = base64.b64decode(data, validate=True)
        if len(png) > MAX_SCREENSHOT_BYTES:
            raise BrowserError("Screenshot exceeds the image byte limit.")
        return Screenshot(png, math.floor(width * scale), math.floor(height * scale), clipped, page.url.encode("utf-8")[:4096].decode("utf-8", errors="ignore"))


def extract(browser: Any, url: str) -> dict[str, Any]:
    redirect_hosts: list[str] = []
    with rendered_document(browser, url, redirect_hosts) as (page, session):
        data: dict[str, Any] = scan_page(page, session, screenshot=False)
        data["redirect_hosts"] = redirect_hosts[:3]
        data["truncated"] |= len(redirect_hosts) > 3
        data["truncated"] = any(data[key] for key in ("truncated", "text_truncated", "links_truncated", "scroll_truncated"))
        data["message"] = f"Read {len(data['content'])} characters and {len(data['links'])} links."
        return data
