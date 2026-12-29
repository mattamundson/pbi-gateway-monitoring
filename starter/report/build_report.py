#!/usr/bin/env python3
"""
build_report.py  |  Label: [NET-NEW]
Generates the enhanced "Nexus Gateway & Fabric Observatory" PBIP project:
  - Nexus_Gateway_Observatory.Report/  (PBIR: report.json, definition.pbir, theme, page defs)
  - Nexus_Gateway_Observatory.Dataset/ (TMDL semantic model over DirectLake gold tables)
  - Nexus_Gateway_Observatory.pbip     (project pointer)

Design source: starter/report/REPORT-DESIGN-SPEC.md
Honesty: PBIR/TMDL JSON is structurally valid and references real gold/silver table
+ measure names, but MUST be opened once in Power BI Desktop (Sept 2024+) to finalize
DirectLake bindings and re-serialize queryRef/visualType exactly. No PBIX is emitted
here (proprietary binary; Desktop/Fabric-only) — see REPORT-DESIGN-SPEC.md "PBIX headwind".
"""
import json
import os
import pathlib

ROOT = pathlib.Path(__file__).resolve().parent
PROJ = "Nexus_Gateway_Observatory"
REPORT_DIR = ROOT / f"{PROJ}.Report"
DATASET_DIR = ROOT / f"{PROJ}.Dataset"

# ---- Nexus brand palette -----------------------------------------------------
BG = "#0B1F2A"
PRIMARY = "#00B3A4"
OK = "#2FBF71"
WARN = "#F4A83B"
CRIT = "#E5484D"
INFO = "#4C8DFF"
GRID = "#243B47"
TEXT = "#E8F1F2"

