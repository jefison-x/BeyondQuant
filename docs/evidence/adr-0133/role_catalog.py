"""Read-only candidate role inventory for isolated rc4 experiments.

This inventory never grants runtime authority. Backend, MCP identity and stage
checks remain mandatory. Run with PyYAML installed from the repository root.
"""
import ast
import json
from pathlib import Path
import re

import yaml

ROOT = Path(__file__).resolve().parents[3]
PROFILE = ROOT / "plugins/dsh-byq/profiles/acp-0.2.0-rc.2"
ROLES = {
    "delegate-market-research": "market_researcher",
    "delegate-factor-research": "factor_researcher",
    "delegate-strategy-research": "strategy_researcher",
    "delegate-backtest-analysis": "backtest_analyst",
    "delegate-ml-research": "ml_researcher",
    "research-judgment-turn": "research_judgment_readonly",
}
# Each addition is an existing Backend permission and a read-only MCP operation.
# Changes to these lists require review of the actual MCP handler and Backend policy.
READ_ADDITIONS = {
    # GET handlers in factor-research.ts and optimization-research.ts.
    # learning_loop.compare_experiments reads owner-scoped signals without
    # writing, although its HTTP transport uses POST.
    "factor_researcher": ("byq_factor_job_get", "byq_experiment_compare"),
    "backtest_analyst": ("byq_optimization_get", "byq_experiment_compare"),
}
# These are local ACP tools, outside the Backend role catalog. They are carried
# forward only where already present in the old profile. They require their
# own runtime/security qualification, including workflow card validation.
LOCAL = frozenset({"web_search", "web_fetch", "pdf_read", "mcp__byq__byq_workflow_card_propose"})
# Local workflow card is exposed under the MCP prefix by the ACP composition.


def assignment(path, name):
    tree = ast.parse(path.read_text())
    for item in tree.body:
        if isinstance(item, ast.Assign) and any(isinstance(t, ast.Name) and t.id == name for t in item.targets):
            return item.value
    raise ValueError(f"Missing {name} in {path}")


def judgment_stages():
    stages = assignment(ROOT / "packages/contracts/research_judgment.py", "STAGE_ALLOWED_TOOLS")
    if not isinstance(stages, ast.Dict):
        raise ValueError("unknown judgment stage format")
    return {ast.literal_eval(key): set(ast.literal_eval(value.args[0]))
            for key, value in zip(stages.keys, stages.values, strict=True)}


def backend_roles():
    path = ROOT / "services/backend/app/agent_research.py"
    tree = ast.parse(path.read_text())
    catalog = next(item.value for item in tree.body if isinstance(item, ast.AnnAssign)
                   and isinstance(item.target, ast.Name) and item.target.id == "ROLE_CATALOG")
    result = {}
    for role in catalog.elts:
        fields = {kw.arg: kw.value for kw in role.keywords}
        result[ast.literal_eval(fields["role_id"])] = {
            "allowed": set(ast.literal_eval(fields["allowed_tools"])),
            "approval": set(ast.literal_eval(fields["approval_required_actions"])),
        }
    result["research_judgment_readonly"] = {
        "allowed": set().union(*judgment_stages().values()),
        "approval": set(),
    }
    return result


def mcp_tools():
    source = (ROOT / "services/mcp/src/server.ts").read_text()
    return set(re.findall(r'\bregisterTool\(\s*"(byq_[a-z0-9_]+)"\s*,', source))


def old_entries():
    entries = {}
    for filename in ("byq-product.patch.yml", "byq-research-judgment.patch.yml"):
        for row in yaml.load((PROFILE / filename).read_text(), Loader=yaml.BaseLoader):
            for item in row.get("insert", []):
                if item.get("id") in ROLES:
                    if item["id"] in entries:
                        raise ValueError("Duplicate role entry")
                    entries[item["id"]] = item["config"]
    if set(entries) != set(ROLES):
        raise ValueError("Legacy role inventory changed")
    return entries


def inventory():
    """Return candidates and explicit differences. No result authorizes execution."""
    backend, registered, entries = backend_roles(), mcp_tools(), old_entries()
    if "byq_workflow_card_propose" not in registered:
        raise ValueError("Missing registered local workflow card tool")
    result = {}
    for entry, role in ROLES.items():
        config = entries[entry]
        policy = backend[role]
        original = config["toolFilter"]["allow"]
        if len(original) != len(set(original)):
            raise ValueError(f"Duplicate legacy tool in {entry}")
        allowed, approval = policy["allowed"], policy["approval"]
        tools, legacy_exceptions, unknown = [], [], []
        for name in original:
            if name in LOCAL:
                tools.append(name)
                if name.startswith("mcp__"):
                    legacy_exceptions.append(name)
            elif name.startswith("mcp__byq__"):
                bare = name.removeprefix("mcp__byq__")
                if bare in allowed and bare in registered:
                    tools.append(name)
                else:
                    unknown.append(name)
            else:
                unknown.append(name)
        additions = READ_ADDITIONS.get(role, ())
        for name in additions:
            if name not in allowed or name not in registered or name in approval:
                raise ValueError(f"Unverified read addition {role}/{name}")
            full = "mcp__byq__" + name
            if full not in tools:
                tools.append(full)
        result[entry] = {
            "role": role, "persona": config["persona"], "tools": tools,
            "read_additions": list(additions),
            "approval_required": sorted(approval),
            "approval_exposed": sorted(name for name in approval if "mcp__byq__" + name in tools),
            "withheld_backend": sorted(name for name in allowed if "mcp__byq__" + name not in tools),
            "excluded_legacy": sorted(unknown),
            "legacy_local_exceptions": sorted(legacy_exceptions),
            "backend_only": sorted(allowed - {n.removeprefix("mcp__byq__") for n in original}),
            "legacy_depth": int(config["maxDepth"]),
            "legacy_background": config["enableRunInBackground"] == "true",
        }
    return result


def task_tools(roles, entry, requested, *, stage=None):
    """Restrict a synthetic task to reviewed capabilities. No automatic approval."""
    role = roles[entry]
    ceiling = set(role["tools"]) - {"mcp__byq__" + t for t in role["approval_required"]}
    if entry == "research-judgment-turn":
        stages = judgment_stages()
        if stage not in stages:
            raise ValueError("a trusted judgment stage is required")
        ceiling &= {"mcp__byq__" + t for t in stages[stage]}
    elif stage is not None:
        raise ValueError("unexpected judgment stage")
    if not requested or not set(requested) <= ceiling:
        raise ValueError("task exceeds candidate role or requires approval")
    return sorted(set(requested))


def candidate_roles():
    """Return isolated experiment inputs. Stage and runtime authorization still apply."""
    return inventory()


if __name__ == "__main__":
    print(json.dumps(inventory(), ensure_ascii=False, indent=2))
