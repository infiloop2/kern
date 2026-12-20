"""X Ads reporting uses a mock API and bounded in-memory report fixtures."""

import copy
import gzip
import io
import json
import unittest
import urllib.parse
import urllib.request
from email.message import Message
from unittest.mock import patch

from host.tools import x_ads
from host.tools.results import ActionFailed
from host.tools.x_ads import analytics, api
from host.tools.x_ads.manifest import MANIFEST
from test_tools import assert_matches_output_schema
from test_tools_x_ads import ACCOUNT_ID, AdsProvider, GEO, host_api

WINDOW = {"account_id": ACCOUNT_ID, "campaign_id": "camp1",
          "start_time": "2026-09-01T00:00:00Z", "end_time": "2026-09-02T00:00:00Z"}
JOB_ID = "1120829647711653888"
JOB_PATH = f"/stats/jobs/accounts/{ACCOUNT_ID}"
URL = f"https://ton.twimg.com/advertiser-api-async-analytics/stats_job_{JOB_ID}.json.gz"
FILTERS = {**WINDOW, "segmentation_type": "REGIONS", "country": GEO}
READ = {**FILTERS, "job_id": JOB_ID}


class AnalyticsTest(unittest.TestCase):
    def setUp(self):
        self.host = host_api()
        self.provider = AdsProvider()
        self.enterContext(patch.object(api, "json_request", side_effect=self.provider.json_request))
        self.download = self.enterContext(patch.object(analytics, "request_bytes"))
        self.diagnostics = self.enterContext(patch("host.tools.shared.ads_diagnostics.host_errors.emit_record"))
        self.scope = {
            "entity": "CAMPAIGN", "entity_ids": ["camp1"], "granularity": "TOTAL", "placement": "ALL_ON_TWITTER",
            "metric_groups": ["BILLING", "ENGAGEMENT", "VIDEO"], "segmentation_type": "REGIONS", "country": GEO,
            "start_time": "2026-09-01T00:00:00+00:00", "end_time": WINDOW["end_time"],
        }
        self.job = {**self.scope, "id": int(JOB_ID), "id_str": JOB_ID, "account_id": ACCOUNT_ID, "status": "SUCCESS", "url": URL}
        self.reach = {"data": [{"id": "camp1", "total_audience_reach": 90, "average_frequency": 1.2}]}
        self.items = [{"segment": {"segment_name": "California", "segment_value": "ca"},
                       "metrics": {"video_content_starts": [50], "video_views_100": [10], "follows": [0]}}]
        self.report = {"request": {"params": self.scope}, "data": [{"id": "camp1", "id_data": self.items}]}
        original = self.provider._respond

        def respond(method, path, params):
            if path == JOB_PATH:
                if method == "POST":
                    return {"data": {**self.job, "status": "PROCESSING", "url": None}}
                self.assertEqual((method, params), ("GET", {"job_ids": JOB_ID}))
                return {"data": [self.job], "next_cursor": "123"}
            if path == f"/stats/accounts/{ACCOUNT_ID}/reach/campaigns":
                self.assertEqual((method, params), ("GET", {"campaign_ids": "camp1",
                                 "start_time": WINDOW["start_time"], "end_time": WINDOW["end_time"]}))
                return self.reach
            return original(method, path, params)

        self.provider._respond = respond

    def call(self, action, values, *, fail=False):
        result = x_ads.BUNDLED_TOOL.execute(action, values, self.host)
        if fail:
            self.assertIsInstance(result, ActionFailed)
            self.assertNotIn("private", result.error)
            return result.error
        assert_matches_output_schema(self, MANIFEST, action, result)
        self.assertNotIn("twimg.com", str(result.result))
        return result.result

    def test_video_and_cost_ratios_from_totals(self):
        self.provider.metrics.update(video_content_starts=[50], video_views_25=[35], video_views_50=[25],
                                     video_views_75=[20], video_views_100=[10], video_total_views=[40],
                                     video_3s100pct_views=[27], video_6s_views=[24], video_15s_views=[15],
                                     video_cta_clicks=[1], billed_engagements=[39], follows=[2])
        result = self.call("get_performance", WINDOW)
        self.assertEqual(result["ratios"], {"view_rate": .4, "completion_rate_per_start": .2,
                         "follows_per_impression": .02, "cost_per_view": .03125,
                         "cost_per_completion": .125, "cost_per_follow": .625})
        for name, series in self.provider.metrics.items():
            self.assertEqual(result["metrics"][name], str(series[0]) if name == "billed_charge_local_micro" else series[0])
        self.provider.metrics_by_placement["TREND"] = {"impressions": [50], "video_total_views": [5],
                                                       "billed_charge_local_micro": [1000000]}
        ratios = self.call("get_performance", WINDOW)["ratios"]
        self.assertEqual(ratios["view_rate"], .3)
        self.assertEqual(ratios["cost_per_view"], .05)
        self.assertIsNone(ratios["cost_per_follow"])
        self.assertIsNone(ratios["cost_per_completion"])
        self.assertEqual(self.provider.writes, [])

    def test_missing_zero_and_bad_milestones(self):
        self.provider.metrics.update(video_content_starts=[0], video_views_100=[0], follows=[None])
        self.assertTrue(all(v is None for v in self.call("get_performance", WINDOW)["ratios"].values()))
        self.provider.metrics["video_views_100"] = ["private"]
        self.assertIn("video_views_100", self.call("get_performance", WINDOW, fail=True))

    def test_reach_window_and_validation(self):
        result = self.call("get_reach", WINDOW)
        self.assertEqual(result, {**WINDOW, **{k: v for k, v in self.reach["data"][0].items() if k != "id"}})
        for bad in ({"id": "other"}, {"average_frequency": True}, {"total_audience_reach": -1}, {"total_audience_reach": 1.1}):
            self.reach = {"data": [{"id": "camp1", **bad}]}
            self.call("get_reach", WINDOW, fail=True)
        self.reach = {"data": []}
        self.assertIsNone(self.call("get_reach", WINDOW)["total_audience_reach"])

    def test_submit_once_poll_and_download(self):
        created = self.call("start_audience_report", FILTERS)
        self.assertEqual(created["job_id"], JOB_ID)
        self.assertEqual(self.provider.writes, [("POST", JOB_PATH, {
            "entity": "CAMPAIGN", "entity_ids": "camp1", "granularity": "TOTAL", "placement": "ALL_ON_TWITTER",
            "metric_groups": "ENGAGEMENT,BILLING,VIDEO", "start_time": WINDOW["start_time"], "end_time": WINDOW["end_time"],
            "country": GEO, "segmentation_type": "REGIONS"})])
        for status in ("PROCESSING", "FAILED", "EXPIRED"):
            self.job["status"] = status
            self.assertEqual(self.call("get_audience_report", READ)["segments"], [])
        self.download.assert_not_called()
        self.job["status"] = "SUCCESS"
        self.items.extend({"segment": str(i), "metrics": {}} for i in range(20))
        self.download.return_value = gzip.compress(json.dumps(self.report).encode())
        page = self.call("get_audience_report", READ)
        self.download.assert_called_once_with("GET", URL, max_bytes=2097152, failure_message="X Ads report download failed.")
        first = page["segments"][0]
        self.assertEqual((first["segment_name"], first["segment_value"]), ("California", "ca"))
        self.assertEqual(first["ratios"]["completion_rate_per_start"], .2)
        self.assertIsNone(first["ratios"]["cost_per_follow"])
        self.assertEqual(first["metrics"]["follows"], 0)
        self.assertEqual(page["next_offset"], 20)
        last = self.call("get_audience_report", {**READ, "offset": 20})
        self.assertEqual([s["segment_value"] for s in last["segments"]], ["19"])
        self.assertIsNone(last["next_offset"])
        self.assertEqual(len(self.provider.writes), 1)

    def test_non_geographic_report_and_no_retry(self):
        for dimension in ("AGE", "GENDER", "PLATFORMS"):
            self.job.update(segmentation_type=dimension, country=None)
            result = self.call("start_audience_report", {**WINDOW, "segmentation_type": dimension})
            self.assertIsNone(result["country"])
            self.assertNotIn("country", self.provider.writes[-1][2])
        self.provider.fail_after = ("POST", JOB_PATH)
        self.call("start_audience_report", FILTERS, fail=True)
        self.assertEqual(len(self.provider.writes), 4)

    def test_bad_inputs_before_egress(self):
        for extra in ({"segmentation_type": "COUNTRIES"}, {"segmentation_type": "AGE"}, {"country": "../"},
                      {"job_id": "1/2"}, {"offset": True}, {"offset": 1000}, {"url": URL}, {"end_time": WINDOW["start_time"]}):
            self.call("get_audience_report", {**READ, **extra}, fail=True)
        self.call("start_audience_report", {**WINDOW, "segmentation_type": "METROS"}, fail=True)
        self.call("get_reach", {**WINDOW, "end_time": "2026-09-09T00:00:00Z"}, fail=True)
        self.assertFalse(self.provider.calls)

    def test_wrong_job_or_untrusted_download_location(self):
        good = self.job
        for patch_fields in ({"account_id": "wrong"}, {"id_str": "9"}, {"id": 2}, {"entity_ids": ["other"]},
                             {"country": None}, {"segmentation_type": "AGE"}, {"end_time": WINDOW["start_time"]},
                             {"url": URL + "?private"}, {"url": URL.replace("ton.twimg.com", "ton.twimg.com.private")},
                             {"url": URL.replace(JOB_ID, "9")}, {"url": URL.replace("https", "http")}):
            self.job = {**good, **patch_fields}
            self.call("get_audience_report", READ, fail=True)
        self.download.assert_not_called()
        self.assertNotIn("private", str(self.diagnostics.call_args_list))

    def test_cdn_diagnostics_keep_only_status_and_fixed_operation(self):
        self.download.side_effect = analytics.WebRequestError("failed", status=403, body=b"private")
        self.call("get_audience_report", READ, fail=True)
        context = self.diagnostics.call_args.args[0]["context"]
        self.assertEqual(context["http_status"], 403)
        self.assertEqual(context["operation"], "GET X Ads analytics file")
        self.assertNotIn("private", str(self.diagnostics.call_args_list))

    def test_wrong_file_scope_or_malformed_rows_fail_entire_page(self):
        for change in ({"account_id": "other"}, {"placement": "TREND"}, {"metric_groups": ["VIDEO"]}, {"entity_ids": ["other"]},
                       {"granularity": "DAY"}, {"country": "wrong"}):
            report = copy.deepcopy(self.report)
            report["request"]["params"].update(change)
            self.download.return_value = gzip.compress(json.dumps(report).encode())
            self.call("get_audience_report", READ, fail=True)
        for row in (self.items[0], {"segment": [], "metrics": {}}, {"segment": "xx", "metrics": {"likes": [1, 2]}}):
            self.items.append(row)
            self.download.return_value = gzip.compress(json.dumps(self.report).encode())
            self.call("get_audience_report", READ, fail=True)
            self.items.pop()
        for body in (b"private", gzip.compress(b"private"), gzip.compress(b" " * (8 * 1024 * 1024 + 1))):
            self.download.return_value = body
            self.call("get_audience_report", READ, fail=True)

    def test_follow_evidence_separates_null_omitted_empty_and_zero(self):
        for fields, source, display in (({}, "OMITTED", None), ({"follows": None}, "NULL", 0),
                                        ({"follows": [None]}, "NULL_BUCKET", 0), ({"follows": [0]}, "REPORTED", 0),
                                        ({"follows": [3]}, "REPORTED", 3)):
            self.provider.metrics = {"impressions": [25], **fields}
            result = self.call("get_performance", WINDOW)
            first, second, _ = result["placement_metrics"]
            self.assertEqual((first["follows_source"], first["follows_ui_equivalent"]), (source, display))
            self.assertEqual(result["metrics"]["follows"], display if source == "REPORTED" else None)
            self.assertIsNone(second["follows_ui_equivalent"])
        self.provider.metrics = {"impressions": [0], "follows": None}
        first = self.call("get_performance", WINDOW)["placement_metrics"][0]
        self.assertIsNone(first["follows_ui_equivalent"])
        original = self.provider._respond
        self.provider._respond = lambda m, p, q: {"data": []} if p.startswith("/stats/") else original(m, p, q)
        first = self.call("get_performance", WINDOW)["placement_metrics"][0]
        self.assertEqual(first["follows_source"], "NO_ROW")
        self.assertIsNone(first["follows_ui_equivalent"])

    def test_performance_drilldown_binds_account_campaign_and_association(self):
        original = self.provider._respond

        def respond(method, path, params):
            if path == "/stats/accounts/" + ACCOUNT_ID:
                self.assertEqual(method, "GET")
                self.assertEqual((params["entity"], params["entity_ids"]), expected)
                data = {"segment": None, "metrics": {"follows": [1]} if params["placement"] == "ALL_ON_TWITTER" else {}}
                return {"data": [{"id": params["entity_ids"], "id_data": [data]}]}
            return original(method, path, params)

        self.provider._respond = respond
        group = {**WINDOW, "line_item_id": "group1"}
        post = {**group, "promoted_post_id": "ad1"}
        for inputs, expected in ((WINDOW, ("CAMPAIGN", "camp1")), (group, ("LINE_ITEM", "group1")),
                                 (post, ("PROMOTED_TWEET", "ad1"))):
            result = self.call("get_performance", inputs)
            self.assertEqual((result["entity"], result["entity_id"]), expected)
            self.assertEqual(result["metrics"]["follows"], 1)
        self.provider.calls.clear()
        for bad in ({"promoted_post_id": "ad1"}, {"line_item_id": "a/b"}, {"line_item_id": "group1", "promoted_post_id": None}):
            self.call("get_performance", {**WINDOW, **bad}, fail=True)
        self.assertFalse(self.provider.calls)
        self.provider.promoted[0]["line_item_id"] = "wrong"
        self.call("get_performance", post, fail=True)
        self.provider.group["campaign_id"] = "other"
        self.call("get_performance", group, fail=True)
        self.assertFalse(any(path.startswith("/stats/") for _, path, _ in self.provider.calls))
        self.assertFalse(self.provider.writes)

    def test_job_accepts_lossless_single_id_and_omitted_redundant_account(self):
        self.download.return_value = gzip.compress(json.dumps(self.report).encode())
        self.job.pop("account_id")
        for identity in ({"id": int(JOB_ID)}, {"id": JOB_ID}, {"id_str": JOB_ID}):
            self.job.pop("id", None)
            self.job.pop("id_str", None)
            self.job.update(identity)
            self.assertEqual(self.call("start_audience_report", FILTERS)["job_id"], JOB_ID)
            self.assertEqual(self.call("get_audience_report", READ)["status"], "SUCCESS")
        self.assertEqual(self.download.call_count, 3)

    def test_job_identifies_bad_fields_without_provider_values(self):
        original = self.job
        for fields, expected in (({"id": float(JOB_ID)}, "id"), ({"id": True}, "id"), ({"id_str": "private"}, "id_str"),
                                 ({"id": 9}, "disagree"), ({"account_id": None}, "account_id"),
                                 ({"id": None, "id_str": None}, "missing"), ({"status": "private"}, "status"),
                                 ({"end_time": "private", "entity": "private"}, "end_time")):
            self.job = {**original, **fields}
            message = self.call("get_audience_report", READ, fail=True)
            self.assertIn(expected, message)
        self.assertIn("find_audience_reports", self.call("start_audience_report", FILTERS, fail=True))
        self.assertEqual(len(self.provider.writes), 1)
        self.download.assert_not_called()
        self.assertNotIn("private", str(self.diagnostics.call_args_list))

    def test_find_exact_jobs_without_post_or_download(self):
        original = self.provider._respond
        jobs = [{**self.job, "country": "different"}, {**self.job, "entity_ids": ["other"]},
                {**self.job, "placement": "TREND"}, {**self.job, "start_time": WINDOW["end_time"]}]

        def respond(method, path, params):
            if path == JOB_PATH:
                self.assertEqual(method, "GET")
                if "cursor" not in params:
                    self.assertEqual(params, {"count": "20"})
                    return {"data": jobs, "next_cursor": "42"}
                self.assertEqual(params, {"cursor": "42", "count": "5"})
                return {"data": [{**self.job, "created_at": WINDOW["end_time"]}]}
            return original(method, path, params)

        self.provider._respond = respond
        self.call("find_audience_reports", {**FILTERS, "cursor": "alice@example.com"}, fail=True)
        self.assertFalse(self.provider.calls)
        first = self.call("find_audience_reports", FILTERS)
        self.assertEqual(first, {"reports": [], "next_cursor": "42"})
        last = self.call("find_audience_reports", {**FILTERS, "cursor": first["next_cursor"], "count": 5})
        self.assertEqual(last["reports"], [{"job_id": JOB_ID, "created_at": WINDOW["end_time"],
                                           "expires_at": None, "status": "SUCCESS", "location_issue": None}])
        jobs.append({**self.job, "account_id": "other"})
        self.call("find_audience_reports", FILTERS, fail=True)
        self.download.assert_not_called()
        self.assertFalse(self.provider.writes)

    def test_location_validation_before_any_download(self):
        bad = (
            (None, "missing URL"), (False, "URL type"), ("", "missing URL"),
            (URL + "?Signature=" + "x" * 8192, "length"), (URL + "\t", "characters"),
            (URL + "#private", "fragment"), (URL + "\\private", "backslash"),
            (URL.replace("https:", "http:"), "HTTPS"),
            (URL.replace("ton.twimg.com", "ton.twimg.com.private"), "authority"),
            (URL.replace("ton.twimg.com", "private@ton.twimg.com"), "authority"),
            (URL.replace("ton.twimg.com", "ton.twimg.com@private"), "authority"),
            (URL.replace("ton.twimg.com", "ton.twimg.com:443"), "authority"),
            (URL.replace("/advertiser-", "/private/advertiser-"), "directory"),
            (URL.replace("stats_job", "../stats_job"), "nested"),
            (URL.replace("stats_job", "%2e%2e%2fstats_job"), "encoded"),
            (URL.replace(JOB_ID, "7" + JOB_ID), "job id mismatch"),
            (URL.replace(JOB_ID, JOB_ID + "8"), "job id mismatch"),
            (URL.replace(".json.gz", ".txt"), "extension"),
            (URL.replace("stats_job_", "private_"), "structure"),
            (URL.replace(".json.gz", "_" + "x" * 129 + ".json.gz"), "structure"),
            (URL + "?private", "query"), (URL + "?token=private&TOKEN=two", "duplicate"),
            (URL + "?token=private%GG", "malformed"), (URL + "?token=private&", "malformed"),
            (URL + "?" + "&".join(f"k{i}=private" for i in range(25)), "too many"),
        )
        for location, reason in bad:
            with self.subTest(reason=reason):
                self.job["url"] = location
                self.assertIn(reason, self.call("get_audience_report", READ, fail=True))
        self.download.assert_not_called()
        self.assertFalse(self.provider.writes)
        self.assertNotIn("private", str(self.diagnostics.call_args_list))

    def test_discovery_classifies_only_matching_success_without_fetch(self):
        original = self.provider._respond

        def respond(method, path, params):
            if path != JOB_PATH:
                return original(method, path, params)
            return {"data": [self.job]}

        self.provider._respond = respond
        for state, url, issue in (("PROCESSING", None, None), ("FAILED", "private", None),
                                  ("SUCCESS", URL, None), ("SUCCESS", None, "missing URL"),
                                  ("SUCCESS", URL + "?Signature=private", None),
                                  ("SUCCESS", URL.replace(JOB_ID, "3"), "filename job id mismatch")):
            self.job.update(status=state, url=url)
            row = self.call("find_audience_reports", FILTERS)["reports"][0]
            self.assertEqual(row["location_issue"], issue)
            self.assertNotIn("private", str(row))
        self.download.assert_not_called()
        self.assertFalse(self.provider.writes)

    def test_versioned_and_signed_files_still_require_exact_downloaded_scope(self):
        self.download.return_value = gzip.compress(json.dumps(self.report).encode())
        for suffix in ("", "-x", "_Abc123", "." + "x" * 128):
            location = URL.replace(".json.gz", suffix + ".json.gz") + "?Expires=123&Signature=private%2Fabc%3D&Key-Pair-Id=k"
            self.job["url"] = location
            result = self.call("get_audience_report", READ)
            self.assertEqual(len(result["segments"]), 1)
            self.assertNotIn("private", str(result))
            self.assertEqual(self.download.call_args.args, ("GET", location))
        self.report["request"]["params"]["entity_ids"] = ["other"]
        self.download.return_value = gzip.compress(json.dumps(self.report).encode())
        self.assertIn("entity_ids", self.call("get_audience_report", READ, fail=True))
        self.assertNotIn("private", str(self.diagnostics.call_args_list))

    def test_corrupt_or_oversize_archive_and_page_boundaries(self):
        for data, reason in ((b"", "JSON"), (b"private", "gzip"), (gzip.compress(b"{}")[:-2], "gzip"),
                             (gzip.compress(b"x" * (8 * 1024 * 1024 + 1)), "expanded"),
                             (gzip.compress(b"private"), "JSON")):
            self.download.return_value = data
            self.assertIn(reason, self.call("get_audience_report", READ, fail=True))
        self.items[:] = [{"segment": str(i), "metrics": {"impressions": [i]}} for i in range(1000)]
        self.download.return_value = gzip.compress(json.dumps(self.report).encode())
        last = self.call("get_audience_report", {**READ, "offset": 980})
        self.assertEqual(len(last["segments"]), 20)
        self.assertEqual(last["segments"][-1]["metrics"]["impressions"], 999)
        self.assertIsNone(last["next_offset"])
        self.items.append({"segment": "1000", "metrics": {}})
        self.download.return_value = gzip.compress(json.dumps(self.report).encode())
        self.assertIn("oversized", self.call("get_audience_report", READ, fail=True))