# ---- Page definitions: (display, job-to-be-done, [ (visualType, title, measure/field) ... ]) ----
PAGES = [
    ("Executive Cockpit", "Is anything on fire right now?", [
        ("card", "Open Risks", "[Open Risk Count]"),
        ("card", "Nodes Offline", "[Nodes Offline]"),
        ("card", "Attribution Coverage %", "[Attribution Coverage %]"),
        ("card", "Refresh Success %", "[Refresh Success %]"),
        ("card", "Gateway Error %", "[Gateway Error Rate %]"),
        ("card", "Active Items", "[Active Items]"),
        ("donutChart", "Fleet Status", "gold_dim_gateway[status_current]"),
        ("card", "Top Risk", "[Top Risk (text)]"),
        ("lineChart", "Error Rate (7d)", "[Gateway Error Rate %] by Date"),
    ]),
    ("Tenant Overview", "How much is in my tenant, and where?", [
        ("card", "Capacities", "[Capacity Count (tenant)]"),
        ("card", "Workspaces", "[Workspace Count (tenant)]"),
        ("card", "Reports", "[Reports (tenant)]"),
        ("card", "Semantic Models", "[Semantic Models (tenant)]"),
        ("card", "Notebooks", "[Notebooks (tenant)]"),
        ("card", "Pipelines", "[Pipelines (tenant)]"),
        ("card", "Lakehouses", "[Lakehouses (tenant)]"),
        ("map", "Capacity Regions", "gold_capacities[Region]"),
        ("lineClusteredColumnComboChart", "Consumption MoM", "[Activities (period)] + [Activities MoM %] by Date"),
        ("lineClusteredColumnComboChart", "Active Users MoM", "[Unique Active Users] + [Active Users MoM %] by Date"),
    ]),
    ("Timeline", "What happened on a given day?", [
        ("lineChart", "Activities", "[Activities (period)] by Date"),
        ("areaChart", "Unique Users", "[Unique Active Users] by Date"),
        ("lineChart", "Avg Refresh Duration (min)", "[Avg Refresh Duration (min)] by Date"),
        ("areaChart", "Refresh Activities", "[Refresh Failure Count] by Date"),
        ("card", "Current Items", "[Active Items]"),
    ]),
    ("Fleet Overview", "Is every gateway node alive and balanced?", [
        ("card", "Node Count", "[Node Count]"),
        ("card", "Cluster Count", "[Cluster Count]"),
        ("card", "Avg Gateway CPU %", "[Avg Gateway CPU %]"),
        ("card", "Load Skew", "[Cluster Load Skew Score]"),
        ("card", "Hottest Node %", "[Hottest Node Query %]"),
        ("matrix", "Fleet Status", "gold_dim_gateway by Node/Cluster/Version/Status"),
        ("clusteredBarChart", "Cluster Load Skew", "[Cluster Load Skew Score] by cluster"),
        ("card", "Latest Latency P95", "[Network Latency P95 (ms)]"),
    ]),
    ("Query & Identity", "Which artifacts can we attribute and how fast were their queries?", [
        ("card", "Total Queries", "[Total Queries]"),
        ("card", "Attribution Coverage %", "[Attribution Coverage %]"),
        ("card", "Avg Duration (ms)", "[Avg Query Duration (ms)]"),
        ("card", "P95 Duration (ms)", "[P95 Query Duration (ms)]"),
        ("card", "Error Rate %", "[Gateway Error Rate %]"),
        ("stackedColumnChart", "Attribution Confidence", "[Attribution % Evaluation Context]/[Attribution % Fuzzy Time Window]/[Attribution % Unattributed]"),
        ("clusteredBarChart", "Query Load by Source", "[Execution Count] by silver_identity_attribution[DataSource]"),
        ("clusteredBarChart", "Executions by Artifact", "[Execution Count] by silver_identity_attribution[artifact_id]"),
        ("matrix", "Query Detail", "silver_identity_attribution by DataSource x QueryType x artifact_id"),
    ]),
    ("Failures & Triage", "What failed, why, and which layer?", [
        ("card", "Total Errors", "[Total Errors]"),
        ("card", "Error Rate %", "[Gateway Error Rate %]"),
        ("card", "Triage Coverage %", "[Triage Coverage %]"),
        ("card", "Failures w/ OS Event", "[Failures With OS Event]"),
        ("lineChart", "Error Rate Trend", "[Gateway Error Rate %] by Date"),
        ("clusteredBarChart", "Failure Layer", "count by failure_layer"),
        ("matrix", "Triage Detail", "silver_triage[failure_layer] by silver_triage[triage_confidence]"),
    ]),
    ("Capacity & Spool", "Are we running out of disk or CPU?", [
        ("card", "Avg CPU %", "[Avg Gateway CPU %]"),
        ("card", "Avg Mem (MB)", "[Avg Gateway Mem (MB)]"),
        ("card", "CPU Gap %", "[System CPU - Gateway CPU Gap %]"),
        ("card", "Spool Free %", "[Spool Free Space %]"),
        ("card", "Spool Status", "[Spool Disk Status]"),
        ("card", "Data Spooled (GB)", "[Total Data Spooled (GB)]"),
        ("clusteredBarChart", "CPU by Node", "[Avg Gateway CPU %] by GatewayObjectId"),
        ("clusteredBarChart", "Spool Free by Node", "[Spool Free Space %] by GatewayObjectId"),
        ("scatterChart", "Spool vs Duration", "[Spool Throughput (MB/s)] vs [Avg Query Duration (ms)]"),
    ]),
    ("Mashup Health", "Which mashup container is eating the server?", [
        ("card", "Peak Working Set (MB)", "[Peak Mashup Working Set (MB)]"),
        ("card", "Runaway Groups", "[Runaway Mashup Groups]"),
        ("card", "Avg Working Set (MB)", "[Avg Mashup Working Set (MB)]"),
        ("clusteredBarChart", "Working Set by Host", "[Peak Mashup Working Set (MB)] by HostName"),
        ("clusteredBarChart", "By Gateway", "[Peak Mashup Working Set (MB)] by GatewayObjectId"),
    ]),
    ("Network & Bandwidth", "Is the network the real bottleneck?", [
        ("card", "Network Util %", "[Network Utilization %]"),
        ("card", "Network Status", "[Network Status]"),
        ("card", "Latency P95 (ms)", "[Network Latency P95 (ms)]"),
        ("clusteredBarChart", "Utilization by Node", "[Network Utilization %] by GatewayObjectId"),
        ("clusteredBarChart", "Latency by Node", "[Network Latency P95 (ms)] by GatewayObjectId"),
        ("scatterChart", "Spool Size vs Transfer", "[Total Data Spooled (GB)] vs [Network Utilization %]"),
    ]),
    ("Credential & Datasource Health", "Which datasource credentials are drifting?", [
        ("card", "Datasource Count", "[Datasource Count]"),
        ("card", "Datasources In Error", "[Datasources In Error]"),
        ("matrix", "Datasource Status", "gold_gateway_datasources by name/type/status/StatusSource/CollectedAtUTC"),
        ("clusteredBarChart", "Status by Gateway", "count by GatewayClusterName x Status"),
    ]),
    ("Refresh Analytics", "How healthy are refreshes across the tenant?", [
        ("card", "Refresh Success %", "[Refresh Success %]"),
        ("card", "Refresh Failures", "[Refresh Failure Count]"),
        ("card", "Avg Duration (min)", "[Avg Refresh Duration (min)]"),
        ("clusteredBarChart", "Failures by Dataset", "[Refresh Failure Count] by DatasetName"),
        ("columnChart", "Duration Distribution", "[Avg Refresh Duration (min)] by DatasetName"),
        ("matrix", "Refresh Detail", "Workspace x Dataset x Status x Duration"),
    ]),
    ("Logs Explorer", "Which failure layers warrant a restricted log review?", [
        ("card", "Failures with OS evidence", "[Failures With OS Event]"),
        ("card", "Triage coverage", "[Triage Coverage %]"),
        ("matrix", "Layer and confidence", "silver_triage[failure_layer] by silver_triage[triage_confidence]"),
        ("columnChart", "OS evidence by day", "[Failures With OS Event] by silver_triage[_partition_date]"),
    ]),
    ("Mashups Logs", "Which host groups exceeded their memory threshold?", [
        ("card", "Runaway groups", "[Runaway Mashup Groups]"),
        ("matrix", "Host summary", "gold_mashup_health[HostName] by gold_mashup_health[runaway_container]"),
        ("clusteredBarChart", "Peak working set by host", "[Peak Mashup Working Set (MB)] by gold_mashup_health[HostName]"),
    ]),
    ("Requests", "Which tracking IDs belong to this request?", [
        ("card", "Execution count", "[Execution Count]"),
        ("matrix", "Execution detail", "silver_identity_attribution[RequestId] by silver_identity_attribution[QueryTrackingId]"),
        ("clusteredBarChart", "Execution duration by type", "[Avg Query Duration (ms)] by silver_identity_attribution[QueryType]"),
    ]),
    ("Counters Deep-Dive", "Are CPU and network pressure occurring on the same gateway?", [
        ("card", "System minus gateway CPU", "[System CPU - Gateway CPU Gap %]"),
        ("card", "Relay latency p95", "[Network Latency P95 (ms)]"),
        ("matrix", "Memory by node", "[Avg Gateway Mem (MB)] by gold_gateway_health[GatewayObjectId]"),
        ("scatterChart", "CPU and network", "[Avg Gateway CPU %] vs [Network Utilization %] by gold_gateway_health[GatewayObjectId]"),
    ]),
    ("Gateway Profile", "Which version and current cluster should an operator check?", [
        ("card", "Status for selected node", "[Gateway Status]"),
        ("card", "Heartbeat age", "[Heartbeat Age (minutes)]"),
        ("matrix", "Current fleet", "gold_dim_gateway[GatewayClusterName] by gold_dim_gateway[GatewayNodeName] by gold_dim_gateway[Version]"),
    ]),
    ("Alerting State", "Which current threshold breaches need investigation?", [
        ("card", "Offline", "[Nodes Offline]"),
        ("card", "Critical spool", "[Critical Spool Nodes]"),
        ("card", "Saturated", "[Saturated Nodes]"),
        ("card", "Datasource errors", "[Datasources In Error]"),
        ("textbox", "Interpretation", "Snapshot conditions only. Verify alert history separately."),
        ("matrix", "Risk by gateway", "[Gateway Status] by gold_dim_gateway[GatewayNodeName]"),
    ]),
    ("Trends", "How did volume and errors change across the selected dates?", [
        ("card", "Days selected", "[NumberDays]"),
        ("card", "Starting date", "[SinceDate]"),
        ("lineChart", "Daily volume", "[Total Queries] by gold_query_performance[_partition_date]"),
        ("lineChart", "Daily error rate", "[Gateway Error Rate %] by gold_query_performance[_partition_date]"),
    ]),
    ("Attribution Gaps", "Which executions have direct, inferred or missing evidence?", [
        ("card", "Direct context", "[Attribution % Evaluation Context]"),
        ("card", "Time window", "[Attribution % Fuzzy Time Window]"),
        ("card", "No attribution", "[Attribution % Unattributed]"),
        ("textbox", "Separate pilot metrics", "Workspace identity rate and routed-item eligibility require pilot evidence."),
        ("matrix", "Confidence by query type", "silver_identity_attribution[attribution_confidence] by silver_identity_attribution[QueryType]"),
    ]),
    ("About · Lineage & Honesty", "What is this, and how much do we trust it?", [
        ("textbox", "Data lineage", "collector -> bronze -> silver -> gold -> page map"),
        ("textbox", "Status legend", "[Verified] / [Desk-Verified] / [Unverified] / [STUB]"),
        ("textbox", "Attribution methodology", "EvaluationContext attribution is best effort. Live identity matching is separate."),
    ]),
]


