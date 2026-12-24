#!/usr/bin/env bash
#
# BeyondQuant local CI — replicates the GitHub Actions checks
# (.github/workflows/ci.yml) so the project can run its own CI locally
# without depending on GitHub-hosted runner billing.
#
# Usage:
#   scripts/ci/local-ci.sh [options]
#
# Options:
#   --base=<sha|ref>   Diff baseline (default: origin/main)
#   --only=<checks>    Comma list: docs,architecture,backend,gateway,runtime,mcp,frontend
#   --all              Run every check (ignore path filtering)
#   --build            Compatibility flag: selected images are always built with Docker cache
#   --with-e2e         Also run frontend Playwright e2e (needs browsers installed)
#   --with-smoke       Also run full compose smoke (./tests/smoke/run.sh)
#   --auto-smoke       Run full compose smoke only for integration-risk changes
#   --with-dsh-web     Also run DSH Web diagnostic profile checks
#   --retain-u6-artifacts  Local full CI only: retain exact U6 images/archive for rehearsal
#   --keep-postgres    Keep the local CI postgres container after the run
#   --no-cleanup       Leave compose/services running (debug)
#   --plan-only        Print the selected checks without executing them
#
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
cd "$REPO_ROOT"

BASE_SHA="origin/main"
DIFF_BASE=""
ONLY=""
ALL=0
DO_BUILD=0
WITH_E2E=0
WITH_SMOKE=0
AUTO_SMOKE=0
WITH_DSH_WEB=0
RETAIN_U6_ARTIFACTS=0
KEEP_POSTGRES=0
NO_CLEANUP=0
RELEASE_ARTIFACTS=0
PLAN_ONLY=0
INTEGRATION_ONLY=0

for arg in "$@"; do
  case "$arg" in
    --base=*) BASE_SHA="${arg#*=}" ;;
    --only=*) ONLY="${arg#*=}" ;;
    --all) ALL=1 ;;
    --release-artifacts) RELEASE_ARTIFACTS=1 ;;
    --component-only) integration=no; export BYQ_CI_COMPONENT_ONLY=1 ;;
    --integration-only) INTEGRATION_ONLY=1; WITH_SMOKE=1; WITH_E2E=1; ONLY=integration ;;
    --build) DO_BUILD=1 ;;
    --with-e2e) WITH_E2E=1 ;;
    --with-smoke) WITH_SMOKE=1 ;;
    --auto-smoke) AUTO_SMOKE=1 ;;
    --with-dsh-web) WITH_DSH_WEB=1 ;;
    --retain-u6-artifacts|--retain-dsh-artifacts) RETAIN_U6_ARTIFACTS=1 ;;
    --keep-postgres) KEEP_POSTGRES=1 ;;
    --no-cleanup) NO_CLEANUP=1 ;;
    --plan-only) PLAN_ONLY=1 ;;
    --help|-h) sed -n '2,28p' "${BASH_SOURCE[0]}"; exit 0 ;;
    *) echo "Unknown option: $arg" >&2; exit 2 ;;
  esac
done

if [ "$RETAIN_U6_ARTIFACTS" -eq 1 ] && { [ "$ALL" -ne 1 ] || [ "$WITH_E2E" -ne 1 ] \
    || [ "$WITH_SMOKE" -ne 1 ] || [ "${GITHUB_ACTIONS:-false}" = true ]; }; then
  echo "U6 artifact handoff requires explicit local --all --with-e2e --with-smoke" >&2
  exit 2
fi

if [ "$RELEASE_ARTIFACTS" -eq 1 ] && { [ "$ALL" -ne 1 ] || [ "$WITH_SMOKE" -ne 1 ] || [ "$WITH_E2E" -ne 1 ]; }; then
  echo "release handoff requires full CI" >&2; exit 2
fi

PASS=0
FAIL=0
CI_BROWSER_READY=0
# Low-noise, redacted-by-the-caller phase timing. This is measurement only: it
# never changes selection, ordering or pass/fail, and the next required remote
# verification produces the baseline without a dedicated Full run. Nested helper
# functions must print informational lines with plain printf, never step(), so a
# sub-message cannot close and misattribute its enclosing phase.
CI_START_EPOCH="$(date +%s)"
PHASE_NAME=""
PHASE_START_EPOCH=0
flush_phase_timing() {
  [ -n "$PHASE_NAME" ] || return 0
  printf '[byq-timing] phase="%s" seconds=%s\n' "$PHASE_NAME" "$(( $(date +%s) - PHASE_START_EPOCH ))"
  PHASE_NAME=""
}
step() {
  flush_phase_timing
  PHASE_NAME="$1"
  PHASE_START_EPOCH="$(date +%s)"
  printf '\n==> %s\n' "$1"
}
ok()  { printf '    [PASS] %s\n' "$1"; PASS=$((PASS+1)); }
bad() { printf '    [FAIL] %s\n' "$1"; FAIL=$((FAIL+1)); }

# ---------------------------------------------------------------- changed paths
docs=no; docs_only=no; architecture=no; backend=no; gateway=no; runtime=no
mcp=no; frontend=no; integration=no; unknown=no; changed_count=0
compute_changed() {
  step "changes: diff baseline $BASE_SHA"
  git fetch --quiet origin 2>/dev/null || true
  if ! git rev-parse --verify --quiet "$BASE_SHA" >/dev/null; then
    echo "    [FAIL] baseline '$BASE_SHA' not found locally" >&2
    return 1
  fi
  DIFF_BASE="$(git merge-base "$BASE_SHA" HEAD 2>/dev/null || true)"
  if [ -z "$DIFF_BASE" ]; then
    echo "    [WARN] no merge base; comparing the exact baseline tree" >&2
    DIFF_BASE="$BASE_SHA"
  fi
  # --no-renames reports both sides of a move so a removed higher-risk path
  # still selects its coverage even when the destination looks low-risk.
  if ! CHANGED="$(git diff --name-only --no-renames "$DIFF_BASE" HEAD)"; then
    echo "    [FAIL] unable to compute changed files from '$DIFF_BASE'" >&2
    return 1
  fi
  if [ "${GITHUB_ACTIONS:-false}" != true ]; then
    CHANGED="$({
      printf '%s\n' "$CHANGED"
      git diff --name-only --no-renames HEAD
      git ls-files --others --exclude-standard
    } | sed '/^$/d' | sort -u)"
  fi
  if [ -z "$CHANGED" ]; then echo "    (no changed files)"; fi
  local classified
  if ! classified="$(printf '%s\n' "$CHANGED" | BYQ_CI_DIFF_BASE="$DIFF_BASE" scripts/ci/classify-changes.sh)"; then
    echo "    [FAIL] change-impact classifier failed; no empty-success fallback" >&2
    return 1
  fi
  while IFS='=' read -r key value; do
    case "$key" in
      changed_count|docs|docs_only|architecture|backend|gateway|runtime|mcp|frontend|integration|unknown)
        printf -v "$key" '%s' "$value"
        ;;
      *) echo "    [FAIL] unknown classifier output: $key" >&2; return 1 ;;
    esac
  done <<< "$classified"
  printf '    plan -> docs=%s architecture=%s backend=%s gateway=%s runtime=%s mcp=%s frontend=%s integration=%s unknown=%s\n' \
    "$docs" "$architecture" "$backend" "$gateway" "$runtime" "$mcp" "$frontend" "$integration" "$unknown"
}

