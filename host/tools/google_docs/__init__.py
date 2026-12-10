"""Drive discovery and revision-bound Google Docs editing."""

from __future__ import annotations

import re
from typing import cast
from urllib.parse import urlencode

from host.param_guard import PARAM_GUARD_PROTECTION, PARAM_GUARD_TECHNICAL_DETAIL
from host.tools import (
    ActionExecuted, ActionFailed, ActionPendingApproval, ActionSpec, ApprovalExecuted,
    ApprovalRecord, ConfigRequirement, DataSummary, DataSummaryCard, DataSummaryLink,
    HostAPI, JSONObject, SetupStep, ToolManifest,
)
from host.tools.json_types import JSONValue
from host.tools.manifest import guarded_input, protect_inputs, validated_input
from host.tools.results import ActionResult, ApprovalResult
from host.tools.shared import outputs
from host.tools.shared.google import (
    GoogleCredentialStore, IntegrationReconnectRequired, google_json_request, google_oauth_setup_steps,
)
from host.tools.shared.inputs import schema
from host.tools.shared.web import UnmappedProviderError

from .edits import OPERATIONS
from .read import document_page

SCOPES = ("https://www.googleapis.com/auth/drive.metadata.readonly", "https://www.googleapis.com/auth/documents")
CREDENTIALS = GoogleCredentialStore(tool_id="google_docs", scopes=("openid", "email", *SCOPES),
                                   required_scopes=frozenset(SCOPES), reconnect_message="Reconnect Google Drive & Docs in Integrations.")
DOCS = "https://docs.googleapis.com/v1/documents/"
DRIVE = "https://www.googleapis.com/drive/v3/files"
DOC_ID = outputs.text("Drive file ID or https://docs.google.com/document/d/ID/edit URL.")
REVISION = outputs.text("Exact revisionId returned by read_document.")
ID_GUARD = guarded_input(allow_identifiers=True, allow_machine_tokens=True)
FILE = outputs.obj({key: outputs.text(label) for key, label in (
    ("id", "Document ID."), ("name", "Document title."), ("modifiedTime", "Last modification time."),
    ("webViewLink", "Open in Google Docs."),
)})
BATCH: JSONObject = {
    "type": "array", "minItems": 1, "maxItems": 50,
    "description": "Google Docs v1 batchUpdate requests in execution order. Each object has one operation: " + ", ".join(OPERATIONS),
    "items": {"oneOf": [schema({op: body}, [op]) for op, body in OPERATIONS.items()]},
}

