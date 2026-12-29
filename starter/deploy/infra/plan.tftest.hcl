mock_provider "fabric" {}

variables {
  environment = "test"
  capacity_id = "11111111-1111-4111-8111-111111111111"
}

run "test_names" {
  command = plan
  assert {
    condition     = fabric_workspace.monitoring.display_name == "gateway-monitor-test" && fabric_lakehouse.telemetry.display_name == "gateway_telemetry_test"
    error_message = "Items must carry the environment."
  }
}

run "reject_unrecognized_environment" {
  command = plan
  variables {
    environment = "production-copy"
  }
  expect_failures = [var.environment]
}
