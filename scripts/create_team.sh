#!/usr/bin/env bash
# create_team.sh — Generate a new team credential and insert it into the production database.
set -euo pipefail

if [[ $# -eq 0 ]]; then
  echo "Usage: ./scripts/create_team.sh \"Team Name\""
  exit 1
fi

TEAM_NAME="$1"
TEAM_ID=$(uuidgen | tr '[:upper:]' '[:lower:]')
# Generate a simple 16-character token
TEAM_TOKEN="token-$(head -c 12 /dev/urandom | base64 | tr -dc 'a-zA-Z0-9' | head -c 12)"

echo "Creating team '$TEAM_NAME' in the cluster database..."

# Insert into the database running in the GKE cluster
kubectl exec -n eval-platform postgres-0 -- psql -U eval -d evaldb -c "
INSERT INTO teams (id, name, token_hash, is_active) 
VALUES ('$TEAM_ID', '$TEAM_NAME', '$TEAM_TOKEN', true);
"

echo ""
echo "✅ Team created successfully!"
echo "Share these credentials with the team member:"
echo "--------------------------------------------------------"
echo "TEAM_ID:    $TEAM_ID"
echo "TEAM_TOKEN: $TEAM_TOKEN"
echo "--------------------------------------------------------"
echo "Note: The platform tracks rate limits (cooldowns) per TEAM_ID."
