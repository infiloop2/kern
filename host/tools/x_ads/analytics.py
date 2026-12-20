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
from host.tools.shared.web import RESPONSE_TOO_LARGE_MESSAGE, WebRequestError, request_bytes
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
    entity, entity_id = "CAMPAIGN", campaign_id
    if "line_item_id" in values:
        entity, entity_id = "LINE_ITEM", str(values["line_item_id"])
    if "promoted_post_id" in values:
        entity, entity_id = "PROMOTED_TWEET", str(values["promoted_post_id"])
    placement_metrics: list[JSONObject] = []
    for placement in ("ALL_ON_TWITTER", "SPOTLIGHT", "TREND"):
        rows, cursor = page_data(client.request("GET", f"/stats/accounts/{account_id}", {
            "entity": entity, "entity_ids": entity_id, "start_time": str(values["start_time"]), "end_time": str(values["end_time"]),
            "granularity": "TOTAL", "placement": placement, "metric_groups": GROUPS,
        }), limit=1)
        if cursor or len(rows) > 1 or (rows and rows[0].get("id") != entity_id):
            raise RuntimeError("X Ads returned metrics for a different entity.")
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
        placement_metrics.append({"placement": placement, "metrics": metrics,
                                  **_follow_evidence(raw, metrics, bool(rows))})
    totals: JSONObject = {}
    for key in (*METRICS, "billed_charge_local_micro"):
        reported = [cast(JSONObject, bucket["metrics"])[key] for bucket in placement_metrics if cast(JSONObject, bucket["metrics"])[key] is not None]
        if key == "billed_charge_local_micro":
            totals[key] = str(sum(int(str(value)) for value in reported)) if reported else None
        else:
            totals[key] = sum(cast(int | float, value) for value in reported) if reported else None
            if isinstance(totals[key], float) and not math.isfinite(cast(float, totals[key])):
                raise RuntimeError(f"X Ads returned an invalid aggregate metric {key}.")
    return {"campaign_id": campaign_id, "entity": entity, "entity_id": entity_id, "currency": currency, "ratios": _ratios(totals, placement_metrics), "start_time": values["start_time"], "end_time": values["end_time"], "metrics": totals, "placement_metrics": cast(list[JSONValue], placement_metrics)}


def _follow_evidence(raw: JSONObject, metrics: JSONObject, has_row: bool) -> JSONObject:
    """Keep the wire representation separate from X's UI convention."""
    display = metrics["follows"]
    if not has_row:
        source = "NO_ROW"
    elif "follows" not in raw:
        source = "OMITTED"
    elif display is None:
        source = "NULL" if raw["follows"] is None else "NULL_BUCKET"
        impressions = metrics["impressions"]
        if isinstance(impressions, (int, float)) and impressions > 0:
            display = 0
    else:
        source = "REPORTED"
    return {"follows_source": source, "follows_ui_equivalent": display}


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


def _scope_differences(row: JSONObject, params: dict[str, str]) -> list[str]:
    """Return only fixed field names. Never include job contents or URLs."""
    differences = [key for key in ("entity", "granularity", "placement", "segmentation_type", "country", "platform")
                   if row.get(key) != params.get(key)]
    if row.get("entity_ids") != [params["entity_ids"]]:
        differences.append("entity_ids")
    groups = row.get("metric_groups")
    if (not isinstance(groups, list) or not all(isinstance(g, str) for g in groups)
            or sorted(cast(list[str], groups)) != sorted(GROUPS.split(","))):
        differences.append("metric_groups")
    differences.extend(k for k in ("start_time", "end_time") if s.returned_time(row.get(k)) != params[k])
    return differences


