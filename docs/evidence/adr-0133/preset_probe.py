"""Build ephemeral rc4 ACP presets and exercise them against loopback fixtures only."""
import json
from pathlib import Path
import runpy

from role_catalog import candidate_roles, task_tools

HERE = Path(__file__).resolve().parent
probe = runpy.run_path(str(HERE / "requalify-acp.py"))


# One isolated task at a time. The provider fixture checks the observed
# sequence independently of this unordered set of task capabilities.
TASKS = {
    "delegate-market-research": {"byq_market_daily"},
    "delegate-factor-research": {"byq_factor_compute", "byq_factor_job_get", "byq_experiment_compare"},
    "delegate-strategy-research": {"byq_research_get"},
    "delegate-backtest-analysis": {"byq_optimization_get", "byq_experiment_compare"},
    "delegate-ml-research": {"byq_ml_training_get"},
}


# Only reviewed read operations. The shared read still requires an exact
# task assignment, checked at ingress and again by Backend.
READS = {
    "delegate-market-research": ("byq_market_daily",),
    "delegate-factor-research": ("byq_factor_job_get",),
    "delegate-strategy-research": (),
    "delegate-backtest-analysis": ("byq_optimization_get",),
    "delegate-ml-research": ("byq_ml_training_get",),
}


def patch_for(roles, entry, *, product_slot=False, five=False):
    source = (probe["PROFILES"] / "byq-product.patch.yml").read_text()
    patch = probe["candidate"](source, "product")
    entries = {row["id"]: row for group in probe["read"](patch) for row in group.get("insert", [])}
    if roles.keys() != probe["DELEGATES"]:
        raise ValueError("missing or unknown delegation entry")
    # Refuse to truncate future safety entries that follow the old delegates.
    start = patch.index("    - id: delegate-market-research")
    tail = probe["read"](patch[start:])
    if len(tail) != len(roles) or {row["id"] for row in tail} != set(roles):
        raise ValueError("unreviewed trailing entry")
    patch = patch[:start]
    # Preserve the rest of the BYQ config including !!js expressions. Never
    # serialize credentials, or use a provider outside the network namespace.
    if not five:
        patch = patch.replace("https://opencode.ai/zen/go/v1", "http://127.0.0.1:18774/v1")
    # Ordinary execution restricts the available model list before session/new.
    model = "deepseek-v4.1-flash" if product_slot else "deepseek-v4-flash"
    patch += f"""
- id: acp
  config:
    provider: opencode-go-chat
    model: {model}
- id: agent-preset-registry
  disabled: false
  config:
    default: byq-root
- insert:
"""
    selected = ("delegate-market-research", "delegate-strategy-research") if entry == "parallel" else (entry,)
    rows = [{"id": "preset-root", "name": "@deepseek-ai/dsh-agent-preset",
             "config": {"id": "byq-root", "plugins": []}}]
    for name, role in roles.items():
        original = entries[name]
        config = original["config"]
        if config["provider"] != "spawn" or config["persona"] != role["persona"]:
            raise ValueError("unexpected role source")
        rows.extend([
            {"id": "preset-" + name, "name": "@deepseek-ai/dsh-agent-preset",
             "config": {"id": name, "plugins": [
                 {"name": "@deepseek-ai/dsh-persona", "config": {"prefix": role["persona"]}},
             ]}},
            {"id": name, "name": original["name"],
             "config": {"provider": "spawn", "toolName": config["toolName"], "agentPreset": name,
                        "maxDepth": int(config["maxDepth"])}},
        ])
    scoped = {k: ("byq_agent_run_start", "byq_agent_authorize", "byq_agent_audit", "byq_research_get", *v) for k, v in READS.items()} if five else TASKS
    delegates = tuple(READS) if five else selected
    grants = {name: task_tools(roles, name, {"mcp__byq__" + t for t in scoped[name]})
              for name in delegates}
    roots = {name: entries[name]["config"]["toolName"] for name in delegates}
    rows.append({"id": "byq-probe-policy", "name": "file:///probe-policy.mjs",
                 "config": {"permissions": grants, "rootTools": list(roots.values())}})
    if five:
        rows[-1]["config"]["roleIds"] = {k: roles[k]["role"] for k in delegates}
        rows[-1]["name"] = "file:///opt/byq/qualification/five-policy.mjs"
    patch += "".join("    - " + json.dumps(row, ensure_ascii=False) + "\n" for row in rows)
    return {"patch": patch, "entry": entry, "tasks": [
        {"name": name, "rootTool": roots[name], "persona": roles[name]["persona"]} for name in selected
    ]}


def run(roles, entry, attack=False, lost=False):
    mounts = [(probe["BYQ"] / "runtime", "/opt/byq/runtime"),
              (probe["BYQ"] / "skills", "/opt/dsh/bundles/dsh-byq/skills"),
              (HERE / "acp-session-probe.mjs", "/probe.mjs"),
              (HERE / "probe-policy.mjs", "/probe-policy.mjs"),
              (HERE / "loopback.mjs", "/loopback.mjs")]
    output = probe["run"](probe["NEW"], "node", ["/probe.mjs", "/opt/dsh", "product", "presets"],
                        json.dumps({**patch_for(roles, entry), "attack": attack, "lost": lost}), mounts)
    summary, session = map(json.loads, output.splitlines())
    probe["require"](session["failures"] == ["pdf-read", "typert", "typert-gateway"],
                     "unexpected plugin inventory")
    return summary


if __name__ == "__main__":
    roles = candidate_roles()
    for name in roles:
        if name != "research-judgment-turn":
            print(run(roles, name), flush=True)
    print(run(roles, "delegate-factor-research", lost=True))
    print(run(roles, "delegate-factor-research", attack=True))
    print(run(roles, "parallel"))
