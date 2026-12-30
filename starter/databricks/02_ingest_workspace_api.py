# Databricks notebook source
# Optional workspace diagnostic. See README.md for completeness boundaries.
# COMMAND ----------

# MAGIC %run ./01_config_auth

# COMMAND ----------

def ingest_workspace_assets():
    def collect(read):
        for workspace in read("groups", "raw_groups", "groups", require_id=True):
            path = f"groups/{workspace['id']}/datasets"
            for dataset in read(path, "raw_datasets", "datasets", require_id=True):
                base = f"{path}/{dataset['id']}"
                read(base + "/refreshes", "raw_refreshes", "refreshes")
                read(base + "/datasources", "raw_datasources", "datasources")

    run_diagnostic("ingest_workspace_assets", collect)


ingest_workspace_assets()
