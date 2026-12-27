import ast
import datetime as dt
import importlib.util
import json
import re
from pathlib import Path
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[2]
SPEC = importlib.util.spec_from_file_location("market_guard", ROOT / "scripts/ci/check-market-data.py")
guard = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(guard)


class MarketDataGovernanceTests(unittest.TestCase):
    def test_flags_production_literals_and_prompt_instructions(self):
        samples = [
            ("services/backend/app/store.py", 'FUND = "999998.OF"', "symbol"),
            ("apps/frontend/src/research.ts", r"const ok = /^(123456|789000)\.SH$/", "symbol"),
            ("services/backend/app/store.py", 'ts_code = "123456"', "code"),
            ("services/backend/app/store.py", '_OFFICIAL_NAV_CNY = 29_000.00', "observation"),
            ("services/mcp/src/server.ts", 'z.literal("2030-03-29")', "date"),
            ("plugins/dsh-byq/profiles/new.yml", "按 2030Q1 GDP 假设", "period"),
            ("plugins/dsh-byq/skills/research/SKILL.md", "最低 3000 积分", "entitlement"),
            ("plugins/dsh-byq/runtime/policy.mjs", "terms = [['fund_nav', 119, 5000]]", "entitlement"),
            ("workers/data/import.py", 'values = {"unit_nav": 1.234}', "observation"),
            ("packages/contracts/result.ts", "const data = { div_cash: 0.143 }", "observation"),
            ("services/backend/app/main.py", "from tests.fixtures.example import bars", "fixture"),
            ("apps/frontend/src/a.ts", "import x from '../fixtures/data.json'", "fixture"),
            ("services/gateway/app/server.py", 'data = open("tests/prices.json")', "fixture"),
            ("apps/frontend/src/data.ts", "const mockPrices = []", "fixture"),
        ]
        for path, content, rule in samples:
            with self.subTest(path=path):
                self.assertTrue(guard.production(Path(path)))
                self.assertIn(rule, guard.rules_for(content))

    def test_tests_are_excluded_but_fixture_files_in_app_are_flagged(self):
        for path in ("services/backend/tests/test_fund.py", "services/mcp/tests/index.ts",
                     "plugins/dsh-byq/runtime/policy.test.mjs", "apps/frontend/src/Nav.spec.ts"):
            self.assertFalse(guard.production(Path(path)))
        self.assertTrue(guard.production(Path("apps/frontend/src/fixtures/nav.json")))
        self.assertFalse(guard.rules_for('value = "20250101983"'))
        self.assertFalse(guard.rules_for('threshold = 0.05'))

    def test_review_is_scoped_to_path_and_matching_lines_with_expiry(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            path = Path("services/backend/app/store.py")
            (root / path).parent.mkdir(parents=True)
            original = 'CHECK = "000001.SZ"\n'
            (root / path).write_text(original)
            digest, _ = guard.inspect(root / path, path)
            record = {"owner": "Data", "basis": "connection check", "review_by": "2030-01-01",
                      "files": {str(path): digest}}
            today = dt.date(2028, 1, 1)
            self.assertFalse(guard.check(root, [path], [record], today))
            self.assertTrue(guard.check(root, [path], [record], dt.date(2030, 1, 2)))
            self.assertTrue(guard.check(root, [path], [{**record, "owner": ""}], today))
            self.assertTrue(guard.check(root, [path], [], today))
            self.assertTrue(guard.check(root, [path], [record, record], today))
            self.assertTrue(guard.check(root, [], [record], today))
            for text in (original * 2, original.replace("CHECK", "ANSWER"), original.replace("001", "002")):
                (root / path).write_text(text)
                self.assertTrue(guard.check(root, [path], [record], today))
            (root / path).write_text("# inserted new comment\n" + original)
            self.assertFalse(guard.check(root, [path], [record], today))

    def test_evidence_and_app_fixtures_are_bound_even_without_matched_numbers(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            for path in (Path("apps/frontend/src/fixtures/demo.json"),
                         Path("services/backend/app/evidence/fund.json")):
                (root / path).parent.mkdir(parents=True)
                (root / path).write_text('{"source":"original"}')
                digest, lines = guard.inspect(root / path, path)
                self.assertIn("file", lines)
                (root / path).write_text('{"source":"altered"}')
                self.assertNotEqual(digest, guard.inspect(root / path, path)[0])

    def test_qualified_scope_copy_must_be_byte_identical_and_present(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            self.assertTrue(guard.scope_errors(root))
            for path in guard.SCOPES:
                (root / path).parent.mkdir(parents=True)
                (root / path).write_text('{"version": "v1"}')
            self.assertFalse(guard.scope_errors(root))
            (root / guard.SCOPES[-1]).write_text('{"version": "v2"}')
            self.assertTrue(guard.scope_errors(root))

    def test_index_snapshot_and_pool_share_the_backend_catalogue(self):
        source = (ROOT / "services/backend/app/index_catalog.py").read_text()
        catalogue = next(ast.literal_eval(node.value) for node in ast.parse(source).body
                         if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name)
                         and node.target.id == "SUPPORTED_INDEXES")
        expected = [item["index_symbol"] for item in catalogue]
        preparation = (ROOT / "services/mcp/src/research-preparation.ts").read_text()
        symbols = re.search(r"export const indexSnapshotSymbol = z\.enum\((\[.*?\])\)", preparation)
        self.assertIsNotNone(symbols)
        self.assertEqual(json.loads(symbols.group(1)), expected)
        self.assertIn('scope_kind: z.literal("index_snapshot"), index_symbol: indexSnapshotSymbol', preparation)
        server = (ROOT / "services/mcp/src/server.ts").read_text()
        self.assertIn("index_symbol: indexSnapshotSymbol", server)
        self.assertNotIn("000001.SZ", server)

    def test_index_discovery_prompt_lists_no_fixed_instrument_examples(self):
        skill = (ROOT / "plugins/dsh-byq/skills/byq-role-contracts/SKILL.md").read_text()
        self.assertIn("byq_market_data_capabilities", skill)
        self.assertNotRegex(skill, guard.MATCHERS["symbol"])

    def test_gate_runs_before_the_matrix_and_release_build(self):
        for workflow, boundary in (("ci-selfhosted.yml", "- id: plan"),
                                   ("release-images.yml", "- name: Set up Node toolchain")):
            body = (ROOT / ".github/workflows" / workflow).read_text().split(boundary)[0]
            self.assertIn("python3 scripts/ci/check-market-data.py", body)
            self.assertIn("python3 -m unittest tests.architecture.test_market_data_governance", body)
