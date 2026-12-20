"""Mocked X Ads workflows and approval integrity; never live ad spend."""

from __future__ import annotations

import copy
import json
import urllib.parse
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from host.runtime.tools import tools_host
from host.tools import x_ads
from host.tools.results import ActionExecuted, ActionFailed, ActionPendingApproval, ApprovalExecuted
from host.tools.shared.web import WebRequestError
from host.tools.x_ads import api as transport, tool
from host.tools.x_ads.manifest import MANIFEST
from test_tools import FakeHostAPI, assert_matches_output_schema

ACCOUNT_ID = "18ce54d4x5t"
POST_ID = "1166476031668015104"
USER_ID = "756201191646691328"
GEO = "96683cc9126741d1"
START = (datetime.now(timezone.utc) + timedelta(days=1)).replace(microsecond=0).strftime("%Y-%m-%dT%H:%M:%SZ")
END = (datetime.now(timezone.utc) + timedelta(days=5)).replace(microsecond=0).strftime("%Y-%m-%dT%H:%M:%SZ")


def host_api():
    return FakeHostAPI(config={key: "fake-" + key for key in transport.CONFIG_KEYS})


def plan(**changes):
    return {"account_id": ACCOUNT_ID, "funding_instrument_id": "fund1", "promotable_user_id": "prom1", "post_id": POST_ID,
            "name": "Kern promotion", "daily_budget_amount_local_micro": "10000000", "total_budget_amount_local_micro": "50000000",
            "start_time": START, "end_time": END, "targeting": [{"type": "LOCATION", "value": GEO}, {"type": "PHRASE_KEYWORD", "value": "agent tools"}], **changes}


class AdsProvider:
    """Exercise real signing/transport and workflows against provider responses."""
    def __init__(self, *, empty=False):
        self.calls = []
        self.account = {"id": ACCOUNT_ID, "name": "Kern advertiser", "timezone": "America/Los_Angeles", "approval_status": "ACCEPTED", "deleted": False}
        self.access = {"user_id": USER_ID, "permissions": ["ACCOUNT_ADMIN"]}
        self.funding = {"id": "fund1", "type": "CREDIT_CARD", "currency": "USD", "entity_status": "ACTIVE", "able_to_fund": True, "deleted": False, "cancelled": False}
        self.promoter = {"id": "prom1", "user_id": USER_ID, "promotable_user_type": "FULL", "deleted": False}
        self.post = {"tweet_id": POST_ID, "full_text": "Build with Kern", "user": {"id_str": USER_ID, "screen_name": "infiloop"}, "nullcast": False, "truncated": False,
                     "entities": {"urls": [{"expanded_url": "https://kern.example/"}]}, "extended_entities": {"media": [{"id_str": "100", "type": "photo", "media_url_https": "https://pbs.twimg.com/media/example.jpg"}]}}
        self.campaign = {"id": "camp1", "name": "Kern promotion", "funding_instrument_id": "fund1", "currency": "USD", "entity_status": "PAUSED", "budget_optimization": "LINE_ITEM", "daily_budget_amount_local_micro": 10000000, "total_budget_amount_local_micro": 50000000, "deleted": False}
        self.group = {"id": "group1", "campaign_id": "camp1", "name": "Kern promotion", "currency": "USD", "entity_status": "PAUSED", "objective": "ENGAGEMENTS", "product_type": "PROMOTED_TWEETS", "placements": ["TWITTER_TIMELINE"], "bid_strategy": "MAX", "goal": "ENGAGEMENT", "pay_by": "ENGAGEMENT", "standard_delivery": True, "start_time": START, "end_time": END, "daily_budget_amount_local_micro": 10000000, "total_budget_amount_local_micro": 50000000, "bid_amount_local_micro": 1000000, "deleted": False, "creative_source": "MANUAL"}
        self.targets = [{"id": "geo1", "line_item_id": "group1", "targeting_type": "LOCATION", "targeting_value": GEO, "name": "United States", "operator_type": "EQ", "deleted": False}]
        self.promoted = [{"id": "ad1", "line_item_id": "group1", "tweet_id": POST_ID, "entity_status": "ACTIVE", "approval_status": "ACCEPTED", "deleted": False}]
        if empty:
            self.campaign = None
            self.group = None
            self.targets = []
            self.promoted = []
        self.next_cursor = None
        self.extra_groups = []
        self.fail = None
        self.fail_after = None
        self.metrics = {"impressions": [100], "engagements": [7], "billed_charge_local_micro": [1250000], "likes": [None]}
        self.metrics_by_placement = {"SPOTLIGHT": {}, "TREND": {}}

    def json_request(self, method, url, *, headers, form=None, **kwargs):
        parsed = urllib.parse.urlsplit(url)
        assert parsed.scheme == "https" and parsed.netloc == "ads-api.x.com"
        assert parsed.path.startswith("/12/") and headers["Authorization"].startswith("OAuth ")
        params = dict(urllib.parse.parse_qsl(parsed.query)) if method == "GET" else dict(form or {})
        path = parsed.path.removeprefix("/12")
        self.calls.append((method, path, params))
        if self.fail == (method, path):
            raise WebRequestError("secret provider body", status=503, body=b"secret credential should never surface")
        response = self._respond(method, path, params)
        if self.fail_after == (method, path):
            raise WebRequestError("ambiguous timeout", status=0)
        return copy.deepcopy(response)

    def _respond(self, method, path, params):
        prefix = "/accounts/" + ACCOUNT_ID
        if method == "GET":
            if path == "/accounts":
                return {"data": [self.account], "next_cursor": self.next_cursor}
            if path == prefix:
                return {"data": self.account}
            if path == prefix + "/authenticated_user_access":
                return {"data": self.access}
            if path == prefix + "/funding_instruments":
                return {"data": [self.funding], "next_cursor": self.next_cursor}
            if path == prefix + "/funding_instruments/fund1":
                return {"data": self.funding}
            if path == prefix + "/promotable_users":
                return {"data": [self.promoter], "next_cursor": self.next_cursor}
            if path == prefix + "/promotable_users/prom1":
                return {"data": self.promoter}
            if path == prefix + "/tweets":
                return {"data": [self.post], "next_cursor": None}
            if path.startswith("/targeting_criteria/"):
                return {"data": [{"name": "United States", "targeting_type": "LOCATION", "targeting_value": GEO, "country_code": "US", "location_type": "COUNTRIES"}], "next_cursor": self.next_cursor}
            if path == prefix + "/campaigns":
                return {"data": [self.campaign] if self.campaign else [], "next_cursor": self.next_cursor}
            if path == prefix + "/campaigns/camp1":
                return {"data": self.campaign}
            if path == prefix + "/line_items":
                return {"data": ([self.group] if self.group else []) + self.extra_groups, "next_cursor": self.next_cursor}
            if path == prefix + "/line_items/group1":
                return {"data": self.group}
            if path == prefix + "/targeting_criteria":
                return {"data": self.targets, "next_cursor": self.next_cursor}
            if path == prefix + "/promoted_tweets":
                return {"data": self.promoted, "next_cursor": self.next_cursor}
            if path == "/stats/accounts/" + ACCOUNT_ID:
                metrics = self.metrics if params["placement"] == "ALL_ON_TWITTER" else self.metrics_by_placement[params["placement"]]
                return {"data": [{"id": "camp1", "id_data": [{"segment": None, "metrics": metrics}]}]}
        if method in ("PUT", "POST"):
            row = {}
            for key, value in params.items():
                row[key] = value.split(",") if key == "placements" else value == "true" if key == "standard_delivery" else int(value) if key.endswith("_local_micro") else value
            if path.endswith("/campaigns"):
                if params.get("budget_optimization") != "LINE_ITEM" or "daily_budget_amount_local_micro" in params:
                    error = {"code": "INVALID_PARAMETER", "parameter": "daily_budget_amount_local_micro",
                             "message": "Creating new campaigns with campaign budget optimization is no longer supported."}
                    raise WebRequestError("X Ads request failed.", status=400, body=json.dumps({"errors": [error]}).encode())
                self.campaign = {**row, "id": "camp1", "currency": "USD", "deleted": False}
                return {"data": self.campaign}
            if path.endswith("/line_items"):
                self.group = {"daily_budget_amount_local_micro": None, "total_budget_amount_local_micro": None, "standard_delivery": None, **row, "id": "group1", "currency": "USD", "pay_by": {"ENGAGEMENTS": "ENGAGEMENT", "REACH": "IMPRESSION", "WEBSITE_CLICKS": "IMPRESSION", "VIDEO_VIEWS": "VIEW"}[row["objective"]], "deleted": False}
                return {"data": self.group}
            if path.endswith("/campaigns/camp1"):
                self.campaign.update(row)
                return {"data": self.campaign}
            if path.endswith("/line_items/group1"):
                self.group.update(row)
                return {"data": self.group}
            if path.endswith("/targeting_criteria"):
                row.update({"id": f"target{len(self.targets) + 1}", "deleted": False})
                self.targets.append(row)
                return {"data": row}
            if path.endswith("/promoted_tweets"):
                row = {"id": "ad1", "line_item_id": params["line_item_id"], "tweet_id": params["tweet_ids"], "entity_status": "ACTIVE", "approval_status": "ACCEPTED", "deleted": False}
                self.promoted.append(row)
                return {"data": [row]}
        raise AssertionError((method, path, params))

    @property
    def writes(self):
        return [call for call in self.calls if call[0] != "GET"]


