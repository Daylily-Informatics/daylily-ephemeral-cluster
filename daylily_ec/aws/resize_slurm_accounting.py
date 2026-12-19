"""Exact, retained-instance CloudFormation resize for an existing accounting DB."""
from __future__ import annotations

from datetime import datetime, timezone
import json
import os
from pathlib import Path
import time
import uuid

import boto3

from daylily_ec.aws.ssm import run_shell


def _save(path, record, phase):
    record.update(phase=phase, updated_at=datetime.now(timezone.utc).isoformat())
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".partial")
    tmp.write_text(json.dumps(record, indent=2, default=str) + "\n")
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)


def _instance(ec2, instance_id):
    rows = [i for r in ec2.describe_instances(InstanceIds=[instance_id])["Reservations"] for i in r["Instances"]]
    if len(rows) != 1:
        raise ValueError("Exact accounting instance did not resolve once")
    return rows[0]


def _volumes(instance):
    mappings = instance["BlockDeviceMappings"]
    if not mappings or any("Ebs" not in x for x in mappings):
        raise ValueError("Resize requires exclusively persistent EBS storage")
    return sorted(x["Ebs"]["VolumeId"] for x in mappings)


def _preview(cfn, change_set):
    result = cfn.describe_change_set(ChangeSetName=change_set)
    if result.get("NextToken"):
        raise ValueError("Unexpected multi-page resize change set")
    if result["Status"] != "CREATE_COMPLETE":
        raise ValueError(f"Change set is not ready: {result['Status']}: {result.get('StatusReason', '')}")
    changes = [x["ResourceChange"] for x in result.get("Changes", [])]
    if len(changes) != 1:
        raise ValueError("Resize must modify exactly one resource")
    change = changes[0]
    if (change["Action"], change["LogicalResourceId"], change["ResourceType"]) != (
        "Modify", "AccountingDbHost", "AWS::EC2::Instance"
    ) or change.get("Replacement") not in ("False", "Conditional"):
        raise ValueError(f"Resize rejected: unexpected resource change {change}")
    details = change.get("Details", [])
    if not details or any(d.get("Target", {}).get("Name") != "InstanceType" or
                          d.get("Target", {}).get("Attribute") != "Properties" for d in details):
        raise ValueError("Resize change set includes properties other than InstanceType")
    return result


def _protect_instance(cfn, record, path):
    """Retain existing policy permissions and add a provider-enforced no-replace fence."""
    previous = cfn.get_stack_policy(StackName=record["stack_id"]).get("StackPolicyBody")
    policy = json.loads(previous) if previous else {"Statement": [
        {"Effect": "Allow", "Action": "Update:*", "Principal": "*", "Resource": "*"}]}
    if not isinstance(policy.get("Statement"), list):
        raise ValueError("Unsupported stack policy statement shape; no policy changed")
    deny = {"Effect": "Deny", "Action": ["Update:Replace", "Update:Delete"],
            "Principal": "*", "Resource": "LogicalResourceId/AccountingDbHost"}
    if deny not in policy["Statement"]:
        policy["Statement"].append(deny)
    record["previous_stack_policy"] = json.loads(previous) if previous else None
    record["protected_stack_policy"] = policy
    _save(path, record, "protection_submission_intent")
    cfn.set_stack_policy(StackName=record["stack_id"], StackPolicyBody=json.dumps(policy))
    observed = json.loads(cfn.get_stack_policy(StackName=record["stack_id"])["StackPolicyBody"])
    if observed != policy:
        raise ValueError("Provider no-replacement policy readback failed")
    record["replacement_and_deletion_denied"] = True
    _save(path, record, "snapshots_complete")


