#!/usr/bin/env bash
set -euo pipefail
base=sha256:00a2dca03976e173b86f23b3ae792b4af161de21e3a9db326611a7a5b19294bc
dir=docs/evidence/adr-0133/image/generated
python3 docs/evidence/adr-0133/image/prepare.py --product-slot
docker image inspect "$base" >/dev/null
# Use only isolated qualification files.
python3 - "$base" "$dir" "${1:-}" <<'PY' | DOCKER_BUILDKIT=0 docker build -q --network none --pull=false -
from pathlib import Path
import sys, json, hashlib, tarfile, io
profile=Path(sys.argv[2])/"byq-product"
patch=profile.with_suffix(".patch.yml").read_bytes()
identity=json.loads(profile.with_suffix(".identity.json").read_bytes())
digest=hashlib.sha256(patch).hexdigest()
assert identity["patch_sha256"] == digest
if sys.argv[3] == "--repair":
    # Dedicated one-turn image for the isolated daily read. No delegate or write tools.
    old = b'"rootTools": ["byq_delegate_market_research", "byq_delegate_strategy_research"]'
    assert patch.count(old) == 1
    tools = ["mcp__byq__byq_" + name for name in ("agent_run_start", "agent_authorize", "market_daily", "agent_audit")]
    patch = patch.replace(old, b'"rootTools": ' + json.dumps(tools).encode())
    digest = identity["patch_sha256"] = hashlib.sha256(patch).hexdigest()
identity.update(profile="byq-product-acp-0.3.0-rc.4-qualification", composition_hash="sha256:"+digest)
sys.path.insert(0, str(Path(sys.argv[2]).parents[1]))
from a3.candidate import guard_bytes
guard = guard_bytes()
with tarfile.open(fileobj=sys.stdout.buffer, mode="w|") as tar:
    for name, content in [
        ("Dockerfile", f"FROM {sys.argv[1]}\nCOPY profiles/ /opt/byq/profiles/\nCOPY guard.js /opt/byq/runtime/byq-continuation-budget.js\nCOPY continuation-policy.mjs /opt/byq/qualification/continuation-policy.mjs\n".encode()),
        ("guard.js", guard),
        ("continuation-policy.mjs", Path("docs/evidence/adr-0133/a3/continuation-policy.mjs").read_bytes()),
        ("profiles/byq-product.patch.yml", patch),
        ("profiles/byq-product.identity.json", (json.dumps(identity, indent=2)+"\n").encode()),
    ]:
        meta=tarfile.TarInfo(name)
        meta.size=len(content)
        tar.addfile(meta, io.BytesIO(content))
PY
