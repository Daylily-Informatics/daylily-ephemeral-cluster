"""Public, incremental account cost facts for Ursa. Never writes CCenter usage.

The explicit source config owns AWS identities, column mappings and price inputs.
CUR queries are partition-pruned and reused until the export manifest changes.
No Cost Explorer requests or sequencing-object enumeration are performed.
"""
from __future__ import annotations

import json
import re
import time
from collections import Counter
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from urllib.parse import urlparse

import boto3
from botocore.exceptions import ClientError

from daylily_ec.aws.cur import _wait_for_query

SCHEMA = "dyec.cost_reporting_snapshot.v1"


def identifier(value):
    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", str(value)):
        raise ValueError(f"Invalid SQL identifier: {value!r}")
    return '"' + value + '"'


def literal(value):
    return "'" + str(value).replace("'", "''") + "'"


def timestamp():
    return datetime.now(timezone.utc).isoformat()


def s3_parts(uri):
    parsed = urlparse(uri)
    if parsed.scheme != "s3" or not parsed.netloc or not parsed.path.strip("/"):
        raise ValueError("An explicit S3 object/prefix URI is required")
    return parsed.netloc, parsed.path.lstrip("/")


class Calls:
    def __init__(self, session):
        self.session = session
        self.counts = Counter()
        self.queries = []

    def call(self, service, region, operation, **kwargs):
        self.counts[f"{service}.{operation}"] += 1
        return getattr(self.session.client(service, region_name=region), operation)(**kwargs)

    def pages(self, service, region, operation, key, **kwargs):
        result = []
        while True:
            page = self.call(service, region, operation, **kwargs)
            result.extend(page.get(key, []))
            token = page.get("NextToken")
            if not token:
                return result
            kwargs["NextToken"] = token

    def query(self, source, sql):
        region = source["region"]
        owner = self
        class QueryLifecycle:
            last = None
            def get_query_execution(self, **kwargs):
                self.last = owner.call("athena", region, "get_query_execution", **kwargs)
                return self.last
        client = QueryLifecycle()
        result = self.call("athena", region, "start_query_execution",
            QueryString=sql, QueryExecutionContext={"Database": source["database"]},
            ResultConfiguration={"OutputLocation": source["output_s3_uri"]},
            WorkGroup=source["workgroup"])
        query_id = result["QueryExecutionId"]
        # Use the existing owner lifecycle and native SUCCEEDED result.
        try:
            _wait_for_query(client, query_execution_id=query_id, poll_interval_seconds=2, timeout_seconds=300)
        finally:
            execution = (client.last or {}).get("QueryExecution", {})
            stats = execution.get("Statistics", {})
            self.queries.append({"query_id": query_id, "bytes_scanned": stats.get("DataScannedInBytes"),
                "engine_ms": stats.get("EngineExecutionTimeInMillis"), "region": region,
                "state": execution.get("Status", {}).get("State")})
        rows = []
        token = None
        names = None
        while True:
            kwargs = {"QueryExecutionId": query_id}
            if token:
                kwargs["NextToken"] = token
            page = self.call("athena", region, "get_query_results", **kwargs)
            if names is None:
                names = [c["Name"] for c in page["ResultSet"]["ResultSetMetadata"]["ColumnInfo"]]
                data = page["ResultSet"]["Rows"][1:]
            else:
                data = page["ResultSet"]["Rows"]
            rows.extend(dict(zip(names, [c.get("VarCharValue") for c in row["Data"]])) for row in data)
            token = page.get("NextToken")
            if not token:
                return rows