want() { # want <check>
  [ "$ALL" -eq 1 ] && return 0
  if [ -n "$ONLY" ]; then
    case ",$ONLY," in *",$1,"*) return 0 ;; *) return 1 ;; esac
  fi
  case "$1" in
    docs)         [ "$docs" = yes ] ;;
    architecture) [ "$architecture" = yes ] ;;
    backend)      [ "$backend" = yes ] ;;
    gateway)      [ "$gateway" = yes ] ;;
    runtime)      [ "$runtime" = yes ] ;;
    mcp)          [ "$mcp" = yes ] ;;
    frontend)     [ "$frontend" = yes ] ;;
    *) return 1 ;;
  esac
}

# ------------------------------------------------------------------- postgres
BYQ_CI_SCOPE="${BYQ_CI_SCOPE:-${GITHUB_RUN_ID:-local}-${GITHUB_RUN_ATTEMPT:-$$}}"
case "$BYQ_CI_SCOPE" in
  .|..|''|*[!A-Za-z0-9_.-]*) echo "invalid CI scope" >&2; exit 2 ;;
esac
CI_PG="byq-ci-postgres-$BYQ_CI_SCOPE"
CI_BACKEND="byq-ci-backend-$BYQ_CI_SCOPE"
CI_PG_NET="byq-ci-network-$BYQ_CI_SCOPE"
CI_PG_VOL="byq-ci-postgres-data-$BYQ_CI_SCOPE"
CI_BACKEND_TEST="byq-ci-backend-test-$BYQ_CI_SCOPE"
CI_GATEWAY_TEST="byq-ci-gateway-test-$BYQ_CI_SCOPE"
CI_RUNTIME_TEST="byq-ci-runtime-test-$BYQ_CI_SCOPE"
CI_MCP_TEST="byq-ci-mcp-test-$BYQ_CI_SCOPE"
CI_COMPOSE_FILES=()
RESOURCES_TOUCHED=0
ACTIVE_CHILD_PID=""
HEAVY_LOCK_HELD=0

cleanup_on_exit() {
  exit_code=$?
  trap - EXIT INT TERM HUP
  if [ "$NO_CLEANUP" -eq 1 ]; then
    echo "CI debug resources retained for scope: $BYQ_CI_SCOPE" >&2
  elif [ "$RESOURCES_TOUCHED" -eq 1 ]; then
    cleanup_args=("--scope=$BYQ_CI_SCOPE" --quiet)
    [ "$KEEP_POSTGRES" -eq 0 ] || cleanup_args+=(--keep-postgres)
    scripts/ci/cleanup-resources.sh "${cleanup_args[@]}" || exit_code=1
  fi
  flush_phase_timing
  printf '[byq-timing] total seconds=%s exit=%s\n' \
    "$(( $(date +%s) - CI_START_EPOCH ))" "$exit_code"
  exit "$exit_code"
}
trap cleanup_on_exit EXIT

terminate_on_signal() {
  code="$1"
  if [ -n "$ACTIVE_CHILD_PID" ]; then
    kill -TERM "$ACTIVE_CHILD_PID" >/dev/null 2>&1 || true
  fi
  exit "$code"
}
trap 'terminate_on_signal 130' INT
trap 'terminate_on_signal 143' TERM HUP

run_interruptible() {
  "$@" &
  ACTIVE_CHILD_PID=$!
  if wait "$ACTIVE_CHILD_PID"; then
    child_status=0
  else
    child_status=$?
  fi
  ACTIVE_CHILD_PID=""
  return "$child_status"
}

prepare_ci_browser() {
  [ "$CI_BROWSER_READY" -eq 1 ] && return 0
  local frontend_dir="$REPO_ROOT/apps/frontend"
  if [ ! -x "$frontend_dir/node_modules/.bin/playwright" ]; then
    if ! run_interruptible bash -c 'cd "$1" && npm ci --no-audit --no-fund' _ "$frontend_dir"; then
      bad "locked Playwright dependency installation"
      return 1
    fi
  fi
  if ! run_interruptible bash -c 'cd "$1" && npx playwright install chromium' _ "$frontend_dir"; then
    bad "Playwright Chromium installation"
    return 1
  fi
  CI_BROWSER_READY=1
}

acquire_heavy_capacity() {
  [ "$HEAVY_LOCK_HELD" -eq 0 ] || return 0
  available_kb="$(awk '/MemAvailable:/ {print $2}' /proc/meminfo)"
  minimum_kb="${BYQ_CI_MIN_AVAILABLE_MEMORY_KB:-3145728}"
  if [ "$available_kb" -lt "$minimum_kb" ]; then
    echo "available memory ${available_kb}KiB is below ${minimum_kb}KiB" >&2
    return 1
  fi
  exec 9>/tmp/byq-ci-heavy.lock
  flock -w "${BYQ_CI_HEAVY_LOCK_TIMEOUT_SECONDS:-900}" 9 || return 1
  HEAVY_LOCK_HELD=1
}

if [ "${GITHUB_ACTIONS:-false}" = true ] && [ "$NO_CLEANUP" -eq 1 ]; then
  echo "--no-cleanup is forbidden in GitHub Actions" >&2
  exit 2
fi

ensure_clean_postgres() {
  RESOURCES_TOUCHED=1
  docker network inspect "$CI_PG_NET" >/dev/null 2>&1 || \
    docker network create --label "byq.ci.scope=$BYQ_CI_SCOPE" "$CI_PG_NET" >/dev/null
  if ! docker inspect "$CI_PG" >/dev/null 2>&1; then
    printf '\n==> postgres: creating clean CI instance (%s)\n' "$CI_PG"
    docker volume create --label "byq.ci.scope=$BYQ_CI_SCOPE" "$CI_PG_VOL" >/dev/null
    docker run -d --name "$CI_PG" --label "byq.ci.scope=$BYQ_CI_SCOPE" --network "$CI_PG_NET" \
      -e POSTGRES_DB=byq_domain -e POSTGRES_USER=byq_app -e POSTGRES_PASSWORD=byq-app-dev \
      -v "$CI_PG_VOL":/var/lib/postgresql/data \
      -v "$REPO_ROOT/infra/postgres/init:/docker-entrypoint-initdb.d:ro" \
      postgres:16-alpine postgres -c max_connections=300 >/dev/null
  fi
  for _ in $(seq 1 30); do
    # The entrypoint's temporary init server listens only on the Unix socket.
    # TCP readiness becomes true after init scripts finish and the final server starts.
    docker exec "$CI_PG" pg_isready -h 127.0.0.1 -U byq_app -d byq_domain >/dev/null 2>&1 && return 0
    sleep 1
  done
  return 1
}
ensure_ci_backend() {
  RESOURCES_TOUCHED=1
  if ! docker inspect "$CI_BACKEND" >/dev/null 2>&1; then
    printf '\n==> backend: starting live MCP contract dependency (%s)\n' "$CI_BACKEND"
    local backend_image
    backend_image="$(ci_image_ref backend)" || return 1
    docker run -d --pull=never --name "$CI_BACKEND" --label "byq.ci.scope=$BYQ_CI_SCOPE" --network "$CI_PG_NET" --network-alias backend \
      -e BYQ_DATABASE_URL="postgresql+psycopg://byq_test:byq-test-dev@$CI_PG:5432/byq_domain_test" \
      -e PYTHONDONTWRITEBYTECODE=1 \
      -v "$REPO_ROOT/services/backend:/app" -w /app \
      -v "$REPO_ROOT/plugins/dsh-byq/registry:/app/plugin-registry:ro" \
      -e BYQ_WEB_EVIDENCE_PROVENANCE_POLICY=/opt/byq-evidence/web-evidence-provenance.json \
      -v "$REPO_ROOT/config/dsh/generated/web-evidence-provenance.json:/opt/byq-evidence/web-evidence-provenance.json:ro" \
      "$backend_image" >/dev/null
  fi
  for _ in $(seq 1 30); do
    docker exec "$CI_BACKEND" python -c \
      "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/healthz', timeout=1)" \
      >/dev/null 2>&1 && return 0
    sleep 1
  done
  docker logs "$CI_BACKEND" >&2 || true
  return 1
}
acp_compose_route_files() {
  # ADR-0110: the single checked-in Compose route selection lives in
  # scripts/release/images.py (ACP_COMPOSE_ROUTE), shared with the release
  # export. The shell never hard-codes a fallback route.
  python3 "$REPO_ROOT/scripts/release/images.py" route
}