class XAdsTest(unittest.TestCase):
    def setUp(self):
        self.diagnostics = self.enterContext(patch("host.tools.shared.ads_diagnostics.host_errors.emit_record"))
        self.api = host_api()
        self.provider = AdsProvider()
        self.enterContext(patch.object(transport, "json_request", side_effect=lambda *a, **kw: self.provider.json_request(*a, **kw)))

    def execute(self, action, values):
        return x_ads.BUNDLED_TOOL.execute(action, values, self.api)

    def propose(self, action, values):
        if action == "launch_campaign":
            self.provider.campaign = self.provider.group = None
            self.provider.targets = []
            self.provider.promoted = []
        result = self.execute(action, values)
        self.assertIsInstance(result, ActionPendingApproval, result)
        self.assertEqual(self.provider.writes, [])
        self.assertLessEqual(len(result.summary.encode("utf-8")), 500)
        return self.api.approvals.approve(result.approval_id)

    def approve(self, record):
        return x_ads.BUNDLED_TOOL.execute_approved(record, self.api)

    def test_http_and_json_errors_have_one_diagnostic_without_leaking_to_result(self):
        for status in (0, 400, 401, 403, 404, 429, 500):
            with self.subTest(status=status), patch.object(transport, "json_request", side_effect=WebRequestError(
                    "X Ads request failed.", status=status, body=b'{"errors":[{"code":"BAD_PARAMETER","message":"provider-only detail"}]}')) as request:
                self.diagnostics.reset_mock()
                result = self.execute("list_accounts", {})
                self.assertIsInstance(result, ActionFailed)
                self.assertNotIn("provider-only detail", result.error)
                request.assert_called_once()
                self.diagnostics.assert_called_once()
                context = self.diagnostics.call_args.args[0]["context"]
                self.assertEqual(context["http_status"], status)
                self.assertEqual(context["operation"], "GET /accounts")
                self.assertIn("provider-only detail", context["provider_response"])
        with patch.object(transport, "json_request", return_value={"operation_errors": [{"code": "BAD", "message": "provider-only detail"}]}):
            self.diagnostics.reset_mock()
            result = self.execute("list_accounts", {})
            self.assertNotIn("provider-only detail", result.error)
            self.assertEqual(self.diagnostics.call_args.args[0]["context"]["http_status"], 200)

    def test_every_read_matches_closed_output_schema(self):
        requests = {
            "list_accounts": {}, "get_account": {"account_id": ACCOUNT_ID},
            "list_funding_sources": {"account_id": ACCOUNT_ID}, "list_promotable_users": {"account_id": ACCOUNT_ID},
            "list_posts": {"account_id": ACCOUNT_ID, "promotable_user_id": "prom1"},
            "lookup_targeting": {"kind": "LOCATION", "query": "United States"},
            "list_campaigns": {"account_id": ACCOUNT_ID}, "get_campaign": {"account_id": ACCOUNT_ID, "campaign_id": "camp1"},
            "get_ad_group": {"account_id": ACCOUNT_ID, "line_item_id": "group1"},
            "get_performance": {"account_id": ACCOUNT_ID, "campaign_id": "camp1", "start_time": "2026-09-01T00:00:00Z", "end_time": "2026-09-02T00:00:00Z"},
        }
        for action, values in requests.items():
            with self.subTest(action=action):
                assert_matches_output_schema(self, MANIFEST, action, self.execute(action, values))
        self.assertEqual(self.provider.writes, [])

    def test_campaign_reads_expose_authoritative_pacing_in_closed_schema(self):
        for pacing in (True, False, None):
            self.provider.campaign.update(budget_optimization="CAMPAIGN", standard_delivery=pacing)
            for action, values in (("list_campaigns", {"account_id": ACCOUNT_ID}),
                                   ("get_campaign", {"account_id": ACCOUNT_ID, "campaign_id": "camp1"})):
                with self.subTest(pacing=pacing, action=action):
                    result = self.execute(action, values)
                    assert_matches_output_schema(self, MANIFEST, action, result)
                    campaign = result.result["campaigns"][0] if action == "list_campaigns" else result.result["campaign"]
                    self.assertIs(campaign["standard_delivery"], pacing)
        self.assertEqual(self.provider.writes, [])

    def test_one_launch_approval_creates_verifies_and_activates_new_campaign(self):
        approval = self.propose("launch_campaign", plan())
        self.assertIn("USD ad group daily 10", approval.summary)
        self.assertEqual(approval.payload["plan"]["targeting"], plan()["targeting"])
        self.assertEqual(approval.payload["references"]["post"]["text"], "Build with Kern")
        self.assertEqual(approval.payload["delivery"]["objective"], "ENGAGEMENTS")
        self.assertEqual(approval.payload["delivery"]["bid_strategy"], "AUTO")
        self.assertIsInstance(self.approve(approval), ApprovalExecuted)
        self.assertEqual(len(self.api.approvals.records), 1)
        self.assertEqual(len(self.provider.targets), 2)
        self.assertEqual(len(self.provider.promoted), 1)
        self.assertEqual(len(self.provider.writes), 7)
        self.assertEqual([params["entity_status"] for _, path, params in self.provider.writes if "entity_status" in params], ["PAUSED", "PAUSED", "ACTIVE", "ACTIVE"])
        self.assertTrue(self.provider.writes[-2][1].endswith("/line_items/group1"))
        self.assertTrue(self.provider.writes[-1][1].endswith("/campaigns/camp1"))
        self.assertEqual(approval.payload["delivery"]["budget_scope"], "LINE_ITEM")
        self.assertEqual(approval.payload["delivery"]["pacing_scope"], "LINE_ITEM")
        self.assertEqual(self.provider.campaign["entity_status"], "ACTIVE")
        self.assertEqual(self.provider.group["entity_status"], "ACTIVE")
        campaign, group = (write[2] for write in self.provider.writes[:2])
        self.assertEqual(campaign["budget_optimization"], "LINE_ITEM")
        for key in (*tool.s.BUDGETS, "standard_delivery"):
            self.assertNotIn(key, campaign)
        for key in tool.s.BUDGETS:
            self.assertEqual(group[key], plan()[key])
        self.assertEqual(group["standard_delivery"], "true")
        self.assertFalse(any("bid_amount_local_micro" in params or "pay_by" in params for _, _, params in self.provider.writes))

    def test_video_launch_reports_caps_and_pacing_on_the_only_group(self):
        self.provider.post["extended_entities"]["media"][0].update(
            type="video", video_info={"variants": [{"url": "https://video.twimg.com/example.mp4"}]})
        values = plan(objective="VIDEO_VIEWS", daily_budget_amount_local_micro="4000000",
                      total_budget_amount_local_micro="5000000")
        approval = self.propose("launch_campaign", values)
        self.assertIsInstance(self.approve(approval), ApprovalExecuted)
        result = self.execute("get_campaign", {"account_id": ACCOUNT_ID, "campaign_id": "camp1"})
        assert_matches_output_schema(self, MANIFEST, "get_campaign", result)
        campaign = result.result["campaign"]
        group, = result.result["ad_groups"]
        self.assertEqual(campaign["budget_optimization"], "LINE_ITEM")
        self.assertIsNone(campaign["standard_delivery"])
        self.assertIs(group["standard_delivery"], True)
        for key in tool.s.BUDGETS:
            self.assertIsNone(campaign[key])
            self.assertEqual(group[key], values[key])

    def test_one_pound_launch_keeps_equal_caps_on_single_ad_group(self):
        self.provider.funding["currency"] = "GBP"
        original = self.provider._respond
        def gbp_response(method, path, params):
            response = original(method, path, params)
            if method == "POST" and path.endswith(("/campaigns", "/line_items")):
                response["data"]["currency"] = "GBP"
            return response
        self.provider._respond = gbp_response
        approval = self.propose("launch_campaign", plan(daily_budget_amount_local_micro="1000000", total_budget_amount_local_micro="1000000", targeting=[]))
        self.assertIsInstance(self.approve(approval), ApprovalExecuted)
        self.assertEqual(self.provider.group["daily_budget_amount_local_micro"], 1000000)
        self.assertEqual(self.provider.group["total_budget_amount_local_micro"], 1000000)
        self.assertEqual(self.provider.group["start_time"], START)
        self.assertEqual(self.provider.group["end_time"], END)

    def test_wrong_initial_campaign_mode_caps_or_pacing_stops_before_child_write(self):
        for changes in ({"budget_optimization": "CAMPAIGN"}, {"budget_optimization": None},
                        {"daily_budget_amount_local_micro": 10000000}, {"total_budget_amount_local_micro": 50000000},
                        {"standard_delivery": True}, {"standard_delivery": False}):
            with self.subTest(changes=changes):
                self.provider = AdsProvider()
                approval = self.propose("launch_campaign", plan())
                original = self.provider._respond
                def changed_response(method, path, params):
                    response = original(method, path, params)
                    if method == "POST" and path.endswith("/campaigns"):
                        response["data"].update(changes)
                    return response
                self.provider._respond = changed_response
                result = self.approve(approval)
                self.assertIsInstance(result, ActionFailed)
                self.assertIn("create campaign camp1", result.error)
                self.assertEqual(len(self.provider.writes), 1)
                self.assertEqual(self.provider.campaign["entity_status"], "PAUSED")

    def test_bad_group_caps_or_pacing_stop_before_targeting(self):
        for key, bad in (("daily_budget_amount_local_micro", 11000000), ("total_budget_amount_local_micro", 60000000),
                         ("standard_delivery", False)):
            for value in (None, bad):
                with self.subTest(key=key, value=value):
                    self.provider = AdsProvider()
                    approval = self.propose("launch_campaign", plan())
                    original = self.provider._respond
                    def changed_response(method, path, params):
                        response = original(method, path, params)
                        if method == "POST" and path.endswith("/line_items"):
                            response["data"][key] = value
                        return response
                    self.provider._respond = changed_response
                    result = self.approve(approval)
                    self.assertIsInstance(result, ActionFailed)
                    self.assertIn(key, result.error)
                    self.assertEqual(len(self.provider.writes), 2)
                    self.assertEqual(self.provider.campaign["entity_status"], "PAUSED")

    def test_old_budget_scope_approval_requires_new_approval_before_writes(self):
        for scope in ("CAMPAIGN", None):
            approval = self.propose("launch_campaign", plan())
            for key in ("budget_scope", "pacing_scope"):
                if scope is None:
                    del approval.payload["delivery"][key]
                else:
                    approval.payload["delivery"][key] = scope
            self.assertIsInstance(self.approve(approval), ActionFailed)
            self.assertEqual(self.provider.writes, [])

    def test_retired_campaign_budget_rejection_reports_diagnostic_once(self):
        approval = self.propose("launch_campaign", plan())
        with patch.object(tool, "_campaign_params", return_value={"daily_budget_amount_local_micro": "10000000"}):
            result = self.approve(approval)
        self.assertIsInstance(result, ActionFailed)
        self.assertIn("create campaign", result.error)
        self.assertNotIn("no longer supported", result.error)
        self.assertEqual(len(self.provider.writes), 1)
        self.assertIsNone(self.provider.campaign)
        self.assertIsNone(self.provider.group)
        self.diagnostics.assert_called_once()
        context = self.diagnostics.call_args.args[0]["context"]
        self.assertEqual(context["phase"], "create campaign")
        self.assertEqual(context["http_status"], 400)
        self.assertEqual(context["operation"], "/".join(("POST /accounts", ACCOUNT_ID, "campaigns")))
        errors = json.loads(context["provider_response"])["errors"]
        self.assertEqual(errors[0]["parameter"], "daily_budget_amount_local_micro")
        self.assertEqual(errors[0]["code"], "INVALID_PARAMETER")

    def test_all_four_objectives_use_auto_and_internal_goal_billing_mapping(self):
        pairs = {"ENGAGEMENTS": ("ENGAGEMENT", "ENGAGEMENT"), "REACH": ("MAX_REACH", "IMPRESSION"), "WEBSITE_CLICKS": ("LINK_CLICKS", "IMPRESSION"), "VIDEO_VIEWS": ("VIDEO_VIEW", "VIEW")}
        for objective, (goal, pay_by) in pairs.items():
            with self.subTest(objective=objective):
                self.provider = AdsProvider(empty=True)
                if objective == "VIDEO_VIEWS":
                    self.provider.post["extended_entities"]["media"][0].update(type="video", video_info={"variants": [{"url": "https://video.twimg.com/example.mp4"}]})
                approval = self.propose("launch_campaign", plan(objective=objective))
                self.assertEqual(approval.payload["delivery"]["goal"], goal)
                self.assertEqual(approval.payload["delivery"]["expected_pay_by"], pay_by)
                self.assertIsInstance(self.approve(approval), ApprovalExecuted)
                self.assertEqual(self.provider.group["objective"], objective)
                self.assertEqual(self.provider.group["bid_strategy"], "AUTO")
                self.assertEqual(self.provider.group["goal"], goal)
                self.assertEqual(self.provider.group["pay_by"], pay_by)
                self.assertFalse(any("bid_amount_local_micro" in params for _, _, params in self.provider.writes))
                self.provider.calls.clear()

    def test_incompatible_objective_creative_rejected_before_approval_or_creation(self):
        mutations = [("WEBSITE_CLICKS", "entities", {}), ("WEBSITE_CLICKS", "entities", {"urls": [{"url": "https://t.co/short"}]}), ("WEBSITE_CLICKS", "entities", {"urls": [{"expanded_url": "javascript:alert(1)"}]}), ("WEBSITE_CLICKS", "entities", {"urls": [{"expanded_url": "https://x.com/i/status/123"}]}), ("WEBSITE_CLICKS", "entities", {"urls": [{"expanded_url": "https://user:password@example.com/"}]}), ("VIDEO_VIEWS", "extended_entities", {"media": [{"type": "photo"}]}), ("VIDEO_VIEWS", "extended_entities", {"media": [{"type": "animated_gif"}]}), ("VIDEO_VIEWS", "extended_entities", {})]
        for objective, field, value in mutations:
            with self.subTest(objective=objective, value=value):
                self.provider = AdsProvider()
                self.provider.post[field] = value
                result = self.execute("launch_campaign", plan(objective=objective))
                self.assertIsInstance(result, ActionFailed)
                self.assertIn(objective, result.error)
                self.assertEqual(self.provider.writes, [])
        self.assertEqual(self.api.approvals.records, {})

    def test_objective_creative_revalidated_before_creation(self):
        for objective in ("WEBSITE_CLICKS", "VIDEO_VIEWS"):
            self.provider = AdsProvider()
            self.provider.post["extended_entities"]["media"][0]["type"] = "video"
            approval = self.propose("launch_campaign", plan(objective=objective))
            self.provider.post["entities"] = {}
            self.provider.post["extended_entities"] = {}
            self.assertIn(objective, self.approve(approval).error)
            self.assertEqual(self.provider.writes, [])

    def test_empty_or_no_location_targeting_is_explicit_worldwide(self):
        for targets in ([], [{"type": "LANGUAGE", "value": "en"}], [{"type": "SIMILAR_TO_FOLLOWERS_OF_USER", "value": "14230524"}]):
            with self.subTest(targets=targets):
                self.provider = AdsProvider()
                approval = self.propose("launch_campaign", plan(targeting=targets))
                self.assertIn("Worldwide, no location restriction", approval.summary)
                self.assertEqual(approval.payload["delivery"]["geographic_scope"], "Worldwide, no location restriction")
                self.assertEqual(approval.payload["plan"]["targeting"], targets)
                self.assertIsInstance(self.approve(approval), ApprovalExecuted)
                self.assertEqual(len(self.provider.targets), len(targets))
                self.assertFalse(any(row["targeting_type"] == "LOCATION" for row in self.provider.targets))
                self.provider.calls.clear()

    def test_numeric_follower_seeds_and_each_expansion_level_are_exact(self):
        targets = [{"type": "SIMILAR_TO_FOLLOWERS_OF_USER", "value": "14230524"}, {"type": "SIMILAR_TO_FOLLOWERS_OF_USER", "value": "90420314"}]
        for expansion in (None, "DEFINED", "EXPANDED", "BROAD"):
            self.provider = AdsProvider()
            values = plan(targeting=targets, **({"audience_expansion": expansion} if expansion else {}))
            approval = self.propose("launch_campaign", values)
            self.assertEqual(approval.payload["plan"]["targeting"], targets)
            self.assertEqual(approval.payload["delivery"]["audience_expansion"], expansion)
            self.assertEqual(approval.payload["delivery"]["expansion_description"], expansion or "No expansion")
            self.assertIsInstance(self.approve(approval), ApprovalExecuted)
            self.assertEqual(self.provider.group.get("audience_expansion"), expansion)
            self.assertEqual([row["targeting_value"] for row in self.provider.targets], ["14230524", "90420314"])
            group_call = next(params for method, path, params in self.provider.writes if path.endswith("/line_items"))
            self.assertEqual("audience_expansion" in group_call, expansion is not None)
            self.provider.calls.clear()

    def test_wrong_provider_billing_defaults_never_activate(self):
        for objective in ("ENGAGEMENTS", "REACH", "WEBSITE_CLICKS", "VIDEO_VIEWS"):
            self.provider = AdsProvider()
            self.provider.post["extended_entities"]["media"][0]["type"] = "video"
            approval = self.propose("launch_campaign", plan(objective=objective))
            original = self.provider._respond
            def incorrect(method, path, params):
                result = original(method, path, params)
                if method == "POST" and path.endswith("/line_items"):
                    self.provider.group["pay_by"] = "UNAPPROVED"
                return result
            self.provider._respond = incorrect
            result = self.approve(approval)
            self.assertIn("pay_by", result.error)
            self.assertEqual(len(self.provider.writes), 2)
            self.assertEqual(self.provider.campaign["entity_status"], "PAUSED")
            self.provider.calls.clear()

    def test_funding_is_explicit_and_live_prerequisites_rechecked(self):
        for change in (lambda p: p.funding.update(able_to_fund=False), lambda p: p.funding.update(cancelled=True), lambda p: p.account.update(approval_status="PENDING")):
            self.provider = AdsProvider()
            approval = self.propose("launch_campaign", plan())
            change(self.provider)
            self.assertIsInstance(self.approve(approval), ActionFailed)
            self.assertIsInstance(self.execute("launch_campaign", plan()), ActionFailed)
            self.assertEqual(self.provider.writes, [])
        self.provider = AdsProvider()
        values = plan()
        del values["funding_instrument_id"]
        self.assertIsInstance(self.execute("launch_campaign", values), ActionFailed)
        self.assertFalse(any("/funding_instruments" in path for _, path, _ in self.provider.calls))

    def test_changed_credentials_invalidate_approval(self):
        approval = self.propose("launch_campaign", plan())
        self.api.config["X_ADS_ACCESS_TOKEN_SECRET"] = "new-secret"
        self.assertIn("credentials changed", self.approve(approval).error)
        self.assertEqual(self.provider.writes, [])
        self.assertNotIn("fake-X_ADS", json.dumps(approval.payload))

    def test_read_only_role_cannot_propose_or_execute_write(self):
        self.provider.access["permissions"] = ["CAMPAIGN_ANALYST"]
        self.assertIsInstance(self.execute("get_account", {"account_id": ACCOUNT_ID}), ActionExecuted)
        self.assertIn("ACCOUNT_ADMIN", self.execute("launch_campaign", plan()).error)
        self.provider.access["permissions"] = ["AD_MANAGER"]
        approval = self.propose("launch_campaign", plan())
        self.provider.access["permissions"] = ["CREATIVE_MANAGER"]
        self.assertIn("ACCOUNT_ADMIN", self.approve(approval).error)
        self.assertEqual(self.provider.writes, [])

    def test_content_media_destinations_and_author_changes_invalidate_approval(self):
        for field, change in (("full_text", "edited"), ("extended_entities", {"media": [{"id_str": "101"}]}), ("entities", {"urls": [{"expanded_url": "https://changed.example/"}]}), ("user", {"id_str": "123"})):
            with self.subTest(field=field):
                self.provider = AdsProvider()
                approval = self.propose("launch_campaign", plan())
                self.provider.post[field] = change
                self.assertIsInstance(self.approve(approval), ActionFailed)
                self.assertEqual(self.provider.writes, [])

    def test_post_engagement_counts_do_not_invalidate_content(self):
        approval = self.propose("launch_campaign", plan())
        self.provider.post["favorite_count"] = 100
        self.provider.post["retweet_count"] = 8
        self.assertIsInstance(self.approve(approval), ApprovalExecuted)

    def test_unsupported_posts_and_mutable_cards_rejected_at_proposal_and_execution(self):
        for key, value in (("retweeted_status", {"id_str": "123"}), ("in_reply_to_status_id_str", "123"), ("nullcast", True), ("card_uri", "card://mutable1"), ("card", {"url": "https://example.com/"})):
            with self.subTest(key=key):
                self.provider = AdsProvider()
                approval = self.propose("launch_campaign", plan())
                self.provider.post[key] = value
                self.assertIsInstance(self.execute("launch_campaign", plan()), ActionFailed)
                self.assertIsInstance(self.approve(approval), ActionFailed)
                self.assertEqual(self.provider.writes, [])

    def test_selected_quote_post_uses_existing_text_and_url_preview(self):
        self.provider.post.update(is_quote_status=True, quoted_status_id_str="123", quoted_status_id=123,
                                  quoted_status={"id_str": "123", "quoted_status_id_str": "456", "article": {"id": "789"}})
        result = self.execute("list_posts", {"account_id": ACCOUNT_ID, "promotable_user_id": "prom1"})
        assert_matches_output_schema(self, MANIFEST, "list_posts", result)
        approval = self.propose("launch_campaign", plan())
        post = approval.payload["references"]["post"]
        self.assertEqual(post["id"], POST_ID)
        self.assertEqual(post["author_id"], USER_ID)
        self.assertEqual(post["url"], f"https://x.com/i/status/{POST_ID}")
        self.assertEqual(post["text"], "Build with Kern")
        self.assertEqual(set(post), {"id", "author_id", "author_username", "text", "created_at", "url", "content_sha256"})
        self.assertIsInstance(self.approve(approval), ApprovalExecuted)
        associations = [c for c in self.provider.writes if c[1].endswith("/promoted_tweets")]
        self.assertEqual(associations[0][2]["tweet_ids"], POST_ID)
        self.assertTrue(all(c[2]["tweet_ids"] == POST_ID for c in self.provider.calls if "tweet_ids" in c[2]))

    def test_available_text_is_sufficient_without_full_preview_or_quote_classification(self):
        for fields in ({"full_text": "Shortened… http://t.co/link", "truncated": True},
                       {"full_text": None, "text": "Available teaser", "is_quote_status": True},
                       {"full_text": "A" * 30000, "quoted_status": {}},
                       {"full_text": "Article teaser", "quoted_status_id_str": "123"}):
            with self.subTest(fields=fields):
                self.provider = AdsProvider()
                self.provider.post.update(fields)
                approval = self.propose("launch_campaign", plan())
                preview = approval.payload["references"]["post"]["text"]
                self.assertLessEqual(len(preview.encode("utf-8")), 25000)
                self.assertIsInstance(self.approve(approval), ApprovalExecuted)

    def test_returned_root_quote_references_remain_digest_bound(self):
        for field in ("quoted_status_id_str", "quoted_status_id"):
            with self.subTest(field=field):
                self.provider = AdsProvider()
                self.provider.post[field] = "123" if field.endswith("str") else 123
                approval = self.propose("launch_campaign", plan())
                self.provider.post[field] = "456" if field.endswith("str") else 456
                self.assertIsInstance(self.approve(approval), ActionFailed)
                self.assertEqual(self.provider.writes, [])

    def test_full_returned_root_text_is_bound_beyond_preview_limit(self):
        self.provider.post["full_text"] = "A" * 30000
        approval = self.propose("launch_campaign", plan())
        self.provider.post["full_text"] = "A" * 29999 + "B"
        self.assertIsInstance(self.approve(approval), ActionFailed)
        self.assertEqual(self.provider.writes, [])

    def test_referenced_bodies_and_nested_quotes_are_not_expanded_or_bound(self):
        self.provider.post.update(quoted_status_id_str="123", quoted_status={"id_str": "123", "full_text": "Original", "quoted_status_id_str": "456"})
        approval = self.propose("launch_campaign", plan())
        self.provider.post["quoted_status"].update(full_text="Edited", quoted_status_id_str="789")
        self.assertIsInstance(self.approve(approval), ApprovalExecuted)

    def test_local_launch_validation_does_not_emit_provider_failure(self):
        for values in (plan(daily_budget_amount_local_micro="60000000"), plan(start_time="2020-01-01T00:00:00Z", end_time="2020-01-02T00:00:00Z")):
            with self.subTest(values=values):
                self.provider.calls.clear()
                self.diagnostics.reset_mock()
                result = self.execute("launch_campaign", values)
                self.assertIsInstance(result, ActionFailed)
                self.assertEqual(self.provider.calls, [])
                self.diagnostics.assert_not_called()

    def test_local_read_validation_does_not_emit_provider_failure(self):
        cases = (
            ("lookup_targeting", {"kind": "LOCATION", "query": "United States", "country_code": "us"}),
            ("lookup_targeting", {"kind": "LANGUAGE", "query": "English", "country_code": "US"}),
            ("list_accounts", {"count": 0}),
            ("get_performance", {"account_id": ACCOUNT_ID, "campaign_id": "camp1", "start_time": "2026-01-01T00:30:00Z", "end_time": "2026-01-01T01:30:00Z"}),
        )
        for action, values in cases:
            with self.subTest(action=action, values=values):
                self.provider.calls.clear()
                self.diagnostics.reset_mock()
                result = self.execute(action, values)
                self.assertIsInstance(result, ActionFailed)
                self.assertEqual(self.provider.calls, [])
                self.diagnostics.assert_not_called()

    def test_flight_expires_while_approval_pending_without_creating(self):
        approval = self.propose("launch_campaign", plan())
        class Later(datetime):
            @classmethod
            def now(cls, tz=None):
                return datetime.now(timezone.utc) + timedelta(days=10)
        with patch.object(tool, "datetime", Later):
            result = self.approve(approval)
        self.assertIn("flight has ended", result.error)
        self.assertEqual(self.provider.writes, [])

    def test_flight_expires_during_final_reads_before_parent_activation(self):
        approval = self.propose("launch_campaign", plan())
        original = self.provider._respond
        final_read = False
        def delayed(method, path, params):
            nonlocal final_read
            response = original(method, path, params)
            if method == "GET" and path.endswith("/funding_instruments/fund1") and self.provider.group and self.provider.group["entity_status"] == "ACTIVE":
                final_read = True
            return response
        class Clock(datetime):
            @classmethod
            def now(cls, tz=None):
                return datetime.now(timezone.utc) + timedelta(days=10 if final_read else 0)
        self.provider._respond = delayed
        with patch.object(tool, "datetime", Clock):
            result = self.approve(approval)
        self.assertIn("flight has ended", result.error)
        self.assertTrue(final_read)
        self.assertEqual(len(self.provider.writes), 6)
        self.assertEqual(self.provider.campaign["entity_status"], "PAUSED")

    def test_each_write_failure_or_ambiguous_outcome_stops_without_retry(self):
        steps = [("POST", "campaigns"), ("POST", "line_items"), ("POST", "targeting_criteria"), ("POST", "promoted_tweets"), ("PUT", "line_items/group1"), ("PUT", "campaigns/camp1")]
        for method, suffix in steps:
            for after in (False, True):
                with self.subTest(suffix=suffix, after=after):
                    self.provider = AdsProvider()
                    approval = self.propose("launch_campaign", plan())
                    failure = (method, f"/accounts/{ACCOUNT_ID}/{suffix}")
                    if after:
                        self.provider.fail_after = failure
                    else:
                        self.provider.fail = failure
                    self.diagnostics.reset_mock()
                    result = self.approve(approval)
                    self.diagnostics.assert_called_once()
                    context = self.diagnostics.call_args.args[0]["context"]
                    self.assertEqual(context["action_id"], "launch_campaign")
                    self.assertIn(context["phase"], result.error)
                    self.assertIsInstance(result, ActionFailed)
                    self.assertIn("Last attempted step:", result.error)
                    self.assertIn("last request may have succeeded", result.error)
                    attempts = [call for call in self.provider.writes if call[:2] == failure]
                    self.assertEqual(len(attempts), 1)
                    if self.provider.campaign and suffix != "campaigns/camp1":
                        self.assertEqual(self.provider.campaign["entity_status"], "PAUSED")
                    if len(self.provider.writes) > 1:
                        self.assertIn("campaign camp1", result.error)
                    if len(self.provider.writes) > 2:
                        self.assertIn("ad group group1", result.error)
                    self.provider.calls.clear()

    def test_created_association_id_retained_on_wrong_response_identity(self):
        approval = self.propose("launch_campaign", plan())
        original = self.provider._respond
        def wrong(method, path, params):
            response = original(method, path, params)
            if method == "POST" and path.endswith("/promoted_tweets"):
                self.provider.promoted[0]["tweet_id"] = "123"
            return response
        self.provider._respond = wrong
        result = self.approve(approval)
        self.assertIn("promoted post ad1", result.error)
        self.assertEqual(self.provider.campaign["entity_status"], "PAUSED")

    def test_configured_drift_and_hidden_caps_before_each_activation_fail_closed(self):
        mutations = [
            lambda p: p.campaign.update(budget_optimization="CAMPAIGN"),
            lambda p: p.campaign.update(standard_delivery=False),
            lambda p: p.campaign.update(daily_budget_amount_local_micro=10000000),
            lambda p: p.group.update(daily_budget_amount_local_micro=11000000),
            lambda p: p.group.update(total_budget_amount_local_micro=60000000),
            lambda p: p.group.update(standard_delivery=False),
            lambda p: p.group.pop("daily_budget_amount_local_micro"),
            lambda p: p.group.pop("total_budget_amount_local_micro"),
            lambda p: p.group.pop("standard_delivery"),
            lambda p: p.targets[0].update(targeting_value="3b77caf94bfc81fe"),
            lambda p: p.group.update(audience_expansion="BROAD"),
            lambda p: p.group.update(frequency_cap=5, duration_in_days=7),
            lambda p: p.group.update(frequency_cap=1),
            lambda p: p.group.update(duration_in_days=1),
            lambda p: p.campaign.update(total_budget_amount_local_micro=60000000),
            lambda p: p.group.update(start_time="2026-01-01T00:00:00Z"),
            lambda p: p.group.update(unknown_config="changed"),
            lambda p: p.promoted[0].update(approval_status="REJECTED"),
            lambda p: p.post.update(full_text="edited during execution"),
            lambda p: p.access.update(user_id="123"),
            lambda p: p.access.update(permissions=["ANALYST"]),
            lambda p: p.funding.update(able_to_fund=False),
        ]
        for after_child in (False, True):
            for mutate in mutations:
                with self.subTest(after_child=after_child, mutate=mutate):
                    self.provider = AdsProvider()
                    approval = self.propose("launch_campaign", plan())
                    original = self.provider._respond
                    def changing(method, path, params):
                        response = original(method, path, params)
                        trigger = method == "PUT" and path.endswith("/line_items/group1") if after_child else method == "POST" and path.endswith("/promoted_tweets")
                        if trigger:
                            mutate(self.provider)
                        return response
                    self.provider._respond = changing
                    self.assertIsInstance(self.approve(approval), ActionFailed)
                    self.assertEqual(self.provider.campaign["entity_status"], "PAUSED")
                    self.assertFalse(any(path.endswith("/campaigns/camp1") for _, path, _ in self.provider.writes))
                    if not after_child:
                        self.assertFalse(any(method == "PUT" for method, _, _ in self.provider.writes))
                    self.provider.calls.clear()

    def test_equivalent_read_representations_pass_both_activation_barriers(self):
        variants = (
            ("inherited funding", lambda p: p.group.update(funding_instrument_id=p.campaign["funding_instrument_id"])),
            ("integer strings", lambda p: p.group.update({key: str(p.group[key]) for key in tool.s.BUDGETS})),
            ("null parent settings", lambda p: p.campaign.update(daily_budget_amount_local_micro=None, total_budget_amount_local_micro=None, standard_delivery=None)),
            ("null optional fields", lambda p: (p.campaign.update(frequency_cap=None, duration_in_days=None), p.group.update(frequency_cap=None, duration_in_days=None, audience_expansion=None, bid_amount_local_micro=None))),
            ("manual creative", lambda p: p.group.update(creative_source="MANUAL", automatic_tweet_promotion=False)),
            ("default inclusion", lambda p: [row.pop("operator_type", None) for row in p.targets]),
            ("zero fractional seconds", lambda p: p.group.update(start_time=START.replace("Z", ".000Z"), end_time=END.replace("Z", ".000Z"))),
            ("same instant with offset", lambda p: p.group.update({key: datetime.strptime(p.group[key], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc).astimezone(timezone(timedelta(hours=1))).isoformat() for key in ("start_time", "end_time")})),
        )
        for after_child in (False, True):
            for label, mutate in variants:
                with self.subTest(after_child=after_child, variant=label):
                    self.provider = AdsProvider()
                    self.diagnostics.reset_mock()
                    approval = self.propose("launch_campaign", plan())
                    original = self.provider._respond
                    def changing(method, path, params):
                        response = original(method, path, params)
                        trigger = method == "PUT" and path.endswith("/line_items/group1") if after_child else method == "POST" and path.endswith("/promoted_tweets")
                        if trigger:
                            mutate(self.provider)
                        return response
                    self.provider._respond = changing
                    self.assertIsInstance(self.approve(approval), ApprovalExecuted)
                    self.assertEqual(self.provider.campaign["entity_status"], "ACTIVE")
                    self.assertEqual(len(self.provider.writes), 7)
                    self.diagnostics.assert_not_called()

    def test_normalization_keeps_changed_or_malformed_settings_blocked(self):
        mutations = (
            lambda p: p.group.update(funding_instrument_id="otherfund"),
            lambda p: p.group.update(automatic_tweet_promotion=0),
            lambda p: p.group.update(automatic_tweet_promotion="false"),
            lambda p: p.group.update(creative_source="AUTOMATIC"),
            lambda p: p.group.update(daily_budget_amount_local_micro=True),
            lambda p: p.group.update(total_budget_amount_local_micro=50000000.0),
            lambda p: p.group.update(total_budget_amount_local_micro="50000001"),
            lambda p: p.group.update(daily_budget_amount_local_micro=0),
            lambda p: p.group.update(bid_amount_local_micro=1000000),
            lambda p: p.group.update(bid_amount_local_micro="1000000"),
            lambda p: p.group.update(bid_amount_local_micro=0),
            lambda p: p.group.update(standard_delivery=False),
            lambda p: p.group.update(start_time=START.replace("Z", ".001Z")),
            lambda p: p.group.update(start_time=START.replace("Z", ".0000001Z")),
            lambda p: p.group.update(start_time=START.replace("Z", "+00:00:00.000001")),
            lambda p: p.group.update(start_time=START.removesuffix("Z")),
            lambda p: p.group.update(start_time=START.replace("Z", "+01:00")),
            lambda p: p.group.update(unknown_config=None),
            lambda p: p.targets[0].update(operator_type="NE"),
            lambda p: p.targets[0].pop("deleted"),
            lambda p: p.promoted[0].pop("deleted"),
        )
        for after_child in (False, True):
            for mutate in mutations:
                with self.subTest(after_child=after_child, mutate=mutate):
                    self.provider = AdsProvider()
                    self.diagnostics.reset_mock()
                    approval = self.propose("launch_campaign", plan())
                    original = self.provider._respond
                    def changing(method, path, params):
                        response = original(method, path, params)
                        trigger = method == "PUT" and path.endswith("/line_items/group1") if after_child else method == "POST" and path.endswith("/promoted_tweets")
                        if trigger:
                            mutate(self.provider)
                        return response
                    self.provider._respond = changing
                    self.assertIsInstance(self.approve(approval), ActionFailed)
                    self.assertEqual(self.provider.campaign["entity_status"], "PAUSED")
                    self.assertFalse(any(path.endswith("/campaigns/camp1") for _, path, _ in self.provider.writes))
                    self.diagnostics.assert_called_once()

    def test_activation_and_end_results_require_confirmed_provider_status(self):
        cases = (
            ("launch_campaign", "line_items/group1", {"entity_status": "PAUSED"}),
            ("launch_campaign", "line_items/group1", {"total_budget_amount_local_micro": 60000000}),
            ("launch_campaign", "line_items/group1", {"standard_delivery": False}),
            ("launch_campaign", "line_items/group1", {"funding_instrument_id": "otherfund"}),
            ("launch_campaign", "line_items/group1", {"bid_amount_local_micro": "1000000"}),
            ("launch_campaign", "campaigns/camp1", {"entity_status": "PAUSED"}),
            ("launch_campaign", "campaigns/camp1", {"total_budget_amount_local_micro": 60000000}),
            ("launch_campaign", "campaigns/camp1", {"standard_delivery": False}),
            ("end_campaign", "campaigns/camp1", {"entity_status": "ACTIVE"}),
            ("end_campaign", "campaigns/camp1", {"entity_status": None}),
            ("end_campaign", "campaigns/camp1", {"deleted": True}),
            ("end_campaign", "campaigns/camp1", {"deleted": None}),
        )
        for action, suffix, changes in cases:
            with self.subTest(action=action, suffix=suffix):
                self.provider = AdsProvider()
                self.diagnostics.reset_mock()
                values = plan() if action == "launch_campaign" else {"account_id": ACCOUNT_ID, "campaign_id": "camp1"}
                approval = self.propose(action, values)
                original = self.provider._respond
                def wrong_status(method, path, params):
                    response = original(method, path, params)
                    if method == "PUT" and path.endswith("/" + suffix):
                        response["data"].update(changes)
                    return response
                self.provider._respond = wrong_status
                result = self.approve(approval)
                self.assertIsInstance(result, ActionFailed)
                self.assertTrue(any(key in result.error for key in changes))
                self.assertEqual(len([call for call in self.provider.writes if call[0] == "PUT" and call[1].endswith("/" + suffix)]), 1)
                self.diagnostics.assert_called_once()
                if suffix.startswith("line_items"):
                    self.assertEqual(self.provider.campaign["entity_status"], "PAUSED")

    def test_auto_bid_amount_in_creation_reply_stops_before_child_writes(self):
        for amount in (0, 1000000, "1000000", True):
            with self.subTest(amount=amount):
                self.provider = AdsProvider()
                self.diagnostics.reset_mock()
                approval = self.propose("launch_campaign", plan())
                original = self.provider._respond
                def added_bid(method, path, params):
                    response = original(method, path, params)
                    if method == "POST" and path.endswith("/line_items"):
                        self.provider.group["bid_amount_local_micro"] = amount
                    return response
                self.provider._respond = added_bid
                result = self.approve(approval)
                self.assertIsInstance(result, ActionFailed)
                self.assertIn("bid_amount_local_micro", result.error)
                self.assertEqual(len(self.provider.writes), 2)
                self.assertEqual(self.provider.campaign["entity_status"], "PAUSED")
                self.diagnostics.assert_called_once()

    def test_snapshot_mismatch_reports_fields_once_before_each_activation(self):
        for after_child in (False, True):
            with self.subTest(after_child=after_child):
                self.provider = AdsProvider()
                self.diagnostics.reset_mock()
                approval = self.propose("launch_campaign", plan())
                original = self.provider._respond
                def changing(method, path, params):
                    response = original(method, path, params)
                    trigger = method == "PUT" and path.endswith("/line_items/group1") if after_child else method == "POST" and path.endswith("/promoted_tweets")
                    if trigger:
                        # Equivalent money representations must not crowd the useful
                        # diagnostic for the genuinely unknown configured field.
                        self.provider.group["daily_budget_amount_local_micro"] = str(self.provider.group["daily_budget_amount_local_micro"])
                        self.provider.group["unknown_config"] = "private configuration value"
                    return response
                self.provider._respond = changing
                result = self.approve(approval)
                self.assertIsInstance(result, ActionFailed)
                self.assertIn("different from its creation response", result.error)
                self.assertEqual(self.provider.campaign["entity_status"], "PAUSED")
                self.assertEqual(self.provider.group["entity_status"], "ACTIVE" if after_child else "PAUSED")
                self.assertFalse(any(path.endswith("/campaigns/camp1") for _, path, _ in self.provider.writes))
                self.diagnostics.assert_called_once()
                context = self.diagnostics.call_args.args[0]["context"]
                self.assertEqual(context["verification_comparison"], "creation_to_active_child_readback" if after_child else "creation_to_paused_readback")
                self.assertEqual(context["verification_difference_1"], "ad_group.unknown_config: MISSING -> STRING")
                self.assertNotIn("verification_difference_2", context)
                self.assertFalse(context["verification_differences_truncated"])
                self.assertIn("create campaign camp1", context["confirmed_resources"])
                self.assertIn("promoted post ad1", context["confirmed_resources"])
                self.assertNotIn("private configuration value", json.dumps(context))

    def test_parent_activation_unknown_drift_is_terminal_and_may_be_live(self):
        approval = self.propose("launch_campaign", plan())
        original = self.provider._respond
        def changed(method, path, params):
            response = original(method, path, params)
            if method == "PUT" and path.endswith("/campaigns/camp1"):
                self.provider.campaign["unknown_config"] = "private configuration value"
            return response
        self.provider._respond = changed
        result = self.approve(approval)
        self.assertIsInstance(result, ActionFailed)
        self.assertIn("Delivery may be active", result.error)
        self.assertEqual(self.provider.campaign["entity_status"], "ACTIVE")
        self.assertEqual(len(self.provider.writes), 7)
        self.diagnostics.assert_called_once()
        context = self.diagnostics.call_args.args[0]["context"]
        self.assertEqual(context["verification_comparison"], "creation_to_active_parent_response")
        self.assertEqual(context["verification_difference_1"], "campaign.unknown_config: MISSING -> STRING")
        self.assertNotIn("private configuration value", json.dumps(context))

    def test_role_order_is_stable_but_membership_changes_still_require_approval(self):
        for changed in (False, True):
            with self.subTest(changed=changed):
                self.provider = AdsProvider()
                self.provider.access["permissions"] = ["AD_MANAGER", "ACCOUNT_ADMIN"]
                approval = self.propose("launch_campaign", plan())
                self.provider.access["permissions"] = ["ACCOUNT_ADMIN", "AD_MANAGER"] if not changed else ["AD_MANAGER"]
                result = self.approve(approval)
                if changed:
                    self.assertIsInstance(result, ActionFailed)
                    self.assertEqual(self.provider.writes, [])
                else:
                    self.assertIsInstance(result, ApprovalExecuted)

    def test_reference_changes_identify_fields_without_echoing_creative_values(self):
        for stage in ("before launch", "paused", "active child"):
            with self.subTest(stage=stage):
                self.provider = AdsProvider()
                self.diagnostics.reset_mock()
                approval = self.propose("launch_campaign", plan())
                if stage == "before launch":
                    self.provider.post["full_text"] = "private edited creative"
                original = self.provider._respond
                def changing(method, path, params):
                    response = original(method, path, params)
                    if stage == "paused" and method == "POST" and path.endswith("/promoted_tweets") or stage == "active child" and method == "PUT" and path.endswith("/line_items/group1"):
                        self.provider.post["full_text"] = "private edited creative"
                    return response
                self.provider._respond = changing
                self.assertIsInstance(self.approve(approval), ActionFailed)
                if stage == "before launch":
                    self.assertEqual(self.provider.writes, [])
                else:
                    self.assertEqual(self.provider.campaign["entity_status"], "PAUSED")
                self.diagnostics.assert_called_once()
                context = self.diagnostics.call_args.args[0]["context"]
                self.assertIn("post.content_sha256: STRING -> STRING", json.dumps(context))
                self.assertNotIn("private edited creative", json.dumps(context))
                self.assertNotIn("Build with Kern", json.dumps(context))

    def test_snapshot_difference_metadata_never_echoes_values_or_hostile_keys(self):
        before = {"name": "private name", "media": {"url": "https://example.com/private?token=credential"}, "targeting": [{"targeting_value": "private phrase"}]}
        after = {"name": "other private name", "media": {"url": "https://example.com/other?token=othercredential"}, "targeting": [{"targeting_value": None}], "https://private.example/secret": "private value", "access_token": "credential"}
        context = tool._difference_context(before, after, "creation_to_paused_readback")
        serialized = json.dumps(context)
        for sensitive in ("private", "credential", "https://", "access_token"):
            self.assertNotIn(sensitive, serialized)
        self.assertIn("targeting[0].targeting_value: STRING -> NULL", serialized)
        self.assertIn("other_field: MISSING -> STRING", serialized)
        deep_before, deep_after = 0, 1
        for _ in range(10):
            deep_before, deep_after = {"nested": deep_before}, {"nested": deep_after}
        cases = (
            ({}, {f"field_{index}": "value" for index in range(100)}),
            ([0] * 64, [0] * 63 + [1]),
            (deep_before, deep_after),
        )
        for before, after in cases:
            with self.subTest(after=after):
                context = tool._difference_context(before, after, "creation_to_paused_readback")
                self.assertLessEqual(len(context), 10)
                self.assertLessEqual(len(json.dumps(context).encode()), 4096)
                self.assertTrue(all(not isinstance(value, str) or len(value.encode()) <= 512 for value in context.values()))
                self.assertTrue(context["verification_differences_truncated"])

    def test_known_pending_creative_configures_active_without_claiming_delivery(self):
        approval = self.propose("launch_campaign", plan())
        self.assertIn("without another Kern approval", approval.summary)
        self.assertIn("blocked until X accepts", approval.payload["delivery"]["provider_review"])
        original = self.provider._respond
        def pending(method, path, params):
            response = original(method, path, params)
            if method == "POST" and path.endswith("/promoted_tweets"):
                self.provider.promoted[0]["approval_status"] = "PENDING"
            return response
        self.provider._respond = pending
        result = self.approve(approval)
        self.assertIsInstance(result, ApprovalExecuted)
        self.assertIn("configured campaign and ad group ACTIVE", result.message)
        self.assertIn("delivery is blocked until X accepts", result.message)
        self.assertIn("not proof of delivery", result.message)
        self.assertEqual(len(self.provider.writes), 7)

    def test_only_pending_to_accepted_review_transition_is_allowed(self):
        for initial, final in (("PENDING", "ACCEPTED"), ("ACCEPTED", "PENDING"), ("PENDING", "REJECTED"), ("PENDING", None), ("PENDING", "UNKNOWN")):
            self.provider = AdsProvider()
            approval = self.propose("launch_campaign", plan())
            original = self.provider._respond
            def review(method, path, params):
                response = original(method, path, params)
                if method == "POST" and path.endswith("/promoted_tweets"):
                    self.provider.promoted[0]["approval_status"] = initial
                if method == "PUT" and path.endswith("/line_items/group1"):
                    self.provider.promoted[0]["approval_status"] = final
                return response
            self.provider._respond = review
            result = self.approve(approval)
            if initial == "PENDING" and final == "ACCEPTED":
                self.assertIsInstance(result, ApprovalExecuted)
                self.assertIn("Last observed X review ACCEPTED", result.message)
            else:
                self.assertIsInstance(result, ActionFailed)
                self.assertEqual(self.provider.campaign["entity_status"], "PAUSED")
            self.provider.calls.clear()

    def test_repeated_review_after_pending_to_accepted_never_activates_parent(self):
        approval = self.propose("launch_campaign", plan())
        original = self.provider._respond
        def reviewed(method, path, params):
            response = original(method, path, params)
            if method == "POST" and path.endswith("/promoted_tweets"):
                self.provider.promoted[0]["approval_status"] = "PENDING"
            if method == "GET" and path.endswith("/promoted_tweets"):
                self.provider.promoted[0]["approval_status"] = "ACCEPTED" if self.provider.group["entity_status"] == "PAUSED" else "PENDING"
            return response
        self.provider._respond = reviewed
        self.assertIsInstance(self.approve(approval), ActionFailed)
        self.assertEqual(self.provider.campaign["entity_status"], "PAUSED")

    def test_unknown_missing_or_rejected_initial_review_leaves_parent_paused(self):
        for status in (None, "UNKNOWN", "REJECTED"):
            self.provider = AdsProvider()
            approval = self.propose("launch_campaign", plan())
            original = self.provider._respond
            def review(method, path, params):
                response = original(method, path, params)
                if method == "POST" and path.endswith("/promoted_tweets"):
                    self.provider.promoted[0]["approval_status"] = status
                return response
            self.provider._respond = review
            result = self.approve(approval)
            self.assertIsInstance(result, ActionFailed)
            self.assertEqual(self.provider.campaign["entity_status"], "PAUSED")
            self.assertEqual(len(self.provider.writes), 5)
            self.provider.calls.clear()

    def test_each_verification_read_failure_leaves_parent_paused(self):
        paths = ("campaigns/camp1", "line_items", "line_items/group1", "targeting_criteria", "promoted_tweets", "authenticated_user_access", "funding_instruments/fund1", "tweets")
        for path_suffix in paths:
            for after_child in (False, True):
                with self.subTest(path=path_suffix, after_child=after_child):
                    self.provider = AdsProvider()
                    approval = self.propose("launch_campaign", plan())
                    original = self.provider._respond
                    def fail_read(method, path, params):
                        response = original(method, path, params)
                        trigger = method == "PUT" and path.endswith("/line_items/group1") if after_child else method == "POST" and path.endswith("/promoted_tweets")
                        if trigger:
                            self.provider.fail = ("GET", f"/accounts/{ACCOUNT_ID}/{path_suffix}")
                        return response
                    self.provider._respond = fail_read
                    result = self.approve(approval)
                    self.assertIsInstance(result, ActionFailed)
                    self.assertIn("Confirmed:", result.error)
                    self.assertEqual(self.provider.campaign["entity_status"], "PAUSED")
                    self.assertFalse(any(path.endswith("/campaigns/camp1") for _, path, _ in self.provider.writes))
                    self.provider.calls.clear()

    def test_later_targeting_write_failure_retains_earlier_criterion_id(self):
        approval = self.propose("launch_campaign", plan())
        original = self.provider._respond
        def first_target(method, path, params):
            response = original(method, path, params)
            if method == "POST" and path.endswith("/targeting_criteria"):
                self.provider.fail = (method, path)
            return response
        self.provider._respond = first_target
        result = self.approve(approval)
        self.assertIsInstance(result, ActionFailed)
        self.assertIn("targeting criterion target1", result.error)
        self.assertEqual(len(self.provider.targets), 1)
        self.assertEqual(self.provider.campaign["entity_status"], "PAUSED")

    def test_incomplete_readback_or_extra_ad_groups_cannot_activate(self):
        for more in (False, True):
            self.provider = AdsProvider()
            approval = self.propose("launch_campaign", plan())
            original = self.provider._respond
            def incomplete(method, path, params):
                response = original(method, path, params)
                if method == "POST" and path.endswith("/promoted_tweets"):
                    if more:
                        self.provider.extra_groups = [{"id": "group2", "campaign_id": "camp1"}]
                    else:
                        self.provider.next_cursor = "nextpage"
                return response
            self.provider._respond = incomplete
            self.assertIsInstance(self.approve(approval), ActionFailed)
            self.assertEqual(self.provider.campaign["entity_status"], "PAUSED")
            self.assertFalse(any(method == "PUT" for method, _, _ in self.provider.writes))
            self.provider.calls.clear()

    def test_derived_delivery_status_changes_do_not_block_exact_activation(self):
        approval = self.propose("launch_campaign", plan())
        original = self.provider._respond
        def activated(method, path, params):
            response = original(method, path, params)
            if method == "PUT" and path.endswith("/line_items/group1"):
                self.provider.group.update(effective_status="PAUSED", servable=False, reasons_not_servable=["PAUSED_CAMPAIGN"], updated_at="later")
            return response
        self.provider._respond = activated
        self.assertIsInstance(self.approve(approval), ApprovalExecuted)
        self.assertEqual(self.provider.campaign["entity_status"], "ACTIVE")

    def test_end_arbitrary_campaign_ignores_settings_and_volatile_fields(self):
        self.provider.extra_groups = [{"id": "group2"}]
        approval = self.propose("end_campaign", {"account_id": ACCOUNT_ID, "campaign_id": "camp1"})
        self.provider.campaign.update(entity_status="ACTIVE", effective_status="ACTIVE", servable=True, reasons_not_servable=[], total_budget_amount_local_micro=90000000, name="Externally renamed")
        self.provider.account["name"] = "Renamed advertiser"
        result = self.approve(approval)
        self.assertIsInstance(result, ApprovalExecuted)
        self.assertIn("reporting retained", result.message)
        self.assertIn("no Kern resume or permanent deletion", result.message)
        self.assertEqual(self.provider.campaign["entity_status"], "PAUSED")
        self.assertEqual(len(self.provider.writes), 1)
        self.assertFalse(any(path.endswith("/line_items") for _, path, _ in self.provider.calls))

    def test_end_ignores_auxiliary_serving_fields_at_proposal_and_execution(self):
        for fields in ({"effective_status": "unexpected provider text"}, {"servable": "false"},
                       {"reasons_not_servable": [None]}, {"reasons_not_servable": {"unexpected": "shape"}}):
            with self.subTest(fields=fields):
                self.provider = AdsProvider()
                self.provider.campaign.update(entity_status="ACTIVE", **fields)
                approval = self.propose("end_campaign", {"account_id": ACCOUNT_ID, "campaign_id": "camp1"})
                for key in ("effective_status", "servable", "reasons_not_servable"):
                    self.assertNotIn(key, approval.payload["campaign"])
                self.provider.campaign.update(effective_status="another unexpected status", servable=0,
                                              reasons_not_servable="malformed after approval")
                result = self.approve(approval)
                self.assertIsInstance(result, ApprovalExecuted)
                self.assertEqual(self.provider.campaign["entity_status"], "PAUSED")
                self.assertEqual(len(self.provider.writes), 1)
                self.assertEqual(self.provider.writes[0][2], {"entity_status": "PAUSED"})

    def test_end_rechecks_role_user_campaign_account_and_credentials(self):
        for change in (lambda p: p.access.update(permissions=["ANALYST"]), lambda p: p.access.update(user_id="123"), lambda p: p.campaign.update(id="another1"), lambda p: p.account.update(deleted=True)):
            self.provider = AdsProvider()
            approval = self.propose("end_campaign", {"account_id": ACCOUNT_ID, "campaign_id": "camp1"})
            change(self.provider)
            self.assertIsInstance(self.approve(approval), ActionFailed)
            self.assertEqual(self.provider.writes, [])
        self.provider = AdsProvider()
        approval = self.propose("end_campaign", {"account_id": ACCOUNT_ID, "campaign_id": "camp1"})
        self.api.config["X_ADS_ACCESS_TOKEN"] = "replacement"
        self.assertIn("credentials changed", self.approve(approval).error)
        self.assertEqual(self.provider.writes, [])

    def test_removed_writes_and_resume_existing_inputs_are_rejected(self):
        for action in ("create_paused_campaign", "pause_campaign", "update_campaign"):
            self.assertIsInstance(self.execute(action, {}), ActionFailed)
            self.assertIsNone(MANIFEST.action(action))
        self.assertIsInstance(self.execute("launch_campaign", {"account_id": ACCOUNT_ID, "campaign_id": "camp1", "promotable_user_id": "prom1"}), ActionFailed)
        self.assertEqual(self.provider.writes, [])
        self.assertEqual(len(MANIFEST.actions), 16)
        self.assertEqual({a.id for a in MANIFEST.actions if a.approval == "operator"}, {"launch_campaign", "end_campaign"})

    def test_legacy_pending_resume_approval_cannot_activate(self):
        legacy = self.api.approvals.request(action_id="launch_campaign", summary="Legacy existing campaign launch",
            payload={"account_id": ACCOUNT_ID, "campaign_id": "camp1", "promotable_user_id": "prom1", "credential_binding": transport.Client(self.api).binding})
        result = self.approve(self.api.approvals.approve(legacy.approval_id))
        self.assertIsInstance(result, ActionFailed)
        self.assertEqual(self.provider.writes, [])
        self.assertEqual(self.provider.campaign["entity_status"], "PAUSED")

    def test_invalid_names_caps_dates_targeting_options_and_unknown_fields(self):
        invalid = [{"name": " "}, {"name": "a" * 256}, {"name": "line\nfeed"}, {"daily_budget_amount_local_micro": "01"}, {"daily_budget_amount_local_micro": "60000000"}, {"bid_amount_local_micro": "1000000"}, {"total_budget_amount_local_micro": "1000000000001"}, {"start_time": "2026-02-30T00:00:00Z"}, {"end_time": "2000-01-01T00:00:00Z"}, {"targeting": None}, {"targeting": [{"type": "LOCATION", "value": "invalid"}]}, {"targeting": [{"type": "LOCATION", "value": GEO, "extra": True}]}, {"targeting": [{"type": "LOCATION", "value": GEO}] * 2}, {"targeting": [{"type": "SIMILAR_TO_FOLLOWERS_OF_USER", "value": "@infiloop"}]}, {"targeting": [{"type": "SIMILAR_TO_FOLLOWERS_OF_USER", "value": "0123"}]}, {"targeting": [{"type": "SIMILAR_TO_FOLLOWERS_OF_USER", "value": "1" * 26}]}, {"targeting": [{"type": "FOLLOWERS_OF_USER", "value": "123"}]}, {"targeting": [{"type": "PHRASE_KEYWORD", "value": str(i)} for i in range(21)]}, {"objective": "WEBSITE_CONVERSIONS"}, {"audience_expansion": "NONE"}, {"audience_expansion": None}, {"extra": "secret"}]
        for changes in invalid:
            with self.subTest(changes=changes):
                self.assertIsInstance(self.execute("launch_campaign", plan(**changes)), ActionFailed)
        self.assertEqual(self.provider.writes, [])
        self.assertEqual(self.api.approvals.records, {})

    def test_unicode_summary_and_bounded_payload(self):
        self.provider.account["name"] = "広告😀" * 50
        approval = self.propose("launch_campaign", plan(name="😀" * 255, targeting=[]))
        self.assertLessEqual(len(approval.summary.encode("utf-8")), 500)
        self.assertIn("Worldwide, no location restriction", approval.summary)
        self.assertLess(len(json.dumps(approval.payload).encode()), 65536)

    def test_read_query_and_cursor_are_guarded_before_egress(self):
        for action, values in (("lookup_targeting", {"kind": "LOCATION", "query": "call +1 415 555 2671"}), ("list_accounts", {"cursor": "alice@example.com"})):
            self.provider.calls.clear()
            result = self.execute(action, values)
            self.assertIsInstance(result, ActionFailed)
            self.assertEqual(self.provider.calls, [])
        self.assertIsInstance(self.execute("list_accounts", {"cursor": "6by4n4"}), ActionExecuted)
        self.assertEqual(self.provider.calls[-1][2]["cursor"], "6by4n4")

    def test_read_pagination_is_explicit_and_bounded(self):
        self.provider.next_cursor = "6by4n4"
        result = self.execute("list_accounts", {"count": 1})
        self.assertEqual(result.result["next_cursor"], "6by4n4")
        self.assertEqual(len(self.provider.calls), 1)
        self.assertIsInstance(self.execute("list_accounts", {"count": 51}), ActionFailed)
        self.assertIsInstance(self.execute("list_accounts", {"count": True}), ActionFailed)

    def test_performance_micros_and_missing_metrics_are_not_zero(self):
        result = self.execute("get_performance", {"account_id": ACCOUNT_ID, "campaign_id": "camp1", "start_time": "2026-09-01T07:00:00Z", "end_time": "2026-09-02T07:00:00Z"})
        self.assertEqual(result.result["metrics"]["billed_charge_local_micro"], "1250000")
        self.assertEqual(result.result["metrics"]["engagements"], 7)
        self.assertIsNone(result.result["metrics"]["likes"])
        self.assertIsNone(result.result["metrics"]["url_clicks"])
        self.assertEqual(self.provider.calls[-1][2]["granularity"], "TOTAL")
        self.assertEqual(self.api.costs.calls, [])

    def test_serving_fields_survive_campaign_and_group_read_projections(self):
        fields = {"effective_status": "PAUSED", "servable": False, "reasons_not_servable": ["PAUSED_BY_ADVERTISER", "INCOMPLETE"]}
        self.provider.campaign.update(fields)
        self.provider.group.update(fields)
        for action, values in (("list_campaigns", {"account_id": ACCOUNT_ID}),
                               ("get_campaign", {"account_id": ACCOUNT_ID, "campaign_id": "camp1"}),
                               ("get_ad_group", {"account_id": ACCOUNT_ID, "line_item_id": "group1"})):
            with self.subTest(action=action):
                result = self.execute(action, values)
                assert_matches_output_schema(self, MANIFEST, action, result)
                rows = result.result.get("campaigns", result.result.get("ad_groups", [result.result.get("ad_group")]))
                if action == "get_campaign":
                    rows = [result.result["campaign"], *rows]
                for row in rows:
                    for key, value in fields.items():
                        self.assertEqual(row[key], value)
                    self.assertFalse(row["reasons_not_servable_truncated"])
        self.assertEqual(self.provider.writes, [])

    def test_serving_fields_preserve_unknown_empty_and_bounded_codes(self):
        for fields, expected in (({}, {"effective_status": None, "servable": None, "reasons_not_servable": None}),
                                 ({"effective_status": None, "servable": None, "reasons_not_servable": None}, {"effective_status": None, "servable": None, "reasons_not_servable": None}),
                                 ({"effective_status": "RUNNING", "servable": True, "reasons_not_servable": []}, {"effective_status": "RUNNING", "servable": True, "reasons_not_servable": []})):
            with self.subTest(fields=fields):
                self.provider.campaign = {key: value for key, value in self.provider.campaign.items() if key not in expected}
                self.provider.campaign.update(fields)
                result = self.execute("get_campaign", {"account_id": ACCOUNT_ID, "campaign_id": "camp1"})
                assert_matches_output_schema(self, MANIFEST, "get_campaign", result)
                for key, value in expected.items():
                    self.assertEqual(result.result["campaign"][key], value)
                self.assertFalse(result.result["campaign"]["reasons_not_servable_truncated"])
        self.provider.campaign["reasons_not_servable"] = ["FUTURE_REASON_" + str(index) for index in range(33)]
        result = self.execute("get_campaign", {"account_id": ACCOUNT_ID, "campaign_id": "camp1"})
        assert_matches_output_schema(self, MANIFEST, "get_campaign", result)
        self.assertEqual(len(result.result["campaign"]["reasons_not_servable"]), 32)
        self.assertTrue(result.result["campaign"]["reasons_not_servable_truncated"])

    def test_malformed_serving_fields_fail_without_echoing_values(self):
        for key, value in (("servable", 0), ("servable", "false"), ("effective_status", "secret@example.com"),
                           ("effective_status", "A" * 65), ("reasons_not_servable", "SECRET_TOKEN"),
                           ("reasons_not_servable", [None]), ("reasons_not_servable", ["secret@example.com"])):
            with self.subTest(key=key, value=value):
                self.provider = AdsProvider()
                self.diagnostics.reset_mock()
                self.provider.group[key] = value
                result = self.execute("get_ad_group", {"account_id": ACCOUNT_ID, "line_item_id": "group1"})
                self.assertIsInstance(result, ActionFailed)
                self.assertIn(key, result.error)
                self.assertNotIn("secret@example.com", result.error)
                self.assertNotIn("SECRET_TOKEN", result.error)
                self.diagnostics.assert_called_once()
                self.assertEqual(self.provider.writes, [])

    def test_malformed_performance_values_fail_once_with_metric_and_placement(self):
        invalid = ([1, 2], [], 1, "secret@example.com", [True], [-1], ["secret@example.com"], [float("inf")], [float("nan")], [{}])
        for placement in ("ALL_ON_TWITTER", "SPOTLIGHT", "TREND"):
            for key in ("impressions", "billed_charge_local_micro"):
                for value in invalid:
                    with self.subTest(placement=placement, key=key, value=value):
                        self.provider = AdsProvider()
                        self.diagnostics.reset_mock()
                        metrics = self.provider.metrics if placement == "ALL_ON_TWITTER" else self.provider.metrics_by_placement[placement]
                        metrics[key] = value
                        result = self.execute("get_performance", {"account_id": ACCOUNT_ID, "campaign_id": "camp1", "start_time": "2026-09-01T00:00:00Z", "end_time": "2026-09-02T00:00:00Z"})
                        self.assertIsInstance(result, ActionFailed)
                        self.assertIn(key, result.error)
                        self.assertIn(placement, result.error)
                        self.assertNotIn("secret@example.com", result.error)
                        self.diagnostics.assert_called_once()
                        stats = [call for call in self.provider.calls if call[1].startswith("/stats/")]
                        self.assertEqual(len(stats), ("ALL_ON_TWITTER", "SPOTLIGHT", "TREND").index(placement) + 1)
                        self.assertEqual(self.provider.writes, [])

    def test_performance_distinguishes_null_from_reported_zero(self):
        for unavailable in (None, [None]):
            self.provider.metrics = {"impressions": [0], "engagements": unavailable, "billed_charge_local_micro": [0]}
            result = self.execute("get_performance", {"account_id": ACCOUNT_ID, "campaign_id": "camp1", "start_time": "2026-09-01T00:00:00Z", "end_time": "2026-09-02T00:00:00Z"})
            assert_matches_output_schema(self, MANIFEST, "get_performance", result)
            self.assertEqual(result.result["metrics"]["impressions"], 0)
            self.assertEqual(result.result["metrics"]["billed_charge_local_micro"], "0")
            self.assertIsNone(result.result["metrics"]["engagements"])

    def test_empty_analytics_rows_are_missing_and_nonfinite_totals_fail(self):
        original = self.provider._respond
        def empty_stats(method, path, params):
            if path.startswith("/stats/"):
                return {"data": []}
            return original(method, path, params)
        self.provider._respond = empty_stats
        values = {"account_id": ACCOUNT_ID, "campaign_id": "camp1", "start_time": "2026-09-01T00:00:00Z", "end_time": "2026-09-02T00:00:00Z"}
        result = self.execute("get_performance", values)
        assert_matches_output_schema(self, MANIFEST, "get_performance", result)
        self.assertTrue(all(value is None for value in result.result["metrics"].values()))
        self.provider._respond = original
        self.provider.metrics["impressions"] = [1e308]
        self.provider.metrics_by_placement["SPOTLIGHT"]["impressions"] = [1e308]
        self.diagnostics.reset_mock()
        result = self.execute("get_performance", values)
        self.assertIsInstance(result, ActionFailed)
        self.assertIn("aggregate metric impressions", result.error)
        self.diagnostics.assert_called_once()

    def test_performance_aggregates_all_placements_and_returns_breakdown(self):
        self.provider.metrics_by_placement = {"SPOTLIGHT": {"impressions": [25], "engagements": [3], "billed_charge_local_micro": [2500000]}, "TREND": {"impressions": [15], "engagements": [2], "billed_charge_local_micro": [750000]}}
        result = self.execute("get_performance", {"account_id": ACCOUNT_ID, "campaign_id": "camp1", "start_time": "2026-09-01T00:00:00Z", "end_time": "2026-09-02T00:00:00Z"})
        self.assertEqual(result.result["metrics"]["billed_charge_local_micro"], "4500000")
        self.assertEqual(result.result["metrics"]["engagements"], 12)
        self.assertEqual(result.result["metrics"]["impressions"], 140)
        self.assertIsNone(result.result["metrics"]["likes"])
        buckets = result.result["placement_metrics"]
        self.assertEqual([row["placement"] for row in buckets], ["ALL_ON_TWITTER", "SPOTLIGHT", "TREND"])
        self.assertEqual(buckets[1]["metrics"]["billed_charge_local_micro"], "2500000")
        self.assertEqual([params["placement"] for method, path, params in self.provider.calls if path.startswith("/stats/")], ["ALL_ON_TWITTER", "SPOTLIGHT", "TREND"])
        assert_matches_output_schema(self, MANIFEST, "get_performance", result)

    def test_performance_preserves_empty_buckets_and_fails_incomplete_reads(self):
        values = {"account_id": ACCOUNT_ID, "campaign_id": "camp1", "start_time": "2026-09-01T00:00:00Z", "end_time": "2026-09-02T00:00:00Z"}
        self.provider.metrics = {}
        result = self.execute("get_performance", values)
        self.assertTrue(all(value is None for value in result.result["metrics"].values()))
        self.assertTrue(all(value is None for row in result.result["placement_metrics"] for value in row["metrics"].values()))
        original = self.provider._respond
        def failing(method, path, params):
            if path.startswith("/stats/") and params["placement"] == "TREND":
                raise WebRequestError("temporarily unavailable", status=503)
            return original(method, path, params)
        self.provider._respond = failing
        self.assertIsInstance(self.execute("get_performance", values), ActionFailed)

    def test_performance_time_window_and_whole_hour_validation(self):
        for end in ("2026-09-09T00:00:00Z", "2026-09-01T00:00:00Z", "2026-09-02T00:01:00Z"):
            result = self.execute("get_performance", {"account_id": ACCOUNT_ID, "campaign_id": "camp1", "start_time": "2026-09-01T00:00:00Z", "end_time": end})
            self.assertIsInstance(result, ActionFailed)

    def test_errors_do_not_disclose_raw_provider_bodies(self):
        self.provider.fail = ("GET", "/accounts")
        result = self.execute("list_accounts", {})
        self.assertIsInstance(result, ActionFailed)
        self.assertNotIn("secret", result.error)
        self.assertEqual(len(self.provider.calls), 1)

    def test_manifests_register_and_unknown_nested_fields_are_rejected(self):
        self.assertIs(tools_host.BUNDLED_TOOLS["x_ads"], x_ads.BUNDLED_TOOL)
        for action in MANIFEST.actions:
            self.assertEqual(tools_host.unsupported_schema_error(action.input_schema), "")
            if action.approval == "direct":
                self.assertEqual(tools_host.unsupported_schema_error(action.output_schema), "")
            else:
                self.assertEqual(action.output_schema, {})
        self.assertTrue(tools_host.validate_against_schema(plan(targeting=[{"type": "LOCATION", "value": GEO, "unreviewed": "x"}]), MANIFEST.action("launch_campaign").input_schema))


