# Clean Break development agent mode (Phase 0)

Status: active on `clean-break/runtime-simplification` under ADR-0088. It does not grant Product DSH Engineering privileges.

## Inventory and merge decision

The repository had `AGENTS.md`, `ARCHITECTURE.md`, `docs/DEVELOPMENT_WORKFLOW.md`, CI policy, and product-side `plugins/dsh-byq/skills`, but no tracked `.codex/` or `.agents/` project configuration. Machine-local Codex settings had Sol/medium, on-request approval and Engineering MCP servers `chrome-devtools` and `openaiDeveloperDocs`. The session uses workspace-write with managed approval, restricted network and a repository write root; an external engineering worktree therefore needs an authorized write path. Local secrets and MCP credentials stay outside Git. Product MCP remains the sole Agent-to-Domain boundary; Engineering MCP is never added to Product Compose or DSH configuration.

Reference studied: [GPT6-SolMedium-LunaMax profile](https://github.com/donvito/codex-astra-luna-orchestrator/tree/main/profiles/GPT6-SolMedium-LunaMax), especially its [config](https://github.com/donvito/codex-astra-luna-orchestrator/blob/main/profiles/GPT6-SolMedium-LunaMax/codex/config.toml). BYQ adapts the role split, not the upstream installer, broad instructions, MCP settings, or permissions. [OpenAI Codex configuration](https://developers.openai.com/codex/config-reference) documents trusted project configuration and role files. Local `codex-cli` at inventory time: 0.157.0.

## Roles and routing

| Role | Work | Output |
|---|---|---|
| Root | Architecture owner; scope, risks, boundaries, phase acceptance | Explicit PASS/FAIL and next gate |
| Explorer | Read-only bounded code/ownership investigation | Findings, evidence, paths, duplication, risks |
| Worker | One assigned subsystem and writer | Diff, tests, risks |
| Researcher | Necessary DSH/API/dependency facts | Primary sources, versions, implications |
| Tester | Focused test execution | PASS/FAIL, commands, failures |
| Reviewer | Independently inspect actual diff, interfaces, schema and tests | Functional, Tests, Architecture PASS/FAIL |

Apply the duties above even when using equivalent local roles. Explicit session selection or delegation
overrides determine models and reasoning effort. Explorer and Researcher do not
edit; Worker edits only its assigned subsystem; Tester does not change product
code; Reviewer inspects the actual diff and does not edit. Each role reports
evidence and risks within its assigned scope.

Engineering tasks use Codex and its configured roles. OpenCode is not required;
invoke it only if the maintainer explicitly requests it. Codex role use does
not depend on an OpenCode attempt or failure. Keep programming costs bounded.
See the routing in [AGENTS.md](../../AGENTS.md).

The project ceiling is four *subagents* (Root is separate). Normal use is one or two agents; independent read-only investigations can fill the ceiling when the active session has capacity. A small task stays with Root. One subsystem has one writer, and concurrent writers must have nonoverlapping ownership or isolated worktrees. Reviewer must not rely on Worker summaries. Root issues the final phase acceptance.

Every delegation states files/subsystem, task, forbidden interfaces, acceptance criteria and tests. Every phase follows investigation or implementation → Tester → independent Reviewer → Root PASS. Root selects review capability appropriate to the task's risk; the Reviewer independently inspects the actual diff and evidence rather than relying on Worker summaries. The Reviewer checks security, correctness, regressions and Clean Break violations: duplicate owner, thick adapter, compatibility shim, DSH capability duplication, event as state, Agent-owned long compute, Job/Artifact bypass, old migration burden and development tooling in product code.

Keep current BYQ worktree, security, test, CI and human merge rules. The user-requested Clean Break is a scoped architecture program; superseding old product ADRs requires a new accepted architecture decision before destructive implementation. Do not mechanically install the external profile or copy product DSH skills into Codex. Existing sessions may retain earlier settings. Role routing must be verified in a fresh trusted Codex session before claiming end-to-end configuration activation.

## Private setup for a trusted checkout

Keep BYQ-specific settings and dispatch preferences in `.codex/config.toml`
and the five role definitions in `.codex/agents/` at the checkout root.
Git ignores `/.codex/`. Keep the shared engineering rules in `AGENTS.md`.
A fresh clone needs its own local setup.

Before updating a checkout that tracks these files, save any personal edits
outside the repository. Restore local settings only after `git ls-files -- .codex`
returns no paths. Never overwrite tracked files in older worktrees.

For new [Codex-managed local worktrees](https://learn.chatgpt.com/docs/environments/git-worktrees#copy-ignored-local-files-into-managed-worktrees),
add `/.worktreeinclude` to the local exclude file located by
`git rev-parse --git-path info/exclude`. In the source checkout, list only the
intended configuration files in the root `.worktreeinclude`, for example

```text
.codex/config.toml
.codex/agents/*.toml
```

This copies ignored files at creation time. It skips source symlinks and
existing destination files. For existing or manually created Git worktrees,
check the destination first and copy the intended files separately.
Later edits do not propagate automatically.

## Validation

- Verify that `git ls-files -- .codex` is empty and `git check-ignore .codex/config.toml` succeeds.
- Locally verify the five role definitions and limit concurrent subagents to four.
- Verify `scripts/ci/verify-worktree.py` and `git diff --check`.
- In a fresh trusted session, dispatch bounded Explorer, Researcher, Worker, Tester and Reviewer probes and inspect actual model/effort and permissions. An agent's instruction to be read-only is behavioral guidance, not a filesystem security boundary.
