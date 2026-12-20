"""Host tool runtime tests: the HostAPI implementation backed by admin state,
manifest schema validation, and the single-use approval lifecycle."""

from __future__ import annotations

from contextlib import nullcontext
import io
import json
from pathlib import Path
from types import SimpleNamespace
import tempfile
import unittest
from unittest.mock import ANY, Mock, patch

import pg_harness

import host.tools as tool_packages
from host.runtime.core import db, state
from host.runtime.core.state import tools as tool_state
from host.runtime.tools import tools_host
from host.tools import (
    ActionExecuted,
    ActionFailed,
    ActionPendingApproval,
    ActionResult,
    ActionSpec,
    ApprovalExecuted,
    ApprovalResult,
    ConfigRequirement,
    ConnectionStatus,
    CredentialFlow,
    DataSummary,
    DataSummaryCard,
    HostAPI,
    JSONObject,
    OAuthCompleteConnectParams,
    OAuthCompleteConnectResult,
    OAuthStartConnectParams,
    OAuthStartConnectResult,
    OpenedStreamingAsset,
    StoredCredential,
    StreamingAsset,
    ToolManifest,
)
from host.tools.shared.web import ProviderWarning, UnmappedProviderError

FAKE_OUTPUT_SCHEMA: JSONObject = {
    "type": "object",
    "required": ["text"],
    "properties": {
        "text": {"type": "string"},
        "token": {"type": "string"},
        "message": {"type": "string"},
    },
    "additionalProperties": False,
}

FAKE_DATA_SUMMARY = DataSummary(
    cards=(
        DataSummaryCard(title="What leaves this host", description="Test data leaves the host."),
        DataSummaryCard(title="Where it can go", description="Only to the test provider."),
        DataSummaryCard(title="What the provider can do with it", description="Test use policy."),
        DataSummaryCard(title="How long the provider retains it", description="Test retention policy."),
    ),
)

FAKE_MANIFEST = ToolManifest(
    tool_id="fake_notes",
    display_name="Fake Notes",
    description="Test-only note tool.",
    connection="oauth",
    data_summary=FAKE_DATA_SUMMARY,
    actions=(
        ActionSpec(id="read_note",
            description="Read the stored note.",
            data_policy="Reads the note from the connected account. Runs directly.",
            input_schema={"type": "object", "properties": {}, "additionalProperties": False},
            output_schema=FAKE_OUTPUT_SCHEMA,
        ),
        ActionSpec(id="crash_note",
            description="Crash before returning a result.",
            data_policy="Test-only crashing action.",
            input_schema={"type": "object", "properties": {}, "additionalProperties": False},
            output_schema=FAKE_OUTPUT_SCHEMA,
        ),
        ActionSpec(id="write_note",
            description="Replace the stored note.",
            data_policy="Writes the note. Approval-gated by the tool.",
            input_schema={
                "type": "object",
                "properties": {"text": {"type": "string"}},
                "required": ["text"],
                "additionalProperties": False,
            },
            approval="operator",
        ),
    ),
    config=(ConfigRequirement(key="FAKE_NOTES_TOKEN", description="Test-only token."),),
)


def _fake_account() -> JSONObject:
    return {"id": "acct-1", "label": "notes@example.com", "scopes": ["notes"]}


def _connection(
    connection_id: str = "connection_test",
) -> tools_host.ConnectionScope:
    return tools_host.ConnectionScope(connection_id=connection_id, account=None)


class FakeCredentialFlow(CredentialFlow):
    def start_connect(self, params: OAuthStartConnectParams, api: HostAPI) -> OAuthStartConnectResult:
        del params, api
        return {"authorization_url": "https://example.test/auth", "state": "state-1"}

    def complete_connect(self, params: OAuthCompleteConnectParams, api: HostAPI) -> OAuthCompleteConnectResult:
        del params
        credential: StoredCredential = {
            "account": {"id": "acct-1", "label": "notes@example.com", "scopes": ["notes"]},
            "secret": {"text": ""},
            "metadata": {},
        }
        api.credentials.save(credential)
        return {"account": credential["account"]}

    def disconnect(self, api: HostAPI) -> None:
        api.credentials.clear()

    def connection_status(self, api: HostAPI) -> ConnectionStatus:
        credential = api.credentials.load()
        if credential is None:
            return {"connected": False}
        return {"connected": True, "account": credential["account"]}


class FakeTool:
    """Minimal in-test tool exercising the credential store, config, and approvals."""

    @property
    def manifest(self) -> ToolManifest:
        return FAKE_MANIFEST

    @property
    def credentials(self) -> CredentialFlow:
        return FakeCredentialFlow()

    def _note_text(self, api: HostAPI) -> str:
        credential = api.credentials.load()
        if credential is None:
            return ""
        secret = credential["secret"]
        text = secret.get("text")
        return text if isinstance(text, str) else ""

    def execute(self, action: str, tool_input: JSONObject, api: HostAPI) -> ActionResult:
        if action == "read_note":
            return ActionExecuted({"text": self._note_text(api), "token": api.config["FAKE_NOTES_TOKEN"]})
        if action == "crash_note":
            raise RuntimeError("unexpected tool crash")
        record = api.approvals.request(
            action_id=action, summary=f"Write the note ({len(str(tool_input.get('text')))} chars).",
            payload={"text": tool_input["text"]},
        )
        return ActionPendingApproval(record.approval_id, record.summary)

    def execute_approved(self, approval: ApprovalRecord, api: HostAPI) -> ApprovalResult:
        text = approval.payload.get("text")
        if text == "fail":
            return ActionFailed("Note write failed.")
        if text == "raise":
            raise RuntimeError("unexpected tool crash")
        existing = api.credentials.load()
        account = existing["account"] if existing is not None else _fake_account()
        api.credentials.save({"account": account, "secret": {"text": text}, "metadata": {}})
        return ApprovalExecuted(f"Wrote the note ({len(str(text))} chars).")


class BadOutputTool:
    @property
    def manifest(self) -> ToolManifest:
        return ToolManifest(
            tool_id="bad_output_tool",
            display_name="Bad Output Tool",
            description="Test-only bad output tool.",
            connection="enable_only",
            data_summary=FAKE_DATA_SUMMARY,
            actions=(
                ActionSpec(
                    id="run",
                    description="Return an invalid result.",
                    data_policy="Test data.",
                    input_schema={"type": "object", "properties": {}, "additionalProperties": False},
                    output_schema=FAKE_OUTPUT_SCHEMA,
                ),
            ),
        )

    @property
    def credentials(self) -> None:
        return None

    def execute(self, action: str, tool_input: JSONObject, api: HostAPI) -> ActionResult:
        del action, tool_input, api
        return ActionExecuted({"message": "missing status"})

    def execute_approved(self, approval: ApprovalRecord, api: HostAPI) -> ApprovalResult:
        del approval, api
        return ActionFailed("Not used.")


def _fake_asset() -> StreamingAsset:
    return StreamingAsset(lambda: nullcontext(
        OpenedStreamingAsset(
            filename="x.bin", media_type="application/octet-stream", size_bytes=1, source=io.BytesIO(b"x")
        )
    ))