def billing_sql(source, period):
    """One account-wide query per changed month, no per-resource fanout."""
    columns = source["columns"]
    required = {"account", "start", "end", "amount", "currency", "service", "resource", "region", "usage_type", "operation", "line_type", "tags"}
    if required - columns.keys():
        raise ValueError("CUR column mapping missing: " + ", ".join(sorted(required - columns.keys())))
    def col(key, sql_type="varchar"):
        return identifier(columns[key]) if columns.get(key) else f"CAST(NULL AS {sql_type})"
    tags = identifier(columns["tags"])
    def tag(key):
        value = source["tag_keys"].get(key)
        return f"element_at({tags}, {literal(value)})" if value else "CAST(NULL AS varchar)"
    dimensions = {
        "account_id": col("account"), "region": col("region"), "az": col("az"),
        "service": col("service"), "resource_id": col("resource"), "usage_type": col("usage_type"),
        "operation": col("operation"), "line_type": col("line_type"), "currency": col("currency"),
        "cluster": tag("cluster"), "project": tag("project"), "cost_center": tag("cost_center"), "budget": tag("budget"),
        "tenant_id": tag("tenant_id"), "purchase_option": col("purchase_option"),
        "usage_unit": col("usage_unit"),
        "instance_type": col("instance_type"), "from_region": col("from_region"), "to_region": col("to_region"),
        "usage_day": f"date_trunc('day', {col('start')})",
    }
    selectors = [f"{expr} AS {identifier(name)}" for name, expr in dimensions.items()]
    selectors.extend([f"min({col('start')}) AS period_start", f"max({col('end')}) AS period_end",
                      f"CAST(sum(CAST({col('amount')} AS decimal(38,12))) AS varchar) AS amount_usd",
                      f"CAST(sum(CAST({col('quantity')} AS double)) AS varchar) AS quantity"])
    return ("SELECT " + ",\n".join(selectors) + "\nFROM " + identifier(source["database"]) + "." + identifier(source["table"])
        + "\nWHERE " + identifier(source["partition_column"]) + " = " + literal(period)
        + " AND " + col("account") + " = " + literal(source["account_id"])
        + "\nGROUP BY " + ",".join(str(i) for i in range(1, len(dimensions) + 1)))


def transfer_kind(service, usage):
    if "NatGateway" in usage:
        return "nat_processing"
    if "DataTransfer-Regional-Bytes" in usage or "InterZone" in usage:
        return "cross_az"
    if "AWS-Out-Bytes" in usage or "AWS-In-Bytes" in usage:
        return "cross_region"
    if "DataTransfer-Out-Bytes" in usage or "DataTransfer-Out-OBytes" in usage:
        return "cloudfront_egress" if service == "AmazonCloudFront" else "internet"
    if "ABytes" in usage:
        return "transfer_acceleration"
    return None


def classify(row, config):
    row = dict(row)
    if row.get("account_id") != config["account_id"] or row.get("currency") != "USD":
        raise ValueError("Cost reporting requires the configured account and USD billing currency")
    for key in ("amount_usd", "quantity"):
        row[key] = None if row.get(key) is None else float(Decimal(row[key]))
    for key in ("period_start", "period_end"):
        parsed = datetime.fromisoformat(str(row[key]).replace("Z", "+00:00"))
        row[key] = parsed.replace(tzinfo=timezone.utc).isoformat()
    row["basis"] = "aws_unblended"
    row["transfer_kind"] = transfer_kind(row.get("service"), row.get("usage_type") or "")
    row["adjustment"] = row.get("line_type") in {"Credit", "Refund", "Tax", "Fee", "RIFee", "SavingsPlanRecurringFee", "SavingsPlanUpfrontFee", "SavingsPlanNegation"}
    row["bucket"] = None
    if row.get("service") == "AmazonS3" and row.get("resource_id"):
        raw = row["resource_id"].removeprefix("arn:aws:s3:::")
        row["bucket"] = raw.split("/", 1)[0]
    mapping = next((m for m in config["resource_mappings"] if m["resource_id"] == row.get("resource_id")
                    and m["account_id"] == row["account_id"] and m["region"] == row.get("region")), None)
    if mapping:
        for field in ("project", "cluster", "tenant_id", "budget", "analysis_infrastructure"):
            if field in mapping:
                row[field] = mapping[field]
    row["analysis_infrastructure"] = bool(row.get("analysis_infrastructure") or row.get("cluster") or
        row.get("bucket") in config["analysis_buckets"])
    row["resource_key"] = ":".join(str(row.get(k) or "unassigned") for k in ("account_id", "region", "service", "resource_id"))
    return row


