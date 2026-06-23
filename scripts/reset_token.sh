#!/usr/bin/env bash
# reset_token.sh — Generate a new token for a team and update the database.
set -euo pipefail

TEAM_NAME=${1:-}
if [[ -z "$TEAM_NAME" ]]; then
  echo "Usage: ./scripts/reset_token.sh \"Team Name\""
  exit 1
fi

TEAM_TOKEN="token-$(head -c 12 /dev/urandom | base64 | tr -dc 'a-zA-Z0-9' | head -c 12)"

kubectl exec -n eval-platform postgres-0 -- psql -U eval -d evaldb -c "
UPDATE teams SET token_hash='$TEAM_TOKEN' WHERE name='$TEAM_NAME';
"

echo "New Token for '$TEAM_NAME': $TEAM_TOKEN"
