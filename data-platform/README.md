# data-platform

Captures TransLink GTFS-Realtime and GTFS Schedule feeds, preserves every raw
snapshot, and models them in Databricks (Bronze → dbt Silver/Gold) into the route
delay data that Genie and the agent service answer from.

This README covers how to run, check and deploy. Design decisions, glossary and
acceptance evidence are kept outside Git in the repository's local `docs/data-platform/`.

## Layout

| Path | What |
| --- | --- |
| `src/transit_realtime_pipeline/` | One-cycle poller (Vehicle Positions, Trip Updates, Service Alerts) and static Schedule capture; local or GCS persistence |
| `tests/`, `scripts/check_ci.py` | Collector checks (offline: lock, Ruff, pytest, skip gate) |
| `Dockerfile`, `cloudbuild.yaml` | Check and runtime images; Cloud Build validates, checks with networking disabled, publishes |
| `infra/terraform/` | GCP: landing bucket, collector and Scheduler identities, Cloud Run Jobs, schedules, build infrastructure |
| `infra/databricks-access/` | Read-only Unity Catalog credential and external location for the landing bucket |
| `databricks/` | Asset bundle: Bronze ingestion notebook, dbt project, `route_delay_summary` function, Genie space |
| `scripts/check_databricks.py` | Databricks-side local checks (ingestion tests, dbt on DuckDB, bundle shape) |

## Setup

Python 3.12 and [uv](https://docs.astral.sh/uv/). Two environments: the root one
(collector, Bronze converters, DuckDB checks) and the dbt one, which pins
protobuf < 7 while the converters need protobuf ≥ 7.

```sh
cd data-platform
uv sync --locked
uv sync --project databricks/dbt --python .venv/bin/python --frozen
```

Enable the pre-push hook once per clone, from the repository root:

```sh
git config core.hooksPath data-platform/.githooks
```

## Checks (offline, no credentials)

```sh
uv run --locked python scripts/check_ci.py           # collector
uv run --locked python scripts/check_databricks.py   # ingestion, dbt, bundle
```

Five collector tests and the local `replay` need private captured snapshots under
`data/` (not in Git). Without them the tests are skipped by an explicit allowlist,
so a green run does not prove they ran.

## Run one poll cycle locally

Set `GTFS_RT_API_KEY`, `GTFS_RT_VEHICLE_POSITIONS_URL`, `GTFS_RT_TRIP_UPDATES_URL`
and `GTFS_RT_SERVICE_ALERTS_URL`, then:

```sh
uv run python -m transit_realtime_pipeline.poller
```

Payloads go to `data/raw/gtfs_rt/<payload_ref>` (content-addressed) and one audit
JSON per feed attempt to `data/ops/capture_attempts/`. After the feeds, one poll
cycle record goes to `data/ops/poll_cycles/` and the latest status to
`data/status/landing/v1/latest.json` (format: `contracts/landing-status/`).
`GTFS_RT_STORAGE_BACKEND=gcs` with `GTFS_RT_GCS_BUCKET` writes payloads, audits and
cycle records to GCS with create-only preconditions; `GTFS_RT_STATUS_BUCKET` names
the separate bucket for `latest.json` (unset: the status is skipped and logged,
capture is unaffected). `GTFS_RT_REQUESTED_FEEDS` (comma-separated, default all
three) limits which feeds one execution captures. URLs must not contain
credentials or query strings; the key is never logged. On macOS,
`zsh scripts/poll_local.zsh` reads the key from the login Keychain.

TransLink's published terms allow 1,000 requests per API key per day; three feeds
every 10 minutes use 432.

## Deploy

**Collector (GCP).** Build with Cloud Build using the dedicated builder identity,
supplying `_BUILD_SERVICE_ACCOUNT`, `_SOURCE_COMMIT` and
`--gcs-source-staging-dir` (Terraform outputs `build_service_account` and
`build_source_staging_uri`). Pin the accepted image by digest in
`infra/terraform/cloud_run_job.tf`, then:

```sh
cd infra/terraform
terraform fmt -check && terraform validate && terraform plan
```

State lives in a GCS backend. The deployed Jobs and Schedulers (realtime every
10 minutes UTC, static daily 09:00 America/Vancouver) are enabled; an unchanged
configuration should plan no changes. A successful build or Scheduler call is not
a completed capture: check executions, logs and durable audit records together.

**Databricks.** From `databricks/`, with a CLI profile named `transit-dev`:

```sh
databricks bundle validate --target main --profile transit-dev
databricks bundle deploy   --target main --profile transit-dev
databricks bundle run transit_bronze_autoloader --target main --profile transit-dev
databricks bundle run transit_slice --target main --profile transit-dev
```

Deploy `main` from the `main` branch; the `showcase` branch owns the `dev` deployment.

`transit_bronze_autoloader` (manual) is the only Bronze writer: run it first, then
`transit_slice` (manual): `dbt build`,
`dbt run-operation deploy_route_delay_summary` and `dbt docs generate`, then
`agent_snapshot`, which writes the agent's delay snapshot
(`contracts/agent-delay-snapshot`) to
`/Volumes/workspace/transit_dev_gold/agent_export/delay_snapshot.json`. Consume
Gold only after the whole run and its tests pass. The Genie space can only be
created once its tables exist, so in a fresh workspace deploy, run the Job, then
deploy again. To change the space, edit `databricks/genie/instructions.md` or
`benchmarks.yml`, regenerate with `.venv/bin/python databricks/genie/build_space.py`
(reads the dbt manifest in `databricks/dbt/target/`; run `dbt parse` first in a
fresh clone), and redeploy.

Runs cost Serverless Jobs and SQL warehouse compute. The dev target shares the
`transit_dev_*` schemas, so keep one writer: only `main`'s
`transit_bronze_autoloader` writes `transit_dev_bronze`. Running the dev target's
copy at the same time is not guarded (intentionally): every write is an
insert-only merge, so the worst case is repeated work, not wrong rows.

**Bronze coverage.** Bronze holds what was converted, not all of Landing. The
cutover (KAN-37) did not backfill; `discover_from_utc` sets where a new Auto Loader
checkpoint starts (`main`: `2026-11-25T05:00:00Z`). As of that cutover, each
realtime feed covers 2026-10-10 to 2026-10-25 04:00 UTC (the retired bounded
loader, plus one run before the start was enforced) and continuously from
2026-11-25 05:00 UTC; there is no data in between. The coverage is not stored
separately: query `capture_attempts` (attempts per `feed_type` over time), the one
source of truth for which captures Bronze holds. A gap there is a time with no
capture in Bronze, so answers spanning it must say which dates their samples
come from.

**Schedule.** `transit_slice` runs `transit_bronze_autoloader` as its first task,
then dbt; a failed ingestion or health check stops the run before dbt, so Gold is
only rebuilt from healthy Bronze. It is scheduled daily at 16:07 UTC (09:07
Vancouver, after the Static capture), for cost, and deploys **paused** (`check_local.py` refuses anything else). Resuming is a cost decision:
do it by hand in the Jobs UI (a development-mode deploy pauses it again).

**Agent snapshot.** `agent_route_hour_delay`, `agent_route_keys` and
`agent_day_types` give the agent `route_delay_summary`'s answers per route, Day
type and hour, built by the function's own macro (`route_delay_summary_rows`), so
the agent quotes what the function would answer. The function is not called per
row with `LATERAL`: Photon fails to compile that on a SQL warehouse
(`PHOTON_EXPR_COMPILATION_FAILED`, checked 2026-11-30). The Day types cover
yesterday to 90 days ahead of the build; while the schedule stays paused the
snapshot ages, and after 90 days the agent reports an error for trips instead of
guessing a Day type. The Volume is external
(`gs://transit-agent-snapshot-26/volume/`), so agent-service downloads the file
itself at startup (`DELAY_SNAPSHOT_PATH=gs://…`); nobody copies it. The bucket is
`infra/terraform/agent_snapshot_bucket.tf`; the write credential and external
location, scoped to that bucket alone, are `infra/databricks-access/agent_snapshot.tf`.

**Health check** (task `health_check`, fails the run and emails the deployer):

| Check | Guards against | Not covered |
|---|---|---|
| Freshness: each realtime feed's latest successful capture in Bronze is under `max_capture_age_minutes` (60) old | stopped collector, expired API key, stalled ingestion | Static schedule (captured daily) |
| Open quarantine | a file broke the contract and nobody replayed or waived it | |
| Coverage: lists Landing's audit prefixes directly; every audit modified after `discover_from_utc` and more than `coverage_settle_minutes` (15) before the ingestion scan started must be in `capture_attempts` or `quarantine` | discovered but not written, and never discovered by Auto Loader | audits up to `discover_from_utc` (outside Bronze by design); audits written from 15 minutes before the scan onward, however long the run takes (next run's work; measured from the check until 2026-11-30, which flagged files written during a 37-minute backlog run) |