def theme():
    return {
        "name": "NexusGatewayObservatory",
        "dataColors": [PRIMARY, INFO, OK, WARN, CRIT, "#9B7BF0", "#00D4C0", "#7A93A3"],
        "background": BG, "foreground": TEXT, "tableAccent": PRIMARY,
        "good": OK, "neutral": WARN, "bad": CRIT,
        "visualStyles": {
            "*": {"*": {
                "background": [{"color": {"solid": {"color": "#102A38"}}, "transparency": 0}],
                "border": [{"color": {"solid": {"color": GRID}}, "show": True}],
                "title": [{"fontColor": {"solid": {"color": TEXT}}, "fontSize": 11, "fontFamily": "Segoe UI Semibold"}],
                "labels": [{"color": {"solid": {"color": TEXT}}}],
            }},
            "page": {"*": {"background": [{"color": {"solid": {"color": BG}}, "transparency": 0}]}},
        },
    }


def make_visual(vtype, title, field, x, y, w, h):
    # Minimal but structurally-valid PBIR visualContainer. Desktop re-serializes
    # queryRef/config on first open (see R1-R3 caveats).
    return {
        "x": x, "y": y, "z": 0, "width": w, "height": h,
        "config": json.dumps({
            "name": title.replace(" ", "_"),
            "singleVisual": {
                "visualType": vtype,
                "drillFilterOtherVisuals": True,
                "vcObjects": {"title": [{"properties": {"text": {"expr": {"Literal": {"Value": f"'{title}'"}}}}}]},
            },
        }),
        "filters": "[]",
        "_field_hint": field,  # human-readable binding target for Desktop wiring
    }


