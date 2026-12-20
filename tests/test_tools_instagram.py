"""Unit tests for the Instagram tool package (all third-party calls mocked)."""

from __future__ import annotations

from dataclasses import replace
from contextlib import contextmanager
from urllib.parse import parse_qs, urlsplit
import unittest
from typing import Any
from unittest.mock import patch

from host.tools.json_types import JSONObject
from host.tools.results import ActionExecuted, ActionFailed, ActionPendingApproval, ApprovalExecuted
from host.tools import instagram
from host.tools.instagram import InstagramTool
from host.tools.shared.web import ProviderWarning, WebRequestError
from host.tools.tool import OAuthCompleteConnectResult

from test_tools import FakeHostAPI, assert_matches_output_schema, FRESH_EXPIRES_AT

ME_RESPONSE: JSONObject = {
    "user_id": "17841400000000000",
    "username": "clawcreates",
    "account_type": "BUSINESS",
    "followers_count": 1234,
    "media_count": 56,
}


def connected_api(*, expires_at: int = FRESH_EXPIRES_AT, obtained_at: int = FRESH_EXPIRES_AT - 10_000_000) -> FakeHostAPI:
    api = FakeHostAPI()
    api.config["INSTAGRAM_APP_ID"] = "ig-app"
    api.config["INSTAGRAM_APP_SECRET"] = "ig-secret"
    api.credentials.save(
        {
            "account": {"id": "17841400000000000", "label": "@clawcreates", "scopes": list(instagram.IG_OAUTH_SCOPES)},
            "secret": {"access_token": "ig-access", "expires_at": expires_at, "obtained_at": obtained_at},
            "metadata": {"created_at": 1, "updated_at": 1},
        }
    )
    return api