def collect_billing(calls, config, previous):
    source = config["cur"]
    output = {}
    errors = []
    now = datetime.now(timezone.utc)
    periods = sorted({(now - timedelta(days=days)).strftime("%Y-%m") for days in range(398)
                      if (now - timedelta(days=days)).strftime("%Y-%m") >= source["first_billing_month"]})
    for period in periods:
        uri = source["manifest_uri_template"].format(month=period, year=period[:4])
        bucket, key = s3_parts(uri)
        try:
            manifest = calls.call("s3", source["region"], "get_object", Bucket=bucket, Key=key)
            definition = json.loads(manifest["Body"].read())
            available = {c["name"] for c in definition["columns"]}
            required = {value for value in source["columns"].values() if value}
            if required - available:
                raise ValueError("CUR delivery has not supplied configured columns: " + ", ".join(sorted(required-available)))
            version = str(manifest.get("VersionId") or manifest["ETag"])
            cached = previous.get(period)
            if cached and cached["source_version"] == version:
                output[period] = {k: v for k, v in cached.items() if k != "refresh_error"}
                continue
            rows = calls.query(source, billing_sql(source, period))
            output[period] = {"source_version": version, "observed_at": timestamp(),
                "source_updated_at": manifest["LastModified"].isoformat(),
                "source_uri": uri, "rows": [classify(row, config) for row in rows]}
        except Exception as exc:
            errors.append({"source": "cur", "period": period, "error": str(exc)})
            # Retain historical facts with their old observation clock and an explicit error.
            if period in previous:
                output[period] = {**previous[period], "refresh_error": str(exc)}
    return output, errors


def inspect_sources(profile, billing_region, inventory_buckets):
    """Explicit operator inventory of source definitions, never auto-select sources."""
    calls = Calls(boto3.Session(profile_name=profile))
    exports = calls.pages("bcm-data-exports", billing_region, "list_exports", "Exports")
    definitions = [calls.call("bcm-data-exports", billing_region, "get_export", ExportArn=e["ExportArn"])["Export"] for e in exports]
    inventories = []
    for bucket in inventory_buckets:
        response = calls.call("s3", billing_region, "list_bucket_inventory_configurations", Bucket=bucket)
        while True:
            inventories.extend({"bucket": bucket, "configuration": c} for c in response.get("InventoryConfigurationList", []))
            if not response.get("IsTruncated"):
                break
            response = calls.call("s3", billing_region, "list_bucket_inventory_configurations", Bucket=bucket, ContinuationToken=response["NextContinuationToken"])
    return {"schema": "dyec.cost_reporting_sources.v1", "exports": definitions, "inventories": inventories, "calls": dict(calls.counts)}


def source_metadata(profile, region, uri):
    """Read one exact source manifest, or list one exact metadata prefix."""
    calls = Calls(boto3.Session(profile_name=profile))
    bucket, key = s3_parts(uri)
    if uri.endswith("/"):
        result = []
        kwargs = {"Bucket": bucket, "Prefix": key, "Delimiter": "/"}
        while True:
            page = calls.call("s3", region, "list_objects_v2", **kwargs)
            result.extend(page.get("CommonPrefixes", []))
            result.extend({"Key": r["Key"], "LastModified": r["LastModified"].isoformat()} for r in page.get("Contents", []))
            if not page.get("IsTruncated"):
                break
            kwargs["ContinuationToken"] = page["NextContinuationToken"]
        return {"uri": uri, "entries": result}
    result = calls.call("s3", region, "get_object", Bucket=bucket, Key=key)
    return {"uri": uri, "modified_at": result["LastModified"].isoformat(), "manifest": json.loads(result["Body"].read())}


