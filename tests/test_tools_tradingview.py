import json
import unittest
from contextlib import contextmanager
from io import BytesIO
from urllib.parse import parse_qs, urlsplit
from unittest.mock import patch

from host.tools import tradingview
from host.tools.shared import mcp_http
from host.tools.shared.web import WebRequestError
from host.tools.tradingview import oauth
from host.tools.results import ActionExecuted, ActionFailed, ActionPendingApproval, ApprovalExecuted
from tests.smoke.smoke_aws import SMOKE_TOOL_CALLS
from test_tools import FakeHostAPI


class TradingViewTests(unittest.TestCase):
    def setUp(self):
        self.api = FakeHostAPI()
        self.tool = tradingview.BUNDLED_TOOL
        self.redirect = "https://kern.example/oauth/callback"
        self.token = {"token_type": "Bearer", "expires_in": 3600, "access_token": "access-secret",
                      "refresh_token": "refresh-secret"}

    def connect(self):
        with patch.object(oauth, "_post", side_effect=[{"client_id": "test-client"}, self.token]) as post:
            start = self.tool.credentials.start_connect({"redirect_uri": self.redirect}, self.api)
            query = parse_qs(urlsplit(start["authorization_url"]).query)
            self.assertEqual(query["code_challenge_method"], ["S256"])
            self.assertEqual(query["scope"], ["mcp:read mcp:tools"])
            self.assertEqual(query["resource"], [oauth.ENDPOINT])
            callback = {"state": start["state"], "code": "issued-code", "redirect_uri": self.redirect}
            self.tool.credentials.complete_connect(callback, self.api)
            self.assertEqual(post.call_args_list[0].args, ("/register",))
            self.assertIn("code_verifier", post.call_args.kwargs["form"])
            with self.assertRaises(ValueError):
                self.tool.credentials.complete_connect(callback, self.api)

    def test_all_actions_use_the_intended_approval_boundary_and_wire_name(self):
        self.connect()
        writes = {"get_active_watchlist", "create_watchlist", "delete_watchlist", "update_watchlist",
                  "add_to_watchlist", "remove_from_watchlist", "create_alert", "update_alert",
                  "delete_alert", "stop_alerts", "restart_alerts", "create_pine_script", "update_pine_script"}
        samples = SMOKE_TOOL_CALLS["tradingview"]
        self.assertEqual({name for name, _ in samples}, set(tradingview.BY_ID))
        self.assertEqual(len(samples), 38)
        for name, args in samples:
            with self.subTest(action=name), patch.object(tradingview, "_call", return_value="done") as call:
                outcome = self.tool.execute(name, args, self.api)
                if name in writes:
                    self.assertIsInstance(outcome, ActionPendingApproval, outcome)
                    call.assert_not_called()
                    saved = self.api.approvals.approve(outcome.approval_id)
                    self.assertEqual(saved.payload["parameters"], args)
                    self.assertIsInstance(self.tool.execute_approved(saved, self.api), ApprovalExecuted)
                else:
                    self.assertIsInstance(outcome, ActionExecuted, outcome)
                self.assertEqual(call.call_count, 1)
                self.assertEqual(call.call_args.args[:2], (name, args))

    def test_refresh_rotation_disconnect_and_replaced_grant(self):
        self.connect()
        record = self.tool.execute("get_active_watchlist", {}, self.api)
        approved = self.api.approvals.approve(record.approval_id)
        old = self.api.credentials.load()
        old["secret"]["expires_at"] = 0
        self.api.credentials.save(old)
        with patch.object(oauth, "_post", return_value={**self.token, "refresh_token": "rotated"}) as exchange:
            refreshed = self.tool.credentials.connected(self.api)
            self.assertEqual(refreshed["account"]["id"], old["account"]["id"])
            self.assertEqual(exchange.call_args.kwargs["form"]["grant_type"], "refresh_token")
        with patch.object(oauth, "request_bytes") as revoke:
            self.tool.credentials.disconnect(self.api)
            self.assertIn(b"token=rotated", revoke.call_args.kwargs["data"])
        self.connect()
        with patch.object(tradingview, "_call") as call:
            self.assertIsInstance(self.tool.execute_approved(approved, self.api), ActionFailed)
            call.assert_not_called()

    def test_invalid_inputs_and_entitlement_overrides_stop_before_network(self):
        for action, args in [
            ("get_pine_script_info", {"code": "x", "script_id": "STD;EMA"}),
            ("get_news_story", {"id": "example", "user_prostatus": "pro"}),
            ("get_alerts", {"alert_ids": [True]}),
            ("validate_pine_script", {"code": "AKIAIOSFODNN7EXAMPLE"}),
            ("run_screener", {"filters": '{"rsi":[0,5],"rsi":[0,2]}'}),
            ("update_watchlist", {"watchlist_id": "42"}),
            ("create_alert", {"symbol": "NASDAQ:AAPL", "webhook": "https://example.com/"}),
        ]:
            with self.subTest(action=action), patch.object(self.tool.credentials, "connected") as connect:
                self.assertIsInstance(self.tool.execute(action, args, self.api), ActionFailed)
                connect.assert_not_called()

    def test_public_client_rejects_invalid_callback_and_mismatched_state(self):
        with patch.object(oauth, "_post", return_value={"client_id": "client"}) as post:
            with self.assertRaises(ValueError):
                self.tool.credentials.start_connect({"redirect_uri": "http://example.com/oauth/callback"}, self.api)
            post.assert_not_called()
            self.tool.credentials.start_connect({"redirect_uri": self.redirect}, self.api)
            with self.assertRaises(ValueError):
                self.tool.credentials.complete_connect({"state": "wrong", "code": "code", "redirect_uri": self.redirect}, self.api)
            self.assertEqual(post.call_count, 1)
            self.assertIsNone(self.api.credentials.load())

    def test_full_mcp_exchange_and_quota_failure(self):
        self.connect()
        messages = []

        @contextmanager
        def respond(method, url, *, headers, data, **kwargs):
            self.assertEqual((method, url), ("POST", oauth.ENDPOINT))
            self.assertEqual(headers["Authorization"], "Bearer access-secret")
            request = json.loads(data)
            messages.append(request["method"])
            if request["method"] == "notifications/initialized":
                yield BytesIO(), {}
                return
            if request["method"] == "initialize":
                result = {"protocolVersion": mcp_http.PROTOCOL}
            else:
                self.assertEqual(request["params"], {"name": "list_watchlists", "arguments": {}})
                result = {"content": [{"type": "text", "text": "watchlists: [] access-secret"}]}
            response = {"jsonrpc": "2.0", "id": request["id"], "result": result}
            yield BytesIO(json.dumps(response).encode()), {"content-type": "application/json"}

        with patch.object(mcp_http, "open_response_stream", side_effect=respond):
            outcome = self.tool.execute("list_watchlists", {}, self.api)
            self.assertEqual(outcome.result, {"result": "watchlists: [] [redacted]"})
            self.assertEqual(messages, ["initialize", "notifications/initialized", "tools/call"])
        with patch.object(mcp_http, "open_response_stream", side_effect=WebRequestError("private", status=429)):
            failure = self.tool.execute("list_watchlists", {}, self.api)
            self.assertIn("limit", failure.error)
            self.assertTrue(self.tool.credentials.connection_status(self.api)["connected"])
