"""Explicit no-replacement repair of disabled-backup fields on S3-linked FSx.

Planning creates a CloudFormation change set, never executes it. Applying
requires its reviewed local SHA and fresh provider/idle evidence.
"""
from __future__ import annotations

import copy
import hashlib
import json
import os
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote, urlparse
from uuid import uuid4

import boto3
import yaml

from daylily_ec.aws.cluster_tags import parse_tag_assignments, stack_id_from_describe_cluster
from daylily_ec.pcluster.runner import describe_cluster
from daylily_ec.workflow.compute_fleet import probe_cluster_idle

SCHEMA = "dyec.linked_fsx_tag_repair.v1"
STABLE = {"CREATE_COMPLETE", "UPDATE_COMPLETE", "UPDATE_ROLLBACK_COMPLETE"}


class LinkedFsxTagRepairError(RuntimeError):
    pass


def require(condition, message):
    if not condition:
        raise LinkedFsxTagRepairError(message)


def digest(raw):
    return hashlib.sha256(raw).hexdigest()


def encode(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), default=str).encode()


def write(path, value):
    raw = json.dumps(value, indent=2, default=str).encode() + b"\n"
    temporary = path.with_suffix(path.suffix + ".tmp")
    with temporary.open("xb") as handle:
        os.chmod(temporary, 0o600)
        handle.write(raw)
    os.replace(temporary, path)
    return digest(raw)


def now():
    return datetime.now(timezone.utc).isoformat()


def template(cfn, stack_id):
    body = cfn.get_template(StackName=stack_id, TemplateStage="Original")["TemplateBody"]
    parsed = yaml.safe_load(body) if isinstance(body, str) else body
    require(isinstance(parsed, dict) and isinstance(parsed.get("Resources"), dict),
            "The current CloudFormation template is malformed")
    return parsed, digest(encode(parsed))


def provider(session, *, cluster, region, profile, file_system_id):
    result = describe_cluster(cluster, region, profile=profile, executable="pcluster")
    require(result.success, "ParallelCluster describe failed")
    details = result.json_body
    require(details.get("clusterName") == cluster, "Cluster identity differs")
    stack_id = stack_id_from_describe_cluster(details)
    require(f":stack/{cluster}/" in stack_id, "Backing stack identity differs")
    cfn = session.client("cloudformation")
    stack = cfn.describe_stacks(StackName=stack_id)["Stacks"][0]
    require(stack["StackStatus"] in STABLE, "Backing stack is not stable")
    fsx = session.client("fsx")
    rows = fsx.describe_file_systems(FileSystemIds=[file_system_id])["FileSystems"]
    require(len(rows) == 1, "Filesystem identity is ambiguous")
    filesystem = rows[0]
    require(filesystem["FileSystemId"] == file_system_id
            and filesystem.get("FileSystemType") == "LUSTRE"
            and filesystem.get("Lifecycle") == "AVAILABLE"
            and filesystem.get("LustreConfiguration", {}).get("DeploymentType") == "PERSISTENT_2",
            "Repair requires one AVAILABLE PERSISTENT_2 Lustre filesystem")
    associations = []
    request = {"Filters": [{"Name": "file-system-id", "Values": [file_system_id]}]}
    seen_tokens = set()
    while True:
        page = fsx.describe_data_repository_associations(**request)
        associations.extend(page["Associations"])
        token = page.get("NextToken")
        if not token:
            break
        require(token not in seen_tokens, "Association pagination repeated a token")
        seen_tokens.add(token)
        request["NextToken"] = token
    require(associations and all(x.get("Lifecycle") == "AVAILABLE"
            and x.get("FileSystemId") == file_system_id and str(x.get("DataRepositoryPath", "")).startswith("s3://")
            for x in associations), "All linked S3 associations must be AVAILABLE")
    current, source_sha = template(cfn, stack_id)
    candidates = []
    for logical_id, resource in current["Resources"].items():
        if resource.get("Type") != "AWS::FSx::FileSystem":
            continue
        row = cfn.describe_stack_resource(StackName=stack_id, LogicalResourceId=logical_id)["StackResourceDetail"]
        if row["PhysicalResourceId"] == file_system_id:
            candidates.append(logical_id)
    require(len(candidates) == 1, "The explicit filesystem must belong to exactly one stack resource")
    return {"stack_id": stack_id, "stack_status": stack["StackStatus"],
            "cluster_status": details["clusterStatus"], "compute_fleet_status": details.get("computeFleetStatus"),
            "logical_id": candidates[0], "source_template_sha256": source_sha,
            "association_ids": sorted(x["AssociationId"] for x in associations)}, stack, current