acp_route_topology() {
  # ADR-0110: the topology is derived from the single checked-in Compose route,
  # never from an ambient selector or from whether a role tag already exists.
  python3 "$REPO_ROOT/scripts/release/images.py" topology
}

acp_unified_image_tag() {
  # The run-scoped project tag the default single-image route declares.
  python3 "$REPO_ROOT/scripts/release/images.py" acp-image
}

set_ci_compose_files() {
  local route
  if ! route="$(acp_compose_route_files)"; then
    echo "ACP Compose route selection failed; no fallback route is permitted" >&2
    return 1
  fi
  if [ -z "$route" ]; then
    echo "ACP Compose route selection was empty; no fallback route is permitted" >&2
    return 1
  fi
  local -a files=()
  local line
  while IFS= read -r line; do
    # Only absolute, ordered, non-blank route entries from the CLI are accepted.
    # A malformed/blank/relative entry fails closed instead of being dropped.
    if [ -z "$line" ]; then
      echo "ACP Compose route selection contained a blank entry; no fallback route is permitted" >&2
      return 1
    fi
    case "$line" in
      /*) ;;
      *)
        echo "ACP Compose route selection entry is not absolute ($line); no fallback route is permitted" >&2
        return 1
        ;;
    esac
    files+=("$line")
  done <<< "$route"
  if [ "${#files[@]}" -eq 0 ]; then
    echo "ACP Compose route selection was empty; no fallback route is permitted" >&2
    return 1
  fi
  CI_COMPOSE_FILES=("${files[@]}")
  local joined
  joined="$(IFS=:; printf '%s' "${CI_COMPOSE_FILES[*]}")"
  export COMPOSE_FILE="$joined"
}

acp_compose() {
  local -a compose_args=()
  local file
  for file in "${CI_COMPOSE_FILES[@]}"; do compose_args+=(-f "$file"); done
  python3 "$REPO_ROOT/scripts/dsh/acp_build.py" -- docker compose "${compose_args[@]}" "$@"
}

release_image_services() {
  python3 -c 'import sys; sys.path.insert(0, "scripts/release"); import images; print("\n".join(images.SERVICES))'
}

prepare_ci_compose_env() {
  # Every CI Compose command uses the managed ACP base+override entry point.
  # The helper resolves ACP build selectors and clears ambient DSH build inputs.
  set_ci_compose_files || return 1
  export COMPOSE_DISABLE_ENV_FILE=1 COMPOSE_ENV_FILES=/dev/null COMPOSE_PROFILES=""
  export COMPOSE_PROJECT_NAME="byq-ci-stack-$BYQ_CI_SCOPE"
  export BYQ_PRODUCT_NETWORK_NAME="byq-ci-product-$BYQ_CI_SCOPE"
  export BYQ_SIGNAL_SANDBOX_NETWORK_NAME="byq-ci-signal-sandbox-$BYQ_CI_SCOPE"
  export BYQ_POSTGRES_VOLUME_NAME="byq-ci-postgres-$BYQ_CI_SCOPE"
  export BYQ_DOMAIN_VOLUME_NAME="byq-ci-domain-$BYQ_CI_SCOPE"
  export BYQ_ML_MODEL_VOLUME_NAME="byq-ci-ml-model-$BYQ_CI_SCOPE"
  export BYQ_DSH_SESSIONS_VOLUME_NAME="byq-ci-dsh-sessions-$BYQ_CI_SCOPE"
  export BYQ_WORKFLOW_TRACES_VOLUME_NAME="byq-ci-workflow-traces-$BYQ_CI_SCOPE"
  export BYQ_ACP_JUDGMENT_NETWORK_NAME="$COMPOSE_PROJECT_NAME-acp-judgment"
  export BYQ_ACP_PRODUCT_SESSIONS_VOLUME_NAME="$COMPOSE_PROJECT_NAME-acp-product-sessions"
  export BYQ_ACP_APPROVAL_RECEIPTS_VOLUME_NAME="$COMPOSE_PROJECT_NAME-acp-approval-receipts"
  export BYQ_ACP_PRODUCT_STATE_VOLUME_NAME="$COMPOSE_PROJECT_NAME-acp-product-state"
  export BYQ_ACP_PRODUCT_CONTROL_VOLUME_NAME="$COMPOSE_PROJECT_NAME-acp-product-control"
  export BYQ_ACP_JUDGMENT_SESSIONS_VOLUME_NAME="$COMPOSE_PROJECT_NAME-acp-judgment-sessions"
  export BYQ_ACP_RUNNER_CONTROL_VOLUME_NAME="$COMPOSE_PROJECT_NAME-acp-runner-control"
  export BYQ_ACP_RUNNER_STATE_VOLUME_NAME="$COMPOSE_PROJECT_NAME-acp-runner-state"
  # An empty host-port asks Docker to allocate an available loopback port.
  # Explicit bindings remain available for local debugging.
  export BYQ_FRONTEND_BIND="${BYQ_CI_FRONTEND_BIND:-127.0.0.1:0}"
  export BYQ_GATEWAY_BIND="${BYQ_CI_GATEWAY_BIND:-127.0.0.1:0}"
  export BYQ_POSTGRES_VOLUME_EXTERNAL=false
  export POSTGRES_DB=byq_domain POSTGRES_USER=byq_app POSTGRES_PASSWORD=byq-app-dev
  export BYQ_DATABASE_URL=postgresql+psycopg://byq_app:byq-app-dev@postgres:5432/byq_domain
  export BYQ_MCP_TOKEN=ci-mcp-test-only BYQ_PRODUCT_TOKEN=ci-product-test-only
  export BYQ_RUNTIME_AUTHORITY_TOKEN=ci-runtime-authority-test-only
  export BYQ_RUNTIME_JUDGMENT_TOKEN=ci-runtime-judgment-test-only
  export BYQ_CREDENTIAL_KEYRING='{"ci-v1":"AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA"}'
  export BYQ_CREDENTIAL_ACTIVE_KEY_ID=ci-v1
  export BYQ_CREDENTIAL_RESOLVER_TOKEN=ci-credential-resolver-test-only
  export BYQ_PLUGIN_DEPLOYMENT_TOKEN=ci-plugin-test-only
  export BYQ_FEEDBACK_HUB_RELAY_TOKEN=ci-relay-test-only
  export DEEPSEEK_API_KEY="" OPENCODE_API_KEY="" TUSHARE_TOKEN="" BYQ_FEEDBACK_GITHUB_TOKEN=""
  export BYQ_FEEDBACK_HUB_URL=""
  # Fixed test-only inputs for the merged ACP Compose configuration.
  export BYQ_ACP_PRODUCT_WORKSPACE_ID="${BYQ_CI_ACP_WORKSPACE_ID:-workspace_ciacp000000000000000000000000000}"
  export BYQ_ACP_PRODUCT_RUNNER_CONTROL_SECRET=ci-acp-product-runner-secret-000000000000000000000000000000
  export BYQ_MCP_ACP_DISCOVERY_TOKEN=ci-acp-discovery-token-000000000000000000000000000000000
  export BYQ_MCP_ACP_SIGNING_KEY=ci-acp-signing-key-00000000000000000000000000000000000
  export BYQ_MCP_ACP_JUDGMENT_SIGNING_KEY=ci-acp-judgment-signing-key-000000000000000000000000000
  export BYQ_ACP_JUDGMENT_RUNNER_CONTROL_SECRET=ci-acp-judgment-runner-secret-000000000000000000000000000000
  export BYQ_MCP_ACP_JUDGMENT_PROOF_TOKEN=ci-acp-judgment-proof-token-0000000000000000000000000000000
  export BYQ_MCP_BACKEND_PROOF_TOKEN=ci-mcp-backend-proof-token-0000000000000000000000000000000
  export BYQ_GATEWAY_SERVICE_TOKEN=ci-gateway-service-token-00000000000000000000000000000000
  export BYQ_DSH_PROVIDER=opencode-go-chat BYQ_DSH_MODEL=deepseek-v4.1-flash
  # ADR-0110: the ACP release topology is derived from the single checked-in
  # Compose route (images.py ACP_COMPOSE_ROUTE) selected by
  # set_ci_compose_files, never from an ambient selector. The adopted default
  # route declares one shared unified build/image; build_test_images builds it
  # once and aliases the one image to the three role tags.
  # SDK rollback artifacts remain offline-only; ambient selectors cannot choose
  # a legacy runtime Dockerfile, compatibility release or session root.
  unset BYQ_DSH_RUNTIME_DOCKERFILE BYQ_DSH_COMPATIBILITY_RELEASE BYQ_DSH_SESSION_ROOT DSH_SESSION_ROOT
  export BYQ_DSH_COMPOSITION=/opt/byq/profiles/byq-product.patch.yml
  export BYQ_WEB_EVIDENCE_PROVENANCE_POLICY=/app/qualified-web-evidence-provenance.json
  export BYQ_PLUGIN_REGISTRY_PATH=/app/plugin-registry/product-plugins.json
  export BYQ_BOOTSTRAP_ADMIN_USERNAME="${BYQ_CI_BOOTSTRAP_ADMIN_USERNAME:-ci-admin}"
  export BYQ_BOOTSTRAP_ADMIN_PASSWORD="${BYQ_CI_BOOTSTRAP_ADMIN_PASSWORD:-ci-bootstrap-test-only}"
  export BYQ_E2E_ADMIN_USERNAME="$BYQ_BOOTSTRAP_ADMIN_USERNAME"
  export BYQ_E2E_ADMIN_PASSWORD="$BYQ_BOOTSTRAP_ADMIN_PASSWORD"
  export BYQ_GOLDEN_OWNER_USERNAME="$BYQ_BOOTSTRAP_ADMIN_USERNAME"
  export BYQ_GOLDEN_OWNER_PASSWORD="$BYQ_BOOTSTRAP_ADMIN_PASSWORD"
  export BYQ_GOLDEN_OTHER_USERNAME="${BYQ_CI_GOLDEN_OTHER_USERNAME:-ci-user}"
  export BYQ_GOLDEN_OTHER_PASSWORD="${BYQ_CI_GOLDEN_OTHER_PASSWORD:-ci-user-test-only}"
}

ci_image() {
  # Compose's default build image name, scoped to this run/attempt.
  printf '%s-%s' "$COMPOSE_PROJECT_NAME" "$1"
}

# Immutable image ids captured once, immediately after the run-scoped build.
# Later container runs must reference these captured ids: a missing id is a hard
# failure, never a silent fallback to the mutable run-scoped tag, and every
# run-scoped run uses --pull=never so it can never resolve a stale registry image.
# Because a "$(ci_image_ref ...)" substitution used as a Docker argument does not
# propagate failure to the enclosing command, callers MUST capture the id with
# explicit failure propagation (see the check_* functions) before running Docker.
declare -A CI_IMAGE_IDS=()
ci_image_ref() {
  local service="$1" image_id
  image_id="${CI_IMAGE_IDS[$service]:-}"
  if [ -z "$image_id" ]; then
    printf 'run-scoped image id for %s was not captured; refusing a mutable tag\n' "$service" >&2
    return 1
  fi
  printf '%s' "$image_id"
}

# Run/attempt-scoped manifest of the exact captured image ids, consumed by the
# independent always-cleanup process so a dangling image (tag lost but id still
# present) is removed and verified. Path is strictly isolated by BYQ_CI_SCOPE.
ci_image_manifest_path() {
  printf '%s' "$REPO_ROOT/.ci-artifacts/$BYQ_CI_SCOPE/image-ids.env"
}

build_test_images() {
  local services=() build_services=() filtered=() service image_id manifest tmp
  local acp_topology="" acp_unified_image="" acp_shared_id="" acp_role_in_services=0
  # These checks validate archived SDK rollback metadata/projections offline;
  # they do not select an SDK build or qualify the ACP image batch.
  python3 scripts/dsh/release.py check --historical-inputs || return 1
  python3 scripts/dsh/promotion.py check || return 1
  # Explicit propagation: errexit is suppressed while main runs this function
  # under `if !`, so a bare call could ignore a route failure and reach Docker.
  prepare_ci_compose_env || return 1
  if [ "$WITH_SMOKE" -eq 1 ] || [ "$WITH_DSH_WEB" -eq 1 ]; then
    local service_list
    service_list="$(release_image_services)" || return 1
    mapfile -t services <<< "$service_list"
    [ "${#services[@]}" -eq 17 ] || return 1
  else
    if want backend || want mcp || want runtime; then services+=(backend); fi
    if want gateway; then services+=(gateway); fi
    if want runtime; then services+=(runtime-adapter); fi
    if want mcp || want runtime; then services+=(mcp); fi
  fi
  [ "${#services[@]}" -gt 0 ] || return 0
  build_services=("${services[@]}")
  # ADR-0110: the topology is derived from the single checked-in Compose route,
  # never from an ambient selector and never from whether a role tag already
  # exists. A missing or unknown topology fails closed; per-role compatibility
  # is only decided by the explicit actual route.
  for service in "${services[@]}"; do
    case "$service" in
      runtime-adapter|acp-product-runner|acp-judgment-runner) acp_role_in_services=1 ;;
    esac
  done
  if [ "$acp_role_in_services" -eq 1 ]; then
    acp_topology="$(acp_route_topology)" || return 1
    case "$acp_topology" in
      single-image|per-role-image) ;;
      *)
        echo "ACP Compose topology is missing or unknown: '${acp_topology}'" >&2
        return 1 ;;
    esac
    if [ "$acp_topology" = "single-image" ]; then
      acp_unified_image="$(acp_unified_image_tag)" || return 1
      # One ACP build: runtime-adapter is the single build target; the two extra
      # role services are never built independently under one shared image.
      for service in "${build_services[@]}"; do
        case "$service" in
          acp-product-runner|acp-judgment-runner) continue ;;
        esac
        filtered+=("$service")
      done
      build_services=("${filtered[@]}")
    fi
  fi
  step "build: selected run-scoped images (cache allowed, stale fallback forbidden)"
  RESOURCES_TOUCHED=1
  acquire_heavy_capacity || return 1
  if [ "${BYQ_CI_GHA_CACHE:-0}" = 1 ]; then
    run_interruptible python3 "$REPO_ROOT/scripts/dsh/acp_build.py" -- \
      python3 "$REPO_ROOT/scripts/ci/build-images.py" "${build_services[@]}" || return 1
  else
    run_interruptible acp_compose build "${build_services[@]}" || return 1
  fi
  if [ "$acp_role_in_services" -eq 1 ] && [ "$acp_topology" = "single-image" ]; then
    # Capture THIS run's built shared immutable id, then unconditionally alias
    # that exact immutable id to every requested role's run-scoped tag. The tag
    # source is the captured id, never the mutable unified tag, so a tag replaced
    # between inspect and alias can never redirect the role tags. A pre-existing
    # role tag is never trusted: the capture below asserts every role equals the
    # shared id.
    acp_shared_id="$(docker image inspect "$acp_unified_image" --format '{{.Id}}')" || return 1
    for service in "${services[@]}"; do
      case "$service" in
        runtime-adapter|acp-product-runner|acp-judgment-runner)
          docker tag "$acp_shared_id" "$(ci_image "$service")" || return 1 ;;
      esac
    done
  fi
  for service in "${services[@]}"; do
    printf '    image identity -> service=%s tag=%s id=' "$service" "$(ci_image "$service")"
    image_id="$(docker image inspect "$(ci_image "$service")" --format '{{.Id}}')" || return 1
    if [ "$acp_topology" = "single-image" ]; then
      case "$service" in
        runtime-adapter|acp-product-runner|acp-judgment-runner)
          if [ "$image_id" != "$acp_shared_id" ]; then
            echo "ACP role $service captured $image_id, not the built shared image $acp_shared_id" >&2
            return 1
          fi ;;
      esac
    fi
    CI_IMAGE_IDS["$service"]="$image_id"
    printf '%s\n' "$image_id"
  done
  manifest="$(ci_image_manifest_path)"
  tmp="$manifest.tmp.$$"
  mkdir -p "$(dirname "$manifest")"
  : > "$tmp"
  for service in "${services[@]}"; do
    printf '%s=%s\n' "$service" "${CI_IMAGE_IDS[$service]}" >> "$tmp"
  done
  mv -f "$tmp" "$manifest"
}
resolve_ci_compose_urls() {
  local frontend_address gateway_address
  frontend_address="$(acp_compose port frontend 80)"
  gateway_address="$(acp_compose port gateway 8100)"
  test -n "$frontend_address"
  test -n "$gateway_address"
  export BYQ_REAL_BASE_URL="http://$frontend_address"
  export BYQ_SMOKE_GATEWAY_URL="http://$gateway_address"
  printf '    isolated endpoints -> frontend=%s gateway=%s\n' \
    "$BYQ_REAL_BASE_URL" "$BYQ_SMOKE_GATEWAY_URL"
}
wait_for_product_ready() {
  local attempt
  for attempt in $(seq 1 30); do
    if curl --fail --silent --show-error --max-time 2 \
        "$BYQ_SMOKE_GATEWAY_URL/readyz" >/dev/null 2>&1; then
      return 0
    fi
    sleep 1
  done
  echo "    [FAIL] Product API was not externally ready after backend restart" >&2
  return 1
}

# ------------------------------------------------------------------- checks
check_hygiene() {
  step "hygiene: git diff --check"
  if [ "${GITHUB_ACTIONS:-false}" = true ]; then
    hygiene_command=(git diff --check "$DIFF_BASE" HEAD)
  else
    hygiene_command=(git diff --check "$DIFF_BASE")
  fi
  if "${hygiene_command[@]}"; then ok "git diff --check"; else bad "git diff --check"; fi
}

check_docs() {
  step "docs: changed Markdown links and structure"
  if scripts/ci/check-docs.py --base="$DIFF_BASE"; then ok "docs checks"; else bad "docs checks"; fi
}

check_architecture() {
  step "architecture: unittest"
  if python3 -m unittest discover -s tests -p 'test_*.py'; then
    ok "architecture tests"; else bad "architecture tests"; fi
}

check_backend() {
  step "backend: pytest against clean postgres"
  ensure_clean_postgres || { bad "clean postgres"; return; }
  RESOURCES_TOUCHED=1
  local backend_image
  if ! backend_image="$(ci_image_ref backend)"; then
    bad "run-scoped backend image id was not captured; refusing a mutable tag"
    return
  fi
  # Every test module runs once. Three independent databases keep committed
  # writes and schema resets isolated while allowing the complete suite to run
  # concurrently on the same exact Backend image.
  if run_interruptible python3 scripts/ci/run_backend_shards.py \
      --repo-root "$REPO_ROOT" --scope "$BYQ_CI_SCOPE" --network "$CI_PG_NET" \
      --postgres "$CI_PG" --image "$backend_image"; then
    ok "backend tests"; else bad "backend tests"; fi
  # Deferred-reset isolation regression: the same schema-isolation tests run in
  # a fixed-seed shuffled order, proving per-test cleanup is order-independent.
  if run_interruptible docker run --pull=never --rm --name "$CI_BACKEND_TEST" --label "byq.ci.scope=$BYQ_CI_SCOPE" --network "$CI_PG_NET" \
      -e BYQ_DATABASE_URL="postgresql+psycopg://byq_test:byq-test-dev@$CI_PG:5432/byq_domain_test" \
      -e BYQ_TEST_SHUFFLE_SEED=1 -e PYTHONDONTWRITEBYTECODE=1 \
      -v "$REPO_ROOT/services/backend:/app" -w /app \
      -v "$REPO_ROOT/workers:/app/workers:ro" \
      -v "$REPO_ROOT/plugins/dsh-byq/registry:/app/plugin-registry:ro" \
      "$backend_image" python -m pytest -q -p no:cacheprovider \
      tests/test_schema_isolation.py; then
    ok "backend schema isolation (shuffled)"; else bad "backend schema isolation (shuffled)"; fi
  if [ -d "$REPO_ROOT/workers/feedback-hub-relay/tests" ]; then
    if run_interruptible docker run --pull=never --rm --name "$CI_BACKEND_TEST" --label "byq.ci.scope=$BYQ_CI_SCOPE" \
        -e PYTHONDONTWRITEBYTECODE=1 -v "$REPO_ROOT/workers/feedback-hub-relay:/relay:ro" -w /relay \
        -v "$REPO_ROOT/workers/feedback_http_deadline.py:/opt/byq-worker-http/feedback_http_deadline.py:ro" \
        -e PYTHONPATH=/opt/byq-worker-http:/app \
        "$backend_image" python -m pytest -q -p no:cacheprovider tests; then
      ok "feedback hub relay tests"; else bad "feedback hub relay tests"; fi
  fi
}

check_cloudflare_feedback_hub() {
  step "central feedback hub: Cloudflare workerd tests and deploy dry-run"
  if (
    # Wrangler imports matching process.env keys as bindings. Product's empty
    # publisher configuration must not override the Hub's fixed repository/test secrets.
    for name in ${!BYQ_FEEDBACK_@}; do unset "$name"; done
    cd "$REPO_ROOT/deploy/feedback-hub-cloudflare"
    npm ci --ignore-scripts --no-audit --no-fund --legacy-peer-deps \
      && npm run check \
      && npm run dry-run
  ); then
    ok "Cloudflare feedback hub tests and bundles"
  else
    bad "Cloudflare feedback hub tests and bundles"
  fi
}

check_gateway() {
  step "gateway: pytest (mocked backend)"
  RESOURCES_TOUCHED=1
  local gateway_image
  if ! gateway_image="$(ci_image_ref gateway)"; then
    bad "run-scoped gateway image id was not captured; refusing a mutable tag"
    return
  fi
  if run_interruptible docker run --rm --pull=never --name "$CI_GATEWAY_TEST" --label "byq.ci.scope=$BYQ_CI_SCOPE" -e PYTHONDONTWRITEBYTECODE=1 \
      -v "$REPO_ROOT/services/gateway:/app" \
      -v "$REPO_ROOT/scripts/evidence/phase48-product-golden.py:/app/tests/phase48-product-golden.py:ro" \
      -v "$REPO_ROOT/packages:/app/packages" -w /app \
      -e BYQ_PHASE48_GOLDEN_SCRIPT_PATH=/app/tests/phase48-product-golden.py \
      "$gateway_image" python -m pytest -q -p no:cacheprovider \
      --durations=10 --durations-min=1.0; then
    ok "gateway tests"; else bad "gateway tests"; fi
}

check_runtime() {
  step "runtime-adapter: pytest"
  local mcp_image runtime_image
  if ! mcp_image="$(ci_image_ref mcp)"; then
    bad "run-scoped mcp image id was not captured; refusing a mutable tag"
    return
  fi
  if ! runtime_image="$(ci_image_ref runtime-adapter)"; then
    bad "run-scoped runtime-adapter image id was not captured; refusing a mutable tag"
    return
  fi
  if run_interruptible docker run --rm --pull=never --label "byq.ci.scope=$BYQ_CI_SCOPE" --network none \
      -v "$REPO_ROOT/plugins/dsh-byq/runtime:/opt/byq/runtime:ro" \
      "$mcp_image" sh -ec '
        for spec in /opt/byq/runtime/*.test.js; do
          case "$spec" in */byq-pdf-*) ;; *) set -- "$@" "$spec";; esac
        done
        node --test "$@"
      '; then
    ok "runtime helper contracts"; else bad "runtime helper contracts"; fi
  # The PDF helpers resolve the official DSH SDK and parser from this image.
  if run_interruptible docker run --rm --pull=never --label "byq.ci.scope=$BYQ_CI_SCOPE" --network none \
      -v "$REPO_ROOT/plugins/dsh-byq/runtime:/opt/byq/runtime:ro" \
      --entrypoint /bin/sh "$runtime_image" -ec 'node --test /opt/byq/runtime/byq-pdf-*.test.js'; then
    ok "PDF runtime helper contracts"; else bad "PDF runtime helper contracts"; fi
  RESOURCES_TOUCHED=1
  if run_interruptible docker run --rm --pull=never --name "$CI_RUNTIME_TEST" --label "byq.ci.scope=$BYQ_CI_SCOPE" --network none -e PYTHONDONTWRITEBYTECODE=1 \
      -e BYQ_F6_BACKEND_SOURCE_PATH=/app/backend/research_continuation.py \
      -v "$REPO_ROOT/services/backend/app/research_continuation.py:/app/backend/research_continuation.py:ro" \
      -v "$REPO_ROOT/services/runtime-adapter:/app" \
      -v "$REPO_ROOT/packages:/app/packages" -w /app \
      -v "$REPO_ROOT/plugins/dsh-byq/runtime:/opt/byq/runtime:ro" \
      -v "$REPO_ROOT/plugins/dsh-byq/skills:/opt/dsh/bundles/dsh-byq/skills:ro" \
      --entrypoint /opt/byq-venv/bin/python3 "$runtime_image" -m pytest -q -p no:cacheprovider \
      --durations=10 --durations-min=1.0; then
    ok "runtime-adapter tests"; else bad "runtime-adapter tests"; fi
}