class WrongResultKindTool:
    """A tool whose returned result contradicts its declared result kind."""

    def __init__(self, *, declared: str, returned: ActionResult) -> None:
        self._declared = declared
        self._returned = returned

    @property
    def manifest(self) -> ToolManifest:
        return ToolManifest(
            tool_id="wrong_kind_tool",
            display_name="Wrong Kind Tool",
            description="Test-only mismatched result tool.",
            connection="enable_only",
            data_summary=FAKE_DATA_SUMMARY,
            actions=(
                ActionSpec(
                    id="run",
                    description="Return the result kind the manifest does not declare.",
                    data_policy="Test data.",
                    input_schema={"type": "object", "properties": {}, "additionalProperties": False},
                    output_schema=FAKE_OUTPUT_SCHEMA if self._declared == "json" else {},
                    approval="operator" if self._declared == "approval" else "direct",
                    returns_asset=self._declared == "asset",
                ),
            ),
        )

    @property
    def credentials(self) -> None:
        return None

    def execute(self, action: str, tool_input: JSONObject, api: HostAPI) -> ActionResult:
        del action, tool_input, api
        return self._returned

    def execute_approved(self, approval: ApprovalRecord, api: HostAPI) -> ApprovalResult:
        del approval, api
        return ActionFailed("Not used.")