class InstagramReadTests(unittest.TestCase):
    def test_manifest_shape(self) -> None:
        tool = InstagramTool()
        self.assertEqual(tool.manifest.connection, "oauth")
        self.assertEqual(
            [spec.id for spec in tool.manifest.actions],
            ["get_profile", "get_recent_media", "get_reel_insights", "get_audience_insights", "get_publishing_limit", "get_comments", "get_comment_replies", "reply_to_comment", "get_conversations", "get_messages", "reply_to_conversation", "post_image", "post_carousel", "post_reel"],
        )

    def test_get_profile_maps_fields(self) -> None:
        def fake_json_request(method: str, url: str, **kwargs: Any) -> JSONObject:
            self.assertIn("/me?", url)
            self.assertIn("access_token=ig-access", url)
            return dict(ME_RESPONSE)

        with patch.object(instagram, "json_request", fake_json_request):
            result = InstagramTool().execute("get_profile", {}, connected_api())
        assert isinstance(result, ActionExecuted)
        self.assertEqual(result.result["username"], "clawcreates")
        self.assertEqual(result.result["followers_count"], 1234)

    def test_every_direct_result_matches_its_declared_output_schema(self) -> None:
        cases: tuple[tuple[str, JSONObject, JSONObject], ...] = (
            ("get_profile", {}, dict(ME_RESPONSE)),
            (
                "get_recent_media",
                {},
                {"data": [{"id": "1", "media_type": "VIDEO", "media_product_type": "REELS",
                           "caption": "hello", "permalink": "https://instagram.com/p/x",
                           "timestamp": "2026-07-01T00:00:00+0000", "like_count": 10, "comments_count": 2}]},
            ),
            # A provider that reports no counts must still satisfy the schema:
            # the manifest declares those fields nullable, not absent.
            ("get_recent_media", {}, {"data": [{"id": "2"}]}),
        )
        limit_cases: tuple[tuple[str, JSONObject, list[JSONObject]], ...] = (
            # get_publishing_limit resolves the account first, so it makes two
            # provider calls.
            ("get_publishing_limit", {}, [dict(ME_RESPONSE), {"data": [{"quota_usage": 4, "config": {"quota_total": 100}}]}]),
            ("get_publishing_limit", {}, [dict(ME_RESPONSE), {"data": []}]),
        )
        for action, tool_input, responses in limit_cases:
            with self.subTest(action=action), patch.object(
                instagram, "json_request", side_effect=responses
            ):
                result = InstagramTool().execute(action, tool_input, connected_api())
            assert_matches_output_schema(self, instagram.MANIFEST, action, result)
        for action, tool_input, provider_response in cases:
            with self.subTest(action=action), patch.object(
                instagram, "json_request", return_value=provider_response
            ):
                result = InstagramTool().execute(action, tool_input, connected_api())
            assert_matches_output_schema(self, instagram.MANIFEST, action, result)

    def test_provider_account_id_must_be_numeric_before_path_use(self) -> None:
        with patch.object(instagram, "json_request", return_value={"user_id": "../media", "username": "bad"}):
            result = InstagramTool().execute("get_publishing_limit", {}, connected_api())
        assert isinstance(result, ActionFailed)
        self.assertIn("stable account id", result.error)

    def test_get_recent_media_maps_engagement(self) -> None:
        def fake_json_request(method: str, url: str, **kwargs: Any) -> JSONObject:
            self.assertIn("/me/media?", url)
            self.assertIn("limit=5", url)
            return {"data": [{"id": "1", "media_type": "VIDEO", "media_product_type": "REELS",
                              "caption": "hello", "permalink": "https://instagram.com/p/x",
                              "timestamp": "2026-07-01T00:00:00+0000", "like_count": 10, "comments_count": 2}]}

        with patch.object(instagram, "json_request", fake_json_request):
            result = InstagramTool().execute("get_recent_media", {"limit": "5"}, connected_api())
        assert isinstance(result, ActionExecuted)
        media = result.result["media"]
        assert isinstance(media, list)
        item = media[0]
        assert isinstance(item, dict)
        self.assertEqual(item["like_count"], 10)
        self.assertEqual(item["product_type"], "REELS")

    def test_get_recent_media_enforces_limit_on_provider_response(self) -> None:
        provider_items = [{"id": str(index)} for index in range(10)]
        with patch.object(instagram, "json_request", return_value={"data": provider_items}):
            result = InstagramTool().execute("get_recent_media", {"limit": "2"}, connected_api())
        assert isinstance(result, ActionExecuted)
        self.assertEqual(len(result.result["media"]), 2)

    def test_recent_media_cursor_reads_older_posts(self) -> None:
        def fake_json_request(method: str, url: str, **kwargs: Any) -> JSONObject:
            if "after=" in url:
                self.assertIn("after=older%3D", url)
                return {"data": [{"id": "2"}]}
            return {"data": [{"id": "1"}], "paging": {"next": "https://graph.instagram.com/next",
                                                         "cursors": {"after": "older="}}}

        with patch.object(instagram, "json_request", fake_json_request):
            first = InstagramTool().execute("get_recent_media", {}, connected_api())
            assert isinstance(first, ActionExecuted)
            self.assertEqual(first.result["next_cursor"], "older=")
            second = InstagramTool().execute("get_recent_media", {"after": "older="}, connected_api())
        assert isinstance(second, ActionExecuted)
        self.assertEqual(second.result["media"][0]["id"], "2")
        self.assertIsNone(second.result["next_cursor"])

    def test_get_reel_insights_maps_lifetime_metrics_and_missing_values(self) -> None:
        def fake_json_request(method: str, url: str, **kwargs: Any) -> JSONObject:
            if "/123/insights?" in url:
                self.assertIn("views%2Creach%2Clikes", url)
                return {"data": [
                    {"name": "views", "total_value": {"value": 45}},
                    {"name": "reach", "values": [{"value": 32}]},
                    {"name": "shares", "total_value": {"value": 0}},
                ]}
            self.assertIn("/123?fields=id%2Cmedia_product_type", url)
            return {"id": "123", "media_product_type": "REELS"}

        with patch.object(instagram, "json_request", fake_json_request):
            result = InstagramTool().execute("get_reel_insights", {"media_id": "123"}, connected_api())
        assert_matches_output_schema(self, instagram.MANIFEST, "get_reel_insights", result)
        assert isinstance(result, ActionExecuted)
        self.assertEqual(result.result["metrics"]["views"], 45)
        self.assertEqual(result.result["metrics"]["reach"], 32)
        self.assertEqual(result.result["metrics"]["shares"], 0)
        self.assertIsNone(result.result["metrics"]["saved"])

    def test_get_reel_insights_rejects_non_reel_before_insights_call(self) -> None:
        with patch.object(instagram, "json_request", return_value={"id": "123", "media_product_type": "FEED"}) as request:
            result = InstagramTool().execute("get_reel_insights", {"media_id": "123"}, connected_api())
        self.assertIsInstance(result, ActionFailed)
        request.assert_called_once()

    def test_existing_connection_can_publish_without_new_insights_scope(self) -> None:
        api = connected_api()
        assert api.credentials.record is not None
        api.credentials.record["account"]["scopes"] = list(instagram.REQUIRED_IG_SCOPES)
        with patch.object(instagram, "json_request", return_value={"data": []}) as request:
            result = InstagramTool().execute("get_reel_insights", {"media_id": "123"}, api)
        assert isinstance(result, ActionFailed)
        self.assertIn("Reconnect", result.error)
        request.assert_not_called()
        self.assertIsNotNone(api.credentials.load())
        with patch.object(instagram, "json_request", return_value={"data": []}):
            recent = InstagramTool().execute("get_recent_media", {}, api)
        self.assertIsInstance(recent, ActionExecuted)
        asset_id = api.assets.add(filename="post.jpg", media_type="image/jpeg", data=b"image")
        with patch.object(instagram, "json_request", return_value=dict(ME_RESPONSE)):
            pending = InstagramTool().execute("post_image", {"image_asset_id": asset_id}, api)
        self.assertIsInstance(pending, ActionPendingApproval)

    def test_reel_insights_rejects_invalid_media_ids(self) -> None:
        for media_id in ("../me", "1" * 31, ""):
            with self.subTest(media_id=media_id), patch.object(instagram, "json_request") as request:
                result = InstagramTool().execute("get_reel_insights", {"media_id": media_id}, connected_api())
            self.assertIsInstance(result, ActionFailed)
            request.assert_not_called()

    def test_read_limit_is_rejected_instead_of_silently_clamped(self) -> None:
        for value in ("0", "26", "9" * 100, "²"):
            with self.subTest(value=value):
                result = InstagramTool().execute("get_recent_media", {"limit": value}, connected_api())
                self.assertIsInstance(result, ActionFailed)

    def test_missing_scope_requires_reconnect(self) -> None:
        api = connected_api()
        assert api.credentials.record is not None
        api.credentials.record["account"]["scopes"] = ["instagram_business_basic"]
        result = InstagramTool().execute("get_profile", {}, api)
        assert isinstance(result, ActionFailed)
        self.assertTrue(result.reconnect_required)
        self.assertIsNone(api.credentials.load())

    def test_expired_token_requires_reconnect(self) -> None:
        result = InstagramTool().execute("get_profile", {}, connected_api(expires_at=1))
        assert isinstance(result, ActionFailed)
        self.assertTrue(result.reconnect_required)

    def test_near_expiry_token_refreshes_in_place(self) -> None:
        current = instagram.now()
        api = connected_api(expires_at=current + 3 * 24 * 3600, obtained_at=current - 30 * 24 * 3600)

        def fake_json_request(method: str, url: str, **kwargs: Any) -> JSONObject:
            if "refresh_access_token" in url:
                return {"access_token": "ig-access-2", "expires_in": 5_184_000}
            if "/me?" in url:
                return dict(ME_RESPONSE)
            raise AssertionError(f"unexpected call: {url}")

        with patch.object(instagram, "json_request", fake_json_request):
            result = InstagramTool().execute("get_profile", {}, api)
        self.assertIsInstance(result, ActionExecuted)
        stored = api.credentials.load()
        assert stored is not None
        self.assertEqual(stored["secret"]["access_token"], "ig-access-2")

    def test_meta_error_code_190_maps_to_reconnect(self) -> None:
        def fake_json_request(method: str, url: str, **kwargs: Any) -> JSONObject:
            raise WebRequestError("failed", status=400, body=b'{"error": {"code": 190, "message": "x"}}')

        with patch.object(instagram, "json_request", fake_json_request):
            result = InstagramTool().execute("get_profile", {}, connected_api())
        assert isinstance(result, ActionFailed)
        self.assertTrue(result.reconnect_required)


