import json
import unittest
from contextlib import ExitStack
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from host.tools import google_docs as docs
from host.tools.results import ActionExecuted, ActionFailed, ActionPendingApproval, ApprovalExecuted
from host.runtime.tools.schema import validate_against_schema
from test_tools import assert_matches_output_schema, connected_google_api, google_userinfo


class GoogleDocsTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.api = connected_google_api("google_docs", frozenset(docs.SCOPES))
        self.request = stack.enter_context(patch.object(docs, "google_json_request"))
        self.identity = stack.enter_context(patch("host.tools.shared.google.get_google_userinfo", return_value=google_userinfo()))

    def run_action(self, action, **params):
        return docs.BUNDLED_TOOL.execute(action, params, self.api)

    def test_search_escapes_drive_syntax_and_preserves_cursor(self):
        self.request.return_value = {"files": [{"id": "abc", "name": "Budget"}], "nextPageToken": "next"}
        result = self.run_action("search_documents", query="Sam's", page_token="abc123")
        self.assertIsInstance(result, ActionExecuted)
        assert_matches_output_schema(self, docs.MANIFEST, "search_documents", result)
        params = parse_qs(urlsplit(self.request.call_args.args[1]).query)
        self.assertIn("name contains 'Sam\\'s'", params["q"][0])
        self.assertEqual(params["pageToken"], ["abc123"])

    def test_document_pages_preserve_formatting_and_unicode(self):
        tabs = [{"documentTab": {"body": {"content": [{"table": {"sample": "📓" * 8100}}]}}}]
        self.request.return_value = {"title": "Notes", "revisionId": "r1", "tabs": tabs}
        page = self.run_action("read_document", view="structure", document_id="https://docs.google.com/document/d/test-doc/edit")
        self.assertIsInstance(page, ActionExecuted)
        assert_matches_output_schema(self, docs.MANIFEST, "read_document", page)
        page2 = self.run_action("read_document", document_id="test-doc", revision_id="r1", view="structure", offset=page.result["nextOffset"])
        self.assertEqual(json.loads(page.result["content"] + page2.result["content"]), tabs)
        self.assertIsInstance(self.run_action("read_document", document_id="test-doc", revision_id="r0"), ActionFailed)

    def test_approved_batch_binds_account_document_revision_and_order(self):
        edits = [
            {"insertText": {"location": {"index": 1}, "text": "Report"}},
            {"updateTextStyle": {"range": {"startIndex": 1, "endIndex": 7}, "fields": "bold", "textStyle": {"bold": True}}},
            {"insertTable": {"rows": 3, "columns": 2, "endOfSegmentLocation": {}}},
            {"updateTableColumnProperties": {
                "tableStartLocation": {"index": 9}, "columnIndices": [0, 1],
                "tableColumnProperties": {"widthType": "FIXED_WIDTH", "width": {"magnitude": 72, "unit": "PT"}},
                "fields": "widthType,width",
            }},
        ]
        params = {"document_id": "test-doc", "revision_id": "r1", "requests": edits}
        self.assertEqual(validate_against_schema(params, docs.MANIFEST.action("edit_document").input_schema), "")
        self.request.return_value = {"title": "Notes", "revisionId": "r1"}
        proposal = self.run_action("edit_document", **params)
        self.assertIsInstance(proposal, ActionPendingApproval)
        self.assertEqual([c.args[0] for c in self.request.call_args_list], ["GET"])
        record = self.api.approvals.approve(proposal.approval_id)
        self.identity.return_value = google_userinfo(sub="wrong-account")
        self.assertIsInstance(docs.BUNDLED_TOOL.execute_approved(record, self.api), ActionFailed)
        self.assertEqual(self.request.call_count, 1)
        self.api = connected_google_api("google_docs", frozenset(docs.SCOPES))
        self.identity.return_value = google_userinfo()
        self.assertIsInstance(docs.BUNDLED_TOOL.execute_approved(record, self.api), ApprovalExecuted)
        self.assertEqual(self.request.call_args.args[:2], ("POST", docs.DOCS + "test-doc:batchUpdate"))
        self.assertEqual(self.request.call_args.kwargs["body"], {"requests": edits, "writeControl": {"requiredRevisionId": "r1"}})

    def test_stale_proposal_and_invalid_document_fail_before_write(self):
        self.request.return_value = {"title": "Notes", "revisionId": "r2"}
        edits = [{"insertText": {"text": "hello", "location": {"index": 1}}}]
        result = self.run_action("edit_document", document_id="test-doc", revision_id="r1", requests=edits)
        self.assertIsInstance(result, ActionFailed)
        self.assertIsInstance(self.run_action("read_document", document_id="../other"), ActionFailed)
        self.assertEqual([c.args[0] for c in self.request.call_args_list], ["GET"])

    def test_create_with_initial_batch_and_partial_failure(self):
        edits = [{"insertText": {"endOfSegmentLocation": {}, "text": "Report"}}]
        proposal = self.run_action("create_document", title="Quarterly", requests=edits)
        self.request.assert_not_called()
        record = self.api.approvals.approve(proposal.approval_id)
        new_doc = {"documentId": "created-id", "revisionId": "new-revision"}
        self.request.side_effect = [new_doc, RuntimeError("provider timeout")]
        result = docs.BUNDLED_TOOL.execute_approved(record, self.api)
        self.assertIsInstance(result, ActionFailed)
        self.assertIn("/created-id/edit", result.error)
        first, second = self.request.call_args_list
        self.assertEqual(first.kwargs["body"], {"title": "Quarterly"})
        self.assertEqual(second.kwargs["body"], {"requests": edits, "writeControl": {"requiredRevisionId": "new-revision"}})

    def test_readable_nested_tab_and_table_indices(self):
        paragraph = {"startIndex": 8, "paragraph": {"elements": [{"textRun": {"content": "Revenue\n"}}]}}
        tabs = [{"tabProperties": {"title": "Report", "tabId": "tab-1"}, "childTabs": [
            {"tabProperties": {"title": "Results", "tabId": "tab-2"}, "documentTab": {"body": {"content": [
                {"table": {"tableRows": [{"tableCells": [{"content": [paragraph]}]}]}}]}}}]}]
        self.request.return_value = {"title": "Document", "tabs": tabs}
        result = self.run_action("read_document", document_id="sample")
        self.assertIn("Results [tab-2]", result.result["content"])
        self.assertIn("[8", result.result["content"])
        self.assertIn("Revenue", result.result["content"])

    def test_search_full_text_uses_relevance_order(self):
        self.request.return_value = {"files": []}
        self.run_action("search_documents", query="budget", search_in="full_text")
        params = parse_qs(urlsplit(self.request.call_args.args[1]).query)
        self.assertIn("fullText contains 'budget'", params["q"][0])
        self.assertNotIn("orderBy", params)