class OAuthSigningTest(unittest.TestCase):
    def test_published_oauth_photo_example_signature(self):
        header = transport.authorization_header("GET", "http://photos.example.net/photos", {"file": "vacation.jpg", "size": "original"},
            ("dpf43f3p2l4k3l03", "kd94hf93k423kf44", "nnch734d00sl2jdk", "pfkkdhi9sl3r4s00"), nonce="kllo9940pd9333jh", timestamp=1191242096)
        self.assertIn('oauth_signature="tR3%2BTy81lMeYAr%2FFid0kMTYa%2FWM%3D"', header)

    def test_encoded_sorted_unicode_form_params_have_one_exact_signature(self):
        keys = ("consumer", "consumer/secret", "access", "token&secret")
        a = transport.authorization_header("POST", transport.BASE_URL + "/accounts/test/campaigns", {"name": "広告 + &", "entity_status": "PAUSED"}, keys, nonce="n", timestamp=1)
        b = transport.authorization_header("POST", transport.BASE_URL + "/accounts/test/campaigns", {"entity_status": "PAUSED", "name": "広告 + &"}, keys, nonce="n", timestamp=1)
        self.assertEqual(a, b)
        c = transport.authorization_header("POST", transport.BASE_URL + "/accounts/test/campaigns", {"entity_status": "PAUSED", "name": "広告   &"}, keys, nonce="n", timestamp=1)
        self.assertNotEqual(a, c)
