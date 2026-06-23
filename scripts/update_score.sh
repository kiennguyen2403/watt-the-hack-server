#!/usr/bin/env bash
# update_score.sh — Manually override a submission's scenario score and refresh the leaderboard.
set -euo pipefail

if [[ $# -lt 3 ]]; then
  echo "Usage: ./scripts/update_score.sh \"Team Name\" \"scenario_id\" 950000"
  exit 1
fi

TEAM_NAME="$1"
SCENARIO_ID="$2"
NEW_SCORE="$3"

echo "Updating score for '$TEAM_NAME' on '$SCENARIO_ID' to $NEW_SCORE..."

kubectl exec -n eval-platform postgres-0 -- psql -U eval -d evaldb -c "
UPDATE scores 
SET final_score = $NEW_SCORE 
WHERE team_id = (SELECT id FROM teams WHERE name = '$TEAM_NAME') 
  AND scenario_id = '$SCENARIO_ID';
REFRESH MATERIALIZED VIEW leaderboard;
"

echo "Score updated and leaderboard refreshed."