class ToolRegistryTests(unittest.TestCase):
    def test_bundled_tool_ids_match_package_directories(self) -> None:
        package_names = set(tools_host._tool_package_names(Path(tool_packages.__path__[0])))

        self.assertEqual(set(tools_host.BUNDLED_TOOLS), package_names)
        for package_name, tool in tools_host.BUNDLED_TOOLS.items():
            with self.subTest(package_name=package_name):
                self.assertEqual(tool.manifest.tool_id, package_name)

    def test_released_tool_ids_remain_installed(self) -> None:
        # These ids key persisted config, credentials, approvals, and audit
        # records. New packages need no edit here. h3max was explicitly retired
        # in favor of fal_ai. linkedin_discovery was explicitly replaced by
        # google_search; operators configure a new key and enable it anew.
        self.assertTrue(
            {
                "brave_search",
                "gmail",
                "google_calendar",
                "google_search_console",
                "fal_ai",
                "ibkr",
                "instagram",
                "instagram_discovery",
                "linkedin",
                "google_search",
                "polymarket",
                "runway",
                "twitter",
                "zoho_mail",
            }.issubset(tools_host.BUNDLED_TOOLS)
        )

        self.assertNotIn("linkedin_discovery", tools_host.BUNDLED_TOOLS)
        self.assertNotIn("twitterapi_io", tools_host.BUNDLED_TOOLS)

    def test_bundled_action_inputs_are_self_describing(self) -> None:
        for tool_id, tool in tools_host.BUNDLED_TOOLS.items():
            for action in tool.manifest.actions:
                properties = action.input_schema.get("properties", {})
                if not isinstance(properties, dict):
                    self.fail(f"{tool_id}.{action.id}.input_schema.properties must be an object")
                for name, schema in properties.items():
                    with self.subTest(tool_id=tool_id, action=action.id, property=name):
                        if not isinstance(schema, dict):
                            self.fail(f"{tool_id}.{action.id}.{name} must be a schema object")
                        self.assertTrue(str(schema.get("description", "")).strip())

    # Tools whose destination is chosen per call (an agent-named public
    # website) have no fixed third party whose privacy policy could be
    # linked; their data-summary cards state destination-dependence instead.
    NO_FIXED_PROVIDER_TOOL_IDS = frozenset({"web_fetch", "browser"})

    def test_bundled_tools_have_complete_operator_guides(self) -> None:
        for tool_id, tool in tools_host.BUNDLED_TOOLS.items():
            manifest = tool.manifest
            with self.subTest(tool_id=tool_id):
                self.assertTrue(manifest.protections)
                self.assertTrue(manifest.setup_steps)
                self.assertEqual(len(manifest.data_summary.cards), 4)
                self.assertEqual(manifest.data_summary.cards[0].title, "What leaves this host")
                self.assertEqual(manifest.data_summary.cards[1].title, "Where it can go")
                self.assertTrue(all(step.title and step.description for step in manifest.setup_steps))
                self.assertTrue(all(card.title and (card.description or card.points) for card in manifest.data_summary.cards))
                if tool_id not in self.NO_FIXED_PROVIDER_TOOL_IDS:
                    self.assertTrue(
                        any(
                            "privacy" in f"{link.label}".lower() or "policy" in f"{link.label}".lower()
                            for card in manifest.data_summary.cards
                            for link in card.links
                        ),
                        f"{tool_id} must link an authoritative privacy policy",
                    )

    def test_tool_package_directory_requires_an_init_file(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / "bad_tool").mkdir()

            with self.assertRaisesRegex(RuntimeError, "must contain a regular __init__.py"):
                tools_host._tool_package_names(root)

    def test_tool_package_directory_rejects_invalid_ids(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            package = root / "bad-tool"
            package.mkdir()
            (package / "__init__.py").write_text("")

            with self.assertRaisesRegex(RuntimeError, "package directory must match"):
                tools_host._tool_package_names(root)

    def test_tool_package_rejects_id_drift(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            package = root / "expected_tool"
            package.mkdir()
            (package / "__init__.py").write_text("")
            mismatched = ToolManifest(
                tool_id="changed_tool",
                display_name="Changed Tool",
                description="Test.",
                connection="enable_only",
                data_summary=FAKE_DATA_SUMMARY,
                actions=(),
            )
            module = SimpleNamespace(BUNDLED_TOOL=SimpleNamespace(manifest=mismatched))

            with patch("host.runtime.tools.tools_host.importlib.import_module", return_value=module):
                with self.assertRaisesRegex(RuntimeError, "tool_id must match the package directory"):
                    tools_host._discover_bundled_tools(root, "test.tools")

    def test_bundled_tool_registration_rejects_duplicate_tool_ids(self) -> None:
        with self.assertRaisesRegex(RuntimeError, "Duplicate bundled tool_id: fake_notes"):
            tools_host._bundled_tool_map((FakeTool(), FakeTool()))

    def test_manifest_rejects_invalid_or_duplicate_action_ids(self) -> None:
        with self.assertRaisesRegex(ValueError, "ActionSpec.id"):
            ToolManifest(
                tool_id="bad_actions",
                display_name="Bad Actions",
                description="Test.",
                connection="enable_only",
                data_summary=FAKE_DATA_SUMMARY,
                actions=(ActionSpec(id="bad action", description="Bad.", data_policy="Test.", input_schema={}),),
            )
        with self.assertRaisesRegex(ValueError, "Duplicate ActionSpec.id"):
            ToolManifest(
                tool_id="duplicate_actions",
                display_name="Duplicate Actions",
                description="Test.",
                connection="enable_only",
                data_summary=FAKE_DATA_SUMMARY,
                actions=(
                    ActionSpec(
                        id="same", description="One.", data_policy="Test.",
                        input_schema={"type": "object", "properties": {}, "additionalProperties": False},
                        output_schema=FAKE_OUTPUT_SCHEMA,
                    ),
                    ActionSpec(
                        id="same", description="Two.", data_policy="Test.",
                        input_schema={"type": "object", "properties": {}, "additionalProperties": False},
                        output_schema=FAKE_OUTPUT_SCHEMA,
                    ),
                ),
            )

    def test_manifest_requires_per_action_data_policy(self) -> None:
        with self.assertRaisesRegex(ValueError, "data_policy"):
            ToolManifest(
                tool_id="no_policy",
                display_name="No Policy",
                description="Test.",
                connection="enable_only",
                data_summary=FAKE_DATA_SUMMARY,
                actions=(ActionSpec(id="run", description="Run.", data_policy="   ", input_schema={}),),
            )


class ToolsHostTestCase(unittest.TestCase):
    def setUp(self) -> None:
        pg_harness.reset_database()
        registry_patch = patch.dict(tools_host.BUNDLED_TOOLS, {"fake_notes": FakeTool()})
        registry_patch.start()
        self.addCleanup(registry_patch.stop)

    def prepare_fake_tool(self, enabled: bool = True, configured: bool = True) -> None:
        with state.mutation() as cur:
            if configured:
                state.save_tool_config_value(cur, "fake_notes", "FAKE_NOTES_TOKEN", "token-1")
            if enabled:
                state.set_tool_enabled(cur, "fake_notes", True)


class HostCredentialsTests(ToolsHostTestCase):
    def test_conditional_mutations_preserve_disconnect_and_new_tokens(self) -> None:
        credentials = tools_host.HostCredentials("fake_notes", _connection())
        loaded: StoredCredential = {
            "account": _fake_account(), "secret": {"access_token": "old"}, "metadata": {},
        }
        refreshed: StoredCredential = {
            **loaded, "secret": {"access_token": "refreshed"},
        }
        reconnected: StoredCredential = {
            **loaded, "secret": {"access_token": "reconnected"},
        }
        credentials.save(loaded)
        credentials.clear()
        self.assertFalse(credentials.save_if_current(loaded, refreshed))
        self.assertFalse(credentials.clear_if_current(loaded))
        self.assertIsNone(credentials.load())

        # Reconnecting the same account must still defeat stale token work.
        credentials.save(reconnected)
        self.assertFalse(credentials.save_if_current(loaded, refreshed))
        self.assertFalse(credentials.clear_if_current(loaded))
        self.assertEqual(credentials.load(), reconnected)
        self.assertTrue(credentials.save_if_current(reconnected, refreshed))
        self.assertEqual(credentials.load(), refreshed)
        self.assertFalse(credentials.clear_if_current(reconnected))
        self.assertTrue(credentials.clear_if_current(refreshed))
        self.assertIsNone(credentials.load())

    def test_conditional_mutations_hold_the_row_against_another_database_session(self) -> None:
        credentials = tools_host.HostCredentials("fake_notes", _connection())
        loaded: StoredCredential = {
            "account": _fake_account(), "secret": {"access_token": "old"}, "metadata": {},
        }
        refreshed: StoredCredential = {**loaded, "secret": {"access_token": "new"}}
        compare = tool_state._credential_is_current

        def compare_then_disconnect(cur, tool_id, connection_id, expected):
            matches = compare(cur, tool_id, connection_id, expected)
            self.assertTrue(matches)
            # A separate session bypasses the in-process mutation lock. Its
            # disconnect must not commit between comparison and save/clear.
            with self.assertRaises(db.pgclient.Error) as blocked:
                with db.transaction() as other:
                    other.execute("SET LOCAL lock_timeout = '100ms'")
                    other.execute(
                        "DELETE FROM tool_credentials WHERE tool_id = %s AND connection_id = %s",
                        (tool_id, connection_id),
                    )
            self.assertEqual(blocked.exception.sqlstate, "55P03")
            return matches

        for operation in ("save", "clear"):
            with self.subTest(operation=operation):
                credentials.save(loaded)
                with patch.object(tool_state, "_credential_is_current", compare_then_disconnect):
                    if operation == "save":
                        self.assertTrue(credentials.save_if_current(loaded, refreshed))
                    else:
                        self.assertTrue(credentials.clear_if_current(loaded))
                self.assertEqual(credentials.load(), refreshed if operation == "save" else None)
                # A disconnect that runs after the transaction still wins.
                credentials.clear()
                self.assertIsNone(credentials.load())

    def test_round_trip_and_partition_isolation(self) -> None:
        credentials = tools_host.HostCredentials("fake_notes", _connection())
        self.assertIsNone(credentials.load())
        stored: StoredCredential = {"account": _fake_account(), "secret": {"text": "hello"}, "metadata": {}}
        credentials.save(stored)
        self.assertEqual(credentials.load(), stored)
        self.assertIsNone(tools_host.HostCredentials("gmail", _connection()).load())
        credentials.clear()
        credentials.clear()  # absent clear is a no-op
        self.assertIsNone(credentials.load())

    def test_connections_are_independent_and_duplicate_accounts_are_rejected(self) -> None:
        first = tools_host.HostCredentials("fake_notes", _connection("connection_first"))
        second = tools_host.HostCredentials("fake_notes", _connection("connection_second"))
        first_record: StoredCredential = {
            "account": {"id": "acct-1", "label": "first@example.com", "scopes": ["notes"]},
            "secret": {"text": "first"},
            "metadata": {},
        }
        second_record: StoredCredential = {
            "account": {"id": "acct-2", "label": "second@example.com", "scopes": ["notes"]},
            "secret": {"text": "second"},
            "metadata": {},
        }
        first.save(first_record)
        second.save(second_record)
        self.assertEqual(first.load(), first_record)
        self.assertEqual(second.load(), second_record)
        self.assertEqual(
            state.tool_connections("fake_notes"),
            [
                {"connection_id": "connection_first", "account": first_record["account"]},
                {"connection_id": "connection_second", "account": second_record["account"]},
            ],
        )
        with self.assertRaisesRegex(ValueError, "already connected"):
            tools_host.HostCredentials(
                "fake_notes", _connection("connection_duplicate")
            ).save(first_record)

        replacement: StoredCredential = {
            "account": {
                "id": "acct-3",
                "label": "replacement@example.com",
                "scopes": ["notes"],
            },
            "secret": {"text": "replacement"},
            "metadata": {},
        }
        with self.assertRaisesRegex(ValueError, "bound to a different fake_notes account"):
            first.save(replacement)
        self.assertEqual(first.load(), first_record)

    def test_scoped_credentials_reject_a_changed_account(self) -> None:
        connection_id = "connection_first"
        original: StoredCredential = {
            "account": {"id": "acct-1", "label": "first@example.com", "scopes": ["notes"]},
            "secret": {"text": "first"},
            "metadata": {},
        }
        replacement: StoredCredential = {
            "account": {"id": "acct-2", "label": "second@example.com", "scopes": ["notes"]},
            "secret": {"text": "second"},
            "metadata": {},
        }
        state.put_tool_credential("fake_notes", original, connection_id)
        scope = tools_host.connection_scope(
            tools_host.BUNDLED_TOOLS["fake_notes"], connection_id
        )

        state.delete_tool_credential("fake_notes", connection_id)
        state.put_tool_credential("fake_notes", replacement, connection_id)

        credentials = tools_host.HostCredentials("fake_notes", scope)
        with self.assertRaisesRegex(
            tools_host.ConnectionAccountChangedError,
            "changed while the tool call was starting",
        ):
            credentials.load()

    def test_value_validation(self) -> None:
        credentials = tools_host.HostCredentials("fake_notes", _connection())
        with self.assertRaises(ValueError):
            credentials.save({"secret": {"bad": float("nan")}})  # type: ignore[typeddict-item]
        with self.assertRaises(ValueError):
            credentials.save({"secret": {"big": "x" * (tools_host.CREDENTIAL_VALUE_MAX_BYTES + 1)}})  # type: ignore[typeddict-item]


class HostAPIScopeTests(ToolsHostTestCase):
    def test_unconnected_oauth_tool_has_no_credential_scope(self) -> None:
        api = tools_host.host_api_for(
            tools_host.BUNDLED_TOOLS["fake_notes"], tools_host.NO_CONNECTION, origin_thread_id=None
        )
        self.assertIsNone(api.credentials.load())
        with self.assertRaisesRegex(ValueError, "without a connection scope"):
            api.credentials.save(
                {"account": _fake_account(), "secret": {}, "metadata": {}}
            )

    def test_enable_only_tool_rejects_an_oauth_connection_scope(self) -> None:
        with self.assertRaisesRegex(ValueError, "does not use account connections"):
            tools_host.host_api_for(
                tools_host.BUNDLED_TOOLS["brave_search"], _connection(), origin_thread_id=None
            )

    def test_enable_only_approval_executes_without_an_account_scope(self) -> None:
        reddit = tools_host.BUNDLED_TOOLS["reddit"]
        self.assertEqual(reddit.manifest.connection, "enable_only")

        def queue(_tool: Tool, action: str, tool_input: JSONObject, api: HostAPI) -> ActionResult:
            del tool_input
            approval = api.approvals.request(
                action_id=action, summary="Publish test value.", payload={}
            )
            return ActionPendingApproval(approval.approval_id, approval.summary)

        def publish(
            _tool: Tool, approval: ApprovalRecord, api: HostAPI
        ) -> ApprovalExecuted:
            del approval, api
            return ApprovalExecuted("Published test value.")

        with (
            patch.object(type(reddit), "execute", queue),
            patch.object(type(reddit), "execute_approved", publish),
        ):
            with state.mutation() as cur:
                state.set_tool_enabled(cur, "reddit", True)
            queued = tools_host.execute_action(
                "reddit",
                "create_post",
                {"subreddit": "kern", "title": "Test", "kind": "self", "text": "Body"},
                origin_thread_id=None,
            )
            decided = tools_host.decide_approval(queued["approval_id"], "approve", public_hostname=None)

        self.assertEqual(decided["approval"]["status"], "executed")
        self.assertEqual(decided["result"]["message"], "Published test value.")


class HostApprovalsTests(ToolsHostTestCase):
    def test_request_validates_action_summary_and_payload(self) -> None:
        approvals = tools_host.HostApprovals(FAKE_MANIFEST, _connection(), origin_thread_id=None)
        with self.assertRaises(ValueError):
            approvals.request(action_id="not_in_manifest", summary="s", payload={})
        with self.assertRaises(ValueError):
            approvals.request(action_id="write_note", summary="", payload={})
        with self.assertRaises(ValueError):
            approvals.request(action_id="write_note", summary="s" * 501, payload={})
        with self.assertRaises(ValueError):
            approvals.request(action_id="write_note", summary="s", payload={"big": "x" * 70_000})

    def test_request_returns_the_pending_record(self) -> None:
        approvals = tools_host.HostApprovals(FAKE_MANIFEST, _connection(), origin_thread_id=None)
        with patch.object(tools_host.approval_assessment, "schedule") as schedule:
            record = approvals.request(action_id="write_note", summary="Write.", payload={"text": "hi"})
        self.assertEqual(record.status, "pending")
        self.assertEqual(record.payload, {"text": "hi"})
        schedule.assert_called_once_with(
            ANY,
            action_description="Replace the stored note.",
            data_policy="Writes the note. Approval-gated by the tool.",
        )


class ToolInputNormalizationTests(unittest.TestCase):
    def test_object_string_uses_normal_execution_and_audit(self) -> None:
        tool = Mock(manifest=FAKE_MANIFEST)
        tool.execute.return_value = ActionExecuted({"text": "hello"})
        api = Mock()
        api.assets._approved_execution.return_value = nullcontext()
        with (
            patch.object(tools_host, "enabled_tool", return_value=tool),
            patch.object(tools_host, "resolve_connection", return_value=_connection()),
            patch.object(tools_host, "host_api_for", return_value=api) as host_api,
            patch.object(tools_host, "_audit") as audit,
        ):
            result = tools_host.execute_action("fake_notes", "read_note", "{}", "thread-24")
        self.assertEqual(result, {"status": "executed", "result": {"text": "hello"}})
        self.assertEqual(tool.execute.call_args.args[1], {})
        self.assertEqual(audit.call_args.kwargs["arguments"], {})
        self.assertEqual(host_api.call_args.kwargs["origin_thread_id"], "thread-24")

    def test_invalid_strings_fail_before_execution_or_audit(self) -> None:
        for value in (
            "{bad}", "[]", "null", "true", "42", json.dumps("{}"),
            '{"text":"one","text":"two"}',
            '{"text":{"x":1,"x":2}}',
            '{"text":NaN}', '{"text":Infinity}', '{"text":1e999}',
            '{"text":false}', '{"unknown":1}', "{} trailing",
            "[" * 1500 + "]" * 1500, "\ud800", [], 1,
            '{"text":"' + "x" * 65536 + '"}',
        ):
            tool = Mock(manifest=FAKE_MANIFEST)
            with (
                self.subTest(value=str(value)[:50]),
                patch.object(tools_host, "enabled_tool", return_value=tool),
                patch.object(tools_host, "resolve_connection", return_value=_connection()),
                patch.object(tools_host, "_audit") as audit,
                self.assertRaises(tools_host.ToolCallError),
            ):
                tools_host.execute_action("fake_notes", "write_note", value, None)
            tool.execute.assert_not_called()
            audit.assert_not_called()

    def test_decode_preserves_values_and_missing_input_behavior(self) -> None:
        value = {"text": "café", "nested": {"array": [None, True, 3, "{}"]}}
        self.assertEqual(tools_host._normalize_tool_input(json.dumps(value)), value)
        self.assertIs(tools_host._normalize_tool_input(value), value)
        self.assertEqual(tools_host._normalize_tool_input(None), {})


class ExecuteActionTests(ToolsHostTestCase):
    def test_multiple_accounts_require_selection_and_run_against_the_selected_connection(self) -> None:
        self.prepare_fake_tool()
        for connection_id, account_id, label, text in (
            ("connection_first", "acct-1", "first@example.com", "first"),
            ("connection_second", "acct-2", "second@example.com", "second"),
        ):
            tools_host.HostCredentials("fake_notes", _connection(connection_id)).save(
                {
                    "account": {"id": account_id, "label": label, "scopes": ["notes"]},
                    "secret": {"text": text},
                    "metadata": {},
                }
            )
        with self.assertRaisesRegex(tools_host.ToolCallError, "multiple connected accounts"):
            tools_host.execute_action("fake_notes", "read_note", {}, origin_thread_id=None)
        result = tools_host.execute_action(
            "fake_notes", "read_note", {}, connection_id="connection_second",
            origin_thread_id=None,
        )
        self.assertEqual(result["result"]["text"], "second")
        event = state.page_tool_events_before(None)[0]
        self.assertEqual(event["connection_id"], "connection_second")
        self.assertEqual(event["account_label"], "second@example.com")

    def test_approval_executes_with_the_connection_selected_when_queued(self) -> None:
        self.prepare_fake_tool()
        credential: StoredCredential = {
            "account": {"id": "acct-2", "label": "second@example.com", "scopes": ["notes"]},
            "secret": {"text": "before"},
            "metadata": {},
        }
        tools_host.HostCredentials(
            "fake_notes", _connection("connection_second")
        ).save(credential)
        queued = tools_host.execute_action(
            "fake_notes", "write_note", {"text": "after"},
            connection_id="connection_second",
            origin_thread_id=None,
        )
        approval = state.tool_approval(queued["approval_id"])
        self.assertEqual(approval["connection_id"], "connection_second")
        self.assertEqual(approval["account_id"], "acct-2")
        tools_host.decide_approval(queued["approval_id"], "approve", public_hostname=None)
        self.assertEqual(
            tools_host.HostCredentials(
                "fake_notes", _connection("connection_second")
            ).load()["secret"],
            {"text": "after"},
        )

    def test_approval_fails_if_its_connection_now_has_another_account(self) -> None:
        self.prepare_fake_tool()
        connection_id = "connection_second"
        tools_host.HostCredentials("fake_notes", _connection(connection_id)).save(
            {
                "account": {
                    "id": "acct-2",
                    "label": "second@example.com",
                    "scopes": ["notes"],
                },
                "secret": {"text": "second"},
                "metadata": {},
            }
        )
        queued = tools_host.execute_action(
            "fake_notes",
            "write_note",
            {"text": "approved for second"},
            connection_id=connection_id,
            origin_thread_id=None,
        )
        state.delete_tool_credential("fake_notes", connection_id)
        replacement: StoredCredential = {
            "account": {
                "id": "acct-3",
                "label": "third@example.com",
                "scopes": ["notes"],
            },
            "secret": {"text": "third"},
            "metadata": {},
        }
        state.put_tool_credential("fake_notes", replacement, connection_id)

        decision = tools_host.decide_approval(queued["approval_id"], "approve", public_hostname=None)

        self.assertEqual(decision["approval"]["status"], "failed")
        self.assertIn("no longer connected", decision["result"]["error"])
        self.assertEqual(
            tools_host.HostCredentials(
                "fake_notes", _connection(connection_id)
            ).load(),
            replacement,
        )

    def test_rejects_unknown_disabled_and_invalid_calls(self) -> None:
        with self.assertRaisesRegex(tools_host.ToolCallError, "Unknown tool"):
            tools_host.execute_action("missing_tool", "read_note", {}, origin_thread_id=None)
        with self.assertRaisesRegex(tools_host.ToolCallError, "not enabled"):
            tools_host.execute_action("fake_notes", "read_note", {}, origin_thread_id=None)
        self.prepare_fake_tool()
        with self.assertRaisesRegex(tools_host.ToolCallError, "no action"):
            tools_host.execute_action("fake_notes", "missing_action", {}, origin_thread_id=None)
        with self.assertRaisesRegex(tools_host.ToolCallError, "text is required"):
            tools_host.execute_action("fake_notes", "write_note", {}, origin_thread_id=None)
        with self.assertRaisesRegex(tools_host.ToolCallError, "unsupported fields"):
            tools_host.execute_action("fake_notes", "read_note", {"bogus": 1}, origin_thread_id=None)

    def test_read_action_executes_with_configured_values(self) -> None:
        self.prepare_fake_tool()
        result = tools_host.execute_action("fake_notes", "read_note", {}, origin_thread_id=None)
        self.assertEqual(result, {"status": "executed", "result": {"text": "", "token": "token-1"}})
        events = state.page_tool_events_before(None)
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["tool_id"], "fake_notes")
        self.assertEqual(events[0]["action_id"], "read_note")
        self.assertEqual(events[0]["outcome"], "executed")
        self.assertTrue(events[0]["has_arguments"])
        self.assertNotIn("arguments", events[0])
        self.assertEqual(state.tool_event(events[0]["seq"])["arguments"], {})

    def test_call_needing_unset_config_reaches_the_tool_and_fails(self) -> None:
        # Config is not gated: an enabled tool with no config still takes the call,
        # and the action fails only because the tool reads a key that is not set —
        # with an operator-actionable message, not a bare KeyError or the generic
        # crash sanitizer.
        self.prepare_fake_tool(configured=False)
        result = tools_host.execute_action("fake_notes", "read_note", {}, origin_thread_id=None)
        self.assertEqual(result["status"], "failed")
        self.assertEqual(
            result["error"],
            "Tool config FAKE_NOTES_TOKEN is not set. The operator must set it under Home > Integrations in the admin UI.",
        )

    def test_write_action_queues_exact_payload(self) -> None:
        self.prepare_fake_tool()
        result = tools_host.execute_action("fake_notes", "write_note", {"text": "ship it"}, origin_thread_id=None)
        self.assertEqual(result["status"], "pending_approval")
        # The id carries the poll token: "approval_<number>.<token>".
        self.assertRegex(result["approval_id"], r"^approval_\d+\.[A-Za-z0-9_-]{20,}$")
        self.assertNotIn("approval_check_token", result)
        record = state.tool_approval(result["approval_id"])
        self.assertIsNotNone(record)
        assert record is not None
        self.assertEqual(record["status"], "pending")
        self.assertEqual(record["payload"], {"text": "ship it"})
        self.assertNotIn("check_token", record)
        self.assertEqual(record["tool_id"], "fake_notes")
        # A guessed sequential number without the token never resolves.
        number = result["approval_id"].split(".", 1)[0]
        self.assertIsNone(state.tool_approval(number))
        self.assertIsNone(state.tool_approval(number + ".wrong-token"))

    def test_string_input_preserves_approval_and_audit_payload(self) -> None:
        self.prepare_fake_tool()
        result = tools_host.execute_action("fake_notes", "write_note", '{"text":"ship it"}', None)
        self.assertEqual(result["status"], "pending_approval")
        record = state.tool_approval(result["approval_id"])
        self.assertIsNotNone(record)
        assert record is not None
        self.assertEqual(record["payload"], {"text": "ship it"})
        event = state.page_tool_events_before(None)[0]
        self.assertEqual(state.tool_event(event["seq"])["arguments"], {"text": "ship it"})

    def test_action_arguments_are_capped_before_execution_or_audit(self) -> None:
        self.prepare_fake_tool()
        with self.assertRaisesRegex(tools_host.ToolCallError, "Tool input exceeds 65536 bytes"):
            tools_host.execute_action("fake_notes", "write_note", {"text": "x" * 70_000}, origin_thread_id=None)
        self.assertEqual(state.page_tool_events_before(None), [])

    def test_pending_approvals_are_capped(self) -> None:
        self.prepare_fake_tool()
        with patch("host.runtime.tools.tools_host.PENDING_APPROVAL_LIMIT", 2):
            first = tools_host.execute_action("fake_notes", "write_note", {"text": "one"}, origin_thread_id=None)
            second = tools_host.execute_action("fake_notes", "write_note", {"text": "two"}, origin_thread_id=None)
            third = tools_host.execute_action("fake_notes", "write_note", {"text": "three"}, origin_thread_id=None)

        self.assertEqual(first["status"], "pending_approval")
        self.assertEqual(second["status"], "pending_approval")
        self.assertEqual(
            third,
            {
                "status": "failed",
                "error": "Too many pending tool approvals. Decide or deny existing approvals before queuing more.",
                "reconnect_required": False,
            },
        )
        self.assertEqual(len(state.list_tool_approvals(10)), 2)
        events = state.page_tool_events_before(None)
        self.assertEqual(events[0]["outcome"], "failed")
        self.assertIn("Too many pending tool approvals", events[0]["detail"])

    def test_tool_crash_is_audited_as_failed_call(self) -> None:
        self.prepare_fake_tool()
        with patch.object(tools_host.host_errors, "report_warning") as report:
            result = tools_host.execute_action("fake_notes", "crash_note", {}, origin_thread_id=None)
        self.assertEqual(result, {"status": "failed", "error": "fake_notes.crash_note failed unexpectedly. Ask the operator to check Host diagnostics.", "reconnect_required": False})
        report.assert_called_once()
        events = state.page_tool_events_before(None)
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["tool_id"], "fake_notes")
        self.assertEqual(events[0]["action_id"], "crash_note")
        self.assertEqual(events[0]["outcome"], "failed")
        self.assertEqual(events[0]["detail"], "fake_notes.crash_note failed unexpectedly. Ask the operator to check Host diagnostics.")
        self.assertEqual(state.tool_event(events[0]["seq"])["arguments"], {})

    def test_unmapped_provider_failure_is_logged_with_operator_context(self) -> None:
        self.prepare_fake_tool()
        provider_error = UnmappedProviderError("Example", "lookup", status=503)
        with (
            patch.object(FakeTool, "execute", side_effect=provider_error),
            patch.object(tools_host.host_errors, "report_warning") as report,
        ):
            result = tools_host.execute_action("fake_notes", "read_note", {}, origin_thread_id=None)
        self.assertEqual(
            result,
            {
                "status": "failed",
                "error": "Example lookup failed (HTTP 503). Ask the operator to check Host diagnostics.",
                "reconnect_required": False,
            },
        )
        report.assert_called_once()
        self.assertEqual(report.call_args.kwargs["context"]["provider"], "Example")
        self.assertEqual(report.call_args.kwargs["context"]["operation"], "lookup")
        self.assertEqual(report.call_args.kwargs["context"]["http_status"], 503)
        self.assertNotIn("provider_response", report.call_args.kwargs["context"])
        self.assertEqual(report.call_args.kwargs["kind"], "provider_failure")

    def test_mapped_provider_warning_keeps_body_in_operator_context_only(self) -> None:
        self.prepare_fake_tool()
        warning = ProviderWarning(
            "X",
            "post",
            "X declined the post request (HTTP 403 forbidden).",
            status=403,
            body=b'{"type":"client-forbidden","detail":"reply blocked"}',
        )
        with (
            patch.object(FakeTool, "execute", side_effect=warning),
            patch.object(tools_host.host_errors, "report_warning") as report,
        ):
            result = tools_host.execute_action("fake_notes", "read_note", {}, origin_thread_id=None)

        self.assertEqual(result["error"], "X declined the post request (HTTP 403 forbidden).")
        self.assertNotIn("reply blocked", result["error"])
        self.assertIn("reply blocked", report.call_args.kwargs["context"]["provider_response"])

    def test_returned_result_kind_must_match_the_declared_one(self) -> None:
        # The declaration is what describe_tool and the admin API publish, so a
        # tool that returns another result kind fails its own call rather than
        # handing the agent a shape nothing described.
        executed = ActionExecuted({"text": "note"})
        pending = ActionPendingApproval("approval_1.token", "Do the thing.")
        for declared, returned, expected in (
            ("json", _fake_asset(), "returns a JSON result but returned StreamingAsset"),
            ("json", pending, "returns a JSON result but returned ActionPendingApproval"),
            ("asset", executed, "returns a file but returned ActionExecuted"),
            ("asset", pending, "returns a file but returned ActionPendingApproval"),
            ("approval", executed, "queues an approval but returned ActionExecuted"),
            ("approval", _fake_asset(), "queues an approval but returned StreamingAsset"),
        ):
            with self.subTest(declared=declared, returned=type(returned).__name__):
                tool = WrongResultKindTool(declared=declared, returned=returned)
                with patch.dict(tools_host.BUNDLED_TOOLS, {"wrong_kind_tool": tool}):
                    with state.mutation() as cur:
                        state.set_tool_enabled(cur, "wrong_kind_tool", True)
                    result = tools_host.execute_action("wrong_kind_tool", "run", {}, origin_thread_id=None)
                self.assertEqual(result["status"], "failed")
                self.assertIn(expected, result["error"])
                self.assertEqual(state.page_tool_events_before(None)[0]["outcome"], "failed")
        # A failure is always allowed, whatever kind the action declares.
        for declared in ("json", "asset", "approval"):
            with self.subTest(declared=declared, returned="ActionFailed"):
                tool = WrongResultKindTool(declared=declared, returned=ActionFailed("provider down"))
                with patch.dict(tools_host.BUNDLED_TOOLS, {"wrong_kind_tool": tool}):
                    with state.mutation() as cur:
                        state.set_tool_enabled(cur, "wrong_kind_tool", True)
                    result = tools_host.execute_action("wrong_kind_tool", "run", {}, origin_thread_id=None)
                self.assertEqual(result["error"], "provider down")

    def test_executed_output_must_match_manifest_output_schema(self) -> None:
        with patch.dict(tools_host.BUNDLED_TOOLS, {"bad_output_tool": BadOutputTool()}):
            with state.mutation() as cur:
                state.set_tool_enabled(cur, "bad_output_tool", True)
            result = tools_host.execute_action("bad_output_tool", "run", {}, origin_thread_id=None)
        self.assertEqual(result["status"], "failed")
        self.assertIn("Invalid output", result["error"])
        self.assertEqual(state.page_tool_events_before(None)[0]["outcome"], "failed")