def idle(cluster, region, profile):
    proof = probe_cluster_idle(cluster_name=cluster, region=region, profile=profile,
                               pcluster_executable="pcluster", timeout=180)
    require(proof.idle, "Repair requires no active DayOA controller or Slurm job")
    return proof.to_payload()


def stack_policy(cfn, stack_id):
    body = cfn.get_stack_policy(StackName=stack_id).get("StackPolicyBody")
    return json.loads(body) if body else None


def protected_policy(previous):
    # No policy means AWS permits every update. Preserve any existing statements.
    result = copy.deepcopy(previous) if previous is not None else {
        "Statement": [{"Effect": "Allow", "Action": "Update:*", "Principal": "*", "Resource": "*"}]}
    require(isinstance(result.get("Statement"), list), "Existing stack policy is malformed")
    result["Statement"].append({"Effect": "Deny", "Action": ["Update:Replace", "Update:Delete"],
                                "Principal": "*", "Resource": "*"})
    return result


def physical_resources(cfn, stack_id):
    rows = []
    request = {"StackName": stack_id}
    tokens = set()
    while True:
        page = cfn.list_stack_resources(**request)
        rows.extend(page["StackResourceSummaries"])
        token = page.get("NextToken")
        if not token:
            break
        require(token not in tokens, "Stack-resource pagination repeated a token")
        tokens.add(token)
        request["NextToken"] = token
    return {row["LogicalResourceId"]: row["PhysicalResourceId"] for row in rows
            if row.get("ResourceStatus") != "DELETE_COMPLETE"}


def validate_changes(cfn, change_set_id, stack_id, logical_id, *, protected=False, original=None):
    receipt = cfn.describe_change_set(ChangeSetName=change_set_id, StackName=stack_id,
                                      IncludePropertyValues=True)
    require(not receipt.get("NextToken"), "Change-set detail exceeds the reviewed single-page bound")
    require(receipt["Status"] == "CREATE_COMPLETE" and receipt["ExecutionStatus"] == "AVAILABLE",
            "Change set is not ready for reviewed execution")
    changes = receipt.get("Changes", [])
    require(changes, "Change set contains no repair")
    found = False
    for item in changes:
        row = item.get("ResourceChange", {})
        resource_id = row.get("LogicalResourceId")
        resource = (original or {}).get("Resources", {}).get(resource_id, {})
        association = (resource.get("Type") == "AWS::FSx::DataRepositoryAssociation"
                       and resource.get("Properties", {}).get("FileSystemId") == {"Ref": logical_id})
        conditional_allowed = protected and (resource_id == logical_id or association)
        require(item.get("Type") == "Resource" and row.get("Action") == "Modify"
                and (row.get("Replacement") == "False"
                     or conditional_allowed and row.get("Replacement") == "Conditional"),
                f"Change set proposes an unprotected addition, deletion or replacement: {resource_id}")
        scope = set(row.get("Scope", []))
        allowed_scope = {"Tags", "Properties", "Metadata"} if protected else (
            {"Tags", "Properties"} if resource_id == logical_id else {"Tags"})
        require(scope and scope <= allowed_scope,
                f"Change set modifies an unrelated resource attribute: {resource_id}")
        require(row.get("Details"), f"Change set omits property details: {resource_id}")
        for detail in row.get("Details", []):
            target = detail.get("Target", {})
            tag = target.get("Attribute") == "Tags" and target.get("RequiresRecreation") == "Never"
            backup = (resource_id == logical_id and target.get("Attribute") == "Properties"
                      and target.get("Name") == "LustreConfiguration"
                      and target.get("Path") == "/Properties/LustreConfiguration/AutomaticBackupRetentionDays"
                      and target.get("AttributeChangeType") == "Remove"
                      and target.get("RequiresRecreation") in ({"Never", "Conditionally"} if protected else {"Never"}))
            reference = (protected and association and target.get("Name") == "FileSystemId"
                         and target.get("Path") == "/Properties/FileSystemId"
                         and detail.get("Evaluation") == "Dynamic"
                         and detail.get("ChangeSource") in {"DirectModification", "ResourceReference"}
                         and detail.get("CausingEntity") in {None, logical_id})
            dependent = (protected and target.get("RequiresRecreation") == "Never" and (
                (resource.get("Type") == "AWS::CloudWatch::Dashboard"
                 and target.get("Path") == "/Properties/DashboardBody" and detail.get("Evaluation") == "Dynamic")
                or (resource.get("Type") == "AWS::CloudFormation::Stack"
                    and target.get("Name") == "Parameters" and logical_id in target.get("Path", "")
                    and detail.get("Evaluation") == "Dynamic")
                or (resource.get("Type") == "AWS::EC2::LaunchTemplate"
                    and target.get("Attribute") == "Metadata"
                    and target.get("Path") == "/Metadata/AWS::CloudFormation::Init")))
            require(tag or backup or reference or dependent,
                    f"Change set contains an unreviewed property target: {resource_id}/{target.get('Path')}")
        if resource_id == logical_id:
            found = True
    require(found, "Change set omitted the explicit FSx repair")
    return receipt


