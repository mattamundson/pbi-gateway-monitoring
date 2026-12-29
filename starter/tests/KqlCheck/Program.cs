// Offline semantic analysis of the queries against the expected KQL database.
using Kusto.Language;
using Kusto.Language.Symbols;

var database = new DatabaseSymbol("Gateway", new TableSymbol[] {
    new TableSymbol("bronze_query_execution", "(RequestId:string, QueryTrackingId:string, QueryExecutionEndTimeUTC:datetime, GatewayObjectId:string, QueryType:string, QueryExecutionDuration:long, Success:bool)"),
    new TableSymbol("bronze_system_counter", "(CounterTimeUTC:datetime, SystemCPUPercent:real, GatewayObjectId:string)"),
    new TableSymbol("bronze_disk_spool", "(CollectedAtUTC:datetime, GatewayHostName:string, FreeSpaceBytes:long)"),
    new TableSymbol("PowerBIDatasetsWorkspace", "(Timestamp:datetime, OperationId:string, OperationName:string, ExecutingUser:string, ItemId:string, WorkspaceId:string, DurationMs:long, CpuTimeMs:long)")
});
var globals = GlobalState.Default.WithDatabase(database);
var files = Directory.GetFiles("starter/kql", "*.kql");
if (files.Length < 6) throw new Exception("Missing KQL assets");
foreach (var file in files) {
    var query = File.ReadAllText(file);
    foreach (var part in query.Split("// split-query", StringSplitOptions.RemoveEmptyEntries)) {
        var errors = KustoCode.ParseAndAnalyze(part, globals).GetDiagnostics()
            .Where(d => d.Severity == "Error").ToArray();
        foreach (var d in errors) Console.Error.WriteLine($"{file}@{d.Start} {d.Code} {d.Message}");
        if (errors.Length > 0) Environment.ExitCode = 1;
    }
    Console.WriteLine($"Analyzed {file}");
}
var bad = File.ReadAllText("starter/kql/01_identity_join.kql").Replace("QueryTrackingId", "QueryTrackingTypo");
if (!KustoCode.ParseAndAnalyze(bad, globals).GetDiagnostics().Any(d => d.Severity == "Error" && d.Message.Contains("QueryTrackingTypo")))
    throw new Exception("Analyzer failed to catch a missing column");
