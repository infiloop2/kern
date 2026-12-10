"""Guard the initial URL and return an anonymous Browser capture as a file."""
from __future__ import annotations

from contextlib import contextmanager
import io
import re
from collections.abc import Iterator
from urllib.parse import urlsplit

from host.param_guard import ParamGuardDenied
from host.runtime.browser import client
from host.tools import ActionExecuted, ActionFailed, ActionResult, ActionSpec, HostAPI, JSONObject
from host.tools.results import OpenedStreamingAsset, StreamingAsset, StreamingAssetError
from host.tools.shared import outputs
from host.tools.shared.inputs import guard_url_parameter_string, decoded_url_component_values
from host.tools.shared.web import is_public_https_url

URL: JSONObject = {"type": "string", "description": "Public HTTPS URL, up to 200 ASCII characters. No credentials, IP literals or non-standard ports."}

SPEC = ActionSpec(
    id="screenshot_url",
    description="Render one public HTTPS page with JavaScript in a fresh anonymous browser and save a full-page PNG screenshot, subject to capture limits.",
    data_policy="Checks the initial URL with the parameter guard, then loads it through the configured Browser connection. Redirects and page resources load under existing Browser network restrictions without repeating the input content guard. No saved login is loaded or retained. Returns a screenshot file and bounded capture metadata without approval; page content is untrusted.",
    input_schema={"type": "object", "properties": {
        "url": URL,
        "full_scroll": {"type": "boolean", "description": "Wait longer per scroll step and cover up to 32000 page pixels in one PNG. Default false."},
    }, "required": ["url"], "additionalProperties": False},
    returns_asset=True,
)


FIELDS: JSONObject = {
    "content": outputs.text("Initial visible document text plus newly observed lines during scrolling, up to 100000 UTF-16 units."),
    "url": outputs.text("Final page URL, capped at 4096 UTF-16 units."),
    "title": outputs.text("Page title, capped at 512 UTF-16 units."),
    "message": outputs.text("Number of characters and links returned."),
    "redirect_hosts": outputs.array_of(outputs.text("Redirect target hostname."), "First three HTTP redirects of the initial navigation."),
    "content_type": outputs.text("Rendered document media type."),
    "links": outputs.array_of(outputs.obj({
        "text": outputs.text("Visible anchor text, capped at 256 UTF-16 units."),
        "href": outputs.text("Absolute HTTP(S) link, up to 2048 UTF-16 units."),
    }, ["text", "href"]), "Up to 100 distinct visible link destinations."),
    "text_truncated": outputs.boolean("Document text exceeded the inline limit."),
    "links_truncated": outputs.boolean("Link scan, count, address or label limit reached."),
    "scroll_truncated": outputs.boolean("Scroll coverage may be partial because rows changed during sampling or a scan limit was reached."),
    "truncated": outputs.boolean("Any output or scrolling limit cut the result short."),
}
RENDERED = ActionSpec(
    id="fetch_rendered_page",
    description="Read visible text and links from one JavaScript-rendered public HTTPS page inline. Use when Web Fetch returns an app shell, missing content or a bot block.",
    data_policy="Sends the guarded URL and page-generated requests over the configured Browser connection in a fresh anonymous profile. Returns untrusted document data inline without approval.",
    input_schema=outputs.obj({"url": URL}, ["url"]),
    output_schema=outputs.obj(FIELDS, list(FIELDS)),
)


@contextmanager
def _open(url: str, full_scroll: bool) -> Iterator[OpenedStreamingAsset]:
    try:
        result = client.screenshot(url, full_scroll=full_scroll)
        summary = (f"Anonymous Browser screenshot: {result.width} × {result.height}. "
                   f"Clipped: {'yes' if result.clipped else 'no'}. Final URL: {result.url}. "
                   "A single PNG shows one state of a scrolling panel or virtual list. Default clipping checks document dimensions.")
        with io.BytesIO(result.png) as source:
            yield OpenedStreamingAsset("browser-screenshot.png", "image/png", len(result.png), source, summary)
    except client.BrowserError as exc:
        raise StreamingAssetError(str(exc)) from exc


def execute(tool_input: JSONObject, api: HostAPI, *, rendered: bool = False) -> ActionResult:
    url = tool_input.get("url")
    full_scroll = tool_input.get("full_scroll", False)
    allowed = {"url"} if rendered else {"url", "full_scroll"}
    if (set(tool_input) - allowed or type(full_scroll) is not bool or not isinstance(url, str)
            or not re.fullmatch(r"[A-Za-z0-9._~:/?#\[\]@!$&'()*+,;=%-]+", url)
            or not is_public_https_url(url, max_chars=200)):
        return ActionFailed("Anonymous Browser action requires one public HTTPS URL of up to 200 ASCII characters, without credentials, IP literals or non-standard ports.")
    try:
        url = guard_url_parameter_string(url, api)
        # Unlike a raw HTTP fetch, a browser exposes the fragment to page scripts.
        for decoded in decoded_url_component_values(urlsplit(url).fragment, plus=False):
            api.outbound.guard_request_parameter_string(decoded)
    except ParamGuardDenied as exc:
        return ActionFailed(str(exc))
    if rendered:
        return ActionExecuted(client.request("/actions/fetch_rendered_page", {"url": url}))
    return StreamingAsset(lambda: _open(url, full_scroll))