MANIFEST = ToolManifest(
    tool_id="google_docs", display_name="Google Drive & Docs", connection="oauth",
    description="Find Google Docs in Drive, read their content and formatting, create documents, and approve edits to text, lists and tables.",
    actions=protect_inputs((
        ActionSpec("search_documents", "List recently modified Google Docs or search titles and document text.",
                   "Sends the guarded search term, search field and optional page token directly to Google Drive.",
                   schema({"query": outputs.text("Optional Drive search term, up to 256 characters."),
                           "search_in": {"type": "string", "enum": ["title", "full_text"], "description": "Search title prefixes (default) or Drive full-text terms."},
                           "page_token": outputs.text("Optional nextPageToken from a previous search.")}),
                   outputs.obj({"files": outputs.array_of(FILE, "Up to 25 Google Docs."),
                                "nextPageToken": outputs.text("Pass as page_token to continue."),
                                "incompleteSearch": outputs.boolean("Google could only search part of Drive.")})),
        ActionSpec("read_document", "Read all tabs including paragraphs, formatting and tables with Google Docs indices.",
                   "Sends the document ID to Google Docs directly. Paging happens locally.",
                   schema({"document_id": DOC_ID, "offset": outputs.integer("Character offset in this view, default 0."),
                           "view": {"type": "string", "enum": ["text", "structure"], "description": "Default text includes tab titles, paragraphs and table cells. Use structure for native JSON and edit indices."},
                           "revision_id": REVISION}, ["document_id"]),
                   outputs.obj({"title": outputs.text("Document title."), "revisionId": REVISION,
                                "content": outputs.text("Up to 8000 characters from the selected view."),
                                "nextOffset": outputs.integer("Continue at this offset with the same revision_id when available.")})),
        ActionSpec("create_document", "Create a Google Doc with optional initial content in the connected account’s My Drive.",
                   "Approval sends the title and optional initial edit batch to Google Docs. The approval result includes the document link.",
                   schema({"title": outputs.text("Document title, 1 to 256 printable characters."), "requests": BATCH}, ["title"]), approval="operator"),
        ActionSpec("edit_document", "Apply ordered Google Docs requests atomically at the revision you read.",
                   "Before approval Kern requests the document title and revision from Google. Approval sends the exact batch to the selected document.",
                   schema({"document_id": DOC_ID, "revision_id": REVISION, "requests": BATCH}, ["document_id", "revision_id", "requests"]), approval="operator"),
    ), {"search_documents": {"search_in": validated_input("Fixed Drive search field."), "query": guarded_input(allow_identifiers=True), "page_token": guarded_input(allow_machine_tokens=True)},
        "read_document": {"view": validated_input("Local view selection."), "document_id": ID_GUARD, "offset": validated_input("Nonnegative integer."),
                          "revision_id": validated_input("Local equality check against the returned revision.")}}),
    config=(ConfigRequirement("GOOGLE_OAUTH_CLIENT_ID", "Google Web application OAuth client ID."),
            ConfigRequirement("GOOGLE_OAUTH_CLIENT_SECRET", "Google Web application OAuth client secret.")),
    setup_steps=google_oauth_setup_steps(
        project_step_description="Select the Google Cloud project for your Kern OAuth client.",
        enable_api_step=SetupStep("Enable the Drive and Docs APIs", "Enable Google Drive API and Google Docs API in this project.",
                                  "https://console.cloud.google.com/apis/library", "Open API Library"),
        scopes_step=SetupStep("Declare Google permissions", "Add openid, email, drive.metadata.readonly and documents under Data Access."),
        connect_step_description="Save the OAuth credentials, enable Google Drive & Docs, and connect the account that owns or can edit your documents."),
    protections=(PARAM_GUARD_PROTECTION, "Every edit requires approval for the account, document, revision and ordered changes."),
    technical_details=(PARAM_GUARD_TECHNICAL_DETAIL,),
    data_summary=DataSummary(cards=(
        DataSummaryCard("What leaves this host", "Search terms, page tokens and document IDs reach Google on reads. Approved creation sends the title and any initial content. Approved changes include the complete edit batch."),
        DataSummaryCard("Where it can go", "Google Drive and Docs receive requests for the connected account. People with access to an edited document can see the changes."),
        DataSummaryCard("What Google can do with it", "Google processes the requests under its privacy policy.", links=(DataSummaryLink("Google Privacy Policy", "https://policies.google.com/privacy"),)),
        DataSummaryCard("How long Google retains it", "Edits become part of the document and may remain in version history.", links=(DataSummaryLink("Google retention policy", "https://policies.google.com/technologies/retention"),)),
    )),
    agent_notes="Read with view=structure to locate tab, segment, table and text indices. Concatenate successive slices using the same view and revision. For edits use native Docs request bodies. Supply tabId in locations and ranges and tabsCriteria for replaceAllText to target a tab. Indices count UTF-16 code units. For independent indexed edits, work back to front to preserve earlier positions. Append with insertText.endOfSegmentLocation. Read again after structural edits to locate new table cells.",
)


def _title(value: object) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > 256 or not value.isprintable():
        raise ValueError("Use a nonblank document title of up to 256 printable characters.")
    return value


