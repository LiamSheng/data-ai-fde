# Databricks 写入智能体延误快照的通道 [2026-12-01]。桶本身由 infra/terraform 创建（agent_snapshot_bucket.tf）。
# 单独一份可写凭证，只授予这个桶：Landing 的凭证保持只读，这份凭证也碰不到 Landing（M6）。
data "google_storage_bucket" "agent_snapshot" {
  name = "transit-agent-snapshot-26"

  lifecycle {
    postcondition {
      condition     = self.location == "NORTHAMERICA-NORTHEAST1" && self.uniform_bucket_level_access
      error_message = "Create the agent snapshot bucket with infra/terraform first."
    }
  }
}

resource "databricks_storage_credential" "agent_snapshot_writer" {
  name           = "transit_agent_snapshot_writer_dev"
  metastore_id   = local.metastore_id
  read_only      = false
  isolation_mode = "ISOLATION_MODE_ISOLATED"
  comment        = "Writes the agent delay snapshot bucket only."

  databricks_gcp_service_account {}
}

# objectUser：新建并覆盖对象（覆盖需要删除权限）；legacyBucketReader：Unity Catalog 校验位置时要列出对象。
resource "google_storage_bucket_iam_member" "agent_snapshot_object_user" {
  bucket = data.google_storage_bucket.agent_snapshot.name
  role   = "roles/storage.objectUser"
  member = "serviceAccount:${databricks_storage_credential.agent_snapshot_writer.databricks_gcp_service_account[0].email}"
}

resource "google_storage_bucket_iam_member" "agent_snapshot_bucket_reader" {
  bucket = data.google_storage_bucket.agent_snapshot.name
  role   = "roles/storage.legacyBucketReader"
  member = "serviceAccount:${databricks_storage_credential.agent_snapshot_writer.databricks_gcp_service_account[0].email}"
}

resource "databricks_external_location" "agent_snapshot" {
  name               = "transit_agent_snapshot_dev"
  metastore_id       = local.metastore_id
  url                = "gs://${data.google_storage_bucket.agent_snapshot.name}/"
  credential_name    = databricks_storage_credential.agent_snapshot_writer.name
  read_only          = false
  isolation_mode     = "ISOLATION_MODE_ISOLATED"
  fallback           = false
  enable_file_events = false
  skip_validation    = false
  comment            = "Agent delay snapshot; the bundle's agent_export volume lives under volume/."

  depends_on = [
    google_storage_bucket_iam_member.agent_snapshot_object_user,
    google_storage_bucket_iam_member.agent_snapshot_bucket_reader,
  ]
}
