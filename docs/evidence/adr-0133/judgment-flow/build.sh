#!/usr/bin/env bash
set -euo pipefail
base=sha256:4b7bdc95ad94dc4dda2ee82d32443d5c36515717f1fe043096f880ee321cbffc
docker image inspect "$base" >/dev/null
if [[ ${1:-} == --five ]]; then
  python3 -B docs/evidence/adr-0133/image/prepare.py --product-slot --five >&2
elif [[ ${1:-} == --a4 ]]; then
  python3 -B docs/evidence/adr-0133/image/prepare.py --product-slot >&2
fi
python3 -B - "$base" "${1:-}" <<'PY' | DOCKER_BUILDKIT=0 docker build --network none --pull=false -q -
from pathlib import Path
import io, sys, tarfile

with tarfile.open(fileobj=sys.stdout.buffer, mode="w|") as archive:
    def put(name, data):
        item = tarfile.TarInfo(name)
        item.size = len(data)
        archive.addfile(item, io.BytesIO(data))
    put('Dockerfile', f'FROM {sys.argv[1]}\nCOPY rootfs /\n'.encode())
    if sys.argv[2] in ("--a4", "--five"):
        evidence = Path("docs/evidence/adr-0133")
        sys.path.insert(0, str(evidence))
        from a3.candidate import guard_bytes
        import json, hashlib
        directory = evidence / "image/generated"
        patch = (directory / "byq-product.patch.yml").read_bytes()
        identity = json.loads((directory / "byq-product.identity.json").read_bytes())
        digest = hashlib.sha256(patch).hexdigest()
        assert identity["patch_sha256"] == digest and (b"five-policy.mjs" if sys.argv[2] == "--five" else b"continuation-policy.mjs") in patch
        identity.update(profile="byq-product-acp-0.3.0-rc.4-qualification", composition_hash="sha256:"+digest)
        put("rootfs/opt/byq/profiles/byq-product.patch.yml", patch)
        put("rootfs/opt/byq/profiles/byq-product.identity.json", json.dumps(identity).encode())
        if sys.argv[2] == "--five":
            put("rootfs/opt/byq/qualification/five-policy.mjs", (evidence / "adapter/five-policy.mjs").read_bytes())
            name = "byq-research-judgment"
            data = (directory / (name + ".patch.yml")).read_bytes()
            descriptor = json.loads((directory / (name + ".identity.json")).read_bytes())
            assert descriptor["patch_sha256"] == hashlib.sha256(data).hexdigest()
            assert b"127.0.0.1:18774" not in patch + data
            descriptor.update(profile=name+"-acp-0.3.0-rc.4-qualification",
                              composition_hash="sha256:"+descriptor["patch_sha256"])
            put("rootfs/opt/byq/profiles/"+name+".patch.yml", data)
            put("rootfs/opt/byq/profiles/"+name+".identity.json", json.dumps(descriptor).encode())
        put("rootfs/opt/byq/runtime/byq-continuation-budget.js", guard_bytes())
        put("rootfs/opt/byq/qualification/probe-policy.mjs", (evidence / "probe-policy.mjs").read_bytes())
        policy = (evidence / "a4/policy.mjs").read_bytes().replace(b"../probe-policy.mjs", b"./probe-policy.mjs")
        put("rootfs/opt/byq/qualification/continuation-policy.mjs", policy)
    for source, dest in [
        ('services/runtime-adapter/app', 'app/app'),
        ('packages/contracts', 'app/packages/contracts'),
        ('packages/contracts', 'opt/byq/acp_product_runner/packages/contracts'),
        ('services/acp_judgment_runner/server.py', 'opt/byq/acp_judgment_runner/server.py'),
        ('plugins/dsh-byq/runtime/byq-judgment-tool-guard.js', 'opt/byq/runtime/byq-judgment-tool-guard.js'),
    ]:
        src = Path(source)
        for path in sorted(src.rglob('*.py')) if src.is_dir() else [src]:
            data = path.read_text()
            if path.name in ('runtime.py', 'server.py') or path.parent.name == 'compat':
                data = data.replace('639ed015397290b3745d163aafe02ffee4aa3f84','22a53e17f6b4c38096bfa655da76c46f2f9887b3')
                data = data.replace('dsh-v0.2.0-rc.2','dsh-v0.3.0-rc.4')
            if path == Path('services/acp_judgment_runner/server.py'):
                pos = data.index('    return result', data.index('def _minimal_child_environment('))
                data = data[:pos] + '    result["NARB_DISABLE_NATIVE_CACHE"] = "1"\n' + data[pos:]
            put(str(Path('rootfs') / dest / path.relative_to(src)), data.encode())
PY