def _document_id(value: object, api: HostAPI) -> str:
    if isinstance(value, str):
        match = re.fullmatch(r"(?:https://docs\.google\.com/document/(?:u/\d+/)?d/)?([\w-]{1,256})(?:/(?:edit|view|preview|copy)(?:[?#][^\s]*)?)?", value, re.ASCII)
        if match:
            return api.outbound.guard_request_parameter_string(match[1], allow_identifiers=True, allow_machine_tokens=True)
    raise ValueError("Supply a Google document ID or edit link.")


def _get(url: str, token: str, **params: str) -> JSONObject:
    return google_json_request("GET", url + "?" + urlencode(params), token,
                               failure_message="Google document request failed.", invalid_response_message="Invalid response from Google.")


def _search(data: JSONObject, api: HostAPI, token: str) -> JSONObject:
    filters = "trashed = false and mimeType = 'application/vnd.google-apps.document'"
    query = data.get("query", "")
    if not isinstance(query, str) or len(query) > 256:
        raise ValueError("query must be a title prefix of up to 256 characters.")
    if query:
        term = api.outbound.guard_request_parameter_string(query, allow_identifiers=True)
        field = "fullText" if data.get("search_in") == "full_text" else "name"
        filters += f" and {field} contains '" + term.replace("\\", "\\\\").replace("'", "\\'") + "'"
    params = {"q": filters, "fields": "nextPageToken,incompleteSearch,files(id,name,modifiedTime,webViewLink)",
              "pageSize": "25", "orderBy": "modifiedTime desc", "supportsAllDrives": "true", "includeItemsFromAllDrives": "true"}
    if query and data.get("search_in") == "full_text":
        del params["orderBy"]
    if "page_token" in data:
        page = data["page_token"]
        if not isinstance(page, str) or not re.fullmatch(r"[A-Za-z0-9_=/+-]{1,4096}", page):
            raise ValueError("Supply the page token returned by Google Drive.")
        params["pageToken"] = api.outbound.guard_request_parameter_string(page, allow_machine_tokens=True)
    return _get(DRIVE, token, **params)


def _edits(value: object) -> list[JSONValue]:
    if not isinstance(value, list) or not 1 <= len(value) <= 50:
        raise ValueError("Supply between 1 and 50 edit requests.")
    for request in value:
        if not isinstance(request, dict) or len(request) != 1:
            raise ValueError("Each edit must specify one Google Docs operation.")
        operation, arguments = next(iter(request.items()))
        if operation not in OPERATIONS or not isinstance(arguments, dict):
            raise ValueError("Unsupported Google Docs edit operation or arguments.")
    return value


def _apply(doc: str, revision: str, edits: list[JSONValue], token: str) -> JSONObject:
    return google_json_request("POST", DOCS + doc + ":batchUpdate", token,
                               body={"requests": edits, "writeControl": {"requiredRevisionId": revision}},
                               failure_message="Edit failed. Read the current revision and check the requested changes.",
                               invalid_response_message="Invalid response from Google Docs.")