def resize_accounting(*, profile, region, stack_name, instance_id, old_type, new_type, receipt, apply):
    """Preview first; apply snapshots and executes only that exact no-replacement plan.

    Interrupted mutations are recorded before dispatch. Unknown outcomes fail closed;
    the caller must inspect the retained receipt rather than create another operation.
    """
    if old_type == new_type:
        raise ValueError("Old and new instance types must differ")
    path = Path(receipt).expanduser().resolve()
    session = boto3.Session(profile_name=profile, region_name=region)
    cfn, ec2 = session.client("cloudformation"), session.client("ec2")
    identity = dict(profile=profile, region=region, stack_name=stack_name, instance_id=instance_id,
                    old_type=old_type, new_type=new_type,
                    account_id=session.client("sts").get_caller_identity()["Account"])
    record = json.loads(path.read_text()) if path.exists() else None
    if record and record["identity"] != identity:
        raise ValueError("Receipt identity differs from exact requested resize")
    stack = cfn.describe_stacks(StackName=stack_name)["Stacks"][0]
    tags = {x["Key"]: x["Value"] for x in stack.get("Tags", [])}
    if tags.get("daylily-ec:component") != "slurm-accounting-mysql":
        raise ValueError("Stack is not an owned Slurm accounting provider")
    resource = cfn.describe_stack_resource(StackName=stack_name, LogicalResourceId="AccountingDbHost")["StackResourceDetail"]
    if resource["PhysicalResourceId"] != instance_id:
        raise ValueError("Stack does not own the requested accounting instance")
    instance = _instance(ec2, instance_id)
    volumes = _volumes(instance)

    if record and record["phase"] == "infrastructure_complete":
        if instance["InstanceType"] != new_type or volumes != record["volume_ids"]:
            raise ValueError("Completed resize no longer matches live identity")
        return record
    if record and record["phase"] == "preview_submitted":
        preview = _preview(cfn, record["change_set_id"])
        record["reviewed_changes"] = preview["Changes"]
        _save(path, record, "prepared")
    if record and record["phase"] not in ("prepared", "snapshots_complete", "update_submitted"):
        raise ValueError(f"Interrupted phase {record['phase']} requires inspection of the retained operation")
    if not record:
        if apply:
            raise ValueError("Create and inspect a preview receipt before --apply")
        if stack["StackStatus"] not in ("CREATE_COMPLETE", "UPDATE_COMPLETE", "UPDATE_ROLLBACK_COMPLETE"):
            raise ValueError("Accounting stack is not stable")
        if instance["InstanceType"] != old_type or instance["State"]["Name"] != "running" or instance["RootDeviceType"] != "ebs":
            raise ValueError("Live instance must match the requested old type and be running")
        params = {x["ParameterKey"]: x["ParameterValue"] for x in stack["Parameters"]}
        if params.get("InstanceType") != old_type:
            raise ValueError("CloudFormation instance type differs from the live old type")
        shape = ec2.describe_instance_types(InstanceTypes=[new_type])["InstanceTypes"][0]
        if instance["Architecture"] not in shape["ProcessorInfo"]["SupportedArchitectures"]:
            raise ValueError("Target architecture is incompatible")
        offerings = ec2.describe_instance_type_offerings(LocationType="availability-zone", Filters=[
            {"Name": "location", "Values": [instance["Placement"]["AvailabilityZone"]]},
            {"Name": "instance-type", "Values": [new_type]},
        ])["InstanceTypeOfferings"]
        if len(offerings) != 1:
            raise ValueError("Target type is not offered in the existing availability zone")
        token = str(uuid.uuid4())
        record = dict(schema_version="dyec.slurm_accounting_resize.v1", identity=identity,
                      stack_id=stack["StackId"], volume_ids=volumes,
                      private_ip=instance.get("PrivateIpAddress"), architecture=instance["Architecture"],
                      target_memory_mib=shape["MemoryInfo"]["SizeInMiB"], operation_token=token,
                      snapshot_ids=[], database_verified=False)
        _save(path, record, "preview_submission_intent")
        response = cfn.create_change_set(
            StackName=stack["StackId"], ChangeSetName="dyec-accounting-resize-" + token,
            ChangeSetType="UPDATE", UsePreviousTemplate=True,
            Parameters=[{"ParameterKey": k, "ParameterValue": new_type} if k == "InstanceType"
                        else {"ParameterKey": k, "UsePreviousValue": True} for k in params],
            Capabilities=stack.get("Capabilities", []), ClientToken=token,
            Description=f"In-place accounting resize {instance_id}: {old_type} to {new_type}",
        )
        record["change_set_id"] = response["Id"]
        _save(path, record, "preview_submitted")
        cfn.get_waiter("change_set_create_complete").wait(ChangeSetName=response["Id"], WaiterConfig={"Delay": 5, "MaxAttempts": 120})
        preview = _preview(cfn, response["Id"])
        record["reviewed_changes"] = preview["Changes"]
        _save(path, record, "prepared")
        return record
    if not apply:
        return record
    if stack["StackId"] != record["stack_id"] or volumes != record["volume_ids"]:
        raise ValueError("Live stack/storage identity changed after preview")

    if record["phase"] in ("prepared", "snapshots_complete"):
        if instance["InstanceType"] != old_type or instance["State"]["Name"] != "running":
            raise ValueError("Live instance state changed before resize")
        preview = _preview(cfn, record["change_set_id"])
        if preview["ExecutionStatus"] != "AVAILABLE" or preview["Changes"] != record["reviewed_changes"]:
            raise ValueError("Reviewed change set is no longer the exact available plan")
        # This narrowly scoped recovery path cannot interrupt an active database.
        probe = run_shell(instance_id, region, "systemctl show mariadb --property=ActiveState --value",
                          profile=profile, as_user="ubuntu", timeout=60,
                          comment="DYEC accounting resize: verify database is already down")
        if probe.stdout.strip().splitlines()[-1] not in ("failed", "inactive"):
            raise ValueError("MariaDB is active or its state is unknown; resize not dispatched")
        record["database_state_probe_command_id"] = probe.command_id
    if record["phase"] == "prepared":
        _save(path, record, "snapshot_submission_intent")
        for volume_id in volumes:
            snap = ec2.create_snapshot(VolumeId=volume_id,
                Description=f"Before retained accounting resize {instance_id} {record['operation_token']}",
                TagSpecifications=[{"ResourceType": "snapshot", "Tags": [
                    {"Key": "Name", "Value": f"accounting-before-resize-{instance_id}"},
                    {"Key": "daylily-ec:resize-operation", "Value": record["operation_token"]},
                ]}])
            record["snapshot_ids"].append(snap["SnapshotId"])
            _save(path, record, "snapshots_pending")
        ec2.get_waiter("snapshot_completed").wait(SnapshotIds=record["snapshot_ids"], WaiterConfig={"Delay": 15, "MaxAttempts": 160})
        _save(path, record, "snapshots_complete")
    if record["phase"] == "snapshots_complete":
        current = _instance(ec2, instance_id)
        if current["InstanceType"] != old_type or _volumes(current) != volumes:
            raise ValueError("Instance changed while snapshots completed")
        probe = run_shell(instance_id, region, "systemctl show mariadb --property=ActiveState --value",
                          profile=profile, as_user="ubuntu", timeout=60,
                          comment="DYEC accounting resize: recheck database immediately before update")
        if probe.stdout.strip().splitlines()[-1] not in ("failed", "inactive"):
            raise ValueError("MariaDB became active; resize not dispatched")
        record["pre_update_database_probe_command_id"] = probe.command_id
        _protect_instance(cfn, record, path)
        _save(path, record, "update_submission_intent")
        cfn.execute_change_set(ChangeSetName=record["change_set_id"], ClientRequestToken=record["operation_token"])
        _save(path, record, "update_submitted")
    if record["phase"] == "update_submitted":
        deadline = time.monotonic() + 1800
        while True:
            current = cfn.describe_stacks(StackName=record["stack_id"])["Stacks"][0]
            status = current["StackStatus"]
            execution = cfn.describe_change_set(ChangeSetName=record["change_set_id"])["ExecutionStatus"]
            if status == "UPDATE_COMPLETE" and execution == "EXECUTE_COMPLETE":
                break
            if status not in ("UPDATE_IN_PROGRESS", "UPDATE_COMPLETE_CLEANUP_IN_PROGRESS", "UPDATE_COMPLETE"):
                record["stack_status"] = status
                _save(path, record, "update_failed")
                raise ValueError(f"Accounting resize failed: {status}")
            if time.monotonic() >= deadline:
                raise TimeoutError("Accounting stack update remains nonterminal; retain receipt")
            time.sleep(10)
        ec2.get_waiter("instance_status_ok").wait(InstanceIds=[instance_id], WaiterConfig={"Delay": 10, "MaxAttempts": 90})
        current = _instance(ec2, instance_id)
        resource = cfn.describe_stack_resource(StackName=stack_name, LogicalResourceId="AccountingDbHost")["StackResourceDetail"]
        if (resource["PhysicalResourceId"] != instance_id or current["InstanceType"] != new_type or
            _volumes(current) != volumes or current.get("PrivateIpAddress") != record["private_ip"]):
            raise ValueError("Post-resize identity/storage/network verification failed")
        record["stack_status"] = "UPDATE_COMPLETE"
        record["instance_state"] = current["State"]["Name"]
        _save(path, record, "infrastructure_complete")
    return record