def ensure_inventory(config_path):
    """Create the explicitly selected daily inventory and its partitioned Athena table.

    Owns only one inventory ID, one table and one destination policy statement.
    No object listing, deletion, lifecycle policy or bucket creation is performed.
    """
    from daylily_ec.aws.cur_export import ensure_glue_database
    config = json.loads(Path(config_path).read_text())
    if config["schema"] != "dyec.cost_inventory_config.v1":
        raise ValueError("Unsupported inventory source configuration")
    session = boto3.Session(profile_name=config["profile"])
    region, account = config["region"], config["account_id"]
    source, destination = config["bucket"], config["destination_bucket"]
    name, prefix = config["inventory_id"], config["destination_prefix"].strip("/")
    s3 = session.client("s3", region_name=region)
    # Same-region placement is part of the S3 Inventory source contract.
    for bucket in (source, destination):
        actual = s3.get_bucket_location(Bucket=bucket, ExpectedBucketOwner=account)["LocationConstraint"] or "us-east-1"
        if actual != region:
            raise ValueError(f"Inventory bucket {bucket} is in {actual}, not configured region {region}")
    try:
        policy = json.loads(s3.get_bucket_policy(Bucket=destination, ExpectedBucketOwner=account)["Policy"])
    except ClientError as exc:
        if exc.response["Error"]["Code"] != "NoSuchBucketPolicy":
            raise
        policy = {"Version": "2012-10-17", "Statement": []}
    sid = "UrsaCostInventory" + re.sub(r"[^A-Za-z0-9]", "", source)
    statement = {"Sid": sid, "Effect": "Allow", "Principal": {"Service": "s3.amazonaws.com"},
        "Action": "s3:PutObject", "Resource": f"arn:aws:s3:::{destination}/{prefix}/*",
        "Condition": {"ArnLike": {"aws:SourceArn": f"arn:aws:s3:::{source}"},
                      "StringEquals": {"aws:SourceAccount": account, "s3:x-amz-acl": "bucket-owner-full-control"}}}
    policy["Statement"] = [r for r in policy["Statement"] if r.get("Sid") != sid] + [statement]
    s3.put_bucket_policy(Bucket=destination, ExpectedBucketOwner=account, Policy=json.dumps(policy))
    s3.put_bucket_inventory_configuration(Bucket=source, Id=name, ExpectedBucketOwner=account,
        InventoryConfiguration={"Id": name, "IsEnabled": True, "IncludedObjectVersions": "All",
            "Schedule": {"Frequency": "Daily"}, "OptionalFields": ["Size", "LastModifiedDate", "StorageClass"],
            "Destination": {"S3BucketDestination": {"AccountId": account, "Bucket": f"arn:aws:s3:::{destination}",
                "Prefix": prefix, "Format": "Parquet", "Encryption": {"SSES3": {}}}}})
    glue = session.client("glue", region_name=region)
    ensure_glue_database(glue, config["database"])
    columns = [("bucket", "string"), ("key", "string"), ("version_id", "string"), ("is_latest", "boolean"),
        ("is_delete_marker", "boolean"), ("size", "bigint"), ("last_modified_date", "timestamp"), ("storage_class", "string")]
    table = {"Name": config["table"], "TableType": "EXTERNAL_TABLE", "PartitionKeys": [{"Name": "dt", "Type": "string"}],
        "StorageDescriptor": {"Columns": [{"Name": n, "Type": t} for n,t in columns],
            "Location": f"s3://{destination}/{prefix}/{source}/{name}/hive/",
            "InputFormat": "org.apache.hadoop.hive.ql.io.SymlinkTextInputFormat",
            "OutputFormat": "org.apache.hadoop.hive.ql.io.IgnoreKeyTextOutputFormat",
            "SerdeInfo": {"SerializationLibrary": "org.apache.hadoop.hive.ql.io.parquet.serde.ParquetHiveSerDe"}},
        "Parameters": {"EXTERNAL": "TRUE", "dayec:managed": "ursa-cost-inventory",
            "projection.enabled": "true", "projection.dt.type": "date", "projection.dt.format": "yyyy-MM-dd-HH-mm",
            "projection.dt.range": config["first_delivery_date"] + "-00-00,NOW", "projection.dt.interval": "1",
            "projection.dt.interval.unit": "HOURS"}}
    try:
        existing = glue.get_table(DatabaseName=config["database"], Name=config["table"])["Table"]
    except ClientError as exc:
        if exc.response["Error"]["Code"] != "EntityNotFoundException":
            raise
        glue.create_table(DatabaseName=config["database"], TableInput=table)
    else:
        if existing.get("Parameters", {}).get("dayec:managed") != "ursa-cost-inventory":
            raise ValueError("Inventory table is not owned by Ursa cost reporting")
        glue.update_table(DatabaseName=config["database"], TableInput=table)
    return {"schema": "dyec.cost_inventory_source.v1", "status": "CONFIGURED", "bucket": source,
        "inventory_id": name, "delivery_prefix_uri": f"s3://{destination}/{prefix}/{source}/{name}/",
        "database": config["database"], "table": config["table"], "region": region,
        "first_delivery": "AWS delivery pending; not a completed inventory"}


