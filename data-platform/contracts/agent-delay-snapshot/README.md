# Agent delay snapshot contract (v1)

One JSON document that Databricks writes after each slice run and the agent
service (`agent-service/src/agent_service/delay_snapshot.py`) loads at startup, so
the agent quotes Gold's delay history without querying a SQL warehouse per
question. Databricks owns this contract; both sides test against the schema and
the example here.

| Field | Source |
| --- | --- |
| `delays` | `agent_route_hour_delay`: `route_delay_summary` for every route, Day type and hour, built by the function's own macro |
| `route_keys` | `agent_route_keys`: every string the function resolves to exactly one route |
| `day_types` | `agent_day_types`: the Day type of each date from yesterday to 90 days ahead |
| `data_as_of` | latest `last_service_date` in `delays` |

Rules the agent relies on:

- Every route a key points at has all 3 x 24 rows; a missing row is a broken file.
- `median_delay_seconds`, `p90_delay_seconds` and `late_sample_share` are null
  unless `is_sufficient`, as the function returns them.
- The agent re-implements none of these rules; it only lower-cases and trims keys.

Written to `/Volumes/<catalog>/<schema_prefix>_gold/agent_export/delay_snapshot.json`
(main: `/Volumes/workspace/transit_dev_gold/agent_export/delay_snapshot.json`, an external
volume whose file is `gs://transit-agent-snapshot-26/volume/delay_snapshot.json`), replaced
whole on each run (`databricks/agent_snapshot/export_snapshot.py`). A run that
would write an empty or rule-breaking document fails instead.
