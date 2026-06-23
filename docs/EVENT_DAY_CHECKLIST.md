# Event Day Checklist

Run top to bottom the morning of the event. Every command is a single line for
Windows PowerShell. **Sections 0–2 are scoring-integrity gates — a mistake here
silently mis-ranks every team. Do them first and verify each one.**

> Audit note (2026-06-04): a full cross-repo audit found several event-day
> landmines. The ones that need a human decision are called out as **⚠ VERIFY**
> below. Don't skip them.

---

## 0. Scoring-integrity gates (CRITICAL — do first, verify each)

### 0a. Reconcile `scenario_baselines` — the live DB is the source of truth

Normalized points = `100 * (naive_cost - raw_cost) / (naive_cost - optimal_cost)`,
looked up by the **public** scenario id the worker records against. A wrong
baseline silently scores teams wrong; for the Gauntlet it's amplified 3x.

The baseline numbers live in **three** places that drift apart:
the live DB table `scenario_baselines` (**authoritative**, what scoring reads),
`infra/k8s/03-configmaps.yaml` (the init/disaster-recovery seed), and
`eval_platform/api/gateway.py` `_DEFAULT_BASELINES` (fallback only).

Print the live table and confirm it matches the values you measured:

```powershell
kubectl exec postgres-0 -n eval-platform -- psql -U eval -d evaldb -c "SELECT scenario_id, naive_cost, optimal_cost FROM scenario_baselines ORDER BY scenario_id;"
```

Expected live rows (keyed by the PUBLIC submit id — these are what the leaderboard joins on):

| scenario_id | naive_cost | optimal_cost |
|---|---|---|
| duck_curve | 973333.85 | 849541.32 |
| frequency_frenzy | 3327933.25 | 1320760.42 |
| melbourne_cold_winter (legacy alias) | 3327933.25 | 1320760.42 |
| ai_grid_shock | 5761211.64 | 1772024.09 |
| operators_mandate | 45262338.70 | 28503217.66 |
| cybersecurity_sandbox | 2901846.62 | 1400000.0 |
| gauntlet | 9937694.29 | 2000000.0 |

> **✓ RESOLVED — ConfigMap re-init now matches the judging table.** The init SQL
> in `03-configmaps.yaml` previously carried stale *sandbox* public-id values
> (duck_curve `975594.6/852112.07`, ai_grid_shock `5761717/1728536`, operators
> `45310996/26561513`) while the live DB and the validated optimals use the
> *judging* values. Since every public id is evaluated against its `_judging`
> variant, each public row must equal its `_judging` row — they now do
> (duck_curve, ai_grid_shock, operators_mandate fixed; frequency_frenzy, cyber,
> gauntlet already matched). The same three were also stale in the gateway's
> `_DEFAULT_BASELINES` bootstrap fallback — fixed there too, so a table-load
> failure can't silently mis-score them. **A Postgres re-init is now safe.**
> Note: the ConfigMap still seeds extra `*_judging` rows the live DB lacks —
> harmless (they only matter for admin direct-`*_judging` test submissions), so
> they're intentionally kept.

### 0b. Frequency Frenzy id rename (DONE — verify it deployed)

The scenario was renamed Melbourne Cold Winter → **Frequency Frenzy**. The public
submit id is now `frequency_frenzy` (was `melbourne_cold_winter`); it's evaluated
against `frequency_frenzy_judging` and baselined under `frequency_frenzy` =
`(3327933.25, 1320760.42)` (the judging-measured cost). The worker keeps
`melbourne_cold_winter` as a legacy alias so a stale client still resolves.

This replaced an earlier bug where the `melbourne_cold_winter` baseline was the
old synthetic `(450372, 300000)` and every Frequency Frenzy submission scored 0.
Verify the fix is live end to end:

- Submit portal Level 2 sends `frequency_frenzy` (mlai-au — needs a Cloudflare
  deploy to go live).
