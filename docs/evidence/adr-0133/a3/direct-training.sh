#!/usr/bin/env bash
# Offline model only. Stop the model and Adapter before dispatch and restart Gateway.
set -euo pipefail
dir="$PWD/docs/evidence/adr-0133/a3"
tmp=$(mktemp -d "$dir/.training.XXXXXXXX")
chmod 711 "$tmp"
hops=$(mktemp "$dir/.model.XXXXXXXX")
report=$(mktemp "$dir/.report.XXXXXXXX")
(cd "$tmp" && exec python3 -B "$dir/training_stub.py" model.sock) >"$hops" & pid=$!
cleanup(){
  kill "$pid" 2>/dev/null || true
  wait "$pid" 2>/dev/null || true
  if [[ -S "$tmp/model.sock" ]]; then unlink "$tmp/model.sock"; fi
  rmdir "$tmp"
  unlink "$hops"
  unlink "$report"
}
trap cleanup EXIT
for i in {1..50}; do [[ -S $tmp/model.sock ]] && break; sleep .1; done
DIRECT_TRAINING=1 bash "$dir/live.sh" rc4 "$tmp/model.sock" --restart-training | tee "$report"
python3 - "$hops" "$report" <<'PY'
import json, sys
from pathlib import Path
lines=Path(sys.argv[1]).read_text().splitlines()
assert lines == [f"HOP 1 {i}" for i in range(1,5)], lines
rows=[json.loads(line.split(" ",1)[1]) for line in Path(sys.argv[2]).read_text().splitlines()
      if line.startswith("TRAINING_USAGE ")]
assert len(rows)==1
row=rows[0]
assert row["model_calls"]==4 and row["unknown_usage_calls"]==row["unverified_usage_roots"]==0
assert (row["input_tokens"],row["cache_read_tokens"],row["output_tokens"]) == (32,8,20)
print("PASS only four initial model requests, no requests after approval")
PY