class ApprovalLifecycleTests(ToolsHostTestCase):
    def queue_write(self, text: str) -> str:
        self.prepare_fake_tool()
        tools_host.HostCredentials("fake_notes", _connection()).save(
            {
                "account": _fake_account(),
                "secret": {"text": ""},
                "metadata": {},
            }
        )
        return tools_host.execute_action("fake_notes", "write_note", {"text": text}, origin_thread_id=None)["approval_id"]

    def test_disabled_tool_cannot_execute_pending_approval(self) -> None:
        approval_id = self.queue_write("hello")
        with state.mutation() as cur:
            state.set_tool_enabled(cur, "fake_notes", False)
        with patch.object(FakeTool, "execute_approved") as publish:
            decision = tools_host.decide_approval(approval_id, "approve", public_hostname=None)
        self.assertEqual(decision["approval"]["status"], "failed")
        self.assertIn("not enabled", decision["result"]["error"])
        publish.assert_not_called()

    def test_approved_execution_must_report_one_message(self) -> None:
        # execute_approved reports a user-visible message or a failure. Any
        # other result kind is drift, and the approval must still reach a
        # terminal state rather than sticking in "approved".
        for returned, expected in (
            (ActionExecuted({"text": "note"}), "returned ActionExecuted for an approved action"),
            (_fake_asset(), "returned StreamingAsset for an approved action"),
            (ActionPendingApproval("approval_2.token", "again"), "returned ActionPendingApproval for an approved action"),
        ):
            with self.subTest(returned=type(returned).__name__):
                approval_id = self.queue_write("hello")
                with patch.object(FakeTool, "execute_approved", return_value=returned):
                    decision = tools_host.decide_approval(approval_id, "approve", public_hostname=None)
                self.assertEqual(decision["approval"]["status"], "failed")
                self.assertIn(expected, decision["result"]["error"])
                self.assertIn(expected, state.tool_approval(approval_id)["result"])

    def test_approve_executes_once_and_records_the_outcome(self) -> None:
        approval_id = self.queue_write("hello")
        decision = tools_host.decide_approval(approval_id, "approve", public_hostname=None)
        self.assertEqual(decision["approval"]["status"], "executed")
        self.assertEqual(decision["result"], {"status": "executed", "message": "Wrote the note (5 chars)."})
        self.assertEqual(state.tool_approval(approval_id)["result"], "Wrote the note (5 chars).")
        self.assertEqual(
            tools_host.HostCredentials("fake_notes", _connection()).load()["secret"],
            {"text": "hello"},
        )
        with self.assertRaisesRegex(tools_host.ToolCallError, "not pending"):
            tools_host.decide_approval(approval_id, "approve", public_hostname=None)

    def test_deny_is_terminal_and_never_executes(self) -> None:
        approval_id = self.queue_write("secret")
        decision = tools_host.decide_approval(approval_id, "deny", public_hostname=None)
        self.assertEqual(decision["approval"]["status"], "denied")
        self.assertEqual(
            tools_host.HostCredentials("fake_notes", _connection()).load()["secret"],
            {"text": ""},
        )
        with self.assertRaisesRegex(tools_host.ToolCallError, "not pending"):
            tools_host.decide_approval(approval_id, "deny", public_hostname=None)

    def test_audit_log_records_the_call_and_the_approval_decision(self) -> None:
        approval_id = self.queue_write("hello")
        tools_host.decide_approval(approval_id, "approve", public_hostname=None)
        # Newest first: the executed decision, then the queued write call.
        events = state.page_tool_events_before(None)
        self.assertEqual([(e["tool_id"], e["action_id"], e["outcome"]) for e in events], [
            ("fake_notes", "write_note", "executed"),
            ("fake_notes", "write_note", "pending_approval"),
        ])
        self.assertEqual(events[0]["detail"], approval_id)
        self.assertEqual(events[1]["detail"], approval_id)
        self.assertEqual(state.tool_event(events[0]["seq"])["arguments"], {"text": "hello"})
        self.assertEqual(state.tool_event(events[1]["seq"])["arguments"], {"text": "hello"})

    def test_tool_events_paginate_newest_first(self) -> None:
        self.prepare_fake_tool()
        for _ in range(5):
            tools_host.execute_action("fake_notes", "read_note", {}, origin_thread_id=None)
        first = state.page_tool_events_before(None, limit=2)
        self.assertEqual([e["seq"] for e in first], sorted((e["seq"] for e in first), reverse=True))
        self.assertEqual(len(first), 2)
        older = state.page_tool_events_before(first[-1]["seq"], limit=2)
        self.assertTrue(all(e["seq"] < first[-1]["seq"] for e in older))

    def test_failed_execution_spends_the_approval(self) -> None:
        approval_id = self.queue_write("fail")
        decision = tools_host.decide_approval(approval_id, "approve", public_hostname=None)
        self.assertEqual(decision["approval"]["status"], "failed")
        self.assertEqual(decision["result"]["status"], "failed")
        self.assertEqual(state.tool_approval(approval_id)["result"], "Note write failed.")
        self.assertEqual(state.page_tool_events_before(None)[0]["detail"], f"{approval_id}: Note write failed.")
        with self.assertRaisesRegex(tools_host.ToolCallError, "not pending"):
            tools_host.decide_approval(approval_id, "approve", public_hostname=None)

    def test_crashing_execution_spends_the_approval(self) -> None:
        approval_id = self.queue_write("raise")
        decision = tools_host.decide_approval(approval_id, "approve", public_hostname=None)
        self.assertEqual(decision["approval"]["status"], "failed")
        self.assertEqual(decision["result"], {"status": "failed", "error": "fake_notes.write_note failed unexpectedly; outcome unknown. Check the provider before requesting another execution.", "reconnect_required": False})
        self.assertEqual(state.tool_approval(approval_id)["status"], "failed")
        self.assertEqual(state.tool_approval(approval_id)["result"], "fake_notes.write_note failed unexpectedly; outcome unknown. Check the provider before requesting another execution.")
        self.assertEqual(state.page_tool_events_before(None)[0]["detail"], f"{approval_id}: fake_notes.write_note failed unexpectedly; outcome unknown. Check the provider before requesting another execution.")

    def test_unknown_approval_is_rejected(self) -> None:
        with self.assertRaisesRegex(tools_host.ToolCallError, "Unknown approval"):
            tools_host.decide_approval("approval_999", "approve", public_hostname=None)
        with self.assertRaisesRegex(tools_host.ToolCallError, "Unknown approval"):
            tools_host.decide_approval("not-an-id", "deny", public_hostname=None)

    def test_restart_recovery_spends_interrupted_approvals(self) -> None:
        approval_id = self.queue_write("hello")
        self.assertTrue(state.transition_tool_approval(approval_id, "pending", "approved", 1))
        tools_host.recover_interrupted_approvals()
        record = state.tool_approval(approval_id)
        self.assertEqual(record["status"], "failed")
        # A failure result is persisted so check_tool_approval reports the
        # interrupted execution rather than an empty outcome.
        self.assertIn("restarted", record["result"])

    def test_maintenance_expires_old_pending_approvals(self) -> None:
        fresh_id = self.queue_write("fresh")
        stale = state.insert_tool_approval("fake_notes", "write_note", "Old write.", {"text": "old"}, created_at=1, pending_limit=tools_host.PENDING_APPROVAL_LIMIT, origin_thread_id=None)
        tools_host.maintain_approvals()
        self.assertEqual(state.tool_approval(stale["approval_id"])["status"], "expired")
        self.assertNotEqual(state.tool_approval(stale["approval_id"])["decided_at"], 0)
        self.assertEqual(state.tool_approval(fresh_id)["status"], "pending")


