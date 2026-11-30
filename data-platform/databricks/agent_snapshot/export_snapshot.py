# Databricks notebook source
# MAGIC %md
# MAGIC # Agent delay snapshot
# MAGIC Runs after `dbt_build` in the slice Job. Reads `agent_route_hour_delay`,
# MAGIC `agent_route_keys` and `agent_day_types` from Gold and replaces the JSON
# MAGIC document at `snapshot_path` (contracts/agent-delay-snapshot). A document that
# MAGIC would break the contract fails the task, so the last good file stays.

# COMMAND ----------

# ruff: noqa: F821
import json
import os
import re
from datetime import UTC, datetime

from snapshot_lib import assemble

dbutils.widgets.text("catalog", "workspace")
dbutils.widgets.text("gold_schema", "transit_dev_gold")
dbutils.widgets.text("snapshot_path", "")

catalog = dbutils.widgets.get("catalog")
schema = dbutils.widgets.get("gold_schema")
path = dbutils.widgets.get("snapshot_path")
for name, value in (("catalog", catalog), ("gold_schema", schema)):
    if not re.fullmatch(r"[A-Za-z0-9_]+", value):
        raise ValueError(f"{name} must be a plain identifier")
if not re.fullmatch(r"/Volumes/[\w-]+/[\w-]+/[\w-]+/[\w./-]+\.json", path):
    raise ValueError("snapshot_path must be a .json file in a /Volumes/ volume")


def rows(table):
    return [
        row.asDict()
        for row in spark.table(f"`{catalog}`.`{schema}`.`{table}`").collect()
    ]


document = assemble(
    rows("agent_route_hour_delay"),
    rows("agent_route_keys"),
    rows("agent_day_types"),
    datetime.now(UTC),
)

# Write beside the target, then replace it: a reader never sees half a file.
partial = path + ".partial"
with open(partial, "w") as out:
    json.dump(document, out, ensure_ascii=False)
os.replace(partial, path)
print(
    json.dumps(
        {
            "snapshot_path": path,
            "data_as_of": document["data_as_of"],
            "delays": len(document["delays"]),
            "route_keys": len(document["route_keys"]),
            "day_types": len(document["day_types"]),
        }
    )
)
