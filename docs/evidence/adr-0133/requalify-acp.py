"""Reproduce the rc4 ACP NO-GO with two immutable local images. No prompt or deployment."""
import hashlib
import json
from pathlib import Path
import runpy
import subprocess

import yaml

HERE = Path(__file__).resolve().parent
BYQ = HERE.parents[2] / "plugins/dsh-byq"
PROFILES = BYQ / "profiles/acp-0.2.0-rc.2"
PERSONAS = runpy.run_path(str(HERE / "profile-parse-probe.py"))["personas"]
OLD = "sha256:24b1407f8f9a1e1d1d414e8f05925c7898451b6bd997d62dc17d81c00d1b1684"
NEW = "sha256:0bdf885463b847c1c6a28d2e81ccceb7a2e2d9529eb94a619ec439280442d8ec"
ROOT = {OLD: "/opt/dsh-runtime", NEW: "/opt/dsh"}
DELEGATES = {"delegate-market-research", "delegate-factor-research", "delegate-strategy-research",
             "delegate-backtest-analysis", "delegate-ml-research", "research-judgment-turn"}


def require(condition, detail):
    if not condition:
        raise ValueError(detail)


def read(text):
    # Preserve !!js as inert strings. Only repository-owned overlays enter the CLI.
    return yaml.load(text, Loader=yaml.BaseLoader)


def candidate(text, role):
    before = read(text)
    if role == "product":
        values = list(PERSONAS(before))
        require(len(values) == 6, "unexpected persona count")
        lines = text.splitlines()
        require(lines[523].startswith('        persona: "') and lines[555].endswith('"'), "profile drift")
        text = "\n".join(lines[:523] + ["        persona: " + json.dumps(values[0], ensure_ascii=False)]
                         + lines[556:]) + "\n"
        require(read(text) == before, "profile text changed semantics")
    for retired, added in (("tool-ralph", "agent-team"), ("tool-subagent-list-agents", "tool-agent-team")):
        old = f"- id: {retired}\n  disabled: true\n"
        require(text.count(old) == 1, "missing retired deny entry")
        text = text.replace(old, f"- id: {added}\n  disabled: true\n")
    return text


def run(image, entry, args, patch="", mounts=()):
    command = ["docker", "run", "--rm", "-i", "--pull", "never", "--network", "none",
               "--user", "10002:10002", "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
               "-e", "DSH_HOME=/tmp/dsh", "-e", "HOME=/tmp"]
    for path, target in mounts:
        command.extend(["-v", f"{path.resolve(strict=True)}:{target}:ro"])
    result = subprocess.run([*command, "--entrypoint", entry, image, *args],
                            input=patch, text=True, capture_output=True, timeout=40)
    require(result.returncode == 0 and not result.stderr.strip(),
            f"{entry} exited {result.returncode}: {result.stderr[:240]}")
    return result.stdout


def dump(image, patch):
    command = ("cat >/tmp/patch.yml; exec node " + ROOT[image] +
               "/apps/cli/lib/bin.js --profile acp --patch /tmp/patch.yml --dump-config")
    return read(run(image, "sh", ["-ec", command], patch))


def session(image, role, mode, patch):
    mounts = [(BYQ / "runtime", "/opt/byq/runtime"), (BYQ / "skills", "/opt/dsh/bundles/dsh-byq/skills"),
              (HERE / "acp-session-probe.mjs", "/probe.mjs")]
    data = json.loads(run(image, "node", ["/probe.mjs", ROOT[image], role, mode], patch, mounts))
    rejected = image == NEW and role == "product"
    failures = {"typert", "typert-gateway"}
    if rejected:
        failures |= DELEGATES | {"pdf-read"}
    if mode == "invalid":
        failures.add("byq-acp-mcp-identity")
    print(image[:12], role, mode, "bound", data["bound"], "plugin errors", data["failures"], flush=True)
    require(set(data["failures"]) == failures, "plugin failure inventory changed")
    require(set(data["rejectedPersonas"]) == (DELEGATES if rejected else set()), "delegate result changed")
    require(data["missingNetwork"] == rejected, "PDF SDK result changed")


def verify_image(image, version, node, commit, lock):
    source = ("cat .byq-source-commit" if image == OLD
              else "git -c safe.directory=/opt/dsh rev-parse HEAD")
    command = (f"cd {ROOT[image]}; {source}; node -v; "
               """node -p "require('./package.json').version"; """
               "node apps/cli/lib/bin.js --version; sha256sum pnpm-lock.yaml")
    lines = run(image, "sh", ["-ec", command]).splitlines()
    require(lines == [commit, node, version, version, lock + "  pnpm-lock.yaml"], "image identity drift")


def main():
    verify_image(OLD, "0.2.0-rc.2", "v24.21.0", "639ed015397290b3745d163aafe02ffee4aa3f84",
                 "80fe05eae33582ae26839afd05f1965f9b0e4be11034ddf9797af6085d5ba9b1")
    verify_image(NEW, "0.3.0-rc.4", "v24.24.0", "22a53e17f6b4c38096bfa655da76c46f2f9887b3",
                 "e2566702685d96e83685703a4f8e2fc0c28c812199432428169f238a97335f62")
    for role, name in (("product", "byq-product"), ("judgment", "byq-research-judgment")):
        source = (PROFILES / (name + ".patch.yml")).read_text()
        patch = candidate(source, role)
        a, b = dump(OLD, source), dump(NEW, patch)
        require(list(PERSONAS(a)) == list(PERSONAS(b)), "composed persona drift")
        disabled = {item["id"] for item in b if item.get("disabled") == "true"}
        require({"agent-team", "tool-agent-team", "tool-subagent-control", "tool-bash", "tool-fs",
                 "tool-jobs", "tool-pwsh", "agent-preset-registry"} <= disabled, "missing disabled plugin")
        print(role, "diagnostic patch sha256", hashlib.sha256(patch.encode()).hexdigest())
        for image, text in ((OLD, source), (NEW, patch)):
            for mode in ("valid", "invalid"):
                session(image, role, mode, text)
    print("Reproduced NO-GO. ACP session creation does not qualify the candidate.")


if __name__ == "__main__":
    main()