class AudienceTransportTest(unittest.TestCase):
    """Exercise the actual URL opener, OAuth, gzip and result wiring offline."""

    def setUp(self):
        self.api = host_api()
        self.provider = AdsProvider()
        self.diagnostics = self.enterContext(patch("host.tools.shared.ads_diagnostics.host_errors.emit_record"))
        self.enterContext(patch.object(urllib.request.HTTPSHandler, "https_open", side_effect=self.respond))
        self.location = URL + "?Expires=1876520000&Signature=private%2Fabc%3D"
        self.status = 200
        self.files = []
        self.scope = {"entity_ids": ["camp1"], "entity": "CAMPAIGN", "granularity": "TOTAL",
                      "metric_groups": ["ENGAGEMENT", "BILLING", "VIDEO"], "placement": "ALL_ON_TWITTER",
                      **{k: FILTERS[k] for k in ("country", "segmentation_type", "start_time", "end_time")}}
        self.payload = {"request": {"params": self.scope}, "data": [{"id": "camp1", "id_data": [
            {"segment": str(i), "metrics": {"impressions": [i + 1]}} for i in range(21)]}]}
        self.body = gzip.compress(json.dumps(self.payload).encode())

    def respond(self, request):
        self.assertEqual(request.get_method(), "GET")
        parts = urllib.parse.urlsplit(request.full_url)
        headers = Message()
        status = 200
        if parts.netloc == "ads-api.x.com":
            self.assertTrue(request.get_header("Authorization").startswith("OAuth "))
            path = parts.path.removeprefix("/12")
            params = dict(urllib.parse.parse_qsl(parts.query))
            if path == JOB_PATH:
                self.assertIn(params, ({"count": "20"}, {"job_ids": JOB_ID}))
                data = {"data": [{**self.scope, "account_id": ACCOUNT_ID, "id": int(JOB_ID),
                                  "status": "SUCCESS", "url": self.location}]}
            else:
                data = self.provider._respond("GET", path, params)
            body = json.dumps(data).encode()
        else:
            self.assertEqual(request.full_url, self.location)
            self.assertIsNone(request.get_header("Authorization"))
            self.assertIsNone(request.get_header("Cookie"))
            self.files.append(request.full_url)
            status = self.status
            if status == 302:
                headers["Location"] = "https://private.invalid/redirect"
            body = self.body if status == 200 else b"private error body"
        response = urllib.request.addinfourl(io.BytesIO(body), headers, request.full_url, status)
        response.msg = "test"
        return response

    def test_discovery_retrieval_and_paging_through_https_handler(self):
        result = x_ads.BUNDLED_TOOL.execute("find_audience_reports", FILTERS, self.api)
        assert_matches_output_schema(self, MANIFEST, "find_audience_reports", result)
        self.assertIsNone(result.result["reports"][0]["location_issue"])
        self.assertNotIn("private", str(result))
        self.assertFalse(self.files)
        values = {**FILTERS, "job_id": result.result["reports"][0]["job_id"]}
        for offset, size in ((0, 20), (20, 1)):
            page = x_ads.BUNDLED_TOOL.execute("get_audience_report", {**values, "offset": offset}, self.api)
            assert_matches_output_schema(self, MANIFEST, "get_audience_report", page)
            self.assertNotIn("private", str(page))
            self.assertEqual(len(page.result["segments"]), size)
            self.assertEqual(page.result["segments"][0]["metrics"]["impressions"], offset + 1)
            self.assertEqual(page.result["next_offset"], 20 if offset == 0 else None)
        self.assertEqual(self.files, [self.location, self.location])
        self.diagnostics.assert_not_called()

    def test_redirect_expiry_and_size_fail_once_without_leaks(self):
        for status in (302, 403, 404, 410, 500, 200):
            with self.subTest(status=status):
                self.status = status
                self.files.clear()
                self.diagnostics.reset_mock()
                self.body = b"x" * (2 * 1024 * 1024 + 1)
                result = x_ads.BUNDLED_TOOL.execute("get_audience_report", READ, self.api)
                self.assertIsInstance(result, ActionFailed)
                self.assertEqual(self.files, [self.location])
                self.diagnostics.assert_called_once()
                context = self.diagnostics.call_args.args[0]["context"]
                self.assertEqual(context["http_status"], status if status != 200 else 0)
                self.assertNotIn("private", str(self.diagnostics.call_args_list))
                self.assertNotIn("private", result.error)
                if status == 302:
                    self.assertIn("redirect refused", result.error)
                elif status in (403, 404, 410):
                    self.assertIn("expiry", result.error)
                elif status == 200:
                    self.assertIn("compressed size limit", result.error)

    def test_alternate_directories_through_discovery_and_file_transport(self):
        # Synthetic paths exercise the permitted grammar. We never log the
        # provider's actual directory names.
        for folder, filename in (
            ("ads/analytics/2026", f"stats_job_{JOB_ID}.json.gz"),
            ("advertiser-api/async-analytics", f"stats-job-{JOB_ID}.json.gz"),
            ("analytics", f"{JOB_ID}.json.gz"),
            ("reports/" + "a/" * 6 + "b" * 128, f"stats_job_{JOB_ID}_v2.json.gz"),
        ):
            with self.subTest(folder=folder):
                self.location = f"https://ton.twimg.com/{folder}/{filename}?Signature=private%2Fabc%3D"
                self.files.clear()
                result = x_ads.BUNDLED_TOOL.execute("find_audience_reports", FILTERS, self.api)
                assert_matches_output_schema(self, MANIFEST, "find_audience_reports", result)
                self.assertIsNone(result.result["reports"][0]["location_issue"])
                self.assertFalse(self.files)
                page = x_ads.BUNDLED_TOOL.execute("get_audience_report", READ, self.api)
                assert_matches_output_schema(self, MANIFEST, "get_audience_report", page)
                self.assertEqual(page.result["next_offset"], 20)
                self.assertNotIn("private", str(page))
                self.assertEqual(self.files, [self.location])
        self.diagnostics.assert_not_called()

    def test_discovery_and_retrieval_report_all_path_failures_before_download(self):
        self.location = "https://ton.twimg.com/private/42.json.gz?Signature=private&signature=private"
        discovery = x_ads.BUNDLED_TOOL.execute("find_audience_reports", FILTERS, self.api)
        assert_matches_output_schema(self, MANIFEST, "find_audience_reports", discovery)
        issue = discovery.result["reports"][0]["location_issue"]
        self.assertIn("directory", issue)
        self.assertIn("job id mismatch", issue)
        self.assertIn("duplicate query field", issue)
        result = x_ads.BUNDLED_TOOL.execute("get_audience_report", READ, self.api)
        self.assertIsInstance(result, ActionFailed)
        self.assertIn(issue, result.error)
        self.assertNotIn("private", str((discovery, result, self.diagnostics.call_args_list)))
        self.assertFalse(self.files)

    def test_untrusted_path_components_never_reach_cdn(self):
        for path in ("", "ads-otherdomain.invalid/", "private/ads/", "adsabc/", "ads//", "ads/./",
                     "ads/../", "ads/%2e%2e/", "ads/x%2fy/", "ads/x%5cy/", "ads/;param/",
                     "analytics/" + "x/" * 8, "stats/" + "x" * 129 + "/", "reports/-x/"):
            with self.subTest(path=path):
                self.location = f"https://ton.twimg.com/{path}stats_job_{JOB_ID}.json.gz"
                result = x_ads.BUNDLED_TOOL.execute("get_audience_report", READ, self.api)
                self.assertIsInstance(result, ActionFailed)
        self.assertFalse(self.files)

    def test_alternate_path_still_checks_downloaded_advertiser_and_campaign(self):
        self.location = f"https://ton.twimg.com/ads/stats/{JOB_ID}.json.gz"
        for change in ({"account_id": "other"}, {"entity_ids": ["other"]}, {"country": "other"},
                       {"segmentation_type": "GENDER"}, {"placement": "TREND"}, {"end_time": FILTERS["start_time"]}):
            report = copy.deepcopy(self.payload)
            report["request"]["params"].update(change)
            self.body = gzip.compress(json.dumps(report).encode())
            result = x_ads.BUNDLED_TOOL.execute("get_audience_report", READ, self.api)
            self.assertIsInstance(result, ActionFailed)
            self.assertNotIn("other", result.error)
        self.assertEqual(len(self.files), 6)
