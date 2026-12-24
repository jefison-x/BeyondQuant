#!/usr/bin/env bash
set -euo pipefail
dir="$PWD/docs/evidence/adr-0133/a3"
tmp=$(mktemp -d "$dir/.funds.XXXXXXXX")
chmod 711 "$tmp"
(cd "$tmp" && exec python3 -B "$dir/fund_stub.py" model.sock) & pid=$!
cleanup(){
  kill "$pid" 2>/dev/null || true
  wait "$pid" 2>/dev/null || true
  if [[ -S "$tmp/model.sock" ]]; then unlink "$tmp/model.sock"; fi
  rmdir "$tmp"
}
trap cleanup EXIT
for i in {1..50}; do [[ -S $tmp/model.sock ]] && break; sleep .1; done
bash "$dir/live.sh" rc4 "$tmp/model.sock" --funds
