"""One account demographic metric, dimension and Meta timeframe per read."""

from __future__ import annotations

from host.tools.json_types import JSONObject, JSONValue
from host.tools.manifest import ActionSpec
from host.tools.shared import inputs, outputs
from host.tools.shared.inputs import ToolInputValidationError

METRICS = ("reached_audience_demographics", "engaged_audience_demographics", "follower_demographics")
BREAKDOWNS = ("country", "city", "age", "gender")
# Graph v20 removed the four follower-only selectors for reached and engaged audiences.
# https://developers.facebook.com/docs/graph-api/changelog/version20.0
AUDIENCE_WINDOWS = ("this_week", "this_month")
TIMEFRAMES = (*AUDIENCE_WINDOWS, "prev_month", "last_14_days", "last_30_days", "last_90_days")

ACTION = ActionSpec(
    id="get_audience_insights",
    description=(
        "Read aggregate demographics for the connected professional account. Choose accounts reached, "
        "accounts that engaged, or followers. Never attribute these buckets to an individual post or Reel. "
        "Requires Instagram insights permission."
    ),
    data_policy=(
        "Direct read without approval. Meta receives the connected account ID and fixed-choice insights "
        "parameters. Aggregate buckets return to the host and active model context."
    ),
    input_schema=inputs.schema({
        "metric": {"type": "string", "enum": [*METRICS], "description": "One account audience."},
        "breakdown": {"type": "string", "enum": [*BREAKDOWNS], "description": "One demographic dimension."},
        "timeframe": {"type": "string", "enum": [*TIMEFRAMES], "description": (
            "Use this_week (7 days) or this_month (30 days) for reach and engagement. "
            "Followers also support prev_month, last_14_days, last_30_days and last_90_days."
        )},
    }, ["metric", "breakdown", "timeframe"]),
    output_schema=outputs.obj({
        "message": outputs.text("Availability and limits on interpreting the returned buckets."),
        "account_id": outputs.text("Verified professional Instagram account ID."),
        "metric": outputs.text("Requested account audience."),
        "breakdown": outputs.text("Requested dimension of each bucket."),
        "timeframe": outputs.text("Requested Meta window, which controls the demographic data."),
        "period": outputs.text("Graph aggregation parameter lifetime. The timeframe limits this request."),
        "metric_type": outputs.text("Graph aggregation type total_value."),
        "buckets": outputs.array_of(outputs.obj({
            "label": outputs.text("Dimension value as reported by Instagram."),
            "count": outputs.nullable({"type": "integer"}, "Reported accounts, null if Instagram omitted the count."),
        }, ["label", "count"]), "Provider buckets in returned order. Empty means no breakdown was returned."),
    }, ["message", "account_id", "metric", "breakdown", "timeframe", "period", "metric_type", "buckets"]),
)


def parameters(tool_input: JSONObject) -> dict[str, str]:
    if set(tool_input) != {"metric", "breakdown", "timeframe"}:
        raise ToolInputValidationError("get_audience_insights requires exactly metric, breakdown and timeframe.")
    metric, breakdown, timeframe = tool_input["metric"], tool_input["breakdown"], tool_input["timeframe"]
    if not isinstance(metric, str) or metric not in METRICS:
        raise ToolInputValidationError("Use one of these Instagram metrics: " + ", ".join(METRICS))
    if not isinstance(breakdown, str) or breakdown not in BREAKDOWNS:
        raise ToolInputValidationError("Use one Instagram breakdown: " + ", ".join(BREAKDOWNS))
    allowed = TIMEFRAMES if metric == "follower_demographics" else AUDIENCE_WINDOWS
    if not isinstance(timeframe, str) or timeframe not in allowed:
        raise ToolInputValidationError(f"Supported timeframes for {metric}: " + ", ".join(allowed))
    return {"metric": metric, "breakdown": breakdown, "timeframe": timeframe,
            "period": "lifetime", "metric_type": "total_value"}


def _buckets(rows: list[JSONObject], params: dict[str, str]) -> list[JSONValue]:
    if not rows:
        return []
    invalid = "Instagram returned an invalid or mismatched audience breakdown."
    row = rows[0]
    if (len(rows) != 1 or row.get("name") != params["metric"]
            or any(key in row and row[key] != params[key] for key in ("period", "timeframe", "metric_type"))):
        raise RuntimeError(invalid)
    total = row.get("total_value")
    if total is None:
        return []
    if not isinstance(total, dict):
        raise RuntimeError(invalid)
    groups = total.get("breakdowns")
    if groups is None or groups == []:
        return []
    if not isinstance(groups, list) or len(groups) != 1 or not isinstance(groups[0], dict):
        raise RuntimeError(invalid)
    group = groups[0]
    # Meta's demographic example includes the timeframe as a separate
    # dimension with an uppercase enum value. Match by key, never position.
    keys = group.get("dimension_keys")
    dimension = params["breakdown"]
    if not isinstance(keys, list) or keys not in (
        [dimension], ["timeframe", dimension], [dimension, "timeframe"]
    ):
        raise RuntimeError(invalid)
    results = group.get("results")
    if results is None:
        return []
    if not isinstance(results, list):
        raise RuntimeError(invalid)
    buckets: list[JSONValue] = []
    for result in results:
        if not isinstance(result, dict):
            raise RuntimeError(invalid)
        values, count = result.get("dimension_values"), result.get("value")
        if not isinstance(values, list) or len(values) != len(keys):
            raise RuntimeError(invalid)
        if "timeframe" in keys:
            window = values[keys.index("timeframe")]
            if window not in (params["timeframe"], params["timeframe"].upper()):
                raise RuntimeError(invalid)
        label = values[keys.index(dimension)]
        if not isinstance(label, str) or not label.strip():
            raise RuntimeError(invalid)
        if count is not None and (isinstance(count, bool) or not isinstance(count, int) or count < 0):
            raise RuntimeError(invalid)
        buckets.append({"label": label, "count": count})
    return buckets


def result(account_id: str, params: dict[str, str], rows: list[JSONObject]) -> JSONObject:
    buckets = _buckets(rows, params)
    message = "Instagram returned account audience buckets." if buckets else "Instagram returned no audience buckets."
    return {
        "message": message + " Instagram reports up to 45 top groups with known demographics. Privacy thresholds apply. Missing counts and buckets are unknown.",
        "account_id": account_id,
        **params,
        "buckets": buckets,
    }