class InstagramAudienceTests(unittest.TestCase):
    action = "get_audience_insights"
    query: JSONObject = {"metric": "follower_demographics", "breakdown": "country", "timeframe": "last_30_days"}

    def read(self, response: JSONObject) -> JSONObject:
        with patch.object(instagram, "json_request", side_effect=[ME_RESPONSE, response]):
            result = InstagramTool().execute(self.action, self.query, connected_api())
        assert_matches_output_schema(self, instagram.MANIFEST, self.action, result)
        assert isinstance(result, ActionExecuted)
        return result.result

    def test_selected_account_and_exact_graph_parameters_for_each_audience(self) -> None:
        for metric in ("reached_audience_demographics", "engaged_audience_demographics", "follower_demographics"):
            windows = ["this_week", "this_month"]
            if metric == "follower_demographics":
                windows.extend(["prev_month", "last_14_days", "last_30_days", "last_90_days"])
            for window in windows:
                for dimension, label in (("country", "US"), ("age", "25-34"), ("city", "London"), ("gender", "F")):
                    query = {"metric": metric, "breakdown": dimension, "timeframe": window}
                    response = {"data": [{"name": metric, "period": "lifetime", "total_value": {
                        "breakdowns": [{"dimension_keys": ["timeframe", dimension], "results": [
                            {"dimension_values": [window.upper(), label], "value": 42},
                        ]}]}}], "paging": {"next": "private-url"}}
                    with self.subTest(**query), patch.object(instagram, "json_request",
                                                            side_effect=[ME_RESPONSE, response]) as request:
                        result = InstagramTool().execute(self.action, query, connected_api())
                        assert_matches_output_schema(self, instagram.MANIFEST, self.action, result)
                        assert isinstance(result, ActionExecuted)
                        profile, insights = request.call_args_list
                        self.assertIn("/me?", profile.args[1])
                        self.assertEqual(insights.args[0], "GET")
                        url = urlsplit(insights.args[1])
                        self.assertEqual((url.scheme, url.netloc, url.path),
                                         ("https", "graph.instagram.com", "/v25.0/17841400000000000/insights"))
                        params = {**query, "period": "lifetime", "metric_type": "total_value"}
                        self.assertEqual(parse_qs(url.query), {**{k: [v] for k, v in params.items()},
                                                              "access_token": ["ig-access"]})
                        self.assertEqual(result.result, {**params, "message": result.result["message"],
                                                         "account_id": ME_RESPONSE["user_id"],
                                                         "buckets": [{"label": label, "count": 42}]})

    def test_timeframe_dimension_can_follow_the_label(self) -> None:
        result = self.read({"data": [{"name": self.query["metric"], "total_value": {"breakdowns": [{
            "dimension_keys": ["country", "timeframe"],
            "results": [{"dimension_values": ["US", "LAST_30_DAYS"], "value": 23}],
        }]}}]})
        self.assertEqual(result["buckets"], [{"label": "US", "count": 23}])

    def test_missing_and_zero_counts_remain_distinct(self) -> None:
        result = self.read({"data": [{"name": self.query["metric"], "total_value": {"breakdowns": [{
            "dimension_keys": ["country"], "results": [
                {"dimension_values": ["US"], "value": 0},
                {"dimension_values": ["CA"], "value": None},
                {"dimension_values": ["GB"]},
            ]}]}}]})
        self.assertEqual(result["buckets"], [{"label": "US", "count": 0}, {"label": "CA", "count": None},
                                             {"label": "GB", "count": None}])

    def test_empty_and_withheld_data_never_invent_buckets(self) -> None:
        self.assertEqual(self.read({"data": []})["buckets"], [])
        for total in (None, {}, {"breakdowns": []}, {"breakdowns": [{"dimension_keys": ["country"], "results": []}]}):
            result = self.read({"data": [{"name": self.query["metric"], "total_value": total}]})
            self.assertEqual(result["buckets"], [])
            self.assertIn("unknown", result["message"])

    def test_invalid_inputs_and_unsupported_windows_never_reach_graph(self) -> None:
        cases = [{**self.query, key: value} for key, value in (
            ("account_id", "123"), ("media_id", "123"), ("period", "day"), ("since", "yesterday"),
            ("metric", "reach"), ("breakdown", "city,age"), ("breakdown", ["age"]), ("timeframe", None),
            ("metric", True), ("timeframe", "last_7_days"), ("breakdown", " country"),
        )]
        cases.extend({k: v for k, v in self.query.items() if k != missing} for missing in self.query)
        cases.extend({**self.query, "metric": metric, "timeframe": window}
                     for metric in ("engaged_audience_demographics", "reached_audience_demographics")
                     for window in ("prev_month", "last_7_days", "last_14_days", "last_30_days", "last_90_days"))
        with patch.object(instagram, "json_request") as request:
            for query in cases:
                with self.subTest(query=query):
                    self.assertIsInstance(InstagramTool().execute(self.action, query, connected_api()), ActionFailed)
            request.assert_not_called()

    def test_missing_scope_and_account_drift_stop_before_insights(self) -> None:
        api = connected_api()
        assert api.credentials.record is not None
        api.credentials.record["account"]["scopes"] = list(instagram.REQUIRED_IG_SCOPES)
        with patch.object(instagram, "json_request", return_value={"user_id": "999"}) as request:
            result = InstagramTool().execute(self.action, self.query, api)
            assert isinstance(result, ActionFailed)
            self.assertIn("Reconnect", result.error)
            request.assert_not_called()
            drift = InstagramTool().execute(self.action, self.query, connected_api())
            assert isinstance(drift, ActionFailed)
            self.assertTrue(drift.reconnect_required)
            request.assert_called_once()

    def test_malformed_or_mismatched_responses_fail_closed(self) -> None:
        row = {"name": self.query["metric"], "period": "lifetime"}
        cases = [{}, {"data": {}}, {"data": [row, row]}, {"data": [{"name": "reach"}]},
                 {"data": [{**row, "period": "day"}]}, {"data": [{**row, "timeframe": "this_week"}]}]
        groups = [{"dimension_keys": ["age"], "results": []}, {"dimension_keys": ["country"], "results": {}}]
        groups.extend({"dimension_keys": ["timeframe", "country"], "results": [
            {"dimension_values": values, "value": 2}
        ]} for values in (["LAST_90_DAYS", "US"], ["US"], [None, "US"]))
        groups.extend({"dimension_keys": ["country"], "results": [{"dimension_values": labels, "value": count}]}
                      for labels, count in (([], 1), (["US", "CA"], 4), (["US"], True), (["US"], -1), (["US"], "2")))
        cases.extend({"data": [{**row, "total_value": {"breakdowns": [group]}}]} for group in groups)
        for response in cases:
            with self.subTest(response=response), patch.object(instagram, "json_request", side_effect=[ME_RESPONSE, response]):
                self.assertIsInstance(InstagramTool().execute(self.action, self.query, connected_api()), ActionFailed)

    def test_provider_errors_keep_safe_codes_and_omit_provider_text(self) -> None:
        for code, message in ((3006, "too few users"), (200, "permission"), (4, "rate limit")):
            error = WebRequestError("failed", status=400, body=(
                '{"error":{"code":%d,"message":"ig-access private-url"}}' % code).encode())
            with (self.subTest(code=code), patch.object(instagram, "json_request", side_effect=[ME_RESPONSE, error]),
                  self.assertRaises(ProviderWarning) as caught):
                InstagramTool().execute(self.action, self.query, connected_api())
            self.assertIn(message, str(caught.exception))
            self.assertIn(str(code), caught.exception.response_body)
            self.assertNotIn("ig-access", caught.exception.response_body)
            self.assertNotIn("private-url", str(caught.exception))


