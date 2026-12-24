"""Static regression checks for the isolated candidate inventory."""
import importlib.util
from pathlib import Path
import unittest
from unittest.mock import patch

spec = importlib.util.spec_from_file_location("role_catalog", Path(__file__).with_name("role_catalog.py"))
catalog = importlib.util.module_from_spec(spec)
spec.loader.exec_module(catalog)


class RoleCatalogTests(unittest.TestCase):
    def test_no_new_business_actions_except_reviewed_reads(self):
        roles = catalog.candidate_roles()
        self.assertEqual(set(roles), set(catalog.ROLES))
        original = catalog.old_entries()
        backend = catalog.backend_roles()
        registered = catalog.mcp_tools()
        for entry, candidate in roles.items():
            with self.subTest(entry=entry):
                role = candidate["role"]
                self.assertEqual(role, catalog.ROLES[entry])
                self.assertEqual(candidate["persona"], original[entry]["persona"])
                old_tools = set(original[entry]["toolFilter"]["allow"])
                tools = set(candidate["tools"])
                additions = {"mcp__byq__" + name for name in catalog.READ_ADDITIONS.get(role, ())}
                self.assertEqual(tools - old_tools, additions - old_tools)
                self.assertEqual(len(tools), len(candidate["tools"]))
                for tool in tools:
                    if tool in catalog.LOCAL:
                        self.assertIn(tool, old_tools)
                        continue
                    self.assertTrue(tool.startswith("mcp__byq__"))
                    name = tool.removeprefix("mcp__byq__")
                    self.assertIn(name, registered)
                    self.assertIn(name, backend[role]["allowed"])
                self.assertEqual(set(candidate["approval_required"]), backend[role]["approval"])
                exposed = {tool.removeprefix("mcp__byq__") for tool in tools if tool.startswith("mcp__byq__")}
                self.assertEqual(set(candidate["withheld_backend"]), backend[role]["allowed"] - exposed)
                self.assertEqual(set(candidate["approval_exposed"]), backend[role]["approval"] & exposed)

    def test_task_boundaries(self):
        roles = catalog.candidate_roles()
        for role, tool in (("delegate-factor-research", "byq_factor_job_cancel"),
                           ("delegate-backtest-analysis", "byq_optimization_submit"),
                           ("delegate-backtest-analysis", "byq_backtest_task_cancel"),
                           ("delegate-ml-research", "byq_ml_strategy_approve"),
                           ("delegate-ml-research", "byq_ml_training_create")):
            with self.subTest(role=role, tool=tool), self.assertRaises(ValueError):
                catalog.task_tools(roles, role, ["mcp__byq__" + tool])
        entry = "research-judgment-turn"
        read = ["mcp__byq__byq_backtest_task_get"]
        for stage in (None, "unknown", "strategy_draft", "final_selection"):
            with self.subTest(stage=stage), self.assertRaises(ValueError):
                catalog.task_tools(roles, entry, read, stage=stage)
        self.assertEqual(catalog.task_tools(roles, entry, read, stage="backtest_analysis"), read)

    def test_absent_or_approval_gated_read_blocks_generation(self):
        registered = catalog.mcp_tools()
        with patch.object(catalog, "mcp_tools", return_value=registered - {"byq_factor_job_get"}):
            with self.assertRaisesRegex(ValueError, "Unverified read"):
                catalog.candidate_roles()
        policies = catalog.backend_roles()
        policies["backtest_analyst"]["approval"].add("byq_optimization_get")
        with patch.object(catalog, "backend_roles", return_value=policies):
            with self.assertRaisesRegex(ValueError, "Unverified read"):
                catalog.candidate_roles()

    def test_missing_reads_and_legacy_exceptions_are_explicit(self):
        roles = catalog.candidate_roles()
        self.assertIn("mcp__byq__byq_factor_job_get", roles["delegate-factor-research"]["tools"])
        self.assertIn("mcp__byq__byq_optimization_get", roles["delegate-backtest-analysis"]["tools"])
        for entry in ("delegate-factor-research", "delegate-backtest-analysis"):
            self.assertIn("mcp__byq__byq_experiment_compare", roles[entry]["tools"])
        ml = roles["delegate-ml-research"]
        self.assertEqual(set(ml["excluded_legacy"]), {
            "mcp__byq__byq_agent_approval_get", "mcp__byq__byq_agent_approval_request",
            "mcp__byq__byq_ml_studies", "mcp__byq__byq_ml_study_get",
        })
        self.assertIn("byq_ml_strategy_approve", ml["approval_required"])
        self.assertIn("byq_backtest_task_cancel", roles["delegate-backtest-analysis"]["approval_required"])
        market = roles["delegate-market-research"]
        self.assertIn("mcp__byq__byq_workflow_card_propose", market["legacy_local_exceptions"])

    def test_judgment_is_read_only_and_needs_stage_narrowing(self):
        judgment = catalog.candidate_roles()["research-judgment-turn"]
        self.assertEqual(judgment["role"], "research_judgment_readonly")
        self.assertEqual(judgment["legacy_depth"], 0)
        self.assertFalse(judgment["legacy_background"])
        self.assertFalse(judgment["approval_required"])
        self.assertTrue(all(tool.startswith("mcp__byq__") for tool in judgment["tools"]))
        self.assertEqual(set(judgment["tools"]), set(
            catalog.old_entries()["research-judgment-turn"]["toolFilter"]["allow"]))


if __name__ == "__main__":
    unittest.main()