def collect_instances(calls, config):
    rows, errors = [], []
    for region in config["regions"]:
        try:
            reservations = calls.pages("ec2", region, "describe_instances", "Reservations",
                Filters=[{"Name": "instance-state-name", "Values": ["running"]}])
            instances = [item for reservation in reservations for item in reservation["Instances"]]
            types = sorted({item["InstanceType"] for item in instances})
            details = {}
            for offset in range(0, len(types), 100):
                details.update({item["InstanceType"]: item for item in calls.pages("ec2", region,
                    "describe_instance_types", "InstanceTypes", InstanceTypes=types[offset:offset + 100])})
            spot_types = sorted({i["InstanceType"] for i in instances if i.get("InstanceLifecycle") == "spot"})
            prices = {}
            for offset in range(0, len(spot_types), 100):
                history = calls.pages("ec2", region, "describe_spot_price_history", "SpotPriceHistory",
                    InstanceTypes=spot_types[offset:offset + 100], ProductDescriptions=["Linux/UNIX"],
                    StartTime=datetime.now(timezone.utc))
                for item in history:
                    key = (item["InstanceType"], item["AvailabilityZone"])
                    if key not in prices or item["Timestamp"] > prices[key]["Timestamp"]:
                        prices[key] = item
            for item in instances:
                tags = {tag["Key"]: tag["Value"] for tag in item.get("Tags", [])}
                tag_keys = config["instance_tag_keys"]
                cluster = tags.get(tag_keys["cluster"])
                if not cluster:
                    continue
                az = item["Placement"]["AvailabilityZone"]
                quote = prices.get((item["InstanceType"], az)) if item.get("InstanceLifecycle") == "spot" else None
                vcpus = details[item["InstanceType"]]["VCpuInfo"]["DefaultVCpus"]
                rows.append({"account_id": config["account_id"], "region": region, "az": az,
                    "resource_id": item["InstanceId"], "cluster": cluster,
                    "partition": tags.get(tag_keys["partition"]), "node_type": tags.get(tag_keys["node_type"]),
                    "instance_type": item["InstanceType"], "purchase_option": item.get("InstanceLifecycle", "on_demand"),
                    "vcpus": vcpus, "hourly_usd": float(quote["SpotPrice"]) if quote else None,
                    "price_observed_at": quote["Timestamp"].isoformat() if quote else None,
                    "observed_at": timestamp(), "launched_at": item["LaunchTime"].isoformat(),
                    "node_name": tags.get(tag_keys["node_name"]), "basis": "spot_market_estimate"})
        except Exception as exc:
            errors.append({"source": "instances", "region": region, "error": str(exc)})
    return rows, errors


def billing_capacity(calls, periods, previous):
    """Price/capacity denominator from billed usage and AWS instance specifications."""
    catalog = dict(previous)
    wanted = {}
    errors = []
    for source in periods.values():
        for row in source["rows"]:
            if row.get("instance_type") and row.get("region") and row["service"] == "AmazonEC2":
                wanted.setdefault(row["region"], set()).add(row["instance_type"])
    for region, names in wanted.items():
        missing = sorted(name for name in names if region+":"+name not in catalog)
        try:
            for offset in range(0, len(missing), 100):
                for item in calls.pages("ec2", region, "describe_instance_types", "InstanceTypes", InstanceTypes=missing[offset:offset+100]):
                    catalog[region+":"+item["InstanceType"]] = item["VCpuInfo"]["DefaultVCpus"]
        except Exception as exc:
            errors.append({"source": "billing_capacity", "region": region, "error": str(exc)})
    for source in periods.values():
        for row in source["rows"]:
            vcpus = catalog.get(str(row.get("region"))+":"+str(row.get("instance_type")))
            usage = row.get("usage_type") or ""
            compute = row["service"] == "AmazonEC2" and ("SpotUsage:" in usage or "BoxUsage:" in usage)
            row["compute_usage"] = compute
            row["provisioned_vcpu_hours"] = row["quantity"]*vcpus if compute and vcpus and row.get("quantity") is not None and row.get("usage_unit") in {"Hrs", "Hours", "hours"} else None
    return catalog, errors