check_mcp() {
  step "mcp: component tests (tsc build + in-container server)"
  ensure_clean_postgres || { bad "clean postgres for MCP"; return; }
  ensure_ci_backend || { bad "live backend for MCP"; return; }
  # A successful domain write needs a real isolated user/workspace, not the
  # deliberately invalid identities used by the original read/error-only tests.
  local contract_workspace mcp_image
  if ! contract_workspace="$(docker exec "$CI_BACKEND" python -c 'from tests.workspace_helpers import trusted_agent_context; print(trusted_agent_context("mcp-contract")["x-byq-workspace-id"])')"; then
    bad "MCP workspace fixture"; return
  fi
  if ! mcp_image="$(ci_image_ref mcp)"; then
    bad "run-scoped mcp image id was not captured; refusing a mutable tag"
    return
  fi
  # Mount only sources so the image's complete node_modules/dist stay intact;
  # run as root so tsc can rewrite /app/dist; start the MCP server in-container
  # because the contract test connects to a live 127.0.0.1:8300 endpoint.
  RESOURCES_TOUCHED=1
  if run_interruptible docker run --rm --pull=never --name "$CI_MCP_TEST" --label "byq.ci.scope=$BYQ_CI_SCOPE" --network "$CI_PG_NET" -u 0 \
      -e BYQ_MCP_TOKEN=ci-phase5-test-only \
      -e BYQ_BACKEND_URL=http://backend:8000 \
      -e MCP_URL=http://127.0.0.1:8300/mcp/v1 \
      -e BYQ_MCP_CONTRACT_OWNER=mcp-contract \
      -e BYQ_MCP_CONTRACT_WORKSPACE="$contract_workspace" \
      -v "$REPO_ROOT/services/mcp/src:/app/src" \
      -v "$REPO_ROOT/services/mcp/tests:/app/tests" \
      -v "$REPO_ROOT/services/mcp/package.json:/app/package.json" \
      -v "$REPO_ROOT/services/mcp/tsconfig.json:/app/tsconfig.json" \
      -w /app "$mcp_image" \
      sh -ec 'npm run build; node dist/src/server.js >/tmp/byq-mcp-server.log 2>&1 & server_pid=$!; trap "kill $server_pid >/dev/null 2>&1 || true" EXIT; sleep 3; npm run test:component'; then
    ok "mcp tests"; else bad "mcp tests"; fi
}