def _job_identity(job: JSONObject, account_id: str, expected: JSONValue = None) -> tuple[str, str]:
    # The signed advertiser endpoint binds the account even if X omits the
    # redundant echo. A present account must agree, including on discovery.
    if job.get("account_id", account_id) != account_id:
        raise RuntimeError("X Ads report account_id mismatch.")
    # Use only exact decimal representations. Never restore digits from a
    # float or choose one of two inconsistent identifiers.
    ids: list[str] = []
    for key in ("id_str", "id"):
        value = job.get(key)
        if value is None:
            continue
        if key == "id" and type(value) is int:
            value = str(value)
        if not isinstance(value, str) or not re.fullmatch(r"[1-9][0-9]{0,24}", value):
            raise RuntimeError(f"X Ads report {key} is not an exact decimal identifier.")
        ids.append(value)
    if not ids:
        raise RuntimeError("X Ads report is missing both id_str and id.")
    if len(set(ids)) != 1:
        raise RuntimeError("X Ads report id_str and id disagree.")
    if expected is not None and ids[0] != expected:
        raise RuntimeError("X Ads report job_id differs from the requested job.")
    status = job.get("status")
    if not isinstance(status, str) or not re.fullmatch("[A-Z_]{1,32}", status):
        raise RuntimeError("X Ads report status is missing or invalid.")
    return ids[0], status


_REPORT_ORIGIN = "https://ton.twimg.com/"
# The API example uses advertiser-api-async-analytics. Live report jobs
# need not use that literal directory. Restrict the namespace and each
# component independently, without resolving redirects or decoding a path.
_REPORT_ROOTS = {"ads", "advertiser", "advertisers", "analytics", "stats", "reports", "reporting"}
_REPORT_COMPONENT = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}")
# Match raw ASCII without decoding or rebuilding a signed query. Values may
# contain base64 padding or percent escapes. Never accept paths in a key.
_QUERY_PAIR = re.compile(r"([A-Za-z0-9_.~-]{1,64})=(?:[A-Za-z0-9._~+/=-]|%[0-9a-fA-F]{2})+")


def _directory_issue(folders: list[str]) -> str | None:
    if not folders:
        return "missing report directory"
    if len(folders) > 8:
        return "too many nested directories"
    if any(not _REPORT_COMPONENT.fullmatch(folder) for folder in folders):
        return "invalid nested or encoded path"
    # Require a complete leading namespace token, never a substring of
    # an unrelated directory. Only allow literal ASCII path components.
    root = re.split("[-_]", folders[0], maxsplit=1)[0]
    if root not in _REPORT_ROOTS:
        return "unexpected report directory"
    return None


def _filename_issue(job_id: str, filename: str) -> str | None:
    if "%" in filename:
        return "encoded path"
    if not filename.endswith(".json.gz"):
        return "unexpected file extension"
    # Match a whole decimal identifier, never an ID substring or a query
    # parameter. X can repeat the stats_job label or use the job ID alone.
    match = re.fullmatch(r"(?:stats[_-]job[_-])?([1-9][0-9]{0,24})(?:[._-][A-Za-z0-9_-]{1,128})?\.json\.gz", filename)
    if not match:
        return "unexpected filename structure"
    if match[1] != job_id:
        return "filename job id mismatch"
    return None


def _query_issue(query: str) -> str | None:
    pairs = query.split("&")
    if len(pairs) > 24:
        return "too many query fields"
    seen: set[str] = set()
    for pair in pairs:
        field = _QUERY_PAIR.fullmatch(pair)
        if not field or field[1].lower() in seen:
            return "malformed or duplicate query field"
        seen.add(field[1].lower())
    return None


def _location_issue(job_id: str, url: JSONValue) -> str | None:
    """Check the provider URL before egress. Only fixed labels may leave here."""
    if url is None or url == "":
        return "missing URL"
    if not isinstance(url, str):
        return "URL type"
    if len(url) > 8192 or not url.isascii() or not url.isprintable() or " " in url:
        return "URL length or characters"
    if "#" in url or "\\" in url:
        return "fragment or backslash"
    if not url.startswith("https://"):
        return "HTTPS required"
    if not url.startswith(_REPORT_ORIGIN):
        return "unapproved CDN authority"
    path, delimiter, query = url[len(_REPORT_ORIGIN):].partition("?")
    *folders, filename = path.split("/")
    # Report independent failures together, using only fixed labels. Do
    # not expose any part of a possibly signed provider URL.
    issues = (_directory_issue(folders), _filename_issue(job_id, filename),
              _query_issue(query) if delimiter else None)
    return ", ".join(issue for issue in issues if issue) or None