- **Unlock gate (prod Django, runtime DB setting).** `frequency_frenzy` must be
  unlocked in `WattTheHackSettings` (https://api.mlai.au/admin), or every
  submission is rejected as locked. Two ways it can be satisfied: `auto_unlock`
  is ON (default — auto-includes every non-judging scenario, so the renamed
  `frequency_frenzy` unlocks automatically from the scenario files), OR, if
  curating manually with `auto_unlock` OFF, the `unlocked_scenarios` list uses
  `frequency_frenzy` — **NOT** the retired `melbourne_cold_winter`. The prod gate
  reads the DB row only; the gitignored local `.env WATT_THE_HACK_UNLOCKED_SCENARIOS`
  affects only the dev FastAPI sandbox, never prod.
- Worker `_SANDBOX_TO_JUDGING` resolves both `frequency_frenzy` and the legacy
  `melbourne_cold_winter` → `frequency_frenzy_judging` (needs a platform-image
  redeploy, §3).
- Live DB has a `frequency_frenzy` baseline row (confirmed in 0a).
- §5 dry-run: a Frequency Frenzy controller scores non-zero.

### 0c. Verify the leaderboard view definition (SUM + 3x Gauntlet, ranked DESC)

The live model is `SUM(phase-1 points) + SUM(gauntlet points) * 3`, ranked
**points DESC**. (The old 50/50 weighted-average model is deprecated.) Inspect:

```powershell
kubectl exec postgres-0 -n eval-platform -- psql -U eval -d evaldb -c "SELECT pg_get_viewdef('leaderboard'::regclass, true);"
```

It must: join the **`scenario_baselines` table** (not inline VALUES), compute
`normalized_score` with a 150 cap, weight gauntlet `* 3`, and `ORDER BY
final_score DESC`. If it's wrong, recreate it from the live table (this joins
the real baselines — never hardcode them):

```powershell
kubectl exec postgres-0 -n eval-platform -- psql -U eval -d evaldb -c "DROP MATERIALIZED VIEW IF EXISTS leaderboard; CREATE MATERIALIZED VIEW leaderboard AS WITH best_per_scenario AS (SELECT DISTINCT ON (s.team_id, sc.scenario_id) s.team_id, sc.scenario_id, sc.final_score AS raw_cost, sc.cost_score, sc.renewable_score, sc.stability_score, sc.reliability_score, sc.scored_at, GREATEST(0.0, LEAST(COALESCE(100.0 * (b.naive_cost - sc.final_score) / NULLIF(b.naive_cost - b.optimal_cost, 0), 0), 150.0)) AS normalized_score FROM scores sc JOIN submissions s ON s.id = sc.submission_id LEFT JOIN scenario_baselines b ON b.scenario_id = sc.scenario_id WHERE s.status = 'COMPLETED' ORDER BY s.team_id, sc.scenario_id, sc.final_score ASC), team_totals AS (SELECT team_id, COALESCE(SUM(normalized_score) FILTER (WHERE scenario_id != 'gauntlet'), 0) + COALESCE(SUM(normalized_score) FILTER (WHERE scenario_id = 'gauntlet'), 0) * 3 AS final_score, SUM(cost_score) AS cost_score, SUM(renewable_score) AS renewable_score, SUM(stability_score) AS stability_score, SUM(reliability_score) AS reliability_score, MAX(scored_at) AS scored_at, COUNT(scenario_id) AS scenarios_scored FROM best_per_scenario GROUP BY team_id) SELECT ROW_NUMBER() OVER (ORDER BY tt.final_score DESC NULLS LAST) AS rank, t.name AS team_name, tt.final_score, tt.cost_score, tt.renewable_score, tt.stability_score, tt.reliability_score, tt.scored_at FROM team_totals tt JOIN teams t ON t.id = tt.team_id; CREATE UNIQUE INDEX IF NOT EXISTS leaderboard_team_name_idx ON leaderboard (team_name); REFRESH MATERIALIZED VIEW leaderboard;"
```

> **⚠ Do NOT use any leaderboard-recreate snippet that inlines
> `scenario_baselines(...) AS (VALUES …)` or uses `AVG(...)*0.5 + AVG(...)*0.5`.**
> Those reintroduce stale baselines and the deprecated 50/50 model. The block
> above is the only sanctioned recovery. `scratch/update.sql` is stale — delete
> it so nobody runs it under pressure.

```powershell
kubectl exec postgres-0 -n eval-platform -- psql -U eval -d evaldb -c "SELECT rank, team_name, final_score FROM leaderboard ORDER BY rank LIMIT 10;"
```

### 0d. ⚠ Confirm the live engine matches the measured baselines

Baselines were measured against the current engine (Cybersecurity 2.0 anomaly
mechanic + scenarios). The eval cluster runs the engine **baked into the base
image** (`pip install /tmp/engine-public-copy`), NOT a pip tag. If a base rebuild
was skipped, teams are scored by an old engine against new baselines. Confirm the
running engine knows the new mechanic:

```powershell
kubectl run engine-check --rm -i --restart=Never -n eval-platform --image="$($env:REGION)-docker.pkg.dev/$($env:PROJECT_ID)/$($env:REPO)/competition/python-cpu:2026" --command -- python -c "from watt_the_hack.engine.engine import SimulationConfig as C; from watt_the_hack.simulation.boot import boot_scenario as b; print('anomaly_knob', hasattr(C(),'anomaly_ack_penalty_per_step')); e,s,sp=b('cybersecurity_judging'); print('anomaly_window', any(ev.get('type')=='anomaly_window' for ev in sp['events']))"
```