check_frontend() {
  step "frontend: npm ci + build + vitest (locked local node toolchain)"
  if ( cd apps/frontend && npm ci --no-audit --no-fund ); then
    ok "frontend locked install"; else bad "frontend locked install"; return; fi
  if ( cd apps/frontend && npm run build ); then
    ok "frontend build"; else bad "frontend build"; fi
  if ( cd apps/frontend && npm run test ); then
    ok "frontend unit tests"; else bad "frontend unit tests"; fi
  if ( cd apps/frontend && npm audit --audit-level=high ); then
    ok "frontend dependency audit"; else bad "frontend dependency audit"; fi
  if [ "$WITH_E2E" -eq 1 ]; then
    if ( cd apps/frontend && npx playwright install chromium && npm run test:e2e:mocked -- \
        --output "$REPO_ROOT/.ci-artifacts/$BYQ_CI_SCOPE/mocked-e2e" ); then
      ok "frontend mocked UI e2e"; else bad "frontend mocked UI e2e"; fi
  fi
}

check_smoke() {
  step "smoke: isolated full compose stack"
  RESOURCES_TOUCHED=1
  if ! acquire_heavy_capacity; then
    bad "heavy-CI resource preflight/lock"
    return
  fi
  if ! prepare_ci_compose_env; then
    bad "isolated compose route selection"
    return 1
  fi
  if ! run_interruptible acp_compose pull postgres; then
    bad "isolated compose Postgres image pull"
    return 1
  fi
  if ! run_interruptible acp_compose up -d --pull never --no-build --wait; then
    acp_compose logs --no-color || true
    bad "isolated compose startup"
    return
  fi
  if ! resolve_ci_compose_urls; then
    bad "isolated compose endpoint discovery"
    return
  fi
  local evidence_dir="$REPO_ROOT/.ci-artifacts/$BYQ_CI_SCOPE"
  mkdir -p "$evidence_dir"
  local workspace_receipt="$evidence_dir/acp-workspace-binding.json"
  if ! BYQ_GOLDEN_ORIGIN="$BYQ_SMOKE_GATEWAY_URL" \
      scripts/evidence/phase48-product-golden.py --workspace-receipt > "$workspace_receipt"; then
    bad "authenticated ACP Product workspace receipt"
    return
  fi
  local product_workspace_id
  if ! product_workspace_id="$(python3 - "$workspace_receipt" "$BYQ_GOLDEN_OWNER_USERNAME" <<'PYCODE'
import json
import re
import sys
from pathlib import Path

receipt = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
workspace = receipt.get("workspace")
if (receipt.get("schema_version") != "byq-ci-acp-workspace-binding.v1"
        or receipt.get("username") != sys.argv[2]
        or not isinstance(workspace, dict)
        or workspace.get("contract") != "personal-workspace.v1"
        or workspace.get("kind") != "personal"
        or workspace.get("role") != "owner"
        or not isinstance(workspace.get("workspace_id"), str)
        or not re.fullmatch(r"workspace_[0-9a-f]{32}", workspace["workspace_id"])):
    raise SystemExit("workspace receipt failed its binding contract")
print(workspace["workspace_id"])
PYCODE
  )"; then
    bad "authenticated ACP Product workspace receipt validation"
    return
  fi
  export BYQ_ACP_PRODUCT_WORKSPACE_ID="$product_workspace_id"
  if ! run_interruptible acp_compose up -d --pull never --no-build --force-recreate --no-deps --wait \
      acp-product-runner runtime-adapter; then
    bad "ACP Product workspace runner rebinding"
    return
  fi
  local service captured_image container_id running_image
  for service in acp-product-runner runtime-adapter; do
    if ! captured_image="$(ci_image_ref "$service")"; then
      bad "run-scoped $service image identity was not captured"
      return
    fi
    if ! container_id="$(acp_compose ps -q "$service")" || [ -z "$container_id" ]; then
      bad "rebound $service container is unavailable"
      return
    fi
    if ! running_image="$(docker inspect "$container_id" --format '{{.Image}}')" \
        || [ "$running_image" != "$captured_image" ]; then
      bad "rebound $service does not use its captured run-scoped image"
      return
    fi
  done
  if run_interruptible python3 "$REPO_ROOT/scripts/dsh/acp_build.py" -- bash ./tests/smoke/run.sh; then
    ok "full smoke"; else bad "full smoke"; fi
  if acp_compose cp scripts/evidence/phase67-seed.py backend:/tmp/phase67-seed.py >/dev/null \
    && acp_compose exec -T backend python /tmp/phase67-seed.py; then
    ok "Phase 67 validated index fixture"; else bad "Phase 67 validated index fixture"; fi
  if acp_compose cp scripts/evidence/phase70-seed.py backend:/tmp/phase70-seed.py >/dev/null \
    && acp_compose exec -T backend python /tmp/phase70-seed.py; then
    ok "Phase 70 multi-index catalogue fixture"; else bad "Phase 70 multi-index catalogue fixture"; fi
  if acp_compose cp scripts/evidence/phase68-seed.py backend:/tmp/phase68-seed.py >/dev/null \
    && acp_compose exec -T backend python /tmp/phase68-seed.py; then
    ok "Phase 68 dynamic inputs fixture"; else bad "Phase 68 dynamic inputs fixture"; fi
  if acp_compose cp scripts/evidence/phase74-seed.py backend:/tmp/phase74-seed.py >/dev/null \
    && acp_compose exec -T backend python /tmp/phase74-seed.py; then
    ok "Phase 74 LightGBM fixture"; else bad "Phase 74 LightGBM fixture"; fi
  if acp_compose cp scripts/evidence/workspace-reset-browser-seed.py backend:/tmp/workspace-reset-browser-seed.py >/dev/null \
    && acp_compose exec -T -e BYQ_RESET_BROWSER_FIXTURE=1 backend python /tmp/workspace-reset-browser-seed.py; then
    ok "ordinary-user successful Reset browser fixture"; else bad "ordinary-user successful Reset browser fixture"; fi
  if acp_compose cp scripts/evidence/f6-permission-seed.py backend:/tmp/f6-permission-seed.py >/dev/null \
    && acp_compose exec -T -e BYQ_F6_FIXTURE=1 backend python /tmp/f6-permission-seed.py; then
    ok "F6 bound-task permission fixture"; else bad "F6 bound-task permission fixture"; fi
  if acp_compose cp scripts/evidence/f2-receipt-seed.py backend:/tmp/f2-receipt-seed.py >/dev/null \
    && acp_compose exec -T -e BYQ_F2_FIXTURE=1 backend python /tmp/f2-receipt-seed.py; then
    ok "F2 original receipt browser fixture"; else bad "F2 original receipt browser fixture"; fi
  if ! prepare_ci_browser; then
    return
  fi
  if ( cd apps/frontend && npm run test:e2e:real -- --output "$REPO_ROOT/.ci-artifacts/$BYQ_CI_SCOPE/real-e2e" ); then
    ok "real Product API browser smoke"; else bad "real Product API browser smoke"; fi
  if BYQ_GOLDEN_ORIGIN="$BYQ_SMOKE_GATEWAY_URL" \
      scripts/evidence/phase74-product-verification.py "$evidence_dir/phase74-identities.json" \
    && acp_compose restart ml-worker >/dev/null \
    && acp_compose up -d --pull never --no-build --wait ml-worker >/dev/null \
    && BYQ_GOLDEN_ORIGIN="$BYQ_SMOKE_GATEWAY_URL" \
      scripts/evidence/phase74-product-verification.py --verify "$evidence_dir/phase74-identities.json"; then
    ok "Phase 74 restart persistence and two-user isolation"; else bad "Phase 74 restart persistence and two-user isolation"; fi
  if BYQ_GOLDEN_ORIGIN="$BYQ_SMOKE_GATEWAY_URL" \
      scripts/evidence/phase90-feedback-verification.py "$evidence_dir/phase90-feedback.json" \
    && acp_compose restart backend >/dev/null \
    && acp_compose up -d --pull never --no-build --wait backend >/dev/null \
    && wait_for_product_ready \
    && BYQ_GOLDEN_ORIGIN="$BYQ_SMOKE_GATEWAY_URL" \
      scripts/evidence/phase90-feedback-verification.py --verify "$evidence_dir/phase90-feedback.json"; then
    ok "Phase 90 feedback restart persistence and two-user isolation"; else bad "Phase 90 feedback restart persistence and two-user isolation"; fi
  if acp_compose cp scripts/evidence/phase48-seed.py backend:/tmp/phase48-seed.py >/dev/null \
    && acp_compose exec -T \
      -e BYQ_GOLDEN_OTHER_USERNAME="$BYQ_GOLDEN_OTHER_USERNAME" \
      -e BYQ_GOLDEN_OTHER_PASSWORD="$BYQ_GOLDEN_OTHER_PASSWORD" \
      backend python /tmp/phase48-seed.py \
    && BYQ_GOLDEN_ORIGIN="$BYQ_SMOKE_GATEWAY_URL" scripts/evidence/phase48-product-golden.py --keyless-acp; then
    ok "ACP keyless Product/business coherence"; else bad "ACP keyless Product/business coherence"; fi
}

