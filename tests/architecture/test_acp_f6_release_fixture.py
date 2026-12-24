"""Offline boundary checks for the captured ACP F6 release fixture."""
from __future__ import annotations

import ast
import hashlib
import importlib.util
from http.client import IncompleteRead
import io
import json
import os
import re
import subprocess
import tempfile
from pathlib import Path
import sys
import unittest
from unittest.mock import call, patch


ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from scripts.dsh.authoritative_version import load_authoritative_version  # noqa: E402
from scripts.release.images import SERVICES  # noqa: E402


def _load_fixture():
    path = ROOT / "scripts/evidence/acp-f6-release-fixture.py"
    spec = importlib.util.spec_from_file_location("acp_f6_release_fixture", path)
    if spec is None or spec.loader is None:
        raise RuntimeError("cannot load ACP F6 release fixture")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _load_runtime_entrypoint():
    path = ROOT / "scripts/evidence/acp-f6-runtime-entrypoint.py"
    spec = importlib.util.spec_from_file_location("acp_f6_runtime_entrypoint", path)
    if spec is None or spec.loader is None:
        raise RuntimeError("cannot load ACP F6 runtime entrypoint")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class AcpF6ReleaseFixtureTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.fixture = _load_fixture()
        cls.selection = load_authoritative_version(ROOT)

    def test_nested_driver_environment_uses_authoritative_acp_selectors(self) -> None:
        inherited = {
            "BYQ_DSH_BUILD_RELEASE_ID": "dsh-0.1.5rc1",
            "BYQ_DSH_BUILD_UNRECOGNIZED": "ambient-value",
            "BYQ_DSH_BUILD_COMPATIBILITY_FAMILY": "dsh-0.1.5rc1",
            "BYQ_DSH_COMPATIBILITY_RELEASE": "dsh-0.1.5rc1",
            "BYQ_RUNTIME_AUTHORITY_TOKEN": "opaque-test-token",
            "OPENCODE_API_KEY": "f6-synthetic-only",
        }
        gateway = "http://127.0.0.1:49152"
        evidence = ROOT / ".ci-artifacts" / "offline-fixture-test" / "f6.json"
        resolved = self.fixture._f6_driver_environment(
            self.selection, inherited, gateway, evidence)

        self.assertEqual(resolved["BYQ_DSH_BUILD_RELEASE_ID"], self.selection["release_id"])
        self.assertEqual(resolved["BYQ_DSH_BUILD_SOURCE_COMMIT"], self.selection["source_commit"])
        self.assertEqual(resolved["BYQ_DSH_BUILD_PNPM_LOCK_SHA256"],
                         self.selection["pnpm_lock_sha256"])
        self.assertEqual(resolved["BYQ_DSH_BUILD_COMPATIBILITY_FAMILY"],
                         self.selection["compatibility_family"])
        self.assertEqual(resolved["BYQ_DSH_BUILD_SESSION_ROOT"],
                         f"/var/lib/byq/dsh-sessions/{self.selection['compatibility_family']}")
        for role, profile in (("ADAPTER", "product"),
                              ("ORDINARY_RUNNER", "product"),
                              ("JUDGMENT_RUNNER", "judgment")):
            self.assertEqual(resolved[f"BYQ_DSH_BUILD_{role}_PROFILE_PATH"],
                             self.selection["profiles"][profile]["path"])
        self.assertNotIn("BYQ_DSH_BUILD_UNRECOGNIZED", resolved)
        self.assertEqual(resolved["BYQ_RUNTIME_AUTHORITY_TOKEN"], "opaque-test-token")
        self.assertEqual(resolved["OPENCODE_API_KEY"], "f6-synthetic-only")
        self.assertEqual(resolved["BYQ_GOLDEN_ORIGIN"], gateway)
        self.assertEqual(resolved["BYQ_F6_EVIDENCE_PATH"], str(evidence))

    def test_synthetic_adapter_override_replaces_dispatcher_and_clears_command(self) -> None:
        project = "byq-ci-stack-offline-unified"
        override = self.fixture._fixture_override(project)
        adapter = override["services"]["runtime-adapter"]
        self.assertEqual(adapter["entrypoint"], [
            "/opt/byq-venv/bin/python3", "/app/acp-f6-runtime-entrypoint.py",
        ])
        self.assertEqual(adapter["command"], [])
        self.assertEqual(adapter["environment"]["BYQ_F6_CI_PROJECT"], project)

    def test_synthetic_entrypoint_allows_per_role_and_unified_adapter_identity(self) -> None:
        entrypoint = _load_runtime_entrypoint()
        identity = {"COMPOSE_PROJECT_NAME": "byq-ci-stack-offline"}
        entrypoint._validate_startup_identity(identity, 10002, 10002)
        entrypoint._validate_startup_identity(
            {**identity, "BYQ_ACP_ROLE": "adapter"}, 10002, 10002)
        for environment, uid, gid in (
            (identity, 0, 0),
            (identity, 10002, 10001),
            ({**identity, "BYQ_ACP_ROLE": "product"}, 10002, 10002),
            ({**identity, "BYQ_ACP_ROLE": "judgment"}, 10002, 10002),
            ({**identity, "BYQ_ACP_ROLE": "unknown"}, 10002, 10002),
        ):
            with self.subTest(environment=environment, uid=uid, gid=gid):
                with self.assertRaises(SystemExit):
                    entrypoint._validate_startup_identity(environment, uid, gid)

    def test_synthetic_entrypoint_rejects_root_before_fixture_import(self) -> None:
        entrypoint = _load_runtime_entrypoint()
        cases = (({}, 0, 0), ({"BYQ_ACP_ROLE": "product"}, 10002, 10002),
                 ({"BYQ_ACP_ROLE": "judgment"}, 10002, 10002))
        for environment, uid, gid in cases:
            with self.subTest(environment=environment, uid=uid, gid=gid), \
                    patch.dict(os.environ, environment, clear=True), \
                    patch.object(entrypoint.os, "geteuid", return_value=uid), \
                    patch.object(entrypoint.os, "getegid", return_value=gid), \
                    patch.object(entrypoint.importlib.util,
                                 "spec_from_file_location") as load_fixture:
                with self.assertRaises(SystemExit):
                    entrypoint.main()
                load_fixture.assert_not_called()

    def test_synthetic_entrypoint_scope_is_independent_of_retired_f6_switch(self) -> None:
        entrypoint = _load_runtime_entrypoint()
        project = "byq-ci-stack-offline-default-f6"
        environment = {
            "COMPOSE_PROJECT_NAME": project, "BYQ_F6_CI_PROJECT": project,
            "BYQ_ACP_ROLE": "adapter", "BYQ_ACP_F6_RELEASE_FIXTURE": "1",
            "BYQ_F6_SYNTHETIC_RUNTIME": "1",
            "BYQ_DSH_COMPATIBILITY_RELEASE": "dsh-v0.3.0-rc.4-acp",
            "BYQ_DSH_PROVIDER": "opencode-go-chat", "BYQ_DSH_MODEL": "deepseek-v4.1-flash",
        }
        for retired in (None, "0", "1"):
            values = dict(environment)
            if retired is not None:
                values["BYQ_F6_EXECUTOR_ENABLED"] = retired
            with self.subTest(retired=retired), patch.dict(os.environ, values, clear=True), \
                    patch.object(entrypoint.os, "geteuid", return_value=10002), \
                    patch.object(entrypoint.os, "getegid", return_value=10002), \
                    patch.object(entrypoint.importlib.util, "spec_from_file_location",
                                 side_effect=RuntimeError("fixture import reached")) as load_fixture:
                with self.assertRaisesRegex(RuntimeError, "fixture import reached"):
                    entrypoint.main()
                load_fixture.assert_called_once()
        for key in ("BYQ_F6_CI_PROJECT", "BYQ_ACP_F6_RELEASE_FIXTURE",
                    "BYQ_F6_SYNTHETIC_RUNTIME", "BYQ_DSH_COMPATIBILITY_RELEASE",
                    "BYQ_DSH_PROVIDER", "BYQ_DSH_MODEL"):
            with self.subTest(invalid=key), patch.dict(os.environ, {**environment, key: "invalid"}, clear=True), \
                    patch.object(entrypoint.os, "geteuid", return_value=10002), \
                    patch.object(entrypoint.os, "getegid", return_value=10002), \
                    patch.object(entrypoint.importlib.util, "spec_from_file_location") as load_fixture:
                with self.assertRaises(SystemExit):
                    entrypoint.main()
                load_fixture.assert_not_called()

    def test_product_slot_uses_created_personal_workspace_before_adapter_restart(self) -> None:
        project = "byq-ci-stack-offline-workspace"
        scope = "offline-workspace"
        workspace = "workspace_" + "a" * 32
        environment = {
            "COMPOSE_PROJECT_NAME": project,
            "BYQ_CI_SCOPE": scope,
            "BYQ_ACP_PRODUCT_WORKSPACE_ID": "workspace_" + "b" * 32,
            "BYQ_ACP_PRODUCT_SESSIONS_VOLUME_NAME": project + "-acp-product-sessions",
            "BYQ_ACP_APPROVAL_RECEIPTS_VOLUME_NAME": project + "-acp-approval-receipts",
            "BYQ_ACP_PRODUCT_STATE_VOLUME_NAME": project + "-acp-product-state",
            "BYQ_ACP_PRODUCT_CONTROL_VOLUME_NAME": project + "-acp-product-control",
        }
        events = []

        volume_keys = (
            "BYQ_ACP_PRODUCT_SESSIONS_VOLUME_NAME",
            "BYQ_ACP_APPROVAL_RECEIPTS_VOLUME_NAME",
            "BYQ_ACP_PRODUCT_STATE_VOLUME_NAME",
            "BYQ_ACP_PRODUCT_CONTROL_VOLUME_NAME",
        )

        def fake_compose(_files, env, _project, *args, **_kwargs):
            events.append((args, {
                "workspace": env.get("BYQ_ACP_PRODUCT_WORKSPACE_ID"),
                "volumes": tuple(env.get(key) for key in volume_keys),
            }))
            if args[0] == "exec" and "/tmp/f6-chain-fixture.py" in args:
                return json.dumps({"owner": "f6-chain-user", "workspace_id": workspace})
            return ""

        with tempfile.TemporaryDirectory() as temporary, \
             patch.dict(os.environ, environment, clear=True), \
             patch.object(self.fixture, "ROOT", Path(temporary)), \
             patch.object(self.fixture, "_compose_files", return_value=[Path("/tmp/base.yml"), Path("/tmp/acp.yml")]), \
             patch.object(self.fixture, "_captured_batch", return_value=({}, {}, {})), \
             patch.object(self.fixture, "_authoritative_compose_environment", side_effect=lambda _selection, env: dict(env)), \
             patch.object(self.fixture, "_fixture_override", return_value={"services": {}}), \
             patch.object(self.fixture, "_compose", side_effect=fake_compose), \
             patch.object(self.fixture, "_verify_captured_running_services",
                          side_effect=self.fixture.FixtureFailure("stop_after_wiring")):
            with self.assertRaises(self.fixture.FixtureFailure) as raised:
                self.fixture.run()
        self.assertEqual(raised.exception.category, "stop_after_wiring")
        self.assertEqual([event[0][0] for event in events[:2]], ["cp", "exec"])
        admin_volumes = tuple(environment[key] for key in volume_keys)
        self.assertEqual(events[0][1]["volumes"], admin_volumes)
        self.assertEqual(events[1][1]["volumes"], admin_volumes)
        starts = [event for event in events if event[0][0] == "up"]
        self.assertEqual(len(starts), 3)
        self.assertEqual(starts[0][0][-1], "acp-product-runner")
        self.assertEqual(starts[0][1]["workspace"], workspace)
        self.assertEqual(starts[1][1]["workspace"], workspace)
        f6_volumes = starts[0][1]["volumes"]
        self.assertEqual(f6_volumes, (
            project + "-f6-acp-product-sessions",
            project + "-f6-acp-approval-receipts",
            project + "-f6-acp-product-state",
            project + "-f6-acp-product-control",
        ))
        self.assertEqual(len(set(f6_volumes)), 4)
        self.assertTrue(set(f6_volumes).isdisjoint(admin_volumes))
        cleanup_source = (ROOT / "scripts/ci/cleanup-resources.sh").read_text(encoding="utf-8")
        self.assertIn('"$PROJECT-f6-acp-approval-receipts"', cleanup_source)
        for suffix in ("sessions", "sessions-rc4", "state", "control"):
            self.assertIn(f'"$PROJECT-f6-acp-product-{suffix}"', cleanup_source)
        self.assertIn('resource_is_scope_owned "$kind" "$resource" || return 0', cleanup_source)
        self.assertEqual(starts[1][1]["volumes"], f6_volumes)
        copies = [index for index, event in enumerate(events) if event[0][0] == "cp"]
        self.assertEqual(len(copies), 2)
        self.assertLess(events.index(starts[1]), copies[1])
        self.assertEqual(events[copies[1]][0][-1], "backend:/tmp/f6-chain-fixture.py")
        self.assertEqual(events[copies[1]][1]["workspace"], workspace)
        self.assertEqual(events[copies[1]][1]["volumes"], f6_volumes)
        self.assertEqual(starts[2][1]["workspace"], environment["BYQ_ACP_PRODUCT_WORKSPACE_ID"])
        self.assertEqual(starts[2][1]["volumes"], admin_volumes)
        self.assertIn("acp-product-runner", starts[2][0])
        with self.assertRaises(self.fixture.FixtureFailure):
            self.fixture._user_fixture_workspace({"owner": "f6-chain-user",
                                                  "workspace_id": "workspace_invalid"})

    def test_running_signal_worker_is_bound_to_its_captured_batch_image(self) -> None:
        image_ids = {
            service: f"sha256:{index + 1:064x}"
            for index, service in enumerate(SERVICES)
        }
        with patch.object(self.fixture, "_docker_json", return_value=[{
            "Id": "sha256:" + "f" * 64,
        }]), patch.object(self.fixture, "_container_image") as inspect_container:
            self.fixture._verify_captured_running_services(
                [], {}, "byq-ci-stack-offline-fixture", image_ids)

        self.assertIn("signal-worker", self.fixture.CAPTURED_RUNNING_SERVICES)
        self.assertIn("signal-sandbox", self.fixture.CAPTURED_RUNNING_SERVICES)
        self.assertIn(call([], {}, "byq-ci-stack-offline-fixture", "signal-worker",
                           image_ids["signal-worker"]), inspect_container.call_args_list)
        self.assertIn(call([], {}, "byq-ci-stack-offline-fixture", "signal-sandbox",
                           image_ids["signal-sandbox"]), inspect_container.call_args_list)

    def test_failed_f6_driver_only_projects_closed_evidence_fields(self) -> None:
        for stage, category in (
            ("background_one_exact_task_ready_read", "background_root_events_missing"),
            ("foreground_1_task_and_strategy_version", "agent_answer_not_persisted_before_deadline"),
        ):
            with self.subTest(stage=stage):
                self._check_f6_projection(stage, category)

    def _check_f6_projection(self, stage: str, category: str) -> None:
        digest = "a" * 64
        record = {
            "stage": "f6_evidence_saved", "phase": "primary", "status": "failed",
            "sha256": digest, "failure_category": category,
            "execution_observation": {"observer_stage": stage},
            "cookie": "private-cookie-canary", "body": "private-body-canary",
        }
        output = io.StringIO()
        result = subprocess.CompletedProcess([], 1, json.dumps(record) + "\n", "private-stderr-canary")
        with patch.object(self.fixture.subprocess, "run", return_value=result), \
             patch("sys.stdout", output):
            with self.assertRaises(self.fixture.FixtureFailure) as raised:
                self.fixture._run(["f6-driver"], env={}, category="f6_product_worker_chain_failed")
        self.assertEqual(raised.exception.category, "f6_product_worker_chain_failed")
        self.assertTrue(output.getvalue().startswith("f6_driver_failure_diagnostic="))
        projected = json.loads(output.getvalue().split("=", 1)[1])
        self.assertEqual(projected["observer_stage"], stage)
        self.assertEqual(projected["failure_category"], category)
        self.assertIsNone(projected["category_sha256"])
        self.assertEqual(projected["sha256"], digest)
        self.assertNotIn("private-cookie-canary", output.getvalue())
        self.assertNotIn("private-body-canary", output.getvalue())
        self.assertNotIn("private-stderr-canary", output.getvalue())

        record["failure_category"] = "secret=private-category-canary"
        output = io.StringIO()
        with patch.object(self.fixture.subprocess, "run", return_value=subprocess.CompletedProcess(
                [], 1, json.dumps(record) + "\n", "")), patch("sys.stdout", output):
            with self.assertRaises(self.fixture.FixtureFailure):
                self.fixture._run(["f6-driver"], env={}, category="f6_product_worker_chain_failed")
        projected = json.loads(output.getvalue().split("=", 1)[1])
        self.assertEqual(projected["failure_category"], "unknown")
        self.assertEqual(projected["category_sha256"], hashlib.sha256(
            b"secret=private-category-canary").hexdigest())
        self.assertNotIn("private-category-canary", output.getvalue())

        output = io.StringIO()
        with patch.object(self.fixture.subprocess, "run", return_value=subprocess.CompletedProcess(
                [], 1, '{"stage":"f6_evidence_saved","phase":"primary","cookie":"private-cookie-canary"}\n', "")), \
             patch("sys.stdout", output):
            with self.assertRaises(self.fixture.FixtureFailure):
                self.fixture._run(["f6-driver"], env={}, category="f6_product_worker_chain_failed")
        self.assertEqual(output.getvalue().strip(),
                         "f6_driver_failure_diagnostic=diagnostic_unavailable")

    def test_failed_f6_browser_only_projects_numeric_source_location(self) -> None:
        report = {"suites": [{"specs": [{"tests": [{"results": [{"errors": [{
            "stack": "private-key-canary\n at /app/tests/e2e/f6-chain.spec.ts:181:23",
            "message": "private-cookie-canary",
        }]}]}]}]}], "stdout": "f6-chain.spec.ts:999:999 private-body-canary"}
        output = io.StringIO()
        with patch.object(self.fixture.subprocess, "run", return_value=subprocess.CompletedProcess(
                [], 1, json.dumps(report), "private-stderr-canary")), patch("sys.stdout", output):
            with self.assertRaises(self.fixture.FixtureFailure) as raised:
                self.fixture._run(["playwright"], env={}, category="f6_product_api_browser_failed")
        self.assertEqual(raised.exception.category, "f6_product_api_browser_failed")
        projected = json.loads(output.getvalue().split("=", 1)[1])
        self.assertEqual(projected, {"status": "available", "locations": [[181, 23]], "truncated": False})
        for secret in ("private-key-canary", "private-cookie-canary", "private-body-canary", "private-stderr-canary"):
            self.assertNotIn(secret, output.getvalue())

    def test_prepared_f6_user_reuses_exact_product_slot_without_second_write(self) -> None:
        driver = ROOT / "scripts/evidence/f6-chain-verification.py"
        tree = ast.parse(driver.read_text(encoding="utf-8"), filename=str(driver))
        selected = [node for node in tree.body
                    if isinstance(node, ast.FunctionDef) and node.name == "_fixture_workspace"]
        self.assertEqual(len(selected), 1)

        class FixtureError(RuntimeError):
            pass

        def require_valid(condition, category):
            if not condition:
                raise FixtureError(category)

        def identifier_valid(value, pattern, category):
            require_valid(isinstance(value, str) and pattern.fullmatch(value) is not None,
                          category)
            return value

        namespace = {"re": re, "require": require_valid, "identifier": identifier_valid}
        exec(compile(ast.Module(body=selected, type_ignores=[]), str(driver), "exec"), namespace)
        workspace = "workspace_" + "a" * 32
        calls = []

        def create_user():
            calls.append("write")
            return {"owner": "f6-chain-user", "workspace_id": workspace}

        resolve = namespace["_fixture_workspace"]
        self.assertEqual(resolve(workspace, workspace, create_user), workspace)
        self.assertEqual(calls, [])
        with self.assertRaisesRegex(FixtureError, "test_user_product_slot_mismatch"):
            resolve(workspace, "workspace_" + "b" * 32, create_user)
        with self.assertRaisesRegex(FixtureError, "test_user_workspace_invalid"):
            resolve("workspace_invalid", workspace, create_user)
        self.assertEqual(calls, [])
        self.assertEqual(resolve(None, None, create_user), workspace)
        self.assertEqual(calls, ["write"])

    def test_product_session_http_diagnostic_excludes_untrusted_response_text(self) -> None:
        driver = ROOT / "scripts/evidence/f6-chain-verification.py"
        tree = ast.parse(driver.read_text(encoding="utf-8"), filename=str(driver))
        selected = [node for node in tree.body
                    if isinstance(node, ast.FunctionDef)
                    and node.name == "_product_session_public_error_reason"]
        self.assertEqual(len(selected), 1)
        namespace = {"json": json}
        exec(compile(ast.Module(body=selected, type_ignores=[]), str(driver), "exec"), namespace)
        classify = namespace["_product_session_public_error_reason"]
        self.assertEqual(classify(io.BytesIO(b'{"detail":"Agent runtime authority is not ready"}')),
                         "runtime_authority_not_ready")
        self.assertEqual(classify(io.BytesIO(b'{"detail":"product model is unavailable"}')),
                         "product_model_unavailable")
        self.assertEqual(classify(io.BytesIO(b'{"detail":"private-value-should-never-appear"}')),
                         "unclassified")
        self.assertEqual(classify(io.BytesIO(b'not-json')),
                         "unclassified")

        class IncompleteResponse:
            def read(self, _limit):
                raise IncompleteRead(b'partial')

        self.assertEqual(classify(IncompleteResponse()), "unclassified")

    def test_success_writes_primary_before_cleanup_closeout(self) -> None:
        driver = ROOT / "scripts/evidence/f6-chain-verification.py"
        tree = ast.parse(driver.read_text(encoding="utf-8"), filename=str(driver))
        drivers = [node for node in tree.body if isinstance(node, ast.Try)
                   and any(isinstance(item, ast.ExceptHandler) for item in node.handlers)
                   and any(isinstance(item, ast.Call)
                           and isinstance(item.func, ast.Name)
                           and item.func.id == "_write_evidence"
                           for statement in node.finalbody for item in ast.walk(statement))]
        self.assertEqual(len(drivers), 1)
        driver_try = drivers[0]
        success_writes = [item for statement in driver_try.body for item in ast.walk(statement)
                          if isinstance(item, ast.Call) and isinstance(item.func, ast.Name)
                          and item.func.id == "_write_evidence"]
        self.assertEqual(len(success_writes), 1)
        self.assertEqual(success_writes[0].keywords, [])
        self.assertEqual(success_writes[0].args, [])
        self.assertGreater(success_writes[0].lineno, driver_try.body[-2].lineno)
        closeout_writes = [item for statement in driver_try.finalbody for item in ast.walk(statement)
                           if isinstance(item, ast.Call) and isinstance(item.func, ast.Name)
                           and item.func.id == "_write_evidence"]
        self.assertEqual(len(closeout_writes), 1)
        self.assertEqual(len(closeout_writes[0].keywords), 1)
        self.assertEqual(closeout_writes[0].keywords[0].arg, "suffix")

    def test_container_identity_check_rejects_stopped_signal_worker(self) -> None:
        project = "byq-ci-stack-offline-fixture"
        container_id = "a" * 64
        image_id = "sha256:" + "b" * 64
        inspected = [{
            "Id": container_id,
            "Image": image_id,
            "Config": {"Labels": {
                "com.docker.compose.project": project,
                "com.docker.compose.service": "signal-worker",
            }},
            "State": {"Running": False},
        }]
        with patch.object(self.fixture, "_compose", return_value=container_id), \
             patch.object(self.fixture, "_docker_json", return_value=inspected):
            with self.assertRaises(self.fixture.FixtureFailure) as raised:
                self.fixture._container_image([], {}, project, "signal-worker", image_id)
        self.assertEqual(raised.exception.category,
                         "captured_service_container_identity_mismatch")


if __name__ == "__main__":
    unittest.main()