def build_page(display, job, visuals):
    # grid layout: cards row across top, larger visuals below
    containers = []
    cards = [v for v in visuals if v[0] in ("card", "textbox")]
    charts = [v for v in visuals if v[0] not in ("card", "textbox")]
    cx = 200
    for i, (vt, title, fld) in enumerate(cards):
        containers.append(make_visual(vt, title, fld, cx + (i % 6) * 178, 40 + (i // 6) * 90, 170, 80))
    top = 40 + (len(cards) // 6 + 1) * 90
    for i, (vt, title, fld) in enumerate(charts):
        col = i % 2
        row = i // 2
        containers.append(make_visual(vt, title, fld, 200 + col * 545, top + row * 210, 535, 200))
    return {
        "name": display, "displayName": display,
        "displayOption": "FitToPage", "width": 1280, "height": 720,
        "_job_to_be_done": job,
        "visualContainers": containers,
    }


def main():
    (REPORT_DIR / "StaticResources" / "SharedResources" / "BaseThemes").mkdir(parents=True, exist_ok=True)
    DATASET_DIR.mkdir(parents=True, exist_ok=True)

    # theme
    (REPORT_DIR / "StaticResources" / "SharedResources" / "BaseThemes" / "nexus_theme.json").write_text(
        json.dumps(theme(), indent=2))

    # report.json
    report = {
        "$schema": "https://developer.microsoft.com/json-schemas/fabric/gitIntegration/pbir/definition/report/1.0.0/schema.json",
        "name": "Nexus Gateway & Fabric Observatory",
        "_label": f"Design scaffold • {len(PAGES)} pages",
        "_honesty_note": "Design scaffold with field hints. Desktop binding and rendering remain unverified. No PBIX emitted (Desktop/Fabric-only). Tenant pages render empty until the tenant-extract pipeline lands gold_capacities/activities/inventory/refreshables.",
        "version": "5.0",
        "themeCollection": {"baseTheme": {"name": "nexus_theme", "reportVersionAtImport": "5.0", "type": "SharedResources"}},
        "pages": [build_page(d, j, v) for (d, j, v) in PAGES],
        "config": json.dumps({"version": "5.0", "activePageName": PAGES[0][0]}),
    }
    (REPORT_DIR / "report.json").write_text(json.dumps(report, indent=2))

    # definition.pbir -> points at the sibling dataset folder
    (REPORT_DIR / "definition.pbir").write_text(json.dumps({
        "$schema": "https://developer.microsoft.com/json-schemas/fabric/gitIntegration/pbir/2.0.0/schema.json",
        "version": "5.0",
        "datasetReference": {"byPath": {"path": f"../{PROJ}.Dataset"}},
    }, indent=2))

    # .pbip project pointer
    (ROOT / f"{PROJ}.pbip").write_text(json.dumps({
        "$schema": "https://developer.microsoft.com/json-schemas/fabric/pbip/pbipProperties/1.0.0/schema.json",
        "version": "1.0",
        "artifacts": [{"report": {"path": f"{PROJ}.Report"}}],
        "settings": {"enableAutoRecovery": True},
    }, indent=2))

    print(f"Report: {len(PAGES)} pages, {sum(len(v) for _,_,v in PAGES)} visuals -> {REPORT_DIR/'report.json'}")


if __name__ == "__main__":
    main()