class SchemaValidationTests(unittest.TestCase):
    def test_object_rules(self) -> None:
        schema = {
            "type": "object",
            "properties": {"to": {"type": "string"}, "flag": {"type": "boolean"}},
            "required": ["to"],
            "additionalProperties": False,
        }
        self.assertEqual(tools_host.validate_against_schema({"to": "a@b.c"}, schema), "")
        self.assertIn("required", tools_host.validate_against_schema({}, schema))
        self.assertIn("unsupported fields", tools_host.validate_against_schema({"to": "x", "y": 1}, schema))
        self.assertIn("must be a string", tools_host.validate_against_schema({"to": 5}, schema))
        self.assertIn("must be a boolean", tools_host.validate_against_schema({"to": "x", "flag": "yes"}, schema))
        self.assertIn("must be an object", tools_host.validate_against_schema([], schema))

    def test_array_enum_and_one_of_rules(self) -> None:
        schema = {
            "type": "object",
            "properties": {
                "kind": {"type": "string", "enum": ["a", "b"]},
                "ids": {"type": "array", "items": {"type": "string"}, "minItems": 1, "maxItems": 2},
                "blocks": {
                    "type": "array",
                    "items": {
                        "oneOf": [
                            {"type": "object", "properties": {"text": {"type": "string"}}, "required": ["text"], "additionalProperties": False},
                            {"type": "object", "properties": {"lines": {"type": "array", "items": {"type": "string"}}}, "required": ["lines"], "additionalProperties": False},
                        ]
                    },
                },
            },
            "additionalProperties": False,
        }
        self.assertEqual(
            tools_host.validate_against_schema(
                {"kind": "a", "ids": ["one"], "blocks": [{"text": "hi"}, {"lines": ["a", "b"]}]}, schema
            ),
            "",
        )
        self.assertIn("one of", tools_host.validate_against_schema({"kind": "c"}, schema))
        self.assertIn("at least 1", tools_host.validate_against_schema({"ids": []}, schema))
        self.assertIn("at most 2", tools_host.validate_against_schema({"ids": ["1", "2", "3"]}, schema))
        self.assertIn("none of the allowed shapes", tools_host.validate_against_schema({"blocks": [{"nope": 1}]}, schema))

    def test_real_manifest_schemas_validate(self) -> None:
        gmail = tools_host.BUNDLED_TOOLS["gmail"].manifest
        send = gmail.action("send_email")
        good = {"to": "a@b.c", "subject": "Hi", "blocks": [{"type": "paragraph", "text": "Hello"}]}
        self.assertEqual(tools_host.validate_against_schema(good, send.input_schema), "")
        self.assertNotEqual(tools_host.validate_against_schema({"to": "a@b.c"}, send.input_schema), "")


