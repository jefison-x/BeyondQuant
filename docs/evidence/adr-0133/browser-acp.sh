# Sourced by browser/run.sh. No shared state between the two DSH processes.
acp_dir="$dir/.."
for turn in 1 2; do
  if [[ $turn == 1 ]]; then
    alias_name=old-acp
    image=sha256:24b1407f8f9a1e1d1d414e8f05925c7898451b6bd997d62dc17d81c00d1b1684
  else
    alias_name=new-acp
    image=sha256:00a2dca03976e173b86f23b3ae792b4af161de21e3a9db326611a7a5b19294bc
  fi
  start --network-alias "$alias_name" --read-only --user 10002:10002 --cap-drop ALL \
    --security-opt no-new-privileges --tmpfs /tmp:rw,noexec,nosuid,nodev,mode=1777,size=64m \
    -e HOME=/tmp -e NARB_DISABLE_NATIVE_CACHE=1 \
    -v "$acp_dir/browser-acp.py:/browser-acp.py:ro" -v "$acp_dir/forward-adapter.py:/forward-adapter.py:ro" \
    -v "$acp_dir/acp-session-probe.mjs:/probe.mjs:ro" -v "$acp_dir/loopback.mjs:/loopback.mjs:ro" \
    --entrypoint /opt/byq-venv/bin/python "$image" /browser-acp.py "$turn"
  if [[ $turn == 1 ]]; then old_acp=$id; else new_acp=$id; fi
done
