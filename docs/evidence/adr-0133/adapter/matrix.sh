#!/usr/bin/env bash
# Isolated database, MCP and Adapter per role, one immutable runtime image.
set -euo pipefail
export ADAPTER_IMAGE=${1:?immutable qualification image}
[[ $ADAPTER_IMAGE =~ ^sha256:[0-9a-f]{64}$ ]]
for role in market_researcher factor_researcher strategy_researcher backtest_analyst ml_researcher; do
  echo "Testing $role"
  PROBE_ROLE="$role" bash docs/evidence/adr-0133/business-probe.sh adapter
  if [[ ${PROBE_NATIVE:-} == 1 ]]; then
    echo "PASS native $role"
  else
    echo "PASS lifecycle $role"
  fi
done