class SchemaDeclarationTests(unittest.TestCase):
    def test_all_bundled_tool_schemas_pass_declaration_validation(self) -> None:
        # This is the explicit pre-merge gate. Runtime registration uses the
        # same path, but CI must catch a bad package before it is deployed.
        discovered = tools_host._discover_bundled_tools()
        self.assertEqual(set(tools_host._bundled_tool_map(discovered)), set(tools_host.BUNDLED_TOOLS))

    def test_declared_subset_passes(self) -> None:
        schema = {
            "type": "object",
            "description": "example",
            "properties": {
                "to": {"type": "string", "description": "recipient"},
                "mode": {"enum": ["a", "b"]},
                "ids": {"type": "array", "items": {"type": "string"}, "minItems": 1, "maxItems": 50},
                "flag": {"type": "boolean"},
                "count": {"type": "integer", "description": "how many"},
                "score": {"type": "number"},
                "shape": {"oneOf": [{"type": "string"}, {"type": "null"}]},
            },
            "required": ["to"],
            "additionalProperties": False,
        }
        self.assertEqual(tools_host.unsupported_schema_error(schema), "")
        # A whole output_schema may be empty (approval-gated actions return a
        # message, not a JSON result), but an input schema may not validate nothing.
        self.assertEqual(tools_host.unsupported_schema_error({}, allow_empty=True), "")
        self.assertNotEqual(tools_host.unsupported_schema_error({}), "")

    def test_numeric_and_null_values_are_enforced_not_merely_declared(self) -> None:
        # A result carrying counts and absent values is why the subset has
        # these types at all, so each must actually reject the wrong value.
        schema = {
            "type": "object",
            "properties": {
                "count": {"type": "integer"},
                "score": {"type": "number"},
                "missing": {"oneOf": [{"type": "string"}, {"type": "null"}]},
            },
            "additionalProperties": False,
        }
        self.assertEqual(tools_host.unsupported_schema_error(schema), "")
        for value in ({"count": 3}, {"score": 1.5}, {"score": 2}, {"missing": None}, {"missing": "x"}):
            with self.subTest(value=value):
                self.assertEqual(tools_host.validate_against_schema(value, schema, path="result"), "")
        # True is not a count, and a float is not an integer.
        for value, expected in (
            ({"count": True}, "result.count must be an integer."),
            ({"count": 1.5}, "result.count must be an integer."),
            ({"score": "3"}, "result.score must be a number."),
            ({"score": True}, "result.score must be a number."),
            ({"missing": 3}, "result.missing matches none of the allowed shapes."),
        ):
            with self.subTest(value=value):
                self.assertEqual(tools_host.validate_against_schema(value, schema, path="result"), expected)

    def test_out_of_subset_declarations_are_rejected(self) -> None:
        # Every shape the call-time validator would silently skip must fail at
        # declaration, so declaration and enforcement cannot drift.
        cases = [
            {"type": "integer", "minimum": 0},
            {"type": "number", "exclusiveMinimum": 0},
            {"type": "null", "enum": [None]},
            {"type": "string", "minLength": 3},
            {"type": "string", "pattern": "^x"},
            {"type": "array"},
            {"type": "array", "items": {"type": "string"}, "minItems": -1},
            {"type": "array", "items": {"type": "string"}, "maxItems": True},
            {"type": "array", "items": {"type": "string"}, "minItems": 2, "maxItems": 1},
            {"type": "object", "properties": {"a": {"type": "string"}}, "required": ["b"]},
            {"type": "object", "properties": {"a": {"type": "string"}}, "required": ["a", "a"]},
            {"type": "object", "properties": {1: {"type": "string"}}},
            {"type": "object", "properties": {"a": {}}},
            {"type": "object", "properties": {"a": {"description": "typeless"}}},
            {"type": "string", "description": 1},
            {"oneOf": [{"type": "string"}], "type": "string"},
            "not-a-dict",
        ]
        for schema in cases:
            with self.subTest(schema=schema):
                self.assertNotEqual(tools_host.unsupported_schema_error(schema), "")

    def test_registration_rejects_out_of_subset_manifests(self) -> None:
        bad = ToolManifest(
            tool_id="bad_schema_tool",
            display_name="Bad Schema Tool",
            description="Test-only.",
            connection="enable_only",
            data_summary=FAKE_DATA_SUMMARY,
            actions=(
                ActionSpec(
                    id="run",
                    description="Uses a keyword the validator does not enforce.",
                    data_policy="Test data.",
                    input_schema={
                        "type": "object",
                        "properties": {"n": {"type": "integer", "minimum": 0}},
                        "additionalProperties": False,
                    },
                    output_schema=FAKE_OUTPUT_SCHEMA,
                ),
            ),
        )

        class BadSchemaTool:
            manifest = bad

        with self.assertRaisesRegex(RuntimeError, "bad_schema_tool.run.input_schema"):
            tools_host._bundled_tool_map((BadSchemaTool(),))


