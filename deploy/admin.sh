#!/usr/bin/env bash
# Run board admin commands on the VM from your laptop. Keys print in YOUR terminal only.
#   ./deploy/admin.sh llmrun keys create --agent muse --role worker
#   ./deploy/admin.sh llmrun keys list
#   ./deploy/admin.sh llmrun keys revoke KEY_ID
#   ./deploy/admin.sh llmrun owner-pair
#   ./deploy/admin.sh llmrun owner-devices --revoke-all
#   ./deploy/admin.sh llmrun backup
set -euo pipefail
VM="${1:?usage: admin.sh VM COMMAND...}"; shift
ARGS="$(printf '%q ' "$@")"
ssh -t "$VM.exe.xyz" "set -a; . ~/.config/llmrun/env; set +a; cd ~/llmrun-mcp && .venv/bin/llmrun-mcp $ARGS"