def run_repair(*, cluster, region, profile, file_system_id, plan_file,
               template_s3_prefix, set_values, apply, expected_plan_sha256,
               review_existing=False, protect_replacements=False):
    path = Path(plan_file).expanduser().absolute()
    require(not path.is_symlink(), "Plan must not be a symbolic link")
    session = boto3.Session(profile_name=profile, region_name=region)
    cfn = session.client("cloudformation")
    observed, stack, original = provider(session, cluster=cluster, region=region,
                                        profile=profile, file_system_id=file_system_id)
    proof = idle(cluster, region, profile)
    if review_existing:
        require(not apply and protect_replacements and not set_values and not template_s3_prefix,
                "Existing preview review requires explicit replacement protection and no new planning arguments")
        require(path.is_file() and digest(path.read_bytes()) == expected_plan_sha256,
                "Existing preview plan SHA differs")
        plan = json.loads(path.read_text())
        require(plan.get("schema_version") == SCHEMA and plan.get("status") == "PREPARING"
                and plan.get("change_set_id"), "Only an unexecuted retained preview can be reviewed")
        require(all(plan[k] == v for k, v in {"cluster": cluster, "region": region,
                "profile": profile, "file_system_id": file_system_id}.items()), "Plan target differs")
        require(observed == plan["provider"], "Provider or template changed since preview")
        proposed_body = cfn.get_template(StackName=observed["stack_id"],
                ChangeSetName=plan["change_set_id"], TemplateStage="Original")["TemplateBody"]
        proposed = yaml.safe_load(proposed_body) if isinstance(proposed_body, str) else proposed_body
        expected = copy.deepcopy(original)
        config = expected["Resources"][observed["logical_id"]]["Properties"]["LustreConfiguration"]
        require(type(config.get("AutomaticBackupRetentionDays")) is int
                and config["AutomaticBackupRetentionDays"] == 0, "Source no longer has explicit zero backup retention")
        del config["AutomaticBackupRetentionDays"]
        require(proposed == expected and digest(encode(proposed)) == plan["template_sha256"],
                "Preview template changes more than the reviewed zero backup property")
        changes = validate_changes(cfn, plan["change_set_id"], observed["stack_id"],
                observed["logical_id"], protected=True, original=original)
        require({x["Key"]: x["Value"] for x in changes["Tags"]} == plan["tags"], "Preview tags differ")
        previous_policy = stack_policy(cfn, observed["stack_id"])
        prior_path = path.with_name(path.stem + "-prior-preview.json")
        require(not prior_path.exists(), "Prior preview receipt already exists")
        write(prior_path, plan)
        plan.update(status="READY_FOR_REVIEW", reviewed_at=now(), idle_proof=proof,
                changes=changes["Changes"], changes_sha256=digest(encode(changes["Changes"])),
                prior_preview_sha256=expected_plan_sha256,
                replacement_protection={"previous_policy": previous_policy,
                    "required_policy": protected_policy(previous_policy),
                    "physical_resources": physical_resources(cfn, observed["stack_id"])})
        sha = write(path, plan)
        return {"schema_version": SCHEMA, "status": plan["status"], "plan_file": str(path),
                "plan_sha256": sha, "change_set_id": plan["change_set_id"],
                "required_policy": plan["replacement_protection"]["required_policy"],
                "resource_count": len(plan["replacement_protection"]["physical_resources"]),
                "provider_mutation_submitted": False}
    require(not protect_replacements, "Protection is selected only during explicit existing-preview review")
    if not apply:
        require(not path.exists(), "Plan already exists; review its recorded change-set identity")
        require(not expected_plan_sha256, "Plan SHA is only accepted with --apply")
        requested = parse_tag_assignments(set_values)
        require(requested, "Explicit target tags are required")
        proposed = copy.deepcopy(original)
        config = proposed["Resources"][observed["logical_id"]]["Properties"]["LustreConfiguration"]
        require(type(config.get("AutomaticBackupRetentionDays")) is int
                and config["AutomaticBackupRetentionDays"] == 0,
                "Repair applies only to an explicit zero backup-retention property")
        del config["AutomaticBackupRetentionDays"]
        restored = copy.deepcopy(proposed)
        restored["Resources"][observed["logical_id"]]["Properties"]["LustreConfiguration"]["AutomaticBackupRetentionDays"] = 0
        require(restored == original, "Repair changed another template property")
        tags = {x["Key"]: x["Value"] for x in stack.get("Tags", [])}
        tags.update(requested)
        require(len(tags) <= 50, "Target tags exceed the stack tag limit")
        parsed = urlparse(template_s3_prefix)
        require(parsed.scheme == "s3" and parsed.netloc and parsed.path.strip("/")
                and not parsed.query and not parsed.fragment, "Explicit S3 template prefix is required")
        body = encode(proposed)
        token = uuid4().hex
        name = "dyec-linked-fsx-" + token
        key = parsed.path.strip("/") + "/" + digest(body) + ".json"
        url = f"https://{parsed.netloc}.s3.{region}.amazonaws.com/{quote(key, safe='/')}"
        plan = {"schema_version": SCHEMA, "status": "PREPARING", "created_at": now(),
                "cluster": cluster, "region": region, "profile": profile, "file_system_id": file_system_id,
                "provider": observed, "idle_proof": proof, "tags": tags,
                "changed_property": "LustreConfiguration.AutomaticBackupRetentionDays: 0 -> absent",
                "template_sha256": digest(body), "template_url": url,
                "change_set_name": name, "client_token": token}
        path.parent.mkdir(parents=True, exist_ok=True)
        write(path, plan)
        session.client("s3").put_object(Bucket=parsed.netloc, Key=key, Body=body,
                ContentType="application/json", IfNoneMatch="*", Metadata={"sha256": digest(body)})
        params = dict(StackName=observed["stack_id"], ChangeSetName=name, ChangeSetType="UPDATE",
                      TemplateURL=url, ClientToken=token,
                      Parameters=[{"ParameterKey": x["ParameterKey"], "UsePreviousValue": True}
                                  for x in stack.get("Parameters", [])],
                      Tags=[{"Key": k, "Value": v} for k, v in sorted(tags.items())],
                      Capabilities=stack.get("Capabilities") or ["CAPABILITY_NAMED_IAM"],
                      Description="Reviewed S3-linked FSx zero-backup field removal and explicit tags; no replacements permitted")
        if stack.get("RoleARN"):
            params["RoleARN"] = stack["RoleARN"]
        result = cfn.create_change_set(**params)
        plan["change_set_id"] = result["Id"]
        write(path, plan)
        cfn.get_waiter("change_set_create_complete").wait(ChangeSetName=result["Id"],
                StackName=observed["stack_id"], WaiterConfig={"Delay": 5, "MaxAttempts": 120})
        changes = validate_changes(cfn, result["Id"], observed["stack_id"], observed["logical_id"])
        plan.update(status="READY_FOR_REVIEW", changes=changes["Changes"],
                    changes_sha256=digest(encode(changes["Changes"])), prepared_at=now())
        sha = write(path, plan)
        return {"schema_version": SCHEMA, "status": plan["status"], "plan_file": str(path),
                "plan_sha256": sha, "change_set_id": result["Id"], "changes": plan["changes"],
                "provider_mutation_submitted": False}

    require(path.is_file() and digest(path.read_bytes()) == expected_plan_sha256,
            "Plan SHA does not match the reviewed artifact")
    require(not set_values and not template_s3_prefix, "Apply consumes only the exact reviewed plan")
    plan = json.loads(path.read_text())
    require(plan.get("schema_version") == SCHEMA and plan.get("status") == "READY_FOR_REVIEW",
            "Plan is not ready for review")
    require(all(plan[k] == v for k, v in {"cluster": cluster, "region": region,
            "profile": profile, "file_system_id": file_system_id}.items()), "Plan target differs")
    require(observed == plan["provider"], "Provider identity, state, template or associations changed")
    protection = plan.get("replacement_protection")
    changes = validate_changes(cfn, plan["change_set_id"], observed["stack_id"], observed["logical_id"],
                               protected=bool(protection), original=original)
    require(digest(encode(changes["Changes"])) == plan["changes_sha256"], "Change-set contents changed")
    if protection:
        require(stack_policy(cfn, observed["stack_id"]) == protection["previous_policy"], "Stack policy changed")
        require(protection["required_policy"] == protected_policy(protection["previous_policy"]),
                "Reviewed protection would not preserve and strengthen the existing policy")
        require(physical_resources(cfn, observed["stack_id"]) == protection["physical_resources"],
                "A physical stack resource changed")
    receipt_path = path.with_name(path.stem + "-execution.json")
    require(not receipt_path.exists(), "Execution intent already exists; inspect it before any retry")
    receipt = {"schema_version": SCHEMA, "status": "EXECUTION_INTENT", "started_at": now(),
               "plan_sha256": expected_plan_sha256, "change_set_id": plan["change_set_id"],
               "cluster": cluster, "file_system_id": file_system_id, "idle_proof": proof}
    write(receipt_path, receipt)
    if protection:
        receipt.update(status="PROTECTION_INTENT", required_policy=protection["required_policy"])
        write(receipt_path, receipt)
        cfn.set_stack_policy(StackName=observed["stack_id"], StackPolicyBody=encode(protection["required_policy"]).decode())
        require(stack_policy(cfn, observed["stack_id"]) == protection["required_policy"],
                "AWS replacement/deletion denial was not installed; execution refused")
        receipt.update(status="EXECUTION_INTENT", protection_verified_at=now())
        write(receipt_path, receipt)
    cfn.execute_change_set(ChangeSetName=plan["change_set_id"], StackName=observed["stack_id"],
                           ClientRequestToken=plan["client_token"])
    cfn.get_waiter("stack_update_complete").wait(StackName=observed["stack_id"],
                    WaiterConfig={"Delay": 15, "MaxAttempts": 240})
    after, final_stack, final_template = provider(session, cluster=cluster, region=region,
                                                profile=profile, file_system_id=file_system_id)
    require(after["stack_status"] == "UPDATE_COMPLETE" and after["cluster_status"] == "UPDATE_COMPLETE",
            "Provider has not reached UPDATE_COMPLETE")
    require(after["stack_id"] == observed["stack_id"] and after["logical_id"] == observed["logical_id"]
            and after["association_ids"] == observed["association_ids"], "Provider identity changed")
    require(digest(encode(final_template)) == plan["template_sha256"], "Final template differs from reviewed repair")
    require({x["Key"]: x["Value"] for x in final_stack.get("Tags", [])} == plan["tags"], "Final tags differ")
    if protection:
        require(stack_policy(cfn, observed["stack_id"]) == protection["required_policy"], "Protection changed")
        require(physical_resources(cfn, observed["stack_id"]) == protection["physical_resources"],
                "A physical stack resource changed during repair")
    receipt.update(status="SUCCEEDED", completed_at=now(), provider=after)
    write(receipt_path, receipt)
    return receipt