check_f6_chain() {
  step "F6: ACP Product/Worker background-completion release fixture"
  local expected_project="byq-ci-stack-$BYQ_CI_SCOPE"
  if [[ "${COMPOSE_PROJECT_NAME:-}" != "$expected_project" ]]; then
    bad "F6 current scoped Compose project guard"
    return
  fi
  local f6_test_image
  if ! f6_test_image="$(ci_image_ref runtime-adapter)"; then
    bad "run-scoped runtime-adapter image id was not captured; refusing a mutable tag"
    return
  fi
  if ! run_interruptible docker run --rm --pull=never --label "byq.ci.scope=$BYQ_CI_SCOPE" \
      --network none -e PYTHONDONTWRITEBYTECODE=1 \
      -e BYQ_F6_DRIVER_PATH=/app/tests/f6-chain-verification.py \
      -e BYQ_F6_FIXTURE_PATH=/app/tests/f6-chain-fixture.py \
      -e BYQ_F6_BACKEND_SOURCE_PATH=/app/backend/research_continuation.py \
      -v "$REPO_ROOT/services/backend/app/research_continuation.py:/app/backend/research_continuation.py:ro" \
      -v "$REPO_ROOT/services/runtime-adapter:/app" -v "$REPO_ROOT/packages:/app/packages" -w /app \
      -v "$REPO_ROOT/scripts/evidence/f6-chain-verification.py:/app/tests/f6-chain-verification.py:ro" \
      -v "$REPO_ROOT/scripts/evidence/f6-chain-fixture.py:/app/tests/f6-chain-fixture.py:ro" \
      --entrypoint /opt/byq-venv/bin/python3 "$f6_test_image" -m pytest -q -p no:cacheprovider tests/test_f6_synthetic_runtime_contract.py; then
    bad "F6 offline ACP provider, settlement, and audit contracts"
    return
  fi
  ok "F6 offline ACP provider, settlement, and audit contracts"
  if ! prepare_ci_browser; then
    return
  fi
  if ! run_interruptible python3 "$REPO_ROOT/scripts/evidence/acp-f6-release-fixture.py"; then
    bad "F6 ACP Product/Worker background-completion release fixture"
    return
  fi
  ok "F6 ACP Product/Worker background-completion release fixture"
}

