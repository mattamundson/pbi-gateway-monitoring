"""Side-by-side rehearsal only. Never overwrite or infer a historical event ID."""


def project_v1(source):
    from pyspark.sql import functions as F
    fields = dict(source.dtypes)
    if not {"GatewayHostName", "TimeCreated", "EventId"} <= fields.keys():
        raise ValueError("not a gateway event table")
    for name, dtype in (("EventRecordId", "bigint"), ("EventKey", "string")):
        if name not in fields:
            source = source.withColumn(name, F.lit(None).cast(dtype))
        elif fields[name] != dtype:
            raise ValueError(f"Incompatible existing {name} type")
    return source


def rehearse(source):
    projected = project_v1(source)
    restored = projected.select(*source.columns)
    if not source.exceptAll(restored).isEmpty() or not restored.exceptAll(source).isEmpty():
        raise ValueError("event migration changed the original multiset")
    return projected