class InstagramReelTests(unittest.TestCase):
    def test_post_reel_description_uses_workspace_language(self) -> None:
        action = next(action for action in instagram.MANIFEST.actions if action.id == "post_reel")
        self.assertIn("video from the agent workspace", action.description)
        self.assertNotIn("stage_video", action.description)
        self.assertNotIn("video_url", action.input_schema["properties"])
        self.assertEqual(action.input_schema["required"], ["video_asset_id"])

    def test_post_reel_rejects_overlong_caption(self) -> None:
        api = connected_api()
        asset_id = api.assets.add(filename="reel.mp4", media_type="video/mp4", data=b"video")
        result = InstagramTool().execute(
            "post_reel",
            {"video_asset_id": asset_id, "caption": "x" * (instagram.MAX_CAPTION_CHARS + 1)},
            api,
        )
        assert isinstance(result, ActionFailed)
        self.assertIn("at most", result.error)

    def test_reel_summary_bounds_provider_account_label(self) -> None:
        summary = instagram._reel_summary(
            {
                "caption": "caption",
                "share_to_feed": True,
                "video_asset": {"filename": "reel.mp4", "size_bytes": 5, "sha256": "a" * 64},
            },
            "@" + "界" * 1_000,
        )
        self.assertLessEqual(len(summary.encode("utf-8")), 500)

    def test_post_reel_stages_asset_metadata_then_uploads_only_after_approval(self) -> None:
        api = connected_api()
        asset_id = api.assets.add(filename="final.mov", media_type="video/quicktime", data=b"video")

        def fake_pending(method: str, url: str, **kwargs: Any) -> JSONObject:
            if "/me?" in url:
                return dict(ME_RESPONSE)
            raise AssertionError(f"no video request before approval: {url}")

        with (
            patch.object(instagram, "json_request", fake_pending),
            patch.object(api.assets, "public_asset_url", side_effect=AssertionError("no grant before approval")),
        ):
            pending = InstagramTool().execute(
                "post_reel", {"video_asset_id": asset_id, "caption": "Local"}, api
            )
        assert isinstance(pending, ActionPendingApproval)
        self.assertIn("final.mov", pending.summary)
        self.assertIn("SHA-256", pending.summary)
        record = api.approvals.approve(pending.approval_id)

        calls: list[str] = []

        def fake_execute(method: str, url: str, **kwargs: Any) -> JSONObject:
            calls.append(url)
            if "/me?" in url:
                return dict(ME_RESPONSE)
            if "/media?" in url and method == "POST":
                self.assertNotIn("upload_type=", url)
                self.assertIn("video_url=https%3A%2F%2Fkern.example%2Ftool-media%2F", url)
                return {"id": "9990002", "uri": "https://rupload.facebook.com/ig-api-upload/x"}
            if "/9990002?" in url:
                return {"status_code": "FINISHED"}
            if "/media_publish?" in url:
                return {"id": "180000001"}
            raise AssertionError(url)

        with patch.object(instagram, "json_request", fake_execute):
            result = InstagramTool().execute_approved(record, api)
        assert isinstance(result, ApprovalExecuted)
        # The agent-facing workspace file remains; this internal approval spool
        # copy is consumed after Meta accepts it.
        self.assertNotIn(asset_id, api.assets.records)

    def test_post_reel_validates_input(self) -> None:
        tool = InstagramTool()
        api = connected_api()
        asset_id = api.assets.add(filename="reel.mp4", media_type="video/mp4", data=b"video")
        for bad_input in (
            {},
            {"video_url": "http://x.example/v.mp4"},
            {"video_url": "https://x.example/v.mp4", "video_asset_id": asset_id},
            {"video_asset_id": 123},
            {"video_asset_id": asset_id, "share_to_feed": "yes"},
        ):
            self.assertIsInstance(tool.execute("post_reel", bad_input, api), ActionFailed, bad_input)

        image_asset_id = api.assets.add(
            asset_id="asset_imageabcdefghijklmnopqrstuv123456",
            filename="frame.png",
            media_type="image/png",
            data=b"image",
        )
        wrong_type = tool.execute("post_reel", {"video_asset_id": image_asset_id}, api)
        assert isinstance(wrong_type, ActionFailed)
        self.assertIn("MP4 or MOV", wrong_type.error)

    def test_changed_asset_is_rejected_before_container_or_public_grant(self) -> None:
        api = connected_api()
        asset_id = api.assets.add(data=b"original")
        with patch.object(instagram, "json_request", return_value=dict(ME_RESPONSE)):
            pending = InstagramTool().execute("post_reel", {"video_asset_id": asset_id}, api)
        record = api.approvals.approve(pending.approval_id)
        api.assets.add(asset_id=asset_id, data=b"changed")
        with (patch.object(instagram, "json_request", return_value=dict(ME_RESPONSE)) as request,
              patch.object(api.assets, "public_asset_url") as grant):
            result = InstagramTool().execute_approved(record, api)
        self.assertIsInstance(result, ActionFailed)
        self.assertIn("no longer matches", result.error)
        self.assertEqual(request.call_count, 1)  # Identity refresh only.
        grant.assert_not_called()

    def test_container_http_error_escapes_to_host_diagnostics_without_secrets(self) -> None:
        api = connected_api()
        asset_id = api.assets.add()
        with patch.object(instagram, "json_request", return_value=dict(ME_RESPONSE)):
            pending = InstagramTool().execute("post_reel", {"video_asset_id": asset_id}, api)
        record = api.approvals.approve(pending.approval_id)
        error = WebRequestError("failed", status=400, body=(
            b'{"error":{"code":100,"error_subcode":2207009,"message":"ig-access private-url"}}'))
        with (patch.object(instagram, "json_request", side_effect=[dict(ME_RESPONSE), error]),
              self.assertRaises(ProviderWarning) as caught):
            InstagramTool().execute_approved(record, api)
        self.assertEqual(caught.exception.operation, "Reel container")
        self.assertEqual(caught.exception.status, 400)
        self.assertIn("2207009", caught.exception.response_body)
        self.assertNotIn("ig-access", caught.exception.response_body)
        self.assertNotIn("private-url", str(caught.exception))

    def test_execute_approved_creates_polls_and_publishes(self) -> None:
        api = connected_api()
        asset_id = api.assets.add(filename="reel.mp4", media_type="video/mp4", data=b"video")

        def fake_pending(method: str, url: str, **kwargs: Any) -> JSONObject:
            if "/me?" in url:
                return dict(ME_RESPONSE)
            raise AssertionError(f"unexpected call: {url}")

        with patch.object(instagram, "json_request", fake_pending):
            pending = InstagramTool().execute(
                "post_reel", {"video_asset_id": asset_id, "caption": "Go"}, api
            )
        assert isinstance(pending, ActionPendingApproval)
        approved_record = api.approvals.approve(pending.approval_id)

        calls: list[str] = []

        def fake_execute(method: str, url: str, **kwargs: Any) -> JSONObject:
            calls.append(f"{method} {url}")
            if "/me?" in url:
                return dict(ME_RESPONSE)
            if "/media?" in url and method == "POST":
                self.assertIn("media_type=REELS", url)
                self.assertNotIn("upload_type=", url)
                self.assertIn("video_url=https%3A%2F%2Fkern.example%2Ftool-media%2F", url)
                return {"id": "9990001", "uri": "https://rupload.facebook.com/ig-api-upload/x"}
            if "/9990001?" in url:
                return {"status_code": "IN_PROGRESS"} if len([c for c in calls if "/9990001?" in c]) == 1 else {"status_code": "FINISHED"}
            if "/media_publish?" in url and method == "POST":
                self.assertIn("creation_id=9990001", url)
                return {"id": "180000000"}
            raise AssertionError(f"unexpected call: {url}")

        with (
            patch.object(instagram, "json_request", fake_execute),
            patch.object(instagram.time, "sleep"),
        ):
            result = InstagramTool().execute_approved(approved_record, api)
        assert isinstance(result, ApprovalExecuted)
        self.assertIn("180000000", result.message)

    def test_execute_approved_rejects_non_reel_action(self) -> None:
        api = connected_api()
        asset_id = api.assets.add(filename="reel.mp4", media_type="video/mp4", data=b"video")
        with patch.object(instagram, "json_request", return_value=dict(ME_RESPONSE)):
            pending = InstagramTool().execute("post_reel", {"video_asset_id": asset_id}, api)
        assert isinstance(pending, ActionPendingApproval)
        approved_record = replace(api.approvals.approve(pending.approval_id), action_id="get_profile")

        with patch.object(instagram, "json_request") as request:
            result = InstagramTool().execute_approved(approved_record, api)

        assert isinstance(result, ActionFailed)
        self.assertEqual(result.error, "Instagram approval action is invalid.")
        request.assert_not_called()
        self.assertIn(asset_id, api.assets.records)

    def test_execute_approved_fails_on_container_error(self) -> None:
        api = connected_api()
        asset_id = api.assets.add(filename="reel.mp4", media_type="video/mp4", data=b"video")

        def fake_pending(method: str, url: str, **kwargs: Any) -> JSONObject:
            if "/me?" in url:
                return dict(ME_RESPONSE)
            raise AssertionError(f"unexpected call: {url}")

        with patch.object(instagram, "json_request", fake_pending):
            pending = InstagramTool().execute("post_reel", {"video_asset_id": asset_id}, api)
        assert isinstance(pending, ActionPendingApproval)
        approved_record = api.approvals.approve(pending.approval_id)

        def fake_execute(method: str, url: str, **kwargs: Any) -> JSONObject:
            if "/me?" in url:
                return dict(ME_RESPONSE)
            if "/media?" in url:
                return {"id": "9990001", "uri": "https://rupload.facebook.com/ig-api-upload/x"}
            if "/9990001?" in url:
                return {"status_code": "ERROR"}
            raise AssertionError(f"unexpected call: {url}")

        with (
            patch.object(instagram, "json_request", fake_execute),
            patch.object(instagram.time, "sleep"),
        ):
            with self.assertRaisesRegex(ProviderWarning, "could not process the video"):
                InstagramTool().execute_approved(approved_record, api)
        self.assertIn(asset_id, api.assets.records)

    def test_execute_approved_fails_when_account_changed(self) -> None:
        api = connected_api()
        asset_id = api.assets.add(filename="reel.mp4", media_type="video/mp4", data=b"video")

        def fake_pending(method: str, url: str, **kwargs: Any) -> JSONObject:
            if "/me?" in url:
                return dict(ME_RESPONSE)
            raise AssertionError(f"unexpected call: {url}")

        with patch.object(instagram, "json_request", fake_pending):
            pending = InstagramTool().execute("post_reel", {"video_asset_id": asset_id}, api)
        assert isinstance(pending, ActionPendingApproval)
        approved_record = api.approvals.approve(pending.approval_id)

        def fake_other(method: str, url: str, **kwargs: Any) -> JSONObject:
            if "/me?" in url:
                return {"user_id": "999", "username": "other"}
            raise AssertionError(f"unexpected call: {url}")

        with patch.object(instagram, "json_request", fake_other):
            result = InstagramTool().execute_approved(approved_record, api)
        assert isinstance(result, ActionFailed)
        self.assertTrue(result.reconnect_required)