class GoogleDocsTool:
    manifest = MANIFEST
    credentials = CREDENTIALS

    def execute(self, action: str, tool_input: JSONObject, api: HostAPI) -> ActionResult:
        try:
            spec = MANIFEST.action(action)
            if spec is None or tool_input.keys() - cast(JSONObject, spec.input_schema["properties"]).keys():
                raise ValueError("Unknown Google Docs action or input field.")
            token = CREDENTIALS.access_token(api)
            if action == "search_documents":
                return ActionExecuted(_search(tool_input, api, token))
            if action == "create_document":
                title = _title(tool_input.get("title"))
                account = CREDENTIALS.refresh_identity(api, token)
                initial = _edits(tool_input["requests"]) if "requests" in tool_input else []
                approval = api.approvals.request(action_id=action, summary=f"Create “{title[:64]}” with {len(initial)} initial edits.",
                                                 payload={"title": title, "account": account["id"], "email": account["label"], "requests": initial})
                return ActionPendingApproval(approval.approval_id, approval.summary)
            doc = _document_id(tool_input.get("document_id"), api)
            revision = tool_input.get("revision_id")
            if action == "read_document":
                document = _get(DOCS + doc, token, includeTabsContent="true", fields="title,revisionId,tabs")
                return ActionExecuted(document_page(document, tool_input))
            edits = _edits(tool_input.get("requests"))
            metadata = _get(DOCS + doc, token, fields="title,revisionId")
            if not isinstance(revision, str) or not revision or revision != metadata.get("revisionId"):
                raise ValueError("Document revision unavailable or changed. Read again before proposing edits.")
            account = CREDENTIALS.refresh_identity(api, token)
            payload: JSONObject = {"account": account["id"], "email": account["label"], "document_id": doc,
                                   "title": metadata["title"], "revision_id": revision, "requests": edits}
            operations = ", ".join(dict.fromkeys(next(iter(edit)) for edit in edits if isinstance(edit, dict)))
            summary = f"Edit {str(metadata['title'])[:64]} ({len(edits)} requests): {operations[:160]}."
            approval = api.approvals.request(action_id=action, summary=summary, payload=payload)
            return ActionPendingApproval(approval.approval_id, approval.summary)
        except IntegrationReconnectRequired as exc:
            return ActionFailed(str(exc), reconnect_required=True)
        except UnmappedProviderError:
            raise
        except (RuntimeError, ValueError) as exc:
            return ActionFailed(str(exc))

    def execute_approved(self, approval: ApprovalRecord, api: HostAPI) -> ApprovalResult:
        try:
            data = approval.payload
            token = CREDENTIALS.access_token(api)
            account = CREDENTIALS.refresh_identity(api, token)
            if account["id"] != data.get("account"):
                raise ValueError("Google Docs approval no longer matches the account or operation.")
            if approval.action_id == "create_document":
                edits = _edits(data["requests"]) if data.get("requests") else []
                created = google_json_request("POST", DOCS.rstrip("/"), token, body={"title": _title(data.get("title"))},
                                              failure_message="Google Docs creation failed.", invalid_response_message="Invalid response from Google Docs.")
                document_id = created.get("documentId")
                if not isinstance(document_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]+", document_id):
                    return ApprovalExecuted("Google accepted the create request. Find the new document by its approved title.")
                link = f"https://docs.google.com/document/d/{document_id}/edit"
                if edits:
                    try:
                        revision = created.get("revisionId")
                        if not isinstance(revision, str) or not revision:
                            return ApprovalExecuted(f"Created {link}. Initial edits were skipped because Google omitted the new revision.")
                        _apply(document_id, revision, edits, token)
                    except RuntimeError:
                        return ActionFailed(f"Created {link}. Google did not confirm the initial edits. Read this document before retrying.")
                return ApprovalExecuted(f"Created Google Doc {link}")
            if approval.action_id != "edit_document":
                raise ValueError("Unsupported Google Docs approval.")
            doc = _document_id(data.get("document_id"), api)
            revision = data.get("revision_id")
            if not isinstance(revision, str) or not revision:
                raise ValueError("Missing approved document revision.")
            response = _apply(doc, revision, _edits(data.get("requests")), token)
            replies = response.get("replies")
            counts = []
            for reply in replies if isinstance(replies, list) else []:
                replacement = reply.get("replaceAllText") if isinstance(reply, dict) else None
                if isinstance(replacement, dict):
                    counts.append(str(replacement.get("occurrencesChanged", 0)))
            if counts:
                return ApprovalExecuted("Applied edits. Replacements per find-and-replace request: " + ", ".join(counts) + ".")
            return ApprovalExecuted("Applied the approved changes to the Google document.")
        except IntegrationReconnectRequired as exc:
            return ActionFailed(str(exc), reconnect_required=True)
        except UnmappedProviderError:
            raise
        except (RuntimeError, ValueError) as exc:
            return ActionFailed(str(exc))


BUNDLED_TOOL = GoogleDocsTool()
