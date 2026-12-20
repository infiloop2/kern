"""Bounded X Ads campaign analytics. Report URLs never cross the tool boundary."""

from __future__ import annotations

import gzip
import io
import json
import math
import re
import zlib
from decimal import Decimal
from typing import cast

from host.tools.json_types import JSONObject, JSONValue
from host.tools.shared.web import WebRequestError, request_bytes
from host.tools.x_ads import shapes as s
from host.tools.x_ads.api import Client, object_data, page_data
from host.tools.x_ads.manifest import METRICS, RATIOS, SPEND

GROUPS = "ENGAGEMENT,BILLING,VIDEO"


def _metric_value(raw: JSONObject, key: str, placement: str) -> JSONValue:
    series = raw.get(key)
    if series is None:
        return None
    if not isinstance(series, list) or len(series) != 1:
        raise RuntimeError(f"X Ads returned malformed TOTAL metric {key} for {placement}: expected a one-value series or null.")
    value = series[0]
    if value is None:
        return None
    if key == "billed_charge_local_micro":
        amount = s.money({key: value}, key)
        if amount is not None:
            return amount
    elif isinstance(value, (int, float)) and not isinstance(value, bool) and (not isinstance(value, float) or math.isfinite(value)) and value >= 0:
        return value
    raise RuntimeError(f"X Ads returned an invalid TOTAL metric {key} for {placement}.")


def performance(client: Client, account_id: str, values: JSONObject, currency: str) -> JSONObject:
    campaign_id = str(values["campaign_id"])
    placement_metrics: list[JSONObject] = []
    for placement in ("ALL_ON_TWITTER", "SPOTLIGHT", "TREND"):
        rows, cursor = page_data(client.request("GET", f"/stats/accounts/{account_id}", {
            "entity": "CAMPAIGN", "entity_ids": campaign_id, "start_time": str(values["start_time"]), "end_time": str(values["end_time"]),
            "granularity": "TOTAL", "placement": placement, "metric_groups": GROUPS,
        }), limit=1)
        if cursor or len(rows) > 1 or (rows and rows[0].get("id") != campaign_id):
            raise RuntimeError("X Ads returned metrics for a different campaign.")
        raw: JSONObject = {}
        if rows:
            segments = rows[0].get("id_data")
            if not isinstance(segments, list) or len(segments) != 1 or not isinstance(segments[0], dict) or segments[0].get("segment") is not None:
                raise RuntimeError("X Ads returned unexpected segmented metrics.")
            candidate = segments[0].get("metrics")
            if not isinstance(candidate, dict):
                raise RuntimeError("X Ads did not return a metrics object.")
            raw = candidate
        metrics = _metrics(raw, placement)
        placement_metrics.append({"placement": placement, "metrics": metrics})
    totals: JSONObject = {}
    for key in (*METRICS, "billed_charge_local_micro"):
        reported = [cast(JSONObject, bucket["metrics"])[key] for bucket in placement_metrics if cast(JSONObject, bucket["metrics"])[key] is not None]
        if key == "billed_charge_local_micro":
            totals[key] = str(sum(int(str(value)) for value in reported)) if reported else None
        else:
            totals[key] = sum(cast(int | float, value) for value in reported) if reported else None
            if isinstance(totals[key], float) and not math.isfinite(cast(float, totals[key])):
                raise RuntimeError(f"X Ads returned an invalid aggregate metric {key}.")
    return {"campaign_id": campaign_id, "currency": currency, "ratios": _ratios(totals, placement_metrics), "start_time": values["start_time"], "end_time": values["end_time"], "metrics": totals, "placement_metrics": cast(list[JSONValue], placement_metrics)}


def _metrics(raw: JSONObject, placement: str) -> JSONObject:
    return {key: _metric_value(raw, key, placement) for key in (*METRICS, SPEND)}


def _ratios(metrics: JSONObject, buckets: list[JSONObject] | None = None) -> JSONObject:
    result: JSONObject = {}
    for name, (numerator, denominator) in RATIOS.items():
        result[name] = None
        top, bottom = metrics[numerator], metrics[denominator]
        if top is None or not bottom:
            continue
        # Never divide one placement's spend by another's outcomes.
        if buckets and any((row[numerator] is None or row[denominator] is None)
                           and any(value is not None and value not in (0, "0") for value in row.values())
                           for row in (cast(JSONObject, b["metrics"]) for b in buckets)):
            continue
        ratio = Decimal(str(top)) / Decimal(str(bottom))
        value = float(ratio / 1_000_000 if numerator == SPEND else ratio)
        if math.isfinite(value):
            result[name] = value
    return result


def reach(client: Client, account_id: str, values: JSONObject) -> JSONObject:
    rows, cursor = page_data(client.request("GET", f"/stats/accounts/{account_id}/reach/campaigns", {
        "campaign_ids": str(values["campaign_id"]), "start_time": str(values["start_time"]), "end_time": str(values["end_time"]),
    }), limit=1)
    if cursor or (rows and rows[0].get("id") != values["campaign_id"]):
        raise RuntimeError("X Ads returned unexpected campaign reach.")
    row = rows[0] if rows else {}
    total, frequency = row.get("total_audience_reach"), row.get("average_frequency")
    if total is not None and (type(total) is not int or total < 0):
        raise RuntimeError("X Ads returned invalid reach.")
    if frequency is not None and (not isinstance(frequency, (int, float)) or isinstance(frequency, bool)
                                  or frequency < 0 or (isinstance(frequency, float) and not math.isfinite(frequency))):
        raise RuntimeError("X Ads returned invalid frequency.")
    return {**values, "total_audience_reach": total, "average_frequency": frequency}