def collect_inventory(calls, config, previous):
    rows, errors, versions = [], [], {}
    for source in config["inventories"]:
        name = source["bucket"]
        try:
            # Only inventory delivery metadata is listed, never source data objects.
            bucket, prefix = s3_parts(source["delivery_prefix_uri"])
            kwargs = {"Bucket": bucket, "Prefix": prefix.rstrip("/") + "/", "Delimiter": "/"}
            deliveries = []
            while True:
                page = calls.call("s3", source["region"], "list_objects_v2", **kwargs)
                deliveries.extend(p["Prefix"] for p in page.get("CommonPrefixes", [])
                    if re.search(r"/\d{4}-\d{2}-\d{2}T\d{2}-\d{2}Z/$", p["Prefix"]))
                if not page.get("IsTruncated"):
                    break
                kwargs["ContinuationToken"] = page["NextContinuationToken"]
            if not deliveries:
                raise ValueError("No inventory deliveries at the configured metadata prefix")
            delivery = max(deliveries)
            key = delivery + "manifest.json"
            dt = datetime.strptime(delivery.rstrip("/").rsplit("/", 1)[-1], "%Y-%m-%dT%H-%MZ")
            partition = dt.strftime("%Y-%m-%d-%H-%M")
            result = calls.call("s3", source["region"], "get_object", Bucket=bucket, Key=key)
            manifest = json.loads(result["Body"].read())
            version = str(result.get("VersionId") or result["ETag"])
            old = previous.get(name)
            if old and old["version"] == version:
                versions[name] = old
                rows.extend(old["rows"])
                continue
            selectors = []
            # Explicit disjoint mapping: longest declared prefix wins, remainder stays unassigned.
            for mapping in sorted(source["prefixes"], key=lambda m: -len(m["prefix"])):
                selectors.append("WHEN starts_with(key," + literal(mapping["prefix"]) + ") THEN " + literal(mapping["category"]))
            if source["category_mode"] == "prefix_depth_2":
                remainder = "concat(split_part(key,'/',1),'/',split_part(key,'/',2))"
            elif source["category_mode"] == "mapped_only":
                remainder = "'unassigned'"
            else:
                raise ValueError("Inventory category_mode must be prefix_depth_2 or mapped_only")
            category = "CASE " + " ".join(selectors) + " ELSE " + remainder + " END" if selectors else remainder
            sql = (f"SELECT {category} AS category, storage_class, sum(CAST(size AS bigint)) AS bytes, count(*) AS objects "
                f"FROM {identifier(source['database'])}.{identifier(source['table'])} "
                f"WHERE bucket={literal(name)} AND {identifier(source['partition_column'])}={literal(partition)} "
                "GROUP BY 1,2")
            observed = datetime.fromtimestamp(int(manifest["creationTimestamp"]) / 1000, timezone.utc).isoformat()
            data = [{**row, "bucket": name, "region": source["region"], "bytes": int(row["bytes"]),
                "objects": int(row["objects"]), "observed_at": observed, "basis": "inventory_storage_allocation",
                "versions": source["included_versions"], "tenant_id": source.get("tenant_id")}
                for row in calls.query(source, sql)]
            versions[name] = {"version": version, "rows": data}
            rows.extend(data)
        except Exception as exc:
            errors.append({"source": "inventory", "bucket": name, "error": str(exc)})
    return rows, versions, errors