check_dsh_web() {
  step "dsh-web: diagnostic profile"
  RESOURCES_TOUCHED=1
  if ! prepare_ci_compose_env; then
    bad "dsh-web compose route selection"
    return 1
  fi
  CI_COMPOSE_FILES+=("$REPO_ROOT/compose.dsh-web.yml")
  COMPOSE_FILE="$(IFS=:; printf '%s' "${CI_COMPOSE_FILES[*]}")"
  export COMPOSE_FILE
  if ! acquire_heavy_capacity; then
    bad "heavy-CI resource preflight/lock"
    return
  fi
  if ! run_interruptible acp_compose --profile dsh-web build dsh; then
    bad "dsh-web build; stale fallback forbidden"
    return
  fi
  if ! run_interruptible acp_compose --profile dsh-web up -d --pull never --no-build --wait; then
    bad "dsh-web startup"
    return
  fi
  if run_interruptible ./tests/smoke/run-dsh-web.sh; then ok "dsh-web smoke"; else bad "dsh-web smoke"; fi
}

# ------------------------------------------------------------------- main
# Allow contract tests to exercise functions with fake Docker, without running CI.
if [[ "${BASH_SOURCE[0]}" != "$0" ]]; then return 0; fi
compute_changed
if [ "${BYQ_CI_COMPONENT_ONLY:-0}" = 1 ]; then integration=no; fi
if [ "$ALL" -eq 1 ] || [ "$INTEGRATION_ONLY" -eq 1 ]; then integration=yes; fi

