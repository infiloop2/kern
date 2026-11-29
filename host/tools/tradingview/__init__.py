"""TradingView's account-scoped MCP tools."""

import json
from typing import cast

from host.param_guard import PARAM_GUARD_PROTECTION, PARAM_GUARD_TECHNICAL_DETAIL
from host.tools.host_api import ApprovalRecord, HostAPI, StoredCredential
from host.tools.json_types import JSONObject
from host.tools.manifest import DataSummary, DataSummaryCard, DataSummaryLink, SetupStep, ToolManifest
from host.tools.results import ActionExecuted, ActionFailed, ActionPendingApproval, ApprovalExecuted
from host.tools.shared.mcp_http import MCPConnection, MCPResponseError, result_text
from host.tools.shared.oauth2 import IntegrationReconnectRequired
from host.tools.shared.web import WebRequestError
from host.tools.tradingview.actions import ACTIONS, BY_ID
from host.tools.tradingview.oauth import ENDPOINT, TradingViewOAuth, token_string
from host.tools.tradingview.parameters import parameters

DOCS = "https://www.tradingview.com/mcp/docs"
MANIFEST = ToolManifest(
    tool_id="tradingview", display_name="TradingView", connection="mcp_oauth", actions=ACTIONS,
    description="Research markets, screen symbols, run Pine scripts, and manage watchlists and price alerts.",
    protections=(PARAM_GUARD_PROTECTION, "Changes to watchlists, alerts and saved scripts require approval. Getting the active watchlist can also change the account."),
    technical_details=(PARAM_GUARD_TECHNICAL_DETAIL, "Public OAuth client registration, S256 PKCE and grant-bound approvals. MCP calls use the fixed TradingView HTTPS endpoint. Kern accepts bounded JSON and SSE responses."),
    setup_steps=(SetupStep(title="Connect TradingView", description="Enable TradingView, click Connect, and grant read and tool access on the TradingView sign-in page. Account entitlements and daily call limits apply.", link_url=DOCS, link_label="TradingView setup and plan limits"),),
    data_summary=DataSummary(cards=(
        DataSummaryCard("What leaves this host", "Kern sends the action arguments, including any Pine source, to TradingView. Watchlist edits, alert changes and saving scripts send the exact approved parameters."),
        DataSummaryCard("Where it can go", "OAuth uses www.tradingview.com. Account requests use mcp.tradingview.com/mcp.", links=(DataSummaryLink("TradingView MCP", DOCS),)),
        DataSummaryCard("How TradingView uses it", "TradingView processes queries, computes indicators and backtests, and applies approved changes to the connected account. Each tool call counts toward the provider plan limit."),
        DataSummaryCard("How long TradingView retains it", "Saved watchlists, alerts and scripts remain in the TradingView account after disconnecting. Provider retention follows its privacy policy.", links=(DataSummaryLink("TradingView privacy policy", "https://www.tradingview.com/privacy-policy/"),)),
    )),
    agent_notes="Use for personal, on-demand viewing under TradingView’s MCP terms. No bulk harvesting, redistribution, automated trading or trading decisions. Use exchange-qualified symbols. Do not retry uncertain writes. Pine source operations send source to TradingView. Respect account entitlements and enabled tools. Use list_watchlists for a side-effect-free read.",
)


def _call(action: str, args: JSONObject, credential: StoredCredential) -> str:
    token = token_string(credential["secret"]["access_token"])
    client = MCPConnection(token, endpoint=ENDPOINT)
    try:
        client.initialize()
        result = client.call(action, args)
        text = result_text(result)
        structured = result.get("structuredContent")
        if structured is None:
            try:
                structured = json.loads(text)
            except (ValueError, RecursionError):
                pass
        if isinstance(structured, dict) and structured.get("success") is False and structured.get("partial") is not True:
            raise ValueError("TradingView reported that the action failed. Check the request and account access.")
        if structured is not None:
            text = json.dumps(structured, ensure_ascii=False, allow_nan=False)
        if not text:
            raise ValueError("TradingView returned no readable result.")
        for secret in (*credential["secret"].values(), client.headers.get("Mcp-Session-Id")):
            if isinstance(secret, str) and secret:
                text = text.replace(secret, "[redacted]")
        return text
    except MCPResponseError:
        raise ValueError("TradingView declined the request. Check the tool inputs, account entitlements and plan limits.") from None
    except WebRequestError as exc:
        if exc.status == 401:
            raise IntegrationReconnectRequired("TradingView authorization expired. Disconnect and reconnect TradingView.") from None
        if exc.status == 429:
            raise ValueError("TradingView's call limit was reached.") from None
        raise ValueError(f"TradingView MCP request failed (HTTP {exc.status or 'unavailable'}). Check the account before retrying a change.") from None
    finally:
        client.close()


class TradingViewTool:
    manifest = MANIFEST
    credentials = TradingViewOAuth()

    def execute(self, action: str, tool_input: JSONObject, api: HostAPI):
        if action not in BY_ID:
            return ActionFailed("Unknown TradingView action.")
        try:
            args = parameters(action, tool_input, api)
            credential = self.credentials.connected(api)
            if BY_ID[action].approval == "operator":
                payload: JSONObject = {"grant_id": credential["account"]["id"], "parameters": tool_input}
                summary = f"{credential['account']['label']}: {BY_ID[action].description} Review the exact arguments."
                if action == "create_alert":
                    channels = [name for name, default in (("email", False), ("mobile_push", True), ("popup", True))
                                if args.get(name, default)]
                    summary += (" Notifications: " + (", ".join(channels) or "none") + ". Expiry: "
                                + str(args.get("expiration", "30 days after creation")) + ". "
                                + ("One firing." if args.get("auto_deactivate") else "Repeating alert."))
                approval = api.approvals.request(action_id=action, payload=payload, summary=summary)
                return ActionPendingApproval(approval.approval_id, summary)
            return ActionExecuted({"result": _call(action, args, credential)})
        except IntegrationReconnectRequired as exc:
            return ActionFailed(str(exc), reconnect_required=True)
        except (ValueError, RuntimeError) as exc:
            return ActionFailed(str(exc))

    def execute_approved(self, approval: ApprovalRecord, api: HostAPI):
        action = approval.action_id
        params = approval.payload.get("parameters")
        if (approval.status != "approved" or action not in BY_ID or BY_ID[action].approval != "operator"
                or not isinstance(params, dict)):
            return ActionFailed("Invalid TradingView approval.")
        try:
            args = parameters(action, cast(JSONObject, params), api)
            credential = self.credentials.connected(api)
            if credential["account"]["id"] != approval.payload.get("grant_id"):
                return ActionFailed("The TradingView connection changed. Request a new approval.")
            return ApprovalExecuted(_call(action, args, credential))
        except IntegrationReconnectRequired as exc:
            return ActionFailed(str(exc), reconnect_required=True)
        except (ValueError, RuntimeError) as exc:
            return ActionFailed(str(exc))


BUNDLED_TOOL = TradingViewTool()