class InstagramImageTests(unittest.TestCase):
    def prepare(self, count=1, caption="  Exact caption\n🧠  "):
        api = connected_api()
        ids = [api.assets.add(asset_id=f"asset_image_{i}", filename=f"slide-{i}.jpg", media_type="image/jpeg", data=f"jpeg-{i}".encode()) for i in range(count)]
        action = "post_image" if count == 1 else "post_carousel"
        tool_input = {"image_asset_id": ids[0]} if count == 1 else {"image_asset_ids": ids}
        tool_input["caption"] = caption
        with (patch.object(instagram, "json_request", return_value=dict(ME_RESPONSE)) as request,
              patch.object(api.assets, "public_asset_url") as grant):
            pending = InstagramTool().execute(action, tool_input, api)
        self.assertIsInstance(pending, ActionPendingApproval)
        self.assertEqual(request.call_count, 1)  # Identity read only, no upload/create.
        grant.assert_not_called()
        return api, ids, api.approvals.approve(pending.approval_id)

    def test_single_image_binds_exact_caption_and_asset_then_publishes(self):
        api, ids, record = self.prepare()
        proposal = record.payload["proposal"]
        self.assertEqual(proposal["caption"], "  Exact caption\n🧠  ")
        self.assertEqual(proposal["image_assets"][0]["sha256"], api.assets.describe(ids[0]).sha256)
        calls = []
        def request(method, url, **kwargs):
            calls.append((method, url))
            params = parse_qs(urlsplit(url).query)
            if "/me?" in url:
                return dict(ME_RESPONSE)
            if "/media?" in url:
                self.assertIn("image_url", params)
                self.assertNotIn("media_type", params)
                self.assertNotIn("is_carousel_item", params)
                self.assertEqual(params["caption"], [proposal["caption"]])
                return {"id": "100"}
            if "/100?" in url:
                return {"status_code": "FINISHED"}
            if "/media_publish?" in url:
                self.assertEqual(params["creation_id"], ["100"])
                return {"id": "900"}
            raise AssertionError(url)
        with patch.object(instagram, "json_request", request):
            result = InstagramTool().execute_approved(record, api)
        self.assertIsInstance(result, ApprovalExecuted)
        self.assertIn("900", result.message)
        self.assertEqual(len([x for x in calls if "/media_publish?" in x[1]]), 1)
        self.assertFalse(api.assets.records)

    def test_carousel_preserves_order_waits_for_every_child_and_publishes_only_parent(self):
        api, ids, record = self.prepare(10)
        self.assertEqual([a["asset_id"] for a in record.payload["proposal"]["image_assets"]], ids)
        live = set()
        def grant(asset_id):
            live.add(asset_id)
            return "https://kern.example/tool-media/" + asset_id
        children, finished, publications = [], set(), []
        polls = {}
        def request(method, url, **kwargs):
            params = parse_qs(urlsplit(url).query)
            if "/me?" in url:
                return dict(ME_RESPONSE)
            if "/media?" in url:
                if params.get("media_type") == ["CAROUSEL"]:
                    self.assertEqual(finished, set(children))
                    self.assertEqual(params["children"], [",".join(children)])
                    self.assertEqual(params["caption"], [record.payload["proposal"]["caption"]])
                    return {"id": "200"}
                index = len(children)
                self.assertEqual(live, set(ids))
                self.assertEqual(params["image_url"], ["https://kern.example/tool-media/" + ids[index]])
                self.assertEqual(params["is_carousel_item"], ["true"])
                self.assertNotIn("caption", params)
                self.assertNotIn("media_type", params)
                children.append(str(100 + index))
                return {"id": children[-1]}
            if "/media_publish?" in url:
                self.assertEqual(live, set(ids))
                self.assertEqual(params["creation_id"], ["200"])
                publications.append(params["creation_id"])
                return {"id": "900"}
            media_id = urlsplit(url).path.rsplit("/", 1)[1]
            polls[media_id] = polls.get(media_id, 0) + 1
            if media_id == "109" and polls[media_id] == 1:
                return {"status_code": "IN_PROGRESS"}
            if media_id in children:
                finished.add(media_id)
            return {"status_code": "FINISHED"}
        with (patch.object(instagram, "json_request", request), patch.object(api.assets, "public_asset_url", grant), patch.object(instagram.time, "sleep") as sleep):
            result = InstagramTool().execute_approved(record, api)
        self.assertIsInstance(result, ApprovalExecuted)
        self.assertEqual(len(publications), 1)
        self.assertEqual(sleep.call_count, 1)
        self.assertEqual(polls["100"], 1)  # Finished children aren't polled again.
        self.assertEqual(live, set(ids))
        self.assertFalse(api.assets.records)

    def test_invalid_image_inputs_never_create_approval_or_provider_write(self):
        api = connected_api()
        jpeg = api.assets.add(filename="a.jpg", media_type="image/jpeg")
        png = api.assets.add(asset_id="png", filename="b.png", media_type="image/png")
        video = api.assets.add(asset_id="video")
        large = api.assets.add(asset_id="large", filename="large.jpg", media_type="image/jpeg")
        meta, raw = api.assets.records[large]
        api.assets.records[large] = (replace(meta, size_bytes=instagram.MAX_IMAGE_BYTES + 1), raw)
        bad = [("post_image", x) for x in ({}, {"image_asset_id": 3}, {"image_asset_id": png}, {"image_asset_id": video}, {"image_asset_id": large}, {"image_asset_id": jpeg, "image_url": "https://elsewhere/image.jpg"}, {"image_asset_id": jpeg, "caption": "x" * 2201}, {"image_asset_id": jpeg, "caption": None})]
        bad += [("post_carousel", {"image_asset_ids": value}) for value in ([], [jpeg], [jpeg, jpeg], [jpeg, png], [jpeg, 1], "abc", [jpeg] * 11)]
        with patch.object(instagram, "json_request") as request:
            for action, tool_input in bad:
                with self.subTest(tool_input=tool_input):
                    self.assertIsInstance(InstagramTool().execute(action, tool_input, api), ActionFailed)
        request.assert_not_called()
        self.assertFalse(api.approvals.records)

    def test_last_changed_or_expired_slide_fails_before_any_grant_or_container(self):
        for expired in (False, True):
            with self.subTest(expired=expired):
                api, ids, record = self.prepare(5)
                if expired:
                    api.assets.delete(ids[-1])
                else:
                    api.assets.add(asset_id=ids[-1], filename="slide-4.jpg", media_type="image/jpeg", data=b"changed")
                with (patch.object(instagram, "json_request", return_value=dict(ME_RESPONSE)) as request,
                      patch.object(api.assets, "public_asset_url") as grant):
                    result = InstagramTool().execute_approved(record, api)
                self.assertIsInstance(result, ActionFailed)
                self.assertEqual(request.call_count, 1)
                grant.assert_not_called()
                self.assertIn(ids[0], api.assets.records)

    def test_image_summary_has_bounded_utf8_size(self):
        summary = instagram._image_summary({"caption": "🧠" * 2200, "image_assets": [{"filename": "界" * 255}] * 10}, "@" + "界" * 1000)
        self.assertLessEqual(len(summary.encode()), 500)
        self.assertIn("10-image carousel", summary)

    def test_processing_failure_retains_grants_until_expiry_and_never_partially_publishes(self):
        for terminal in ("ERROR", "EXPIRED", "IN_PROGRESS"):
            with self.subTest(terminal=terminal):
                api, ids, record = self.prepare(2)
                live = set()
                def grant(asset_id):
                    live.add(asset_id)
                    return "https://kern.example/tool-media/" + asset_id
                responses = [dict(ME_RESPONSE), {"id": "100"}, {"id": "101"}]
                responses += [{"status_code": "FINISHED"}, {"status_code": terminal}]
                responses += [{"status_code": terminal}] * 7
                with (patch.object(instagram, "json_request", side_effect=responses) as request,
                      patch.object(api.assets, "public_asset_url", grant), patch.object(instagram.time, "sleep") as sleep,
                      self.assertRaises(ProviderWarning)):
                    InstagramTool().execute_approved(record, api)
                self.assertEqual(live, set(ids))
                self.assertEqual(set(api.assets.records), set(ids))
                self.assertFalse(any("media_publish" in c.args[1] for c in request.call_args_list))
                self.assertLessEqual(sleep.call_count, 7)

    def test_parent_processing_failure_never_publishes_children(self):
        api, ids, record = self.prepare(2)
        responses = [dict(ME_RESPONSE), {"id": "100"}, {"id": "101"}, {"status_code": "FINISHED"}, {"status_code": "FINISHED"}, {"id": "200"}, {"status_code": "ERROR"}]
        with (patch.object(instagram, "json_request", side_effect=responses) as request, self.assertRaises(ProviderWarning)):
            InstagramTool().execute_approved(record, api)
        self.assertFalse(any("media_publish" in c.args[1] for c in request.call_args_list))
        self.assertEqual(set(api.assets.records), set(ids))

    def test_unconfirmed_publish_retains_assets_and_is_not_success_or_retried(self):
        for response in ({}, {"id": "bad/id"}, {"id": 123}):
            with self.subTest(response=response):
                api, ids, record = self.prepare()
                with patch.object(instagram, "json_request", side_effect=[dict(ME_RESPONSE), {"id": "100"}, {"status_code": "FINISHED"}, response]) as request:
                    result = InstagramTool().execute_approved(record, api)
                self.assertIsInstance(result, ActionFailed)
                self.assertIn("Check recent media before retrying", result.error)
                self.assertEqual(sum("media_publish" in c.args[1] for c in request.call_args_list), 1)
                self.assertIn(ids[0], api.assets.records)

    def test_invalid_container_id_stops_before_publish(self):
        api, ids, record = self.prepare(2)
        with patch.object(instagram, "json_request", side_effect=[dict(ME_RESPONSE), {"id": "not-an-id"}]) as request:
            result = InstagramTool().execute_approved(record, api)
        self.assertIsInstance(result, ActionFailed)
        self.assertEqual(request.call_count, 2)
        self.assertEqual(set(api.assets.records), set(ids))

    def test_image_provider_failure_preserves_sanitized_diagnostics(self):
        api, ids, record = self.prepare()
        error = WebRequestError("failed", status=400, body=b'{"error":{"code":100,"error_subcode":2207009,"message":"ig-access private-url"}}')
        with (patch.object(instagram, "json_request", side_effect=[dict(ME_RESPONSE), error]), self.assertRaises(ProviderWarning) as caught):
            InstagramTool().execute_approved(record, api)
        self.assertEqual(caught.exception.operation, "image container")
        self.assertIn("2207009", caught.exception.response_body)
        self.assertNotIn("ig-access", caught.exception.response_body)
        self.assertNotIn("private-url", str(caught.exception))
        self.assertIn(ids[0], api.assets.records)

    def test_carousel_account_change_prevents_grants_and_writes(self):
        api, ids, record = self.prepare(2)
        with (patch.object(instagram, "json_request", return_value={"user_id": "999", "username": "other"}) as request,
              patch.object(api.assets, "public_asset_url") as grant):
            result = InstagramTool().execute_approved(record, api)
        self.assertIsInstance(result, ActionFailed)
        self.assertEqual(request.call_count, 1)
        grant.assert_not_called()


