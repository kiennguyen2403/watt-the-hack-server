#!/usr/bin/env bash
# get_token.sh — Retrieve a team's plaintext token from the database.
set -euo pipefail

TEAM_NAME=${1:-}
if [[ -z "$TEAM_NAME" ]]; then
  echo "Usage: ./scripts/get_token.sh \"Team Name\""
  exit 1
fi

TOKEN=$(kubectl exec -n eval-platform postgres-0 -- psql -U eval -d evaldb -tAc "SELECT token_hash FROM teams WHERE name='$TEAM_NAME';")

if [[ -z "$TOKEN" ]]; then
  echo "Team '$TEAM_NAME' not found."
  exit 1
fi

echo "Team:  $TEAM_NAME"
echo "Token: $TOKEN"
