"""Generate disposable candidate sources from exact current files."""
from pathlib import Path
import hashlib, io, json, sys, tarfile

root=Path.cwd()
out=Path(sys.argv[1])
out.mkdir(parents=True,exist_ok=True)
policy={"mode":"normal","maxRetries":3,"retryableCodes":["INVALID_TOOL_ARGUMENTS"]}

# Only the official ordinary route gets the candidate policy. Other routes stay closed.
for source, name, start, end, old, new in [
    ("services/runtime-adapter/app/compat/dsh_acp.py","dsh_acp.py",
     '    if len(value) == 3:', '    if len(value) == 2:',
     'config.get("retryPolicy") != {"mode": "normal", "maxRetries": 0}',
     'config.get("retryPolicy") != '+repr(policy)),
    ("services/acp_product_runner/server.py","server.py",
     '    if (isinstance(value, list) and len(value) == 3', '        disabled_default = value[1]',
     'route_config.get("retryPolicy") != {"mode": "normal", "maxRetries": 0}',
     'route_config.get("retryPolicy") != '+repr(policy)),
]:
    text=(root/source).read_text()
    a=text.index(start); b=text.index(end,a+len(start))
    segment=text[a:b]
    assert segment.count(old)==1,(name,old)
    result=text[:a]+segment.replace(old,new)+text[b:]
    if name=="dsh_acp.py":
        assert result.count('family = "dsh-v0.2.0-rc.2-acp"')==1
        result=result.replace('family = "dsh-v0.2.0-rc.2-acp"','family = "dsh-v0.3.0-rc.4-acp"')
    result=result.replace("dsh-v0.2.0-rc.2-acp","dsh-v0.3.0-rc.4-acp")
    (out/name).write_text(result)
(out/"compat_init.py").write_text((root/"services/runtime-adapter/app/compat/__init__.py").read_text().replace(
    'ACP_COMPATIBILITY_FAMILY = "dsh-v0.2.0-rc.2-acp"',
    'ACP_COMPATIBILITY_FAMILY = "dsh-v0.3.0-rc.4-acp"'))

# Build input comes from the pinned rc4 candidate image. Profile and identity are
# updated together, so the real Product Runner sees the same verified composition.
if len(sys.argv)>2:
    import subprocess
    base=sys.argv[2]
    def read(path):
        return subprocess.check_output(["docker","run","--rm","--pull","never","--network","none",
             "--entrypoint","cat",base,path])
    patch=read("/opt/byq/profiles/byq-product.patch.yml")
    identity=json.loads(read("/opt/byq/profiles/byq-product.identity.json"))
    old=b"    provider: opencode-go-chat\n    model: deepseek-v4.1-flash"
    assert patch.count(old)==1
    patch=patch.replace(old,b"    provider: deepseek-official\n    model: deepseek-flash")
    digest=hashlib.sha256(patch).hexdigest()
    identity.update(patch_sha256=digest,composition_hash="sha256:"+digest,
                    profile="byq-product-rc4-retry-qualification")
    with tarfile.open(fileobj=sys.stdout.buffer,mode="w|") as tar:
        for name,data in [("Dockerfile",f"FROM {base}\nCOPY profile.yml /opt/byq/profiles/byq-product.patch.yml\nCOPY identity.json /opt/byq/profiles/byq-product.identity.json\n".encode()),
                          ("profile.yml",patch),("identity.json",(json.dumps(identity,indent=2)+"\n").encode())]:
            meta=tarfile.TarInfo(name); meta.size=len(data); tar.addfile(meta,io.BytesIO(data))
(out/"runtime.py").write_text((root/"services/runtime-adapter/app/runtime.py").read_text()
    .replace("dsh-v0.2.0-rc.2","dsh-v0.3.0-rc.4")
    .replace("639ed015397290b3745d163aafe02ffee4aa3f84","22a53e17f6b4c38096bfa655da76c46f2f9887b3"))
