# Gateway and tenant report

The [Nexus project](Nexus_Gateway_Observatory.pbip) contains a 12-page design,
a generated semantic model and a [measure catalog](../semantic-model/measures.dax).
The report JSON contains layout and field hints. The hints describe intended
bindings. Desktop rendering, DAX evaluation, Direct Lake connections and
publication are **unverified**. The original four-page `gateway_monitor.report.json`
and standalone `definition.pbir` are historical design references.

## Reproduce the report checks

From the repository root, run the following commands with Python 3.12.

```sh
python starter/report/build_report.py
python starter/report/build_dataset_tmdl.py
python starter/tests/test_report_contract.py
```

The test regenerates assets in a temporary directory, compares them with the
committed files and checks relationship keys, measure names and qualified column
references. The Spark integration suite compares model fields with actual
gateway pipeline outputs. These checks cannot evaluate a DAX expression or
establish that Desktop will accept the project.

## What the metrics mean

| Question | Grain and source | Interpretation |
| --- | --- | --- |
| How long did queries take? | One execution per request and tracking ID in `silver_identity_attribution` | Average and P95 use individual durations. Use this table for source and artifact slicers on duration visuals. |
| How many queries failed? | Gateway, source, query type and hour in `gold_query_performance` | Sum errors and queries before dividing. Filters on execution detail do not propagate between facts. |
| Which gateways are affected? | One current gateway in `gold_dim_gateway_current` | Current membership filters query facts. SCD2 history remains separate. |
| Which credentials need investigation? | Cluster and datasource within one complete inventory file in `gold_gateway_datasources` | Inspect observation time and probe provenance. Failed probes are unknown. Connection details stay out of this projection. |
| When did this happen? | A date key from the UTC day of each event | Use a UTC Spark session. Keep timestamps for diagnosis. The Date table starts in 2024 and extends through next year at refresh. |
| How complete is attribution? | Executions with an attribution signal divided by total executions | The KQL identity match experiment has a separate denominator. Coverage does not prove a person's identity. |

Gateway health and mashup health are current snapshots. Historical trends
require a retained time series. Use the [engineering review](../../docs/ENGINEERING-REVIEW.md)
for deployment prerequisites and recovery procedures.

## Pilot verification

1. In an isolated workspace, verify the physical tables and date range against the
   approved source. Enable datasource enumeration for the datasource page.
2. Configure the Direct Lake connection, bind the model, mark the Date table,
   import the measures and wire each visual in Desktop. Validate each page
   against its source totals, including a non-midnight event and a missing probe.
3. Review access, refresh behavior and alert delivery before publication.
   Record any unsupported model features or bindings. The repository does
   not include a validated PBIX.

See the [design history](REPORT-DESIGN-SPEC.md) and [third-party notices](../../NOTICE).
The design draws on [pbigtwmonitor](https://github.com/RuiRomano/pbigtwmonitor)
and [fuam-basic](https://github.com/GT-Analytics/fuam-basic).