class ToolConfigStateTests(ToolsHostTestCase):
    def test_host_api_config_is_scoped_to_the_tool(self) -> None:
        with state.mutation() as cur:
            state.save_tool_config_value(cur, "fake_notes", "FAKE_NOTES_TOKEN", "token-1")
            # The same key name for a different tool is a separate value.
            state.save_tool_config_value(cur, "gmail", "GOOGLE_OAUTH_CLIENT_ID", "other")
        tool = tools_host.BUNDLED_TOOLS["fake_notes"]
        api = tools_host.host_api_for(
            tool, tools_host.connection_scope(tool, _connection().connection_id), origin_thread_id=None
        )
        self.assertEqual(dict(api.config), {"FAKE_NOTES_TOKEN": "token-1"})
        # Clearing a value removes the key from the tool's config view.
        with state.mutation() as cur:
            state.save_tool_config_value(cur, "fake_notes", "FAKE_NOTES_TOKEN", "")
        cleared = tools_host.host_api_for(
            tool, tools_host.connection_scope(tool, _connection().connection_id), origin_thread_id=None
        )
        self.assertEqual(dict(cleared.config), {})

    def test_config_and_credentials_are_encrypted_at_rest(self) -> None:
        with state.mutation() as cur:
            state.save_tool_config_value(cur, "fake_notes", "FAKE_NOTES_TOKEN", "super-secret-key")
        credential = {
            "account": {"id": "acct-1", "label": "notes@example.com", "scopes": ["notes"]},
            "secret": {"refresh_token": "rt-secret"},
            "metadata": {"created_at": "2026-07-09T00:00:00Z"},
        }
        state.put_tool_credential("fake_notes", credential, _connection().connection_id)
        # The secret columns must be secretbox ciphertext, never the plaintext;
        # the connected-account columns are non-secret by contract and stay
        # readable in place.
        with db.transaction() as cur:
            cur.execute("SELECT value FROM tool_config WHERE tool_id = 'fake_notes' AND key = 'FAKE_NOTES_TOKEN'")
            config_value = cur.fetchone()[0]
            cur.execute(
                "SELECT account_id, account_label, secret FROM tool_credentials WHERE tool_id = 'fake_notes'"
            )
            account_id, account_label, credential_secret = cur.fetchone()
        self.assertTrue(config_value.startswith("enc:v1:"))
        self.assertNotIn("super-secret-key", config_value)
        self.assertEqual(account_id, "acct-1")
        self.assertEqual(account_label, "notes@example.com")
        self.assertTrue(credential_secret.startswith("enc:v1:"))
        self.assertNotIn("rt-secret", credential_secret)
        # Round-trips transparently for the tool call and credential layers.
        tool = tools_host.BUNDLED_TOOLS["fake_notes"]
        api = tools_host.host_api_for(
            tool, tools_host.connection_scope(tool, _connection().connection_id), origin_thread_id=None
        )
        self.assertEqual(dict(api.config), {"FAKE_NOTES_TOKEN": "super-secret-key"})
        self.assertEqual(
            state.tool_credential("fake_notes", _connection().connection_id), credential
        )

    def test_malformed_credential_is_rejected(self) -> None:
        # A credential missing its contract fields is refused outright instead
        # of stored partially.
        with self.assertRaises(ValueError):
            state.put_tool_credential(
                "fake_notes",
                {"secret": {"refresh_token": "rt-secret"}},
                _connection().connection_id,
            )
        self.assertIsNone(state.tool_credential("fake_notes", _connection().connection_id))


if __name__ == "__main__":
    unittest.main()