class InstagramCredentialFlowTests(unittest.TestCase):
    def complete_connect(
        self, exchange_response: JSONObject, *, api: FakeHostAPI | None = None
    ) -> OAuthCompleteConnectResult:
        """Run a full connect against a given code-exchange response."""
        api = api if api is not None else FakeHostAPI()
        api.config["INSTAGRAM_APP_ID"] = "ig-app"
        api.config["INSTAGRAM_APP_SECRET"] = "ig-secret"
        flow = InstagramTool().credentials
        start = flow.start_connect({"redirect_uri": "https://host.example/cb"}, api)
        self.assertTrue(start["authorization_url"].startswith("https://www.instagram.com/oauth/authorize?"))
        self.assertIn("instagram_business_content_publish", start["authorization_url"])
        self.assertIn("instagram_business_manage_insights", start["authorization_url"])
        self.assertIn("instagram_business_manage_comments", start["authorization_url"])
        self.assertIn("instagram_business_manage_messages", start["authorization_url"])

        def fake_json_request(method: str, url: str, **kwargs: Any) -> JSONObject:
            if url == instagram.IG_TOKEN_URL:
                return exchange_response
            if "/access_token?" in url:
                self.assertIn("grant_type=ig_exchange_token", url)
                self.assertIn("access_token=short-token", url)
                return {"access_token": "long-token", "token_type": "bearer", "expires_in": 5_184_000}
            if "/me?" in url:
                self.assertIn("access_token=long-token", url)
                return dict(ME_RESPONSE)
            raise AssertionError(f"unexpected call: {url}")

        with patch.object(instagram, "json_request", fake_json_request):
            return flow.complete_connect(
                {"code": "auth-code", "state": start["state"], "redirect_uri": "https://host.example/cb"}, api
            )

    def test_complete_connect_exchanges_short_then_long_lived_token(self) -> None:
        api = FakeHostAPI()
        result = self.complete_connect(
            {
                "data": [{
                    "access_token": "short-token",
                    "user_id": 178414,
                    "permissions": ",".join(instagram.IG_OAUTH_SCOPES),
                }]
            },
            api=api,
        )
        self.assertEqual(result["account"]["id"], "17841400000000000")
        self.assertEqual(result["account"]["label"], "@clawcreates")
        stored = api.credentials.load()
        assert stored is not None
        self.assertEqual(stored["secret"]["access_token"], "long-token")

    def test_complete_connect_records_the_permissions_the_provider_reported(self) -> None:
        api = FakeHostAPI()
        # The wrapped response reports permissions as a list; a grant wider than
        # the requested scopes is recorded as granted rather than trimmed.
        result = self.complete_connect(
            {
                "data": [{
                    "access_token": "short-token",
                    "permissions": [
                        "instagram_business_basic",
                        "instagram_business_content_publish",
                        "instagram_business_manage_insights",
                        "instagram_business_manage_comments",
                        "instagram_business_manage_messages",
                        "extra_reported_scope",
                    ],
                }]
            },
            api=api,
        )
        self.assertEqual(
            result["account"]["scopes"],
            [*instagram.IG_OAUTH_SCOPES, "extra_reported_scope"],
        )
        stored = api.credentials.load()
        assert stored is not None
        self.assertEqual(stored["account"]["scopes"], result["account"]["scopes"])

    def test_complete_connect_rejects_a_response_reporting_no_permissions(self) -> None:
        # An unverifiable grant fails the connect: recording the requested
        # scopes would pass every later required-scope check on a snapshot the
        # provider never confirmed.
        api = connected_api()
        before = api.credentials.load()
        with self.assertRaises(RuntimeError) as caught:
            self.complete_connect({"access_token": "short-token", "user_id": 178414}, api=api)
        self.assertIn("no granted permissions", str(caught.exception))
        self.assertEqual(api.credentials.load(), before)

    def test_complete_connect_rejects_an_under_approved_grant_and_keeps_the_connection(self) -> None:
        api = connected_api()
        before = api.credentials.load()
        with self.assertRaises(RuntimeError) as caught:
            self.complete_connect(
                {"data": [{"access_token": "short-token", "permissions": "instagram_business_basic"}]}, api=api
            )
        self.assertIn("instagram_business_content_publish", str(caught.exception))
        self.assertEqual(api.credentials.load(), before)

    def test_complete_connect_requires_insights_for_new_grant(self) -> None:
        api = connected_api()
        before = api.credentials.load()
        with self.assertRaises(RuntimeError) as caught:
            self.complete_connect({"access_token": "short-token",
                                   "permissions": "instagram_business_basic,instagram_business_content_publish"}, api=api)
        self.assertIn("instagram_business_manage_insights", str(caught.exception))
        self.assertEqual(api.credentials.load(), before)

    def test_new_connections_require_each_interaction_scope_and_preserve_old_grants_on_failure(self) -> None:
        for scope in (instagram.IG_COMMENTS_SCOPE, instagram.IG_MESSAGES_SCOPE):
            with self.subTest(scope=scope):
                api = connected_api()
                before = api.credentials.load()
                permissions = [permission for permission in instagram.IG_OAUTH_SCOPES if permission != scope]
                with self.assertRaisesRegex(RuntimeError, scope):
                    self.complete_connect({"access_token": "short-token", "permissions": permissions}, api=api)
                self.assertEqual(api.credentials.load(), before)


if __name__ == "__main__":
    unittest.main()