if [ "$AUTO_SMOKE" -eq 1 ] && [ "$integration" = yes ]; then
  WITH_SMOKE=1
fi

printf '    execution -> all=%s e2e=%s smoke=%s dsh_web=%s\n' \
  "$ALL" "$WITH_E2E" "$WITH_SMOKE" "$WITH_DSH_WEB"
if [ "$PLAN_ONLY" -eq 1 ]; then
  exit 0
fi

if ! build_test_images; then
  bad "image build/identity gate; tests must not reuse old images"
  exit 1
fi

check_hygiene
want docs && check_docs
want architecture && check_architecture
if want backend; then
  check_backend
  check_cloudflare_feedback_hub
fi
want gateway && check_gateway
want runtime && check_runtime
want mcp && check_mcp
want frontend && check_frontend
[ "$WITH_SMOKE" -eq 1 ] && check_smoke
if [ "$WITH_SMOKE" -eq 1 ] && [ "$integration" = yes ] && { want runtime || [ "$INTEGRATION_ONLY" -eq 1 ]; }; then check_f6_chain; fi
[ "$WITH_DSH_WEB" -eq 1 ] && check_dsh_web

printf '\n=============================\n'
if [ "$FAIL" -gt 0 ]; then
  printf 'Local CI: %d passed, %d FAILED\n' "$PASS" "$FAIL"
  exit 1
fi
if [ "$RETAIN_U6_ARTIFACTS" -eq 1 ]; then
  python3 scripts/dsh/retain_u6_ci_images.py --scope "$BYQ_CI_SCOPE" || exit 1
fi
if [ "$RELEASE_ARTIFACTS" -eq 1 ]; then
  python3 scripts/release/images.py export || exit 1
fi
printf 'Local CI: all %d checks passed\n' "$PASS"
