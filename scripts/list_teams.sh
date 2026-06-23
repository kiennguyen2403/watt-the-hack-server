#!/usr/bin/env bash
# list_teams.sh — Query the live GKE PostgreSQL database to list all registered teams and their active status.
set -euo pipefail

echo "Querying live database for teams..."
echo "--------------------------------------------------------"

kubectl exec -n eval-platform postgres-0 -- psql -U eval -d evaldb -c "
SELECT 
    id AS team_id,
    name AS team_name,
    is_active
FROM teams
ORDER BY created_at ASC;
"