def _check_scope(row: JSONObject, params: dict[str, str]) -> None:
    groups = row.get("metric_groups")
    if (row.get("entity_ids") != [params["entity_ids"]] or row.get("platform") is not None
            or not isinstance(groups, list) or not all(isinstance(g, str) for g in groups)
            or sorted(cast(list[str], groups)) != sorted(GROUPS.split(","))
            or any(s.returned_time(row.get(k)) != params[k] for k in ("start_time", "end_time"))
            or any(row.get(k) != params.get(k) for k in ("entity", "granularity", "placement", "segmentation_type", "country"))):
        raise RuntimeError("X Ads audience report scope does not match the selected campaign and filters.")


def _download(job_id: str, url: JSONValue) -> JSONObject:
    # Construct the only permitted file path locally. No redirects, arbitrary
    # URLs, query parameters, credentials, or OAuth headers on the CDN request.
    expected = f"https://ton.twimg.com/advertiser-api-async-analytics/stats_job_{job_id}.json.gz"
    if url != expected:
        raise RuntimeError("X Ads returned an unexpected report location.")
    try:
        body = request_bytes("GET", expected, max_bytes=2 * 1024 * 1024, failure_message="X Ads report download failed.")
        limit = 8 * 1024 * 1024
        with gzip.GzipFile(fileobj=io.BytesIO(body)) as stream:
            content = stream.read(limit + 1)
        if len(content) > limit:
            raise ValueError("Expanded report too large.")
        report = json.loads(content)
    except WebRequestError as exc:
        # CDN failures can echo download links. Retain status only.
        exc.body = b""
        exc.operation = "GET X Ads analytics file"
        raise RuntimeError("X Ads report download failed.") from exc
    except (RuntimeError, OSError, EOFError, zlib.error, ValueError, RecursionError):
        raise RuntimeError("X Ads could not download or decode the bounded report.") from None
    if not isinstance(report, dict) or report.get("errors") or report.get("operation_errors"):
        raise RuntimeError("X Ads returned an invalid report.")
    return report


def _label(value: JSONValue) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip() or len(value) > 128 or not value.isprintable():
        raise RuntimeError("X Ads returned an invalid segment label.")
    return value


def _segments(report: JSONObject, params: dict[str, str], account_id: str) -> list[JSONValue]:
    request = report.get("request")
    scope = request.get("params") if isinstance(request, dict) else None
    if not isinstance(scope, dict) or scope.get("account_id", account_id) != account_id:
        raise RuntimeError("X Ads did not identify the report scope.")
    _check_scope(scope, params)
    rows, cursor = page_data(report, limit=1)
    if cursor or (rows and rows[0].get("id") != params["entity_ids"]):
        raise RuntimeError("X Ads returned unexpected campaign segments.")
    items = rows[0].get("id_data") if rows else []
    if not isinstance(items, list) or len(items) > 1000:
        raise RuntimeError("X Ads returned invalid or oversized audience data.")
    results: list[JSONValue] = []
    seen: set[str | None] = set()
    for row in items:
        if not isinstance(row, dict) or "segment" not in row or not isinstance(row.get("metrics"), dict):
            raise RuntimeError("X Ads returned an incomplete segment.")
        segment = row["segment"]
        if isinstance(segment, dict):
            code = _label(segment.get("segment_value"))
            name = _label(segment.get("segment_name"))
            if code is None and name is None:
                raise RuntimeError("X Ads returned an empty segment object.")
        else:
            code, name = _label(segment), None
        if (code or name) in seen:
            raise RuntimeError("X Ads returned duplicate audience segments.")
        seen.add(code or name)
        metrics = _metrics(cast(JSONObject, row["metrics"]), "ALL_ON_TWITTER")
        results.append({"segment_value": code, "segment_name": name, "metrics": metrics, "ratios": _ratios(metrics)})
    return results


def audience(client: Client, account_id: str, values: JSONObject, currency: str, *, start: bool) -> JSONObject:
    params = {
        "entity": "CAMPAIGN", "entity_ids": str(values["campaign_id"]), "granularity": "TOTAL",
        "placement": "ALL_ON_TWITTER", "metric_groups": GROUPS,
        **{key: str(values[key]) for key in ("start_time", "end_time", "segmentation_type", "country") if key in values},
    }
    path = f"/stats/jobs/accounts/{account_id}"
    if start:
        job = object_data(client.request("POST", path, params))
    else:
        # X may supply a cursor even for a single filtered job id.
        jobs, _ = page_data(client.request("GET", path, {"job_ids": str(values["job_id"])}), limit=1)
        if not jobs:
            raise RuntimeError("X Ads report job unavailable or expired.")
        job = jobs[0]
    job_id, status = job.get("id_str"), job.get("status")
    if (not isinstance(job_id, str) or not re.fullmatch(r"[1-9][0-9]{0,24}", job_id)
            or ("id" in job and str(job["id"]) != job_id) or (not start and job_id != values["job_id"])
            or job.get("account_id") != account_id or not isinstance(status, str) or not re.fullmatch("[A-Z_]{1,32}", status)):
        raise RuntimeError("X Ads returned an unexpected report job.")
    _check_scope(job, params)
    result: JSONObject = {**values, "job_id": job_id, "status": status, "country": params.get("country"),
                          "placement": params["placement"], "currency": currency}
    if start:
        return result
    offset = cast(int, result.pop("offset", 0))
    items = _segments(_download(job_id, job.get("url")), params, account_id) if status == "SUCCESS" else []
    return {**result, "segments": items[offset:offset + 20], "next_offset": offset + 20 if offset + 20 < len(items) else None}
