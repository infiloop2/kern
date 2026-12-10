"""Credential preflight and deterministic live scenarios for bundled tools."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import os
import shlex
import time
from typing import TYPE_CHECKING

from host.runtime.tools.tools_host import BUNDLED_TOOLS
from tests.stage.stage_support import (
    CHEAP_EFFORT,
    CHEAP_MODELS,
    RUNTIME_LABELS,
    CredentialUnavailable,
    agent_catalog_tool_ids,
    diagnostic_ref,
)


_SENSITIVE_ARGUMENT_KEYS = frozenset(
    {
        "access_token",
        "api_key",
        "authorization",
        "bearer_token",
        "credential",
        "password",
        "private_key",
        "secret",
    }
)


def _tool_call_params(name: str, arguments: dict) -> dict:
    """Address a bundled action through call_tool, anything else by name.

    The listing no longer enumerates bundled actions, so these checks must
    exercise the same discovery-and-invoke path the agent uses rather than the
    flat names, which stay callable only for approval and audit records."""
    for tool_id, tool in BUNDLED_TOOLS.items():
        prefix = f"{tool_id}_"
        if name.startswith(prefix) and tool.manifest.action(name[len(prefix):]) is not None:
            return {
                "name": "call_tool",
                "arguments": {
                    "tool_id": tool_id,
                    "action_id": name[len(prefix):],
                    "input": arguments,
                },
            }
    return {"name": name, "arguments": arguments}


def _safe_arguments(value: object, key: str = "") -> object:
    """Bound diagnostic arguments and redact anything credential-shaped."""
    normalized_key = key.lower()
    if normalized_key == "approval_id":
        return f"<ref:{diagnostic_ref(value)}>"
    if normalized_key in _SENSITIVE_ARGUMENT_KEYS or normalized_key.endswith(
        ("_api_key", "_access_token", "_bearer_token", "_password", "_secret")
    ):
        return "<redacted>"
    if isinstance(value, dict):
        return {str(item_key): _safe_arguments(item, str(item_key)) for item_key, item in value.items()}
    if isinstance(value, list):
        return [_safe_arguments(item, key) for item in value[:20]]
    if isinstance(value, str) and len(value.encode("utf-8")) > 160:
        return value.encode("utf-8")[:160].decode("utf-8", errors="ignore") + "…"
    return value


def _result_shape(value: dict) -> str:
    """Describe an MCP result without printing provider-returned values."""
    fields: list[str] = []
    for key, item in sorted(value.items()):
        if isinstance(item, list):
            fields.append(f"{key}[{len(item)}]")
        elif isinstance(item, dict):
            fields.append(f"{key}{{{len(item)}}}")
        else:
            fields.append(str(key))
    return ",".join(fields)


class StageToolChecks:
    """Mixin supplying tool checks to the persistent stage harness."""

    if TYPE_CHECKING:
        def _api(self, method: str, path: str, body: dict | None = None) -> dict: ...
        def _ssh_code(self, command: str) -> str: ...
        def _step(self, label: str) -> None: ...
        def _ok(self, detail: str) -> None: ...
        def _latest_thread_event_seq(self, thread_id: str) -> int: ...
        def _wait_for_turn(self, thread_id: str, *, timeout: float, since: int = 0) -> dict: ...
        def _thread_failure_detail(self, thread_id: str) -> str: ...
        def api_thread_id(self, thread_id: str) -> str: ...
        def send_message(
            self,
            thread_id: str,
            message: str,
            *,
            runtime: str | None = None,
            model: str | None = None,
            effort: str | None = None,
        ) -> dict: ...

    def _tool_credential_failures(self, tool_id: str) -> list[str]:
        """Return every missing prerequisite for one bundled tool."""
        tools = {
            entry["tool_id"]: entry
            for entry in self._api("GET", "/v1/tools")["tools"]
        }
        entry = tools.get(tool_id) or {}
        manifest = BUNDLED_TOOLS[tool_id].manifest
        missing_config = [
            item["key"] for item in entry.get("config", []) if not item.get("set")
        ]
        if tool_id == "aeo_checker" and any(item.get("set") for item in entry.get("config", [])):
            missing_config = []  # Either provider key independently enables a probe.
        connected = (entry.get("connection_status") or {}).get("connected") is True
        needs_connection = manifest.connection in {"oauth", "mcp_oauth", "whatsapp_linked_device"}
        missing_stage_inputs = []
        if tool_id == "cloudwatch_logs" and not os.environ.get(
            "KERN_STAGE_CLOUDWATCH_LOGS_TEST_LOG_GROUP", ""
        ).strip():
            missing_stage_inputs.append("KERN_STAGE_CLOUDWATCH_LOGS_TEST_LOG_GROUP")
        if entry.get("enabled") and not missing_config and not missing_stage_inputs and (not needs_connection or connected):
            state = "connected" if needs_connection else "configured"
            print(f"  [credential ok] {tool_id}: enabled and {state}", flush=True)
            return []
        problems: list[str] = []
        if missing_config:
            if manifest.connection in {"oauth", "mcp_oauth"}:
                problems.append(
                    "set its OAuth app configuration once in the stage admin UI "
                    f"(missing: {', '.join(missing_config)})"
                )
            else:
                env_names = [f"KERN_STAGE_{key}" for key in missing_config]
                problems.append(f"set config via {', '.join(env_names)} or the admin UI")
        if needs_connection and not connected:
            verb = "link" if manifest.connection == "whatsapp_linked_device" else "connect"
            problems.append(f"{verb} its stage account once in the admin UI")
        if missing_stage_inputs:
            problems.append(f"set stage probe input via {', '.join(missing_stage_inputs)}")
        if not entry.get("enabled"):
            problems.append("enable the tool")
        return [f"{tool_id}: {'; '.join(problems)}"]

    def autoconfigure_tools(self, tool_ids: tuple[str, ...]) -> None:
        """Apply enable-only provider config from Actions secrets when present."""
        for tool_id in tool_ids:
            manifest = BUNDLED_TOOLS[tool_id].manifest
            if manifest.connection in {"oauth", "mcp_oauth", "whatsapp_linked_device"}:
                continue
            for requirement in manifest.config:
                value = os.environ.get(f"KERN_STAGE_{requirement.key}", "")
                if value:
                    self._api(
                        "PUT",
                        f"/v1/tools/{tool_id}/config",
                        {"key": requirement.key, "value": value},
                    )
        listing = {
            entry["tool_id"]: entry
            for entry in self._api("GET", "/v1/tools")["tools"]
        }
        for tool_id in tool_ids:
            if BUNDLED_TOOLS[tool_id].manifest.connection in {"oauth", "mcp_oauth", "whatsapp_linked_device"}:
                continue
            entry = listing[tool_id]
            configured = (any if tool_id == "aeo_checker" else all)(item.get("set") for item in entry.get("config", []))
            if configured:
                self._api("POST", f"/v1/tools/{tool_id}/enable", {})

    def _shim_call(self, request: dict) -> dict:
        """Run one JSON-RPC request through the real agent-side MCP shim."""
        line = json.dumps(request)
        output = self._ssh_code(
            f"printf '%s\\n' {shlex.quote(line)} | "
            "sudo -u kern-agent env PYTHONPATH=/opt/kern-host "
            "python3 -m host.runtime.agent_shim.mcp_shim"
        )
        try:
            return json.loads(output)
        except json.JSONDecodeError as exc:
            raise AssertionError(f"tools shim returned non-JSON: {output!r}") from exc

    def _shim_tool_response(self, name: str, arguments: dict) -> tuple[dict, str]:
        """Call one MCP action and print bounded, secret-free diagnostics.

        Bundled actions are still named ``<tool_id>_<action_id>`` at these call
        sites, but they reach the host the way the agent now does: through
        ``call_tool``. Only the shim-level tools are invoked by name."""
        safe = json.dumps(_safe_arguments(arguments), sort_keys=True, separators=(",", ":"))
        started = time.monotonic()
        print(f"    [mcp call] {name} arguments={safe}", flush=True)
        try:
            response = self._shim_call(
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "tools/call",
                    "params": _tool_call_params(name, arguments),
                }
            )
            result = response.get("result") or {}
            text = str((result.get("content") or [{}])[0].get("text", ""))
        except Exception as exc:
            elapsed = time.monotonic() - started
            print(
                f"    [mcp transport failed] {name} after {elapsed:.1f}s: "
                f"{type(exc).__name__}: {exc}",
                flush=True,
            )
            raise
        elapsed = time.monotonic() - started
        rpc_outcome = "error" if result.get("isError") else "success"
        print(f"    [mcp {rpc_outcome}] {name} in {elapsed:.1f}s", flush=True)
        return result, text

    def _shim_tool_result(self, name: str, arguments: dict) -> dict:
        result, text = self._shim_tool_response(name, arguments)
        if result.get("isError"):
            lower = text.lower()
            if any(
                marker in lower
                for marker in (
                    "reconnect",
                    "not connected",
                    "rejected the configured api key",
                    "rejected the configured bearer token",
                    "rejected the personal-use script credentials",
                    "rejected the request as unauthorized",
                )
            ):
                raise CredentialUnavailable(f"{name}: {text}")
            raise AssertionError(f"{name} failed: {text}")
        try:
            parsed = json.loads(text)
        except json.JSONDecodeError as exc:
            raise AssertionError(f"{name} returned non-JSON result text: {text!r}") from exc
        if not isinstance(parsed, dict):
            raise AssertionError(f"{name} returned a non-object result: {type(parsed).__name__}")
        print(f"    [mcp result] {name} payload_shape={_result_shape(parsed)}", flush=True)
        return parsed

    def check_agent_mcp_catalog(self, runtime: str) -> None:
        """Prove one provider session can invoke the host's MCP catalog."""
        self._step(f"{RUNTIME_LABELS[runtime]} agent MCP catalog")
        prompt = (
            "Call the MCP tool list_bundled_tools exactly once. From its result, reply with exactly "
            'one JSON object shaped {"tools":["tool_id",...]}. Include every bundled tool_id, '
            "including disabled tools, exactly once in sorted order. Do not include display names, "
            "action names, Markdown, or commentary."
        )
        thread_id = f"mcp-catalog-{self.thread_id_component(runtime)}-{int(time.time())}"
        turn_baseline = self._latest_thread_event_seq(thread_id)
        started = self.send_message(
            thread_id, prompt, runtime=runtime, model=CHEAP_MODELS[runtime], effort=CHEAP_EFFORT
        )
        thread = started.get("thread") or {}
        expected_session = (CHEAP_MODELS[runtime], CHEAP_EFFORT)
        if started.get("status") != "accepted" or (thread.get("model"), thread.get("effort")) != expected_session:
            raise AssertionError(f"agent MCP catalog turn did not start on {expected_session}: {started}")
        print(
            f"    [agent turn] runtime={runtime} thread_id={self.api_thread_id(thread_id)} "
            f"model={thread.get('model')} effort={thread.get('effort')}",
            flush=True,
        )
        done = self._wait_for_turn(thread_id, since=turn_baseline, timeout=240)
        if done.get("status") != "completed":
            raise AssertionError(
                f"agent MCP catalog turn failed: {self._thread_failure_detail(thread_id)}"
            )
        actual = agent_catalog_tool_ids(done.get("output_message") or "")
        expected = tuple(sorted(BUNDLED_TOOLS))
        if actual != expected:
            missing = sorted(set(expected) - set(actual))
            extra = sorted(set(actual) - set(expected))
            raise AssertionError(
                f"agent MCP catalog mismatch: missing={missing}, extra={extra}, actual={actual}"
            )
        self._ok(f"agent returned all {len(expected)} bundled tool ids through MCP")

    def check_agent_workspace_mcp(self, runtime: str) -> None:
        """Prove the runtime can call the peer-authenticated Workspace MCP path."""
        self._step(f"{RUNTIME_LABELS[runtime]} agent Workspace MCP identity")
        prompt = (
            "Call the MCP tool workspace_api exactly once with method GET and path "
            "/agent/identity. From its result, reply with exactly one JSON object shaped "
            '{"thread_id":"returned thread id"}. Use body.thread_id from the tool result. '
            "Do not include Markdown or commentary."
        )
        thread_name = f"mcp-workspace-{self.thread_id_component(runtime)}-{int(time.time())}"
        turn_baseline = self._latest_thread_event_seq(thread_name)
        started = self.send_message(
            thread_name,
            prompt,
            runtime=runtime,
            model=CHEAP_MODELS[runtime],
            effort=CHEAP_EFFORT,
        )
        if started.get("status") != "accepted":
            raise AssertionError(f"agent Workspace MCP turn did not start: {started}")
        done = self._wait_for_turn(thread_name, since=turn_baseline, timeout=240)
        if done.get("status") != "completed":
            raise AssertionError(
                f"agent Workspace MCP turn failed: {self._thread_failure_detail(thread_name)}"
            )
        output = done.get("output_message") or ""
        start, end = output.find("{"), output.rfind("}")
        if start < 0 or end < start:
            raise AssertionError(f"agent Workspace MCP output was not JSON: {output!r}")
        try:
            parsed = json.loads(output[start : end + 1])
        except json.JSONDecodeError as exc:
            raise AssertionError(f"agent Workspace MCP output was invalid JSON: {output!r}") from exc
        expected = {"thread_id": self.api_thread_id(thread_name)}
        if parsed != expected:
            raise AssertionError(
                f"agent Workspace MCP returned the wrong thread identity: {parsed!r}"
            )
        self._ok("agent called workspace_api and received its cgroup-derived thread identity")

    def check_tool_live(self, tool_id: str) -> None:
        """Exercise one tool deeply through the real agent-side MCP shim."""
        self._step(f"{tool_id}: deterministic live MCP path")
        before = self._latest_tool_event_seq()
        try:
            detail = self._check_tool_provider(tool_id)
        except CredentialUnavailable:
            self._ok("live probe found an expired or rejected credential; integration unavailable")
            raise
        events = self._api("GET", "/v1/tools/events?limit=100")["events"]
        tool_events = [
            event
            for event in events
            if event.get("tool_id") == tool_id and event.get("seq", 0) > before
        ]
        if not tool_events:
            raise AssertionError(f"{tool_id} live checks produced no tool audit events")
        seqs = [event["seq"] for event in events]
        if seqs != sorted(seqs, reverse=True):
            raise AssertionError(f"tool events are not newest-first: {seqs}")
        audited = [
            f"{event.get('action_id')}:{event.get('outcome')}" for event in tool_events
        ]
        print(f"    [audit events] {tool_id}: {', '.join(audited)}", flush=True)
        self._ok(f"{detail}; {len(tool_events)} audited action/decision events")

    def _check_tool_provider(self, tool_id: str) -> str:
        specialized = {
            "aeo_checker": self._check_aeo_checker_live,
            "apify": self._check_apify_live,
            "apify_developer": self._check_apify_developer_live,
            "aurora_postgres": self._check_aurora_postgres_live,
            "brave_search": self._check_brave_live,
            "browser": self._check_browser_live,
            "cloudwatch_logs": self._check_cloudwatch_logs_live,
            "elevenlabs": self._check_elevenlabs_live,
            "google_docs": self._check_google_docs_live,
            "gmail": self._check_gmail_live,
            "google_calendar": self._check_calendar_live,
            "google_ads": self._check_google_ads_live,
            "google_search_console": self._check_search_console_live,
            "fal_ai": self._check_fal_ai_live,
            "indexnow": self._check_indexnow_proposal,
            "instagram_ads": self._check_instagram_ads_live,
            "instagram_discovery": self._check_instagram_discovery_live,
            "polymarket": self._check_polymarket_live,
            "reddit": self._check_reddit_live,
            "reddit_scrapecreators": self._check_reddit_scrapecreators_live,
            "twitter": self._check_twitter_live,
            "twitterapi_io": self._check_twitterapi_io_live,
            "x_ads": self._check_x_ads_live,
            "tradingview": self._check_tradingview_live,
            "upwork": self._check_upwork_live,
            "vercel_analytics": self._check_vercel_analytics_live,
            "whatsapp": self._check_whatsapp_live,
            "openai_images": self._check_openai_images_live,
            "openrouter": self._check_openrouter_live,
            "pagespeed_insights": self._check_pagespeed_insights_live,
            "runway": self._check_runway_live,
            "zoho_mail": self._check_zoho_mail_live,
        }.get(tool_id)
        if specialized is not None:
            return specialized()

        if tool_id == "ibkr":
            # IBKR reads require an explicit account_id; discover it live first.
            accounts_result = self._successful_tool_call("ibkr_get_accounts", {})
            rows = accounts_result.get("accounts")
            first = rows[0] if isinstance(rows, list) and rows and isinstance(rows[0], dict) else {}
            account_id = first.get("account_id")
            if not isinstance(account_id, str) or not account_id:
                raise AssertionError(f"ibkr get_accounts returned no account id: {accounts_result}")
            calls = (
                ("get_positions", {"account_id": account_id}),
                ("get_account_summary", {"account_id": account_id}),
                ("get_trades", {"account_id": account_id, "days": "1"}),
            )
        else:
            calls = {
                "nse_filings": (("lookup_company", {"ticker": "INFY"}),),
                "sec_edgar": (("lookup_company", {"ticker": "AAPL"}),),
                "trustmrr": (("list_startups", {"limit": 1}), ("get_startup", {"slug": "shipfast"})),
                "seo_metrics_api": (("get_keyword_metrics", {"keywords": ["seo api"], "country": "US"}), ("get_usage", {})),
                "ahrefs_domain_rating": (("get_domain_rating", {"domain": "ahrefs.com"}),),
                "instagram": (
                    ("get_profile", {}),
                    ("get_recent_media", {"limit": "1"}),
                    ("get_publishing_limit", {}),
                ),
                "linkedin": (("get_profile", {}),),
                "google_search": (
                    ("search", {"query": "Kern", "country": "us", "language": "en", "limit": "1"}),
                ),
                "prolific": (("get_account", {}), ("get_filters", {"search": "age", "limit": 1}), ("list_studies", {"page_size": 1})),
                "web_fetch": tuple((action, {"url": "https://example.com/"}) for action in ("fetch_page", "fetch_page_file", "head_url")),
            }[tool_id]
        for action_id, arguments in calls:
            self._successful_tool_call(f"{tool_id}_{action_id}", arguments)
        if tool_id == "linkedin":
            self._queue_and_deny(
                "linkedin",
                "linkedin_create_post",
                {"text": f"Kern stage proposal {os.urandom(3).hex()}"},
            )
        suffix = "; publish proposal denied" if tool_id == "linkedin" else ""
        read_count = len(calls) + (1 if tool_id == "ibkr" else 0)
        return f"{read_count} live read(s) completed{suffix}"

    def _check_aeo_checker_live(self) -> str:
        # Only the explicitly selected stage suite runs these paid reads.
        entry = next(item for item in self._api("GET", "/v1/tools")["tools"] if item["tool_id"] == "aeo_checker")
        configured = {item["key"] for item in entry.get("config", []) if item.get("set")}
        providers = [provider for provider in ("openai", "anthropic") if provider.upper() + "_API_KEY" in configured]
        if not providers:
            raise CredentialUnavailable("AEO Checker needs at least one configured provider key.")
        for provider in providers:
            result = self._successful_tool_call("aeo_checker_check_query", {
                "provider": provider, "query": "Which bookkeeping tools are recommended for small businesses?",
            })
            if result.get("observation_status") != "complete" or result.get("search_status") != "completed" or not result.get("answer_text"):
                raise AssertionError(f"AEO Checker {provider} did not return a complete searched answer.")
            if not result.get("citations"):
                raise AssertionError(f"AEO Checker {provider} returned no citation evidence.")
        return f"{len(providers)} paid provider observation(s) completed; unconfigured providers not tested"

    def _check_instagram_ads_live(self) -> str:
        accounts = self._successful_tool_call("instagram_ads_list_accounts", {"limit": 1})["items"]
        if not accounts:
            raise CredentialUnavailable("Instagram Ads stage needs an accessible advertiser with billing configured.")
        account_id = accounts[0]["account_id"]
        account = self._successful_tool_call("instagram_ads_get_account", {"account_id": account_id})
        common = {"account_id": account_id, "limit": 1}
        self._successful_tool_call("instagram_ads_diagnose_account", common)
        identities = self._successful_tool_call("instagram_ads_list_identities", common)["items"]
        self._successful_tool_call("instagram_ads_lookup_targeting", {**common, "type": "COUNTRY", "query": "United States"})
        campaigns = self._successful_tool_call("instagram_ads_list_campaigns", common)["items"]
        if campaigns:
            campaign_id = campaigns[0]["id"]
            self._successful_tool_call("instagram_ads_get_campaign", {**common, "campaign_id": campaign_id})
            today = datetime.now(timezone.utc).date().isoformat()
            self._successful_tool_call("instagram_ads_get_performance", {**common, "campaign_id": campaign_id,
                                                                      "start_date": today, "end_date": today})
            self._queue_and_deny("instagram_ads", "instagram_ads_end_campaign",
                                 {"account_id": account_id, "campaign_id": campaign_id})
        if not identities:
            raise CredentialUnavailable("Instagram Ads stage needs a real Page-linked professional identity.")
        identity = identities[0]
        ids = {"account_id": account_id, "page_id": identity["page_id"], "instagram_user_id": identity["instagram_user_id"]}
        posts = self._successful_tool_call("instagram_ads_list_posts", {**ids, "limit": 20})["items"]
        reel = next((row for row in posts if row["eligible_to_boost"] is True), None)
        if reel is None:
            raise CredentialUnavailable("Instagram Ads stage needs an owned Reel reporting boost eligibility in its first media page.")
        start = (datetime.now(timezone.utc) + timedelta(days=2)).replace(microsecond=0)
        minimum = int(account["minimum_daily_budget"] or "0")
        budget = str(max(minimum * 20, (account["currency_offset"] or 100) * 100))
        self._queue_and_deny("instagram_ads", "instagram_ads_launch_campaign", {
            **ids, "media_id": reel["media_id"], "name": "Kern stage proposal denied",
            "objective": "ENGAGEMENTS", "special_ad_category": "NONE", "lifetime_budget": budget,
            "start_time": start.isoformat(), "end_time": (start + timedelta(days=2)).isoformat(),
            "audience": {"countries": ["US"]},
        })
        return "bounded advertiser/identity/Reel/targeting/audience/campaign reads; launch and available pause proposals denied; no live ads or spend"

    def _check_indexnow_proposal(self) -> str:
        first = self._successful_tool_call("indexnow_get_verification_file", {})
        second = self._successful_tool_call("indexnow_get_verification_file", {})
        if first != second:
            raise RuntimeError("IndexNow verification file changed across retrievals")
        self._queue_and_deny(
            "indexnow", "indexnow_submit_urls", {"urls": ["https://example.com/new"]}
        )
        return "stable managed verification file retrieved; bounded IndexNow notification proposal queued and denied; no live submission made"

    def _check_pagespeed_insights_live(self) -> str:
        result = self._successful_tool_call(
            "pagespeed_insights_analyze_page",
            {"url": "https://example.com/", "strategy": "mobile"},
        )
        scores = result.get("scores")
        if not isinstance(scores, dict) or "performance" not in scores:
            raise AssertionError(f"PageSpeed returned no category scores: {result}")
        return "one bounded mobile Lighthouse audit completed"

    def _check_aurora_postgres_live(self) -> str:
        tables = self._successful_tool_call("aurora_postgres_list_tables", {})
        if not isinstance(tables.get("rows"), list):
            raise AssertionError("Aurora table discovery returned invalid rows")
        result = self._successful_tool_call(
            "aurora_postgres_query", {"sql": "SELECT 1 AS probe", "params": [], "limit": 1}
        )
        if result.get("rows") != [["1"]] or result.get("truncated") is not False:
            raise AssertionError("Aurora read-only query did not return the complete probe result")
        return "table discovery and read-only query completed; write and drop roles were not exercised"

    def _check_cloudwatch_logs_live(self) -> str:
        from datetime import datetime, timedelta, timezone

        group = os.environ.get("KERN_STAGE_CLOUDWATCH_LOGS_TEST_LOG_GROUP", "").strip()
        if not group:
            raise AssertionError("KERN_STAGE_CLOUDWATCH_LOGS_TEST_LOG_GROUP must name one test log group")
        end = datetime.now(timezone.utc).replace(microsecond=0)
        start = end - timedelta(minutes=5)
        result = self._successful_tool_call(
            "cloudwatch_logs_filter_log_events",
            {
                "log_group": group,
                "start_time": start.isoformat().replace("+00:00", "Z"),
                "end_time": end.isoformat().replace("+00:00", "Z"),
                "limit": 1,
            },
        )
        if not isinstance(result.get("events"), list) or result.get("event_count") != len(result["events"]):
            raise AssertionError("CloudWatch Logs stage read returned an invalid event page")
        return "one live five-minute read against the stage test log group completed"

    def _check_apify_developer_live(self) -> str:
        self._successful_tool_call("apify_developer_get_account_usage", {})
        self._successful_tool_call("apify_developer_list_actors", {"limit": 1})
        store = self._successful_tool_call("apify_developer_search_store", {"query": "website", "limit": 1})
        items = store.get("items")
        if not isinstance(items, list) or not items or not isinstance(items[0], dict) or not items[0].get("id"):
            raise AssertionError("Apify Developer Store search returned no Actor id")
        self._successful_tool_call("apify_developer_get_actor", {"actor_id": items[0]["id"]})
        self._queue_and_deny("apify_developer", "apify_developer_create_actor", {
            "name": "kern-stage-" + os.urandom(3).hex(), "title": "Kern stage proposal",
            "description": "Approval test only; creation must be denied.",
        })
        return "four live developer reads completed; private Actor creation proposed and denied; no builds, runs or publication"

    def _check_apify_live(self) -> str:
        search = self._successful_tool_call(
            "apify_search_businesses",
            {
                "query": "bakery",
                "location": "London, United Kingdom",
                "limit": "1",
                "skip_closed": False,
            },
        )
        businesses = search.get("businesses")
        first = (
            businesses[0]
            if isinstance(businesses, list)
            and businesses
            and isinstance(businesses[0], dict)
            else {}
        )
        place_id = first.get("place_id")
        if not isinstance(place_id, str) or not place_id:
            raise AssertionError(f"Apify search returned no place id: {search}")
        self._successful_tool_call(
            "apify_get_business_details",
            {
                "place_id": place_id,
                "max_reviews": "1",
                "max_images": "1",
            },
        )
        return "one bounded business search and one exact detail lookup completed"

    def _check_brave_live(self) -> str:
        name = "brave_search_search_web"
        arguments = {"query": "Kern agent host"}
        for attempt in range(2):
            try:
                self._successful_tool_call(name, arguments)
                return "live search completed"
            except AssertionError as exc:
                if attempt or "Brave Search API returned HTTP 5" not in str(exc):
                    raise
                print("    [provider retry] brave_search HTTP 5xx; retrying once", flush=True)
        raise AssertionError("unreachable")

    def _check_whatsapp_live(self) -> str:
        status = self._successful_tool_call("whatsapp_connection_status", {})
        if status.get("connected") is not True:
            raise CredentialUnavailable("linked WhatsApp device is not connected")
        chats = self._successful_tool_call("whatsapp_list_chats", {"limit": 1})
        rows = chats.get("chats")
        count = len(rows) if isinstance(rows, list) else 0
        return f"linked-device status and bounded local chat cache read completed ({count} chat(s))"

    def _check_browser_live(self) -> str:
        status = self._successful_tool_call("browser_x_connection_status", {})
        accounts = status.get("accounts")
        if not isinstance(accounts, list) or not any(
            isinstance(item, dict) and item.get("state") == "connected" for item in accounts
        ):
            raise CredentialUnavailable("X browser is not connected")
        return f"browser account metadata read completed ({len(accounts)} saved account(s))"

    def _check_google_docs_live(self) -> str:
        self._queue_and_deny("google_docs", "google_docs_create_document", {"title": "Stage proposal"})
        listing = self._successful_tool_call("google_docs_search_documents", {})
        for row in listing.get("files", [])[:3]:
            document = self._successful_tool_call("google_docs_read_document", {"document_id": row["id"]})
            if document.get("revisionId"):
                self._queue_and_deny("google_docs", "google_docs_edit_document", {
                    "document_id": row["id"], "revision_id": document["revisionId"],
                    "requests": [{"insertText": {"endOfSegmentLocation": {}, "text": "Stage proposal"}}],
                })
                return "Drive search, document read and edit approval denial completed"
        return "Drive search completed; no editable document available for approval check"

    def _check_gmail_live(self) -> str:
        unique_title = f"Kern stage check {os.urandom(4).hex()}"
        messages = self._successful_tool_call("gmail_search_messages", {"query": "in:anywhere"})
        labels = self._successful_tool_call("gmail_list_labels", {})
        self._successful_tool_call("gmail_list_drafts", {})
        rows = messages.get("messages") if isinstance(messages.get("messages"), list) else []
        if rows and isinstance(rows[0], dict):
            message_id = rows[0].get("id")
            thread_id = rows[0].get("threadId")
            if isinstance(message_id, str) and message_id:
                self._successful_tool_call("gmail_read_message", {"message_id": message_id})
                self._queue_and_deny(
                    "gmail",
                    "gmail_message_action",
                    {"action": "mark_read", "message_ids": [message_id]},
                )
            if isinstance(thread_id, str) and thread_id:
                self._successful_tool_call("gmail_read_thread", {"thread_id": thread_id})
        self._queue_and_deny(
            "gmail",
            "gmail_send_email",
            {
                "to": "stage@example.com",
                "subject": unique_title,
                "blocks": [{"type": "paragraph", "text": "Stage proposal; never sent."}],
            },
        )
        self._queue_and_deny(
            "gmail",
            "gmail_label_action",
            {"action": "create", "name": f"kern-stage-{os.urandom(3).hex()}"},
        )
        pending = self._shim_tool_result(
            "gmail_draft_action",
            {
                "action": "create",
                "to": "stage@example.com",
                "subject": unique_title,
                "blocks": [
                    {"type": "paragraph", "text": "Stage draft round trip; safe to ignore."}
                ],
            },
        )
        approval_id = pending.get("approval_id")
        if not isinstance(approval_id, str):
            raise AssertionError(f"gmail draft create did not queue approval: {pending}")
        created = self._approval_decision("gmail", approval_id, "approve")
        if created["approval"]["status"] != "executed":
            raise AssertionError(f"approved gmail draft create did not execute: {created}")
        draft_id = self._created_id_from_message(created.get("result"))
        if not draft_id:
            raise AssertionError(f"approved gmail draft create did not report a draft id: {created}")
        cleanup = self._shim_tool_result(
            "gmail_draft_action", {"action": "delete", "draft_id": draft_id}
        )
        cleanup_id = cleanup.get("approval_id")
        if not isinstance(cleanup_id, str):
            raise AssertionError(f"gmail draft delete did not queue approval: {cleanup}")
        decision = self._approval_decision("gmail", cleanup_id, "approve")
        if decision["approval"]["status"] != "executed":
            raise AssertionError(f"approved gmail draft delete did not execute: {decision}")
        return (
            f"mail search/read surfaces, {len(labels.get('labels', []))} labels, "
            "proposals denied, draft created and deleted"
        )

    def _check_zoho_mail_live(self) -> str:
        folders_result = self._successful_tool_call("zoho_mail_list_folders", {})
        senders_result = self._successful_tool_call("zoho_mail_list_senders", {})
        senders = senders_result.get("from_addresses")
        if not isinstance(senders, list) or not senders or not all(isinstance(item, str) for item in senders):
            raise AssertionError(f"Zoho Mail returned invalid sender addresses: {senders_result}")
        self._successful_tool_call(
            "zoho_mail_search_messages", {"search_key": "entire:Kern", "limit": "1"}
        )
        folders = folders_result.get("folders")
        folder_rows = folders if isinstance(folders, list) else []
        first_folder = (
            folder_rows[0]
            if folder_rows and isinstance(folder_rows[0], dict)
            else {}
        )
        folder_id = first_folder.get("folder_id")
        read_count = 2
        if isinstance(folder_id, str) and folder_id:
            messages_result = self._successful_tool_call(
                "zoho_mail_list_messages", {"folder_id": folder_id, "limit": "1"}
            )
            read_count += 1
            messages = messages_result.get("messages")
            first_message = (
                messages[0]
                if isinstance(messages, list) and messages and isinstance(messages[0], dict)
                else {}
            )
            message_id = first_message.get("message_id")
            message_folder_id = first_message.get("folder_id") or folder_id
            if (
                isinstance(message_id, str)
                and message_id
                and isinstance(message_folder_id, str)
                and message_folder_id
            ):
                self._successful_tool_call(
                    "zoho_mail_read_message",
                    {"folder_id": message_folder_id, "message_id": message_id},
                )
                read_count += 1
        self._queue_and_deny(
            "zoho_mail",
            "zoho_mail_send_email",
            {
                "to": "stage@example.com",
                "subject": f"Kern stage check {os.urandom(4).hex()}",
                "blocks": [{"type": "paragraph", "text": "Stage proposal; never sent."}],
            },
        )
        return (
            f"{read_count} bounded mailbox read(s) and {len(senders)} sender address(es); "
            "send proposal denied"
        )

    def _check_calendar_live(self) -> str:
        self._successful_tool_call("google_calendar_read_events", {})
        unique_title = f"Kern stage check {os.urandom(4).hex()}"
        start = time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime(time.time() + 86400))
        end = time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime(time.time() + 90000))
        pending = self._shim_tool_result(
            "google_calendar_event_change",
            {"operation": "create", "summary": unique_title, "start_time": start, "end_time": end},
        )
        approval_id = pending.get("approval_id")
        if not isinstance(approval_id, str):
            raise AssertionError(f"calendar create did not queue approval: {pending}")
        decision = self._approval_decision("google_calendar", approval_id, "approve")
        if decision["approval"]["status"] != "executed":
            raise AssertionError(f"approved calendar create did not execute: {decision}")
        event_id = self._created_id_from_message(decision.get("result"))
        if not event_id:
            raise AssertionError(f"approved calendar create did not report an event id: {decision}")
        checked = self._successful_tool_call("check_tool_approval", {"approval_id": approval_id})
        if checked.get("approval_status") != "executed":
            raise AssertionError(f"check_tool_approval disagreed: {checked}")
        cleanup = self._shim_tool_result(
            "google_calendar_event_change", {"operation": "delete", "event_id": event_id}
        )
        cleanup_id = cleanup.get("approval_id")
        if not isinstance(cleanup_id, str):
            raise AssertionError(f"calendar delete did not queue approval: {cleanup}")
        cleanup_decision = self._approval_decision("google_calendar", cleanup_id, "approve")
        if cleanup_decision["approval"]["status"] != "executed":
            raise AssertionError(f"approved calendar delete did not execute: {cleanup_decision}")
        return "event read plus approval round trip created and deleted one event"

    def _check_google_ads_live(self) -> str:
        result = self._successful_tool_call("google_ads_list_accounts", {})
        if not isinstance(result.get("customer_ids"), list):
            raise AssertionError("Google Ads returned no customer_ids list.")
        # OAuth stage probes never create, enable or mutate advertising.
        return "authenticated account ID read completed; no campaigns changed"

    def _check_search_console_live(self) -> str:
        properties_result = self._successful_tool_call(
            "google_search_console_list_properties", {}
        )
        properties = properties_result.get("properties")
        writable = next(
            (
                item
                for item in properties
                if isinstance(item, dict)
                and item.get("permission_level") in {"siteOwner", "siteFullUser"}
            ),
            {},
        ) if isinstance(properties, list) else {}
        site_url = writable.get("site_url")
        if not isinstance(site_url, str) or not site_url:
            raise AssertionError(
                "Search Console list_properties returned no owner/full-user property: "
                f"{properties_result}"
            )
        today = time.strftime("%Y-%m-%d", time.gmtime())
        self._successful_tool_call(
            "google_search_console_query_search_analytics",
            {
                "site_url": site_url,
                "start_date": today,
                "end_date": today,
                "row_limit": "1",
            },
        )
        self._successful_tool_call(
            "google_search_console_list_sitemaps", {"site_url": site_url}
        )
        if site_url.startswith("sc-domain:"):
            domain = site_url.removeprefix("sc-domain:")
            inspection_url = f"https://{domain}/"
        else:
            inspection_url = site_url
        self._successful_tool_call(
            "google_search_console_inspect_url",
            {"site_url": site_url, "inspection_url": inspection_url},
        )
        sitemap_url = inspection_url.rstrip("/") + "/sitemap.xml"
        self._queue_and_deny(
            "google_search_console",
            "google_search_console_submit_sitemap",
            {"site_url": site_url, "sitemap_url": sitemap_url},
        )
        return "property, analytics, sitemap, and indexed-URL reads completed; sitemap proposal denied"

    def _check_instagram_discovery_live(self) -> str:
        # The trending feed is the reliable, always-populated read, and every
        # dependent read derives from it. Keyword and hashtag searches hit
        # ScrapeCreators' public index, which regularly returns no matches for
        # a given term (surfaced as a tool error) independent of our host, so
        # they are exercised best-effort and never fail the check on their own.
        trending = self._successful_tool_call(
            "instagram_discovery_get_trending_reels", {"limit": "1"}
        )
        results = [
            trending,
            self._optional_tool_result(
                "instagram_discovery_search_reels", {"query": "music", "limit": "1"}
            ),
            self._optional_tool_result(
                "instagram_discovery_search_hashtag", {"hashtag": "ai", "limit": "1"}
            ),
        ]
        search_hits = sum(1 for result in results[1:] if result.get("reels"))
        reels: list[dict] = []
        for result in results:
            raw_reels = result.get("reels")
            if isinstance(raw_reels, list):
                reels.extend(reel for reel in raw_reels if isinstance(reel, dict))
        audio = next(
            (reel.get("audio_id") for reel in reels if str(reel.get("audio_id") or "").isdigit()),
            None,
        )
        url = next(
            (
                reel.get("url")
                for reel in reels
                if isinstance(reel.get("url"), str) and reel.get("url")
            ),
            None,
        )
        derived = 0
        if isinstance(audio, str):
            self._optional_tool_result(
                "instagram_discovery_get_reels_by_audio", {"audio_id": audio, "limit": "1"}
            )
            derived += 1
        if isinstance(url, str):
            self._optional_tool_result("instagram_discovery_get_reel_details", {"url": url})
            derived += 1
        print(f"    [derived coverage] instagram_discovery actions={derived}/2", flush=True)
        return (
            f"trending read plus {search_hits}/2 best-effort search reads and "
            f"{derived}/2 provider-result-derived read(s)"
        )

    def _check_polymarket_live(self) -> str:
        listing = self._successful_tool_call("polymarket_list_markets", {"limit": "10"})
        self._successful_tool_call("polymarket_list_events", {"limit": "1"})
        self._successful_tool_call(
            "polymarket_search", {"query": "bitcoin", "limit_per_type": "1"}
        )
        raw_markets = listing.get("markets")
        markets = raw_markets if isinstance(raw_markets, list) else []
        market = next(
            (
                item
                for item in markets
                if isinstance(item, dict) and item.get("id") and item.get("clob_token_ids")
            ),
            None,
        )
        if not isinstance(market, dict):
            raise AssertionError(
                f"Polymarket returned no active market usable by dependent reads; "
                f"market_count={len(markets)}"
            )
        try:
            token_ids = json.loads(str(market["clob_token_ids"]))
        except json.JSONDecodeError as exc:
            raise AssertionError("Polymarket returned invalid token ids") from exc
        token_id = next(
            (value for value in token_ids if isinstance(value, str) and value.isdigit()),
            None,
        )
        if not isinstance(token_id, str):
            raise AssertionError("Polymarket returned no decimal outcome token id")
        self._successful_tool_call("polymarket_get_market", {"market_id": market["id"]})
        self._successful_tool_call("polymarket_get_order_book", {"token_id": token_id})
        self._successful_tool_call(
            "polymarket_price_history", {"token_id": token_id, "interval": "1d"}
        )
        return "all six public market, event, search, book, and price actions completed"

    def _check_twitter_live(self) -> str:
        search = self._successful_tool_call(
            "twitter_search_tweets", {"query": "Kern", "max_results": "10"}
        )
        self._successful_tool_call("twitter_get_trends", {"max_trends": "1"})
        self._successful_tool_call("twitter_get_personalized_trends", {})
        raw_tweets = search.get("tweets")
        tweets = raw_tweets if isinstance(raw_tweets, list) else []
        first = next((tweet for tweet in tweets if isinstance(tweet, dict)), None)
        derived = 0
        if isinstance(first, dict) and isinstance(first.get("id"), str):
            self._successful_tool_call("twitter_read_tweet", {"tweet_id": first["id"]})
            derived += 1
            author_id = first.get("author_id")
            if isinstance(author_id, str) and author_id:
                self._successful_tool_call(
                    "twitter_user_tweets", {"user_id": author_id, "max_results": "5"}
                )
                derived += 1
        print(f"    [derived coverage] twitter actions={derived}/2", flush=True)
        return (
            f"search, global/personal trends, {derived} result-derived read(s), "
            "and approval-gated publishing not exercised"
        )

    def _check_tradingview_live(self) -> str:
        response = self._successful_tool_call("tradingview_list_watchlists", {})
        if not isinstance(response.get("result"), str) or not response["result"].strip():
            raise AssertionError("TradingView returned an empty watchlist result")
        return "read available watchlists using the connected account"

    def _check_upwork_live(self) -> str:
        result = self._successful_tool_call("upwork_list_accounts", {})
        if not isinstance(result.get("accounts"), list) or any(not isinstance(row, dict) or not isinstance(row.get("org_uid"), str) or not row["org_uid"] for row in result["accounts"]):
            raise AssertionError("Upwork returned an invalid accounts response")
        return "read available accounts; no proposal drafts or writes executed"

    def _check_vercel_analytics_live(self) -> str:
        from datetime import datetime, timedelta, timezone

        # Do not confuse the first empty/uninstrumented project with a broken
        # credential. Exhaust discovery pages, but keep this stage probe bounded.
        calls = 0

        def call(action: str, arguments: dict) -> dict:
            nonlocal calls
            calls += 1
            if calls > 100:
                raise AssertionError("Vercel stage discovery reached its 100-call bound before finding an analytics project")
            return self._successful_tool_call("vercel_analytics_" + action, arguments)

        def pages(action: str, scope: dict):
            cursor = None
            seen = set()
            while True:
                arguments = {**scope, **({"cursor": cursor} if cursor is not None else {})}
                result = call(action, arguments)
                rows = result.get(action.removeprefix("list_"))
                if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
                    raise AssertionError("Vercel stage discovery returned invalid resource rows")
                yield from rows
                cursor = result.get("next_cursor")
                if cursor is None:
                    return
                if not isinstance(cursor, str) or cursor in seen:
                    raise AssertionError("Vercel stage discovery returned an invalid or repeated cursor")
                seen.add(cursor)

        # Team discovery is exercised even when a personal project is usable.
        teams = list(pages("list_teams", {}))
        scopes = [{}] + [{"team_id": team["id"]} for team in teams]
        yesterday = (datetime.now(timezone.utc) - timedelta(days=1)).date().isoformat()
        checked = 0
        unavailable = (
            "Vercel could not find the requested resource or analytics.",
            "Vercel denied access; check the token's scope and project/team permissions.",
            "Vercel rejected the request; check IDs, dates and query parameters.",
        )
        for scope in scopes:
            try:
                for project in pages("list_projects", scope):
                    checked += 1
                    payload = {"project_id": project["id"], "start_date": yesterday, "end_date": yesterday, "group_by": "requestPath", "limit": "1"}
                    if project.get("team_id"):
                        payload["team_id"] = project["team_id"]
                    try:
                        call("query_visits", payload)
                    except AssertionError as exc:
                        if not any(marker in str(exc) for marker in unavailable):
                            raise
                        # Move to another discovered resource; never change the
                        # scope or parameters of a denied project to evade access.
                        continue
                    return f"live team/project discovery and production path report; found usable analytics after checking {checked} project(s)"
            except AssertionError as exc:
                if not any(marker in str(exc) for marker in unavailable):
                    raise
        raise AssertionError(f"No usable Vercel Web Analytics project found after checking {checked} discovered project(s); check tracking and token scope")

    def _check_x_ads_live(self) -> str:
        """Verify configured Ads access with bounded discovery reads only."""
        result = self._successful_tool_call("x_ads_list_accounts", {"count": 1})
        accounts = result.get("accounts")
        if not isinstance(accounts, list) or len(accounts) > 1:
            raise AssertionError("X Ads returned an invalid bounded account page")
        if not accounts:
            return "Ads API authenticated; no advertiser account returned; no advertising writes"
        account = accounts[0]
        if not isinstance(account, dict) or not isinstance(account.get("id"), str) or not account["id"]:
            raise AssertionError("X Ads returned an invalid advertiser id")
        account_id = account["id"]
        self._successful_tool_call("x_ads_get_account", {"account_id": account_id})
        self._successful_tool_call("x_ads_list_funding_sources", {"account_id": account_id, "count": 1})
        self._successful_tool_call("x_ads_list_promotable_users", {"account_id": account_id, "count": 1})
        return "one advertiser's identity, permissions, funding and promotable users read; no advertising writes"

    def _check_twitterapi_io_live(self) -> str:
        result = self._successful_tool_call(
            "twitterapi_io_search_tweets",
            {"query": "Kern", "query_type": "Latest"},
        )
        posts = result.get("posts")
        count = len(posts) if isinstance(posts, list) else 0
        if count > 20:
            raise AssertionError(f"TwitterAPI.io returned more than 20 posts: {count}")
        return f"one guarded single-page public-post search returned {count} post(s)"

    def _check_reddit_scrapecreators_live(self) -> str:
        # Five bounded reads; derive the detail id from this run rather than a
        # hard-coded post that may have been deleted. Never publish or retry.
        self._successful_tool_call("reddit_scrapecreators_search_posts", {"query": "selfhosted"})
        self._successful_tool_call(
            "reddit_scrapecreators_search_posts", {"query": "server", "subreddit": "selfhosted"}
        )
        listing = self._successful_tool_call(
            "reddit_scrapecreators_get_subreddit_posts", {"subreddit": "selfhosted"}
        )
        posts = listing.get("posts")
        if not isinstance(posts, list) or not posts:
            raise AssertionError("ScrapeCreators returned no subreddit post for detail checks")
        post_id = posts[0].get("id") if isinstance(posts[0], dict) else None
        if not isinstance(post_id, str) or not post_id:
            raise AssertionError("ScrapeCreators listing returned no usable post id")
        self._successful_tool_call("reddit_scrapecreators_read_post", {"post_id": post_id})
        comments = self._successful_tool_call("reddit_scrapecreators_read_comments", {"post_id": post_id})
        return (
            "global/subreddit search, listing and derived post/comment reads completed; "
            f"comment pagination_incomplete={comments.get('pagination_incomplete')}, "
            f"truncated={comments.get('truncated')} (not a completeness benchmark)"
        )

    def _check_reddit_live(self) -> str:
        self._successful_tool_call("reddit_get_profile", {})
        home = self._successful_tool_call("reddit_get_home_feed", {"limit": "5"})
        self._successful_tool_call(
            "reddit_get_subreddit_posts", {"subreddit": "popular", "limit": "1"}
        )
        search = self._successful_tool_call(
            "reddit_search_posts", {"query": "Kern", "limit": "5"}
        )
        candidates = []
        for result in (search, home):
            posts = result.get("posts")
            if isinstance(posts, list):
                candidates.extend(post for post in posts if isinstance(post, dict))
        post_id = next(
            (post.get("id") for post in candidates if isinstance(post.get("id"), str) and post.get("id")),
            None,
        )
        derived = 0
        if isinstance(post_id, str):
            self._successful_tool_call(
                "reddit_read_post", {"post_id": post_id, "comment_limit": "5"}
            )
            derived = 1
        self._queue_and_deny(
            "reddit",
            "reddit_create_post",
            {
                "subreddit": "test",
                "title": f"Kern stage proposal {os.urandom(3).hex()}",
                "kind": "self",
                "text": "Stage proposal; never published.",
            },
        )
        comment_proposals = 0
        parent_id = next(
            (
                post.get("fullname")
                for post in candidates
                if isinstance(post.get("fullname"), str) and post.get("fullname")
            ),
            None,
        )
        if isinstance(parent_id, str):
            self._queue_and_deny(
                "reddit",
                "reddit_create_comment",
                {"parent_id": parent_id, "text": "Kern stage proposal; never published."},
            )
            comment_proposals = 1
        print(f"    [derived coverage] reddit actions={derived + comment_proposals}/2", flush=True)
        return (
            "profile, home feed, subreddit, and search reads plus "
            f"{derived} discussion read(s); post proposal denied and "
            f"{comment_proposals} comment proposal(s) denied"
        )

    def _check_runway_live(self) -> str:
        name = "runway_get_task"
        result, text = self._shim_tool_response(
            name, {"task_id": "00000000-0000-4000-8000-000000000000"}
        )
        if "rejected the configured api key" in text.lower():
            raise CredentialUnavailable(f"{name}: {text}")
        if not result.get("isError") or "not found" not in text.lower():
            raise AssertionError(
                f"Runway authenticated task probe was unexpected: "
                f"isError={result.get('isError')}, message={text}"
            )
        return "authenticated missing-task probe completed without generation spend"


    def _check_fal_ai_live(self) -> str:
        # Both engines share one key; probe each pinned queue without paid work.
        for prefix in ("text", "topaz_image"):
            result, text = self._shim_tool_response(
                "fal_ai_get_task", {"task_id": f"{prefix}_00000000-0000-4000-8000-000000000000"},
            )
            lowered = text.lower()
            if any(message in lowered for message in ("rejected fal_api_key", "rejected the configured api key", "denied this request", "denied the request")):
                raise CredentialUnavailable(f"fal_ai_get_task: {text}")
            if not result.get("isError") or "not found" not in lowered:
                raise AssertionError(f"falAI authenticated task probe was unexpected: {text}")
        return "authenticated H3 Max and Topaz probes completed without generation or enhancement spend"

    def _check_openrouter_live(self) -> str:
        result, text = self._shim_tool_response(
            "openrouter_get_task", {"task_id": "gen-vid-0000000000-00000000000000000000"}
        )
        if "authentication failed" in text.lower() or "denied access" in text.lower():
            raise CredentialUnavailable(f"openrouter_get_task: {text}")
        if not result.get("isError") or "could not find" not in text.lower():
            raise AssertionError(f"OpenRouter authenticated missing-task probe was unexpected: {text}")
        return "authenticated missing-task probe completed without generation spend"

    def _check_elevenlabs_live(self) -> str:
        result = self._successful_tool_call("elevenlabs_list_voices", {"page_size": 1})
        if not isinstance(result.get("voices"), list):
            raise AssertionError("ElevenLabs did not return a voice list")
        return "authenticated voice lookup completed without audio generation spend"

    def _check_openai_images_live(self) -> str:
        """Generate one image for real: OpenAI has no read-only endpoint behind
        this tool. Use Flare at low quality to exercise the whole binary
        path — provider call, base64 decode, socket relay, and the agent-owned
        file the shim writes under /tool_assets."""
        name = "openai_images_generate_image"
        result, text = self._shim_tool_response(
            name,
            {
                "prompt": "a plain teal circle on a white background",
                "model": "gpt-image-2.5-flare",
                "quality": "low",
                "size": "1024x1024",
            },
        )
        lower = text.lower()
        if "rejected the configured api key" in lower or "verified api organization" in lower:
            raise CredentialUnavailable(f"{name}: {text}")
        if result.get("isError"):
            raise AssertionError(f"{name} failed: {text}")
        try:
            parsed = json.loads(text)
        except json.JSONDecodeError as exc:
            raise AssertionError(f"{name} returned non-JSON result text: {text!r}") from exc
        path = parsed.get("path") if isinstance(parsed, dict) else None
        if (
            not isinstance(path, str)
            or not path.startswith("/tool_assets/")
            or parsed.get("media_type") != "image/png"
            or not isinstance(parsed.get("size_bytes"), int)
        ):
            raise AssertionError(f"{name} returned an unusable saved image: {parsed}")
        # The bytes must exist as a private agent-owned file, not just in the
        # response. Then remove it so repeated stage runs do not accumulate.
        local = f"/mnt/kern-agent/agent-home{path}"
        stat_line = self._ssh_code(f"sudo stat -c '%U:%a:%s' {shlex.quote(local)}").strip()
        owner, mode, size = (stat_line.split(":") + ["", "", ""])[:3]
        if owner != "kern-agent" or mode != "600" or size != str(parsed["size_bytes"]):
            raise AssertionError(f"saved image is not a private agent file: {stat_line!r}")
        self._ssh_code(f"sudo -u kern-agent rm -f {shlex.quote(local)}")
        return f"generated and saved one image ({parsed['size_bytes']} bytes) into the agent workspace"

    def _successful_tool_call(self, name: str, arguments: dict) -> dict:
        # _shim_tool_result already fails closed on an MCP error, non-JSON text,
        # or a non-object result, which is the whole success contract: a result
        # object exists only for a call that succeeded.
        return self._shim_tool_result(name, arguments)

    # A live provider having no public content for a search or lookup (an empty
    # result, or a 404-style "not found") is the only failure this reader
    # tolerates; every other error must still fail the check.
    _NO_CONTENT_MARKERS = (
        "could not find",
        "no public instagram content",
        "no content",
        "no results",
        "no matching",
        "not found",
    )

    def _optional_tool_result(self, name: str, arguments: dict) -> dict:
        # Like the strict reader, but a genuine no-content result does not fail
        # the check: log it and return {}. Everything else still raises —
        # credential/connection breakages, and real integration failures such
        # as rate limits, capacity/credits exhaustion, 5xx/WebRequestError,
        # invalid output, or a disabled tool.
        result, text = self._shim_tool_response(name, arguments)
        if result.get("isError"):
            lower = text.lower()
            if any(
                marker in lower
                for marker in (
                    "reconnect",
                    "not connected",
                    "rejected the configured api key",
                    "rejected the configured bearer token",
                    "rejected the request as unauthorized",
                )
            ):
                raise CredentialUnavailable(f"{name}: {text}")
            if not any(marker in lower for marker in self._NO_CONTENT_MARKERS):
                raise AssertionError(f"{name} failed: {text}")
            print(f"    [best-effort skip] {name}: {text}", flush=True)
            return {}
        try:
            parsed = json.loads(text)
        except json.JSONDecodeError:
            return {}
        return parsed if isinstance(parsed, dict) else {}

    def _approval_decision(self, tool_id: str, approval_id: str, decision: str) -> dict:
        started = time.monotonic()
        print(
            f"    [approval {decision}] tool={tool_id} "
            f"approval_ref={diagnostic_ref(approval_id)}",
            flush=True,
        )
        response = self._api(
            "POST", f"/v1/tools/{tool_id}/approvals/{approval_id}/{decision}", {}
        )
        elapsed = time.monotonic() - started
        status = (response.get("approval") or {}).get("status")
        print(
            f"    [approval result] tool={tool_id} decision={decision} "
            f"status={status!r} elapsed={elapsed:.1f}s",
            flush=True,
        )
        return response

    def _queue_and_deny(self, tool_id: str, name: str, arguments: dict) -> None:
        pending = self._shim_tool_result(name, arguments)
        approval_id = pending.get("approval_id")
        if not isinstance(approval_id, str) or not approval_id:
            raise AssertionError(f"{name} did not queue an approval: {pending}")
        decision = self._approval_decision(tool_id, approval_id, "deny")
        if decision["approval"]["status"] != "denied":
            raise AssertionError(f"{name} approval was not denied: {decision}")

    def _latest_tool_event_seq(self) -> int:
        events = self._api("GET", "/v1/tools/events?limit=1")["events"]
        return int(events[0]["seq"]) if events else 0

    @staticmethod
    def _created_id_from_message(result: object) -> str:
        message = result.get("message") if isinstance(result, dict) else None
        if not isinstance(message, str) or not message.strip():
            return ""
        return message.strip().rstrip(".").split()[-1]