Both must print `True`. If not, rebuild the base image per
`AGENT_DEPLOY_BASE_IMAGE.md` (build → push AR → copy into cluster registry →
**bust the Kaniko env-image cache** → restart build-worker). The cache bust is
the step people forget — without it the new engine never lands.

---

## 1. Revert rate limits & playtesting configs

Live values are in the `eval-platform-config` ConfigMap (not just `config.py`
defaults). Patch and restart the gateway:

```powershell
kubectl patch configmap eval-platform-config -n eval-platform --type merge -p '{\"data\":{\"SUBMISSION_COOLDOWN_S\":\"300\",\"MAX_DAILY_SUBMISSIONS\":\"10\",\"MAX_INFLIGHT_SUBMISSIONS\":\"2\"}}'
```

```powershell
kubectl rollout restart deployment/eval-gateway -n eval-platform
```

Playtest values (may be live now): cooldown=0, daily=10000, in-flight=100.
Production values: cooldown=300, daily=10, in-flight=2. **Confirm the patch took
by reading it back:**

```powershell
kubectl get configmap eval-platform-config -n eval-platform -o jsonpath='{.data.SUBMISSION_COOLDOWN_S}{\" \"}{.data.MAX_DAILY_SUBMISSIONS}{\" \"}{.data.MAX_INFLIGHT_SUBMISSIONS}'
```

## 1b. Delete playtest + audit team accounts

Remove the 15 `Playtest Team NN` accounts and any audit teams so participants
can't brute-force the board:

```powershell
kubectl exec postgres-0 -n eval-platform -- psql -U eval -d evaldb -c "DELETE FROM scores WHERE team_id IN (SELECT id FROM teams WHERE name LIKE 'Playtest Team %' OR name IN ('Test Team','ScoreAudit','StressDeps','PostDeploy','GauntletV2','Audit3','CyberV2','Cyber2Verify')); DELETE FROM submissions WHERE team_id IN (SELECT id FROM teams WHERE name LIKE 'Playtest Team %' OR name IN ('Test Team','ScoreAudit','StressDeps','PostDeploy','GauntletV2','Audit3','CyberV2','Cyber2Verify')); DELETE FROM teams WHERE name LIKE 'Playtest Team %' OR name IN ('Test Team','ScoreAudit','StressDeps','PostDeploy','GauntletV2','Audit3','CyberV2','Cyber2Verify'); REFRESH MATERIALIZED VIEW leaderboard;"
```

```powershell
kubectl exec postgres-0 -n eval-platform -- psql -U eval -d evaldb -c "SELECT name FROM teams ORDER BY created_at;"
```

## 2. Revert authentication to bcrypt (if still on raw-token compare)

`eval_platform/api/gateway.py` may use `hmac.compare_digest(x_team_token,
row["token_hash"])` (playtest). For production, store bcrypt hashes and verify
with `bcrypt.checkpw(...)`. Update `create_team.sh` to store bcrypt hashes too.
(If you keep raw tokens for event simplicity, that's a conscious risk decision —
note it.)

---

## 3. Redeploy the gateway/workers (only if you changed `eval_platform/` code)

```powershell
docker build -f docker/platform.Dockerfile -t "$($env:REGION)-docker.pkg.dev/$($env:PROJECT_ID)/$($env:REPO)/eval-platform:latest" .
```

```powershell
docker push "$($env:REGION)-docker.pkg.dev/$($env:PROJECT_ID)/$($env:REPO)/eval-platform:latest"
```

```powershell
kubectl rollout restart deployment/eval-gateway deployment/build-worker deployment/eval-worker -n eval-platform
```

Engine/scenario changes are NOT covered by this — those live in the **base
image** and need the §0d base-image flow.

---

## 4. Capacity & resilience pre-checks (⚠ from the audit)

