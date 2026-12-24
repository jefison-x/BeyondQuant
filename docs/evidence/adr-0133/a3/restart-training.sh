#!/usr/bin/env bash
# Current rc4 qualification uses direct durable training dispatch.
set -euo pipefail
exec bash "$PWD/docs/evidence/adr-0133/a3/direct-training.sh"