def _download(job_id: str, url: JSONValue) -> JSONObject:
    issue = _location_issue(job_id, url)
    if issue:
        raise RuntimeError(f"X Ads rejected the report location before download ({issue}).")
    # Only a signed API response can supply this location. Use the shared
    # redirect-free transport with no API credentials, headers or cookies.
    try:
        body = request_bytes("GET", cast(str, url), max_bytes=2 * 1024 * 1024, failure_message="X Ads report download failed.")
    except WebRequestError as exc:
        # Do not chain an HTTP exception that might contain a signed URL.
        status = exc.status
        oversized = str(exc) == RESPONSE_TOO_LARGE_MESSAGE
    else:
        return _decode_report(body)
    message = "X Ads report download failed."
    if oversized:
        message = "X Ads report exceeds the compressed size limit."
    elif status in (403, 404, 410):
        message = "X Ads report file unavailable. Check job status and expiry with find_audience_reports."
    elif 300 <= status < 400:
        message = "X Ads report redirect refused."
    raise WebRequestError(message, status=status, operation="GET X Ads analytics file")


def _decode_report(body: bytes) -> JSONObject:
    limit = 8 * 1024 * 1024
    try:
        with gzip.GzipFile(fileobj=io.BytesIO(body)) as stream:
            content = stream.read(limit + 1)
    except (OSError, EOFError, zlib.error):
        raise RuntimeError("X Ads report is not a complete gzip archive.") from None
    if len(content) > limit:
        raise RuntimeError("X Ads report exceeds the expanded size limit.")
    try:
        report = json.loads(content)
    except (ValueError, RecursionError):
        raise RuntimeError("X Ads report contains invalid JSON.") from None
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
    differences = _scope_differences(scope, params)
    if differences:
        raise RuntimeError("X Ads downloaded report mismatch in " + ", ".join(differences) + ".")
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


def _report_params(values: JSONObject) -> dict[str, str]:
    return {
        "entity": "CAMPAIGN", "entity_ids": str(values["campaign_id"]), "granularity": "TOTAL",
        "placement": "ALL_ON_TWITTER", "metric_groups": GROUPS,
        **{key: str(values[key]) for key in ("start_time", "end_time", "segmentation_type", "country") if key in values},
    }


def find_reports(client: Client, account_id: str, values: JSONObject, page: dict[str, str], count: int) -> JSONObject:
    """Recover matching jobs after ambiguous submissions without creating a job."""
    jobs, cursor = page_data(client.request("GET", f"/stats/jobs/accounts/{account_id}", page), limit=count)
    params = _report_params(values)
    matches: list[JSONValue] = []
    for job in jobs:
        if _scope_differences(job, params):
            continue
        job_id, status = _job_identity(job, account_id)
        matches.append({"job_id": job_id, "status": status, "created_at": s.returned_time(job.get("created_at")),
                        "expires_at": s.returned_time(job.get("expires_at")),
                        "location_issue": _location_issue(job_id, job.get("url")) if status == "SUCCESS" else None})
    return {"reports": matches, "next_cursor": cursor}


def audience(client: Client, account_id: str, values: JSONObject, currency: str, *, start: bool) -> JSONObject:
    params = _report_params(values)
    path = f"/stats/jobs/accounts/{account_id}"
    if start:
        job = object_data(client.request("POST", path, params))
    else:
        # X may supply a cursor even for a single filtered job id.
        jobs, _ = page_data(client.request("GET", path, {"job_ids": str(values["job_id"])}), limit=1)
        if not jobs:
            raise RuntimeError("X Ads report job unavailable or expired.")
        job = jobs[0]
    job_id, status = _job_identity(job, account_id, values.get("job_id"))
    differences = _scope_differences(job, params)
    if differences:
        raise RuntimeError("X Ads report job mismatch in " + ", ".join(differences) + ".")
    result: JSONObject = {**values, "job_id": job_id, "status": status, "country": params.get("country"),
                          "placement": params["placement"], "currency": currency}
    if start:
        return result
    offset = cast(int, result.pop("offset", 0))
    items = _segments(_download(job_id, job.get("url")), params, account_id) if status == "SUCCESS" else []
    return {**result, "segments": items[offset:offset + 20], "next_offset": offset + 20 if offset + 20 < len(items) else None}
