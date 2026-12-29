# Isolated workspace on an existing approved capacity. No identity or grants.
terraform {
  required_version = ">= 1.9, < 2.0"
  required_providers {
    fabric = {
      source  = "microsoft/fabric"
      version = "1.10.0"
    }
  }
}

variable "environment" {
  type = string
  validation {
    condition     = contains(["dev", "test", "prod"], var.environment)
    error_message = "Use dev, test or prod."
  }
}

variable "capacity_id" {
  type = string
  validation {
    condition     = can(regex("^[0-9A-Fa-f]{8}(-[0-9A-Fa-f]{4}){3}-[0-9A-Fa-f]{12}$", var.capacity_id))
    error_message = "Supply the approved capacity GUID."
  }
}

resource "fabric_workspace" "monitoring" {
  display_name = "gateway-monitor-${var.environment}"
  capacity_id  = var.capacity_id
  lifecycle {
    prevent_destroy = true
  }
}

resource "fabric_lakehouse" "telemetry" {
  display_name = "gateway_telemetry_${var.environment}"
  workspace_id = fabric_workspace.monitoring.id
  lifecycle {
    prevent_destroy = true
  }
}
