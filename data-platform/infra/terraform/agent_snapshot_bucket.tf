# 智能体的延误快照（contracts/agent-delay-snapshot/）。[2026-12-01]
# Databricks 的 slice job 每次运行后整份覆盖（经 external volume 写入，见 infra/databricks-access/agent_snapshot.tf），
# agent-service 启动时读取。私有：快照不含个人数据，但只有服务需要读它，没有理由公开。
# 与 Landing 分开：Databricks 对 Landing 只有只读凭证，这里需要写入。
resource "google_storage_bucket" "agent_snapshot" {
  name     = "transit-agent-snapshot-26"
  location = "NORTHAMERICA-NORTHEAST1"

  storage_class               = "STANDARD"
  uniform_bucket_level_access = true
  public_access_prevention    = "enforced"
  force_destroy               = false

  # 每次运行覆盖同一个对象：不保留旧版本，也不软删除，否则旧副本会持续计费。
  # 上一份好的快照留在原处，是因为导出任务遇到违反契约的数据会失败而不写（snapshot_lib.py）。
  versioning {
    enabled = false
  }

  soft_delete_policy {
    retention_duration_seconds = 0
  }

  labels = {
    environment = "dev"
    purpose     = "agent-delay-snapshot"
  }
}

output "agent_snapshot_bucket" {
  description = "Bucket the slice job writes the agent delay snapshot to."
  value       = google_storage_bucket.agent_snapshot.name
}
