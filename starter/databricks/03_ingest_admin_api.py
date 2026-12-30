# Databricks notebook source
# Optional diagnostic only. Endpoint availability and permissions need tenant verification.
# COMMAND ----------

# MAGIC %run ./01_config_auth

# COMMAND ----------

_ADMIN_ENTITIES = [
    ("groups_admin", "admin/groups?$top=5000", "raw_groups_admin"),
    ("capacities", "admin/capacities", "raw_capacities"),
    ("gateways", "admin/gateways", "raw_gateways"),
    ("datasources", "admin/datasources", "raw_datasources"),
]


def ingest_admin_assets():
    def collect(read):
        for entity, path, table in _ADMIN_ENTITIES:
            read(path, table, entity, limit=5000 if entity == "groups_admin" else None)

    run_diagnostic("ingest_admin_assets", collect)


ingest_admin_assets()