Coverage lists every audit on every run, so its cost grows with Landing
(about 430 audits a day). Split it into a cheap per-run check and a daily full
listing when that cost matters.

**Checkpoint.** Auto Loader state lives in
`/Volumes/<catalog>/<bronze_schema>/checkpoints/landing_autoloader/v3/`, one
directory per audit prefix; discovered files go to the `audit_inbox` table.
Conversion is driven by the inbox minus `capture_attempts` and `quarantine`, so
the checkpoint only decides what is discovered, never what Bronze holds.

- *Reset*: bump the version in `landing_autoloader.py` (`v3` → `v4`). The new
  checkpoint rediscovers Landing from `discover_from_utc`; rediscovered audits
  already in Bronze merge as no-ops. Never delete the inbox or Bronze tables.
- *Backfill*: set `discover_from_utc` to an earlier time (or `all`) and reset the
  checkpoint. Cost scales with Landing's size (discovery) and the audits
  converted: at the KAN-37 cutover (2026-11-25), discovering about 14,000 audits
  took about 37 minutes and converting about 1,400 took about 26.

**Intentionally not protected** (worst case accepted; revisit if it changes):

- Two Jobs writing `transit_dev_bronze` at once (the dev target's autoloader copy
  is never run): insert-only merges make the worst case repeated work.
- Landing objects deleted or rewritten after conversion: Bronze keeps what it
  converted; replay reads Landing again and stops on an immutable key collision.
- Bronze content checks are contract checks (bytes, counts, types), not
  plausibility; delay outliers are Silver's and Gold's tests.
