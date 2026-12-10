"""Page document bodies in reading order or return their native edit coordinates."""

from __future__ import annotations

import json
from typing import Any, cast

from host.tools.json_types import JSONObject


def _body_text(content: list[dict[str, Any]]) -> str:
    parts: list[str] = []
    for block in content:
        if "paragraph" in block:
            paragraph = block["paragraph"]
            style = paragraph.get("paragraphStyle", {}).get("namedStyleType", "")
            bullet = "• " if "bullet" in paragraph.get("paragraphStyle", {}) else ""
            parts.append(f"[{block.get('startIndex', 0)} {style}] {bullet}")
            parts.extend(element.get("textRun", {}).get("content", "")
                         for element in block["paragraph"].get("elements", []))
        elif "table" in block:
            for row in block["table"].get("tableRows", []):
                cells = (_body_text(cell.get("content", [])).rstrip("\n") for cell in row.get("tableCells", []))
                parts.append("\t".join(cells) + "\n")
        elif "tableOfContents" in block:
            parts.append(_body_text(block["tableOfContents"].get("content", [])))
    return "".join(parts)


def _tabs_text(tabs: list[dict[str, Any]]) -> str:
    parts: list[str] = []
    for tab in tabs:
        title = tab.get("tabProperties", {}).get("title", "")
        parts.append(f"{title} [{tab.get('tabProperties', {}).get('tabId', '')}]\n" + _body_text(tab.get("documentTab", {}).get("body", {}).get("content", [])))
        if tab.get("childTabs"):
            parts.append(_tabs_text(tab["childTabs"]))
    return "\n".join(parts)


def document_page(document: JSONObject, data: JSONObject) -> JSONObject:
    offset = data.get("offset", 0)
    view = data.get("view", "text")
    if type(offset) is not int or offset < 0 or view not in ("text", "structure"):
        raise ValueError("Use a nonnegative offset and choose text or structure.")
    revision = data.get("revision_id")
    if revision is not None and revision != document.get("revisionId"):
        raise ValueError("Document changed. Read again from offset 0.")
    tabs = document.get("tabs")
    if not isinstance(tabs, list):
        raise ValueError("Google Docs returned no tab content.")
    content = (_tabs_text(cast(list[dict[str, Any]], tabs)) if view == "text" else
               json.dumps(tabs, ensure_ascii=False, separators=(",", ":"), sort_keys=True))
    result: JSONObject = {"title": document["title"], "content": content[offset:offset + 8000]}
    if "revisionId" in document:
        result["revisionId"] = document["revisionId"]
    if offset + 8000 < len(content):
        result["nextOffset"] = offset + 8000
    return result