- **LLM key + quota.** operators_mandate, cybersecurity, and the Gauntlet are all
  LLM scenarios. There is ONE OpenAI key in `llm-api-secret`. If it's missing or
  quota-exhausted mid-event, every LLM submission silently falls back to a
  do-nothing score (the team sees a vague "runtime error in step()", not "LLM
  unreachable"). Confirm the secret is populated and the account has billing
  headroom for the expected call volume:
  ```powershell
  kubectl get secret llm-api-secret -n eval-jobs -o jsonpath='{.data.OPENAI_API_KEY}' | %{ if ($_) { 'KEY PRESENT' } else { 'KEY MISSING' } }
  ```
- **RabbitMQ PDB vs replicas.** `06-databases.yaml` runs RabbitMQ at `replicas: 1`
  but `09-autoscaling.yaml` sets the PDB `minAvailable: 2` — a node drain/upgrade
  will hang forever. Set `minAvailable: 1` (or scale RMQ to 3) before any node
  maintenance.
- **Postgres is a single replica AND stores submission ZIPs as BYTEA on a 1Gi
  PVC.** ~10 large (100MB) submissions can fill it; an out-of-disk Postgres takes
  the whole platform down. Raise `postgres-data` to ≥20Gi and confirm headroom:
  ```powershell
  kubectl exec postgres-0 -n eval-platform -- psql -U eval -d evaldb -c "SELECT pg_size_pretty(pg_database_size('evaldb'));"
  ```
- **Env-image cache probe.** `build_worker._image_exists` does an *unauthenticated*
  HTTP HEAD against Artifact Registry; a false cache-HIT ships an image that was
  never built → eval `TIMEOUT`. Covered by the §5 fresh-requirements dry-run.

---

## 5. Pre-event dry-runs (do ALL — each catches a different failure)

Create one throwaway team, then submit the reference optimal for each scenario
and confirm a sane score. (Delete the team afterward per §1b.)

1. **Each scenario scores in range.** Submit the reference `optimal.py` (from
   `Watt-The-Hack/playtester/reference_controllers/`) for duck_curve,
   ai_grid_shock, operators_mandate, cybersecurity_sandbox, and **especially
   melbourne_cold_winter** (validates 0b) and gauntlet. Each should land near its
   intended points, not 0 and not a flat baseline.
2. **Fresh `requirements.txt` builds.** Submit any controller with a unique
   never-seen requirement (e.g. `cvxpy==1.5.3`) so Kaniko must cold-build against
   the current base. It must reach `COMPLETED`, not `TIMEOUT` (validates the
   cache probe + base image).
3. **LLM scenario scores non-baseline.** Confirm a gauntlet/cyber/operators
   submission produces a real (non-do-nothing) score — proves the LLM key path
   works end to end.
4. **Cooldown enforced.** Submit twice rapidly from one team; the second must be
   rejected with the cooldown message.
5. **Gauntlet cap = 1.** Submit gauntlet twice from one team; the second must be
   rejected (`Submission limit reached … gauntlet`).

---

## 6. Monitoring

- Grafana reachable to admins (`./scripts/ops.sh dashboards`).
- Tail the workers during the first live submissions:
  ```powershell
  kubectl logs -n eval-platform deployment/eval-worker --tail=50 -f
  ```

---

## Known issues carried into the event (decide before, or accept)

These were found in the audit and are NOT auto-fixed (they need a code change +
baseline re-measure, or touch scenarios owned by other devs):

- **Engine `agent_plan` dual-read** (`engine.py` / `runner.py`): the diesel-ban
  *exemption* and the *phishing trap* read `state["agent_plan"]` (plan/replan
  output only), while `containment_ack` / `anomaly_ack` read
  `action["agent_plan"]` (step output). Controllers that set keys in `step()`
  (the documented pattern) get their exemption ignored → wrongful diesel-ban
  penalty on the Gauntlet; and the phishing trap is toothless. Fix = resolve one
  effective plan (`{**state_plan, **action_plan}`) in the engine and pass it to
  all fine helpers — **then re-measure every affected baseline** (gauntlet,
  operators_mandate). High-risk this close to the event; the reference optimals
  happen not to trigger it, so live ranking is not corrupted, but two documented
  mechanics don't work.
- **Submit portal entrypoint fallback** (`watt-the-hack…advanced-submit.tsx`): if
  a controller has no `controller` function and no class with `step()`, the
  detector ships the *first* top-level function as the entrypoint → silent
  do-nothing score that still **burns an attempt** (worst on the 1-shot Gauntlet).
  Make the fallback block with a clear error instead.
- **Attempt-count UI race**: the "X of N remaining" chip/modal shows the full
  allowance before the first poll resolves, so a team that already used its
  Gauntlet attempt can be told it has one. Gate the submit button on
  `submissions !== null`.
- **Django sandbox DoS** (`mlai-backend`): `/sim/run` `steps` has no upper bound
  and `code`-mode controllers leak runaway threads (100ms join can't kill them).
  A participant can hang a gunicorn worker. Add a `steps` cap + a gunicorn
  `--timeout`. (Sandbox only — does not affect judging.)
- **mlai-backend engine pin** is `@v0.2.0` (a frozen tag). When you finalise the
  engine, bump the tag in `requirements-engine.txt` **and redeploy Django** —
  `sync_engine.sh` does NOT move the tag, so the sandbox won't pick up a new
  engine on its own.
