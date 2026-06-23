# Evaluation Platform: Creating Team IDs and Management

This document outlines how to manage teams, handle rate limits, and understand caching on the Evaluation Platform (GCP).

## 1. Creating New Team IDs

The platform tracks and evaluates submissions per team. Each team requires a unique UUID (`id`) and a secure token (`token_hash`) stored directly in the live PostgreSQL database (`evaldb`) in the GCP cluster.

**To create a new team:**
Run the provided Bash script from the `Watt-The-Hack-Admin` repository. This script automatically generates a UUID and a secure random token, then inserts them into the live database.

```bash
./scripts/create_team.sh "Team Name"
```

**Example Output:**
```text
✅ Team created successfully!
Share these credentials with the team member:
--------------------------------------------------------
TEAM_ID:    2f8d3b5e-9c1a-4b72-8d9e-1f2a3b4c5d6e
TEAM_TOKEN: token-aB3dE8fG1hJ2
--------------------------------------------------------
```

### Playtesting Best Practices
When playtesting with multiple people, **issue a unique Team ID to each person**. This ensures they don't trip over each other's rate limits and cooldown timers.

---

## 2. Viewing Registered Teams

You can verify which teams exist in the live PostgreSQL database by running the listing script:

```bash
./scripts/list_teams.sh
```

This connects to the `postgres-0` pod in the `eval-platform` namespace and queries the `teams` table, showing the Team ID, Team Name, and Active Status.

---

## 3. Rate Limits & Submission Caps

To prevent abuse on the day of the event, the API gateway enforces several throttles. **These are defined in `eval_platform/config.py`**.

- **`SUBMISSION_COOLDOWN_S`**: A strict cooldown window between submissions per team. (Default: 300 seconds / 5 minutes).
- **`MAX_DAILY_SUBMISSIONS`**: The total allowed submissions per team per UTC calendar day. (Default: 10).
- **`MAX_INFLIGHT_SUBMISSIONS`**: Limits concurrent queued evaluations per team to prevent them from hogging the build/eval queue. (Default: 2).

### Playtesting Configuration
For playtesting, `SUBMISSION_COOLDOWN_S` has been reduced to `0` and `MAX_DAILY_SUBMISSIONS` has been raised to `1000`. 
**Remember to revert these in `config.py` (and redeploy the `eval-gateway` image) before the main event.**

---

## 4. Container Caching Mechanism

The build system leverages an intelligent, hash-based caching mechanism to save compute and cost. 

1. When a submission is received, the Gateway extracts the `requirements.txt` file and computes its `SHA-256` hash.
2. The `build-worker` queries the internal container registry to see if an image tag matching the first 16 characters of that hash (`competition/python-env-cpu:<hash>`) already exists.
3. **If it exists (Cache Hit)**: Kaniko is skipped completely. The worker immediately marks the build as `BUILT` and passes the cached image reference directly to the `eval-worker`.
4. **If it does not exist (Cache Miss)**: A Kaniko Job is spun up to build the Docker image with the new dependencies, which is then pushed to the internal registry for future cache hits.

Because of this, if a team iterates purely on their Python logic (`strategy.py`) without changing their `requirements.txt`, **a new container is NOT built**. The evaluation simply mounts the team's Python logic into the pre-cached environment, meaning zero wasted compute.
