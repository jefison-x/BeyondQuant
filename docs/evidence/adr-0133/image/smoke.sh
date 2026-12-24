#!/usr/bin/env bash
# Test a locally built immutable image. No host ports or external network.
set -euo pipefail
image=${1:?pass immutable local sha256 image ID}
[[ "$image" =~ ^sha256:[0-9a-f]{64}$ ]]
docker image inspect "$image" >/dev/null
containers=()
cleanup() {
  for container in "${containers[@]}"; do docker rm -f "$container" >/dev/null 2>&1 || true; done
}
trap cleanup EXIT
secret=$(printf '%032d' 123 | base64 -w0)
for role in adapter product judgment; do
  user=0:0
  [[ "$role" == adapter ]] && user=10002:10002
  env_args=(-e "BYQ_ACP_ROLE=$role")
  case "$role" in
    product) env_args+=(-e BYQ_ACP_PRODUCT_WORKSPACE_ID=workspace-qualification
      -e "BYQ_ACP_PRODUCT_RUNNER_CONTROL_SECRET=$secret");;
    judgment) judgment_secret=$(printf '%032d' 456 | base64 -w0)
      env_args+=(-e "BYQ_ACP_JUDGMENT_RUNNER_CONTROL_SECRET=$judgment_secret");;
  esac
  container=$(docker run --pull never -d --network none --security-opt no-new-privileges \
    --user "$user" "${env_args[@]}" "$image")
  containers=("$container" "${containers[@]}")
  ready=0
  for attempt in {1..60}; do
    if [[ "$role" == adapter ]]; then
      if docker exec "$container" /opt/byq-venv/bin/python -c \
        'import json,urllib.request; r=json.load(urllib.request.urlopen("http://127.0.0.1:8400/readyz",timeout=2)); assert r["release_id"]=="dsh-v0.3.0-rc.4" and r["runtime_adapter"]=="ready"' >/dev/null 2>&1; then ready=1; break; fi
    else
      directory=/run/byq-acp-runner
      [[ "$role" == product ]] && directory=/run/byq-acp-product-runner
      if docker exec "$container" sh -ec "test -S $directory/control.sock && test -f $directory/ready && test \"\$(cat /proc/1/comm)\" = python3" >/dev/null 2>&1; then ready=1; break; fi
    fi
    [[ "$(docker inspect -f '{{.State.Running}}' "$container")" == true ]] || break
    sleep 0.5
  done
  if [[ "$ready" != 1 ]]; then
    docker logs --tail 20 "$container" >&2
    echo "Role failed: $role" >&2
    exit 1
  fi
  echo "PASS $role PID 1 and readiness"
done
if docker run --rm --pull never --network none -e BYQ_ACP_ROLE=invalid "$image"; then
  echo "Invalid role unexpectedly accepted" >&2; exit 1
else
  code=$?
  [[ "$code" == 64 ]]
fi
echo "PASS unknown role rejected"
