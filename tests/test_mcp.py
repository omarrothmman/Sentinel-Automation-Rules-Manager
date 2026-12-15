import importlib.util
import sys
import tempfile
import unittest
from pathlib import Path

from sentinel_automation.gui import GuiConfig, GuiService
from sentinel_automation.mcp_server import SentinelMcp, create_server
from sentinel_automation.util import atomic_write_json

from .helpers import FakeArmClient, resource, workspace
from .test_watchlists import WatchlistClient

MCP_AVAILABLE = importlib.util.find_spec("mcp") is not None


@unittest.skipUnless(MCP_AVAILABLE, 'Install the "mcp" extra to run MCP tests')
class McpTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        (self.root / "rules").mkdir()
        self.target = workspace()
        atomic_write_json(self.root / "inventory.json", {"workspaces": [self.target.to_dict()]})
        self.client = WatchlistClient()
        self.client.seed(self.target)
        self.service = GuiService(
            GuiConfig(
                self.root / "inventory.json",
                self.root / "state",
                self.root / "rules",
                "cli",
                self.client.api_version,
            ),
            self.client,
        )
        self.adapter = SentinelMcp(self.service)

    async def test_protocol_plan_apply_rollback_and_discovery(self):
        from mcp import ClientSession, StdioServerParameters
        from mcp.client.stdio import stdio_client

        params = StdioServerParameters(
            command=sys.executable,
            args=["-m", "tests.mcp_fixture", str(self.root)],
            cwd=str(Path(__file__).resolve().parents[1]),
        )
        async with stdio_client(params) as (read, write), ClientSession(read, write) as session:
            initialized = await session.initialize()
            self.assertEqual(initialized.serverInfo.name, "sentinel-manager")
            listed = await session.list_tools()
            tools = {tool.name: tool for tool in listed.tools}
            self.assertEqual(len(tools), 18)
            self.assertTrue(tools["get_watchlist"].annotations.readOnlyHint)
            self.assertTrue(tools["apply_changes"].annotations.destructiveHint)
            self.assertIn("confirmation", tools["apply_changes"].inputSchema["required"])
            status = await session.call_tool("sentinel_status", {})
            self.assertFalse(status.isError)
            self.assertEqual(status.structuredContent["transport"], "stdio")
            plan = await session.call_tool(
                "plan_watchlist_change",
                {
                    "targets": self.target.key,
                    "alias": "AllowedIPs",
                    "action": "update",
                    "key_column": "IP",
                    "key_value": "10.0.0.1",
                    "values": {"Note": "MCP edit"},
                },
            )
            self.assertFalse(plan.isError, plan.content)
            self.assertIn("Before:", plan.content[0].text)
            details = plan.structuredContent
            self.assertTrue(details["approval_required"])
            self.assertEqual(details["next_step"], "review_plan")
            self.assertEqual(details["deployment_review"]["workspaces"], [self.target.key])
            unreviewed = await session.call_tool(
                "apply_changes",
                {"plan_file": details["plan_file"], "confirmation": 'deploy "AllowedIPs"'},
            )
            self.assertTrue(unreviewed.isError)
            reviewed = await session.call_tool("review_plan", {"plan_file": details["plan_file"]})
            self.assertFalse(reviewed.isError)
            self.assertEqual(
                reviewed.structuredContent["next_step"], "await_user_typed_confirmation"
            )
            self.assertEqual(
                reviewed.structuredContent["confirmation_phrase"], 'deploy "AllowedIPs"'
            )
            self.assertIn("DEPLOYMENT REVIEW", reviewed.content[0].text)
            self.assertIn("CHANGE SUMMARY", reviewed.content[0].text)
            self.assertIn("BEFORE / AFTER", reviewed.content[0].text)
            self.assertIn('type exactly: deploy "AllowedIPs"', reviewed.content[0].text)
            rejected = await session.call_tool(
                "apply_changes", {"plan_file": details["plan_file"], "confirmation": "yes"}
            )
            self.assertTrue(rejected.isError)
            self.assertIn('deploy "AllowedIPs"', rejected.content[0].text)
            current = await session.call_tool(
                "get_watchlist", {"workspace": self.target.key, "alias": "AllowedIPs"}
            )
            self.assertEqual(current.structuredContent["items"][0]["values"]["Note"], "old")
            applied = await session.call_tool(
                "apply_changes",
                {
                    "plan_file": details["plan_file"],
                    "confirmation": "Deploy “AllowedIPs”",
                },
            )
            self.assertFalse(applied.isError, applied.content)
            run_id = applied.structuredContent["run_id"]
            self.assertTrue((self.root / "state" / "backups" / run_id / "manifest.json").is_file())
            unreviewed_rollback = await session.call_tool(
                "rollback_changes", {"run_id": run_id, "confirmation": 'rollback "AllowedIPs"'}
            )
            self.assertTrue(unreviewed_rollback.isError)
            run = await session.call_tool("review_run", {"run_id": run_id})
            self.assertFalse(run.isError, run.content)
            self.assertEqual(run.structuredContent["confirmation_phrase"], 'rollback "AllowedIPs"')
            self.assertIn("FINAL APPROVAL", run.content[0].text)
            for bad in (f"ROLLBACK {run_id}", "yes", 'deploy "AllowedIPs"'):
                refused = await session.call_tool(
                    "rollback_changes", {"run_id": run_id, "confirmation": bad}
                )
                self.assertTrue(refused.isError, bad)
            restored = await session.call_tool(
                "rollback_changes", {"run_id": run_id, "confirmation": "Rollback AllowedIPs"}
            )
            self.assertFalse(restored.isError, restored.content)
            current = await session.call_tool(
                "get_watchlist", {"workspace": self.target.key, "alias": "AllowedIPs"}
            )
            self.assertEqual(current.structuredContent["items"][0]["values"]["Note"], "old")
            invalid = await session.call_tool("review_plan", {"plan_file": "../inventory.json"})
            self.assertTrue(invalid.isError)
            self.assertIn("error_info", invalid.structuredContent)
            malformed = await session.call_tool("plan_watchlist_change", {"action": "update"})
            self.assertTrue(malformed.isError)

    async def test_read_only_omits_writes_and_local_guard_rejects(self):
        server = create_server(self.service, read_only=True)
        names = {tool.name for tool in await server.list_tools()}
        self.assertNotIn("apply_changes", names)
        self.assertNotIn("rollback_changes", names)
        self.assertIn("plan_rule_change", names)
        readonly = SentinelMcp(self.service, read_only=True)
        self.assertTrue(readonly.call(lambda: readonly.apply("test.json", 'deploy "x"')).isError)

    async def test_disconnected_apply_keeps_confirmation_pending(self):
        planned = self.adapter.planned(
            self.service.watchlists(
                {
                    "request": "plan",
                    "targets": self.target.key,
                    "alias": "AllowedIPs",
                    "action": "update",
                    "key_column": "IP",
                    "key_value": "10.0.0.1",
                    "values": {"Note": "after sign-in"},
                }
            )
        )
        self.adapter.review(planned["plan_file"])
        client, self.service.client = self.service.client, None
        failed = self.adapter.call(
            lambda: self.adapter.apply(planned["plan_file"], 'deploy "AllowedIPs"')
        )
        self.assertTrue(failed.isError)
        self.assertIn("Connect to Azure first", failed.content[0].text)
        self.service.client = client
        applied = self.adapter.apply(planned["plan_file"], 'deploy "AllowedIPs"')
        self.assertTrue(applied["report"]["successful"])

    async def test_rollback_review_is_specific_and_keeps_pending_when_disconnected(self):
        def apply(note):
            planned = self.adapter.planned(
                self.service.watchlists(
                    {
                        "request": "plan",
                        "targets": self.target.key,
                        "alias": "AllowedIPs",
                        "action": "update",
                        "key_column": "IP",
                        "key_value": "10.0.0.1",
                        "values": {"Note": note},
                    }
                )
            )
            self.adapter.review(planned["plan_file"])
            return self.adapter.apply(planned["plan_file"], 'deploy "AllowedIPs"')["run_id"]

        first = apply("first")
        self.adapter.review_run(first)
        second = apply("second")
        self.adapter.review_run(second)
        # Only the most recently reviewed run can be rolled back.
        stale = self.adapter.call(lambda: self.adapter.rollback(first, 'rollback "AllowedIPs"'))
        self.assertTrue(stale.isError)
        client, self.service.client = self.service.client, None
        offline = self.adapter.call(lambda: self.adapter.rollback(second, 'rollback "AllowedIPs"'))
        self.assertTrue(offline.isError)
        self.assertIn("Connect to Azure first", offline.content[0].text)
        self.service.client = client
        report = self.adapter.rollback(second, 'rollback "AllowedIPs"')
        self.assertTrue(report["report"]["successful"], report)

    def test_no_change_review_has_no_approval_prompt(self):
        from sentinel_automation.mcp_server import result_text

        text = result_text(
            {
                "plan": {"operation": "set-enabled", "targets": []},
                "plan_file": "p.json",
                "deployment_review": {"workspaces": [], "counts": {}},
                "approval_required": False,
                "approval_question": "No changes to deploy.",
                "next_step": "done",
            }
        )
        self.assertIn("No changes to deploy.", text)
        self.assertNotIn("FINAL APPROVAL", text)

    async def test_review_is_specific_to_plan_and_current_session(self):
        def plan(note):
            return self.adapter.planned(
                self.service.watchlists(
                    {
                        "request": "plan",
                        "targets": self.target.key,
                        "alias": "AllowedIPs",
                        "action": "update",
                        "key_column": "IP",
                        "key_value": "10.0.0.1",
                        "values": {"Note": note},
                    }
                )
            )

        first = plan("first")
        self.adapter.review(first["plan_file"])
        second = plan("second")
        denied = self.adapter.call(
            lambda: self.adapter.apply(second["plan_file"], second["confirmation_phrase"])
        )
        self.assertTrue(denied.isError)
        restarted = SentinelMcp(self.service)
        denied = restarted.call(
            lambda: restarted.apply(first["plan_file"], first["confirmation_phrase"])
        )
        self.assertTrue(denied.isError)
        self.assertEqual(
            self.client.list_watchlist_items(self.target, "AllowedIPs")[0]["properties"][
                "itemsKeyValue"
            ]["Note"],
            "old",
        )

    async def test_tool_schemas_and_rule_flow(self):
        rule_id = "00000000-0000-0000-0000-000000000001"
        self.service.client = FakeArmClient({(self.target.key, rule_id): resource(rule_id)})
        server = create_server(self.service)

        # Invoke registered functions directly here; the subprocess test covers MCP serialization.
        def invoke(name, **kwargs):
            return server._tool_manager.get_tool(name).fn(**kwargs)

        planned = invoke(
            "plan_rule_change",
            targets=self.target.key,
            operation="set-enabled",
            rule_id=rule_id,
            enabled=False,
        )
        self.assertFalse(planned.isError, planned.content)
        details = planned.structuredContent
        reviewed = invoke("review_plan", plan_file=details["plan_file"])
        self.assertFalse(reviewed.isError, reviewed.content)
        self.assertTrue(
            self.service.client.get_rule(self.target, rule_id)["properties"]["triggeringLogic"][
                "isEnabled"
            ]
        )
        applied = invoke(
            "apply_changes",
            plan_file=details["plan_file"],
            confirmation=reviewed.structuredContent["confirmation_phrase"],
        )
        self.assertFalse(applied.isError, applied.content)
        replay = invoke(
            "apply_changes",
            plan_file=details["plan_file"],
            confirmation=reviewed.structuredContent["confirmation_phrase"],
        )
        self.assertTrue(replay.isError)
        self.assertFalse(
            self.service.client.get_rule(self.target, rule_id)["properties"]["triggeringLogic"][
                "isEnabled"
            ]
        )
        run_id = applied.structuredContent["run_id"]
        run = invoke("review_run", run_id=run_id).structuredContent
        phrase, force_phrase = run["confirmation_phrase"], run["force_confirmation_phrase"]
        self.assertTrue(phrase.startswith('rollback "'))
        self.assertTrue(force_phrase.startswith('force rollback "'))
        # force needs the force phrase, and the normal phrase cannot be used with force
        denied = invoke("rollback_changes", run_id=run_id, confirmation=phrase, force=True)
        self.assertTrue(denied.isError)
        denied = invoke("rollback_changes", run_id=run_id, confirmation=force_phrase)
        self.assertTrue(denied.isError)
        restored = invoke("rollback_changes", run_id=run_id, confirmation=phrase)
        self.assertFalse(restored.isError, restored.content)
        replay = invoke("rollback_changes", run_id=run_id, confirmation=phrase)
        self.assertTrue(replay.isError)

    def test_confirmation_phrase_matching(self):
        from sentinel_automation.mcp_server import confirmation_matches, confirmation_phrase

        one = ["Close benign"]
        self.assertEqual(confirmation_phrase(one), 'deploy "Close benign"')
        for ok in ('deploy "Close benign"', "DEPLOY  “close benign”", "deploy Close benign"):
            self.assertTrue(confirmation_matches(ok, one), ok)
        for bad in ("yes", "deploy", 'deploy "Other"', 'apply "Close benign"', "", None):
            self.assertFalse(confirmation_matches(bad, one), bad)
        two = ["A", "B"]
        self.assertTrue(confirmation_matches('deploy "B", "A"', two))
        self.assertFalse(confirmation_matches('deploy "A"', two))
        self.assertFalse(confirmation_matches('deploy "A", "B", "C"', two))
        self.assertFalse(confirmation_matches('deploy "A"', []))
        self.assertTrue(confirmation_matches('Rollback "A"', ["A"], "rollback"))
        self.assertTrue(confirmation_matches('force rollback "A"', ["A"], "force rollback"))
        self.assertFalse(confirmation_matches('force rollback "A"', ["A"], "rollback"))
        self.assertFalse(confirmation_matches('rollback "A"', ["A"], "force rollback"))
        self.assertFalse(confirmation_matches('deploy "A"', ["A"], "rollback"))

    async def test_offline_startup_from_unrelated_working_directory(self):
        from mcp import ClientSession, StdioServerParameters
        from mcp.client.stdio import stdio_client

        # The installed entry point must not depend on the desktop client's working directory.
        params = StdioServerParameters(
            command=sys.executable,
            args=[
                "-m",
                "sentinel_automation.mcp_server",
                "--root",
                str(self.root),
                "--inventory",
                "inventory.json",
                "--read-only",
            ],
            cwd=str(self.root),
        )
        import anyio

        with anyio.fail_after(20):
            async with stdio_client(params) as (read, write), ClientSession(read, write) as session:
                await session.initialize()
                result = await session.call_tool("sentinel_status", {})
                self.assertFalse(result.structuredContent["connected"])
                self.assertTrue(result.structuredContent["read_only"])
                inventory = await session.call_tool("list_workspaces", {})
                self.assertFalse(inventory.isError)
                self.assertEqual(
                    inventory.structuredContent["workspaces"][0]["key"], self.target.key
                )