def produce(config_path, output_path, *, previous_path=None):
    started = time.monotonic()
    config = json.loads(Path(config_path).read_text())
    if config.get("schema") != "dyec.cost_reporting_config.v1":
        raise ValueError("Unsupported cost reporting configuration")
    for key in ("config_revision", "profile", "account_id", "regions", "cur", "resource_mappings", "analysis_buckets", "inventories", "instance_tag_keys", "generation_prices", "storage_class_usage_types"):
        if key not in config:
            raise ValueError(f"Missing explicit cost reporting configuration: {key}")
    if not re.fullmatch(r"\d{12}", config["account_id"]) or not config["regions"]:
        raise ValueError("Explicit AWS account and regions are required")
    if config["cur"]["account_id"] != config["account_id"]:
        raise ValueError("CUR source account must match report account")
    output = Path(output_path)
    if not output.is_absolute() or not Path(config_path).is_absolute():
        raise ValueError("Cost reporting paths must be absolute")
    previous = json.loads(Path(previous_path).read_text()) if previous_path else {}
    if previous.get("config_revision") != config["config_revision"]:
        previous = {}  # An explicit source-contract revision invalidates cached attribution.
    calls = Calls(boto3.Session(profile_name=config["profile"]))
    periods, failures = collect_billing(calls, config, previous.get("billing_periods", {}))
    instance_type_vcpus, errors = billing_capacity(calls, periods, previous.get("instance_type_vcpus", {}))
    failures.extend(errors)
    instances, errors = collect_instances(calls, config)
    failures.extend(errors)
    inventory, inventory_versions, errors = collect_inventory(calls, config, previous.get("inventory_versions", {}))
    failures.extend(errors)
    prices = config["generation_prices"]
    query_cost = sum(max(10_000_000, ((q["bytes_scanned"] + 999999) // 1000000) * 1000000)
                     * float(prices["athena_usd_per_tb"]) / 1_000_000_000_000 for q in calls.queries
                     if q["bytes_scanned"] is not None and q["state"] in {"SUCCEEDED", "CANCELLED"})
    runtime = time.monotonic() - started
    components = {"athena_estimated_usd": query_cost, "cost_explorer_requests": 0,
        "cost_explorer_estimated_usd": 0, "worker_compute_estimated_usd": runtime / 3600 * float(prices["worker_hourly_usd"]) if prices["worker_hourly_usd"] is not None else None,
        "s3_request_estimated_usd": (calls.counts.get("s3.get_object", 0) * float(prices["s3_get_usd_per_1000"])
            + calls.counts.get("s3.list_objects_v2", 0) * float(prices["s3_list_usd_per_1000"])) / 1000}
    document = {"schema": SCHEMA, "config_revision": config["config_revision"], "generated_at": timestamp(), "account_id": config["account_id"],
        "regions": config["regions"], "billing_periods": periods, "instances": instances,
        "instance_type_vcpus": instance_type_vcpus,
        "inventory": inventory, "inventory_versions": inventory_versions, "failures": failures,
        "source_config": {"first_billing_month": config["cur"]["first_billing_month"],
            "resource_mappings": config["resource_mappings"], "storage_class_usage_types": config["storage_class_usage_types"]},
        "coverage": {"billing": "available" if periods else "unavailable", "inventory": "configured" if config["inventories"] else "not_configured"},
        "generation_cost": {**components, "billed_usd": None, "estimated_usd": sum(v for k,v in components.items() if k.endswith("_usd") and v is not None),
            "runtime_seconds": runtime, "calls": dict(calls.counts), "athena_queries": calls.queries,
            "price_observed_at": prices["observed_at"], "basis": "estimated_incremental_plus_allocated_compute",
            "worker_hourly_usd": prices["worker_hourly_usd"],
            "unknown_components": ["inventory delivery and retained artifact storage billed outside this invocation"]
                + (["shared worker compute rate is not configured"] if prices["worker_hourly_usd"] is None else [])}}
    output.parent.mkdir(parents=True, exist_ok=True)
    temporary = output.with_suffix(output.suffix + ".tmp")
    temporary.write_text(json.dumps(document, separators=(",", ":")))
    temporary.replace(output)
    return {"schema": SCHEMA, "status": "partial" if failures else "available", "output_path": str(output),
            "generated_at": document["generated_at"], "generation_cost": document["generation_cost"], "failures": failures}
