"""Translate Kern's closed action inputs into TradingView arguments."""

import json
import re
from datetime import date, datetime

from host.runtime.tools.schema import validate_against_schema
from host.tools.host_api import HostAPI
from host.tools.json_types import JSONObject
from host.tools.shared.inputs import decoded_url_component_values
from host.tools.tradingview.actions import BY_ID, ID_FIELDS

ID_PATTERNS = {
    "watchlist_id": r"[0-9]{1,20}",
    "script_id": r"(?:USER|PUB|STD);[A-Za-z0-9_.:/-]{1,256}",
    "id": r"[A-Za-z0-9_.:/-]{1,512}",
    "view_id": r"[A-Za-z0-9_.:/+=-]{1,512}",
}
PINE_RUNS = {"get_pine_script_info", "run_pine_backtest", "run_pine_indicator"}
LIMITS = {"get_news": 200, "get_alerts_log": 2000, "search_pine_scripts": 50, "run_screener": 1000}


def _unique(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate JSON key.")
        result[key] = value
    return result


def _object(field, raw):
    try:
        obj = json.loads(raw, object_pairs_hook=_unique)
    except (ValueError, TypeError, RecursionError):
        raise ValueError(f"{field} requires a JSON object with unique keys.") from None
    if not isinstance(obj, dict):
        raise ValueError(f"{field} requires a JSON object.")
    for key, value in obj.items():
        if field == "inputs":
            valid = re.fullmatch(r"in_[0-9]+", key) and type(value) in (int, float, str, bool)
        elif key in {"index", "analyst_rating"}:
            valid = isinstance(value, (str, int, float)) and not isinstance(value, bool)
        else:
            valid = (re.fullmatch(r"[A-Za-z0-9_.|+-]+", key) and isinstance(value, list) and len(value) == 2
                     and all(item is None or type(item) in (int, float) for item in value))
        if not valid:
            raise ValueError(f"Unsupported entry in {field}.")
    return obj


def parameters(action: str, value: JSONObject, api: HostAPI) -> JSONObject:
    spec = BY_ID[action]
    # Structural validation is also applied during approval replay.
    error = validate_against_schema(value, spec.input_schema)
    if error:
        raise ValueError(error)
    args = dict(value)
    for key, item in value.items():
        if key in ID_FIELDS and (not isinstance(item, str) or not re.fullmatch(ID_PATTERNS[key], item)):
            raise ValueError(f"Invalid TradingView {key}.")
        if key in ("date_from", "date_to", "start_date", "end_date") and isinstance(item, str):
            try:
                if len(item) == 10:
                    date.fromisoformat(item)
                else:
                    datetime.fromisoformat(item.replace("Z", "+00:00"))
            except ValueError:
                raise ValueError(f"Use an ISO date or timestamp for {key}.") from None
        if isinstance(item, list) and not item:
            raise ValueError(f"{key} must contain at least one item.")
        if spec.approval == "direct":
            for scalar in item if isinstance(item, list) else [item]:
                if isinstance(scalar, str):
                    options = dict(allow_identifiers=key in ID_FIELDS, allow_machine_tokens=key in ID_FIELDS,
                                   allow_longer_text=key == "code")
                    api.outbound.guard_request_parameter_string(scalar, **options)
                    for decoded in decoded_url_component_values(scalar, plus=True):
                        api.outbound.guard_request_parameter_string(decoded, **options)
        if key in ("inputs", "filters"):
            obj = _object(key, item)
            # JSON escapes can conceal strings from inspection of the original input.
            for subkey, subvalue in obj.items():
                for part in [subkey, *(subvalue if isinstance(subvalue, list) else [subvalue])]:
                    if isinstance(part, str):
                        api.outbound.guard_request_parameter_string(part)
                        for decoded in decoded_url_component_values(part, plus=True):
                            api.outbound.guard_request_parameter_string(decoded)
            args[key] = obj
    if action in PINE_RUNS and (("code" in args) == ("script_id" in args) or "version" in args and "script_id" not in args):
        raise ValueError("Supply exactly one of code or script_id. A version requires script_id.")
    if action == "update_pine_script" and not str(args["script_id"]).startswith("USER;"):
        raise ValueError("Only an owned USER script can be updated.")
    if action == "update_watchlist" and not ({"name", "description"} & args.keys()):
        raise ValueError("Supply a watchlist name or description.")
    if action == "create_alert":
        if "conditions" in args:
            if "price" in args or "condition" in args:
                raise ValueError("Choose either a price threshold or one raw price condition.")
            raw = args["conditions"]
            if not isinstance(raw, str):
                raise ValueError("Expected a JSON array of conditions.")
            try:
                conditions = json.loads(raw, object_pairs_hook=_unique)
            except (ValueError, RecursionError):
                raise ValueError("Invalid TradingView price condition.") from None
            if not isinstance(conditions, list) or len(conditions) != 1 or not isinstance(conditions[0], dict):
                raise ValueError("TradingView supports one price condition.")
            args["conditions"] = conditions
        elif "price" not in args:
            raise ValueError("Supply a price for the alert.")
    if action == "run_pine_backtest" and "date_to" in args and "date_from" not in args:
        raise ValueError("A backtest end date requires a start date.")
    if action == "get_symbol_data_batch" and isinstance(args["symbols"], list) and len(args["symbols"]) > 50:
        raise ValueError("A batch supports up to 50 symbols.")
    for key in ("limit", "count", "return_bars", "calc_bars_count", "days", "alert_id", "offset", "include_trades"):
        number = args.get(key)
        if isinstance(number, int):
            low = 0 if key in ("offset", "include_trades") else 1
            high = {"return_bars": 1000, "include_trades": 200, "limit": LIMITS.get(action, 2**53-1)}.get(key, 2**53-1)
            if not low <= number <= high:
                raise ValueError(f"{key} must be between {low} and {high}.")
    ids = args.get("alert_ids")
    if isinstance(ids, list) and any(type(i) is not int or i <= 0 or i > 2**53-1 for i in ids):
        raise ValueError("Alert IDs must be positive safe integers.")
    if action in {"create_alert", "update_alert"}:
        if "condition" in args and args["condition"] not in ("cross", "cross_up", "cross_down", "greater", "less"):
            raise ValueError("Unsupported TradingView price comparison.")
        if len(str(args.get("message", ""))) > 4000:
            raise ValueError("Alert messages allow up to 4000 characters.")
    name_limits = {"create_watchlist": 500, "update_watchlist": 500, "create_alert": 300,
                   "update_alert": 300, "create_pine_script": 128}
    if action in name_limits and len(str(args.get("name", ""))) > name_limits[action]:
        raise ValueError(f"The name exceeds TradingView's {name_limits[action]}-character limit.")
    if "min_importance" in args and args["min_importance"] not in (-1, 0, 1):
        raise ValueError("Calendar importance must be -1, 0 or 1.")
    json.dumps(args, allow_nan=False)
    return args
