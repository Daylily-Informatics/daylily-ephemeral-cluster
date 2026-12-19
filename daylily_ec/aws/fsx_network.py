"""Explicit TCP Lustre network contract for managed FSx and its clients.

ParallelCluster 3.15 creates storage ingress/egress but omits client ingress
from storage. Provision the client-side rules BEFORE the provider launches a
node; audit actual interfaces and launch templates again before readiness.
"""
from __future__ import annotations

import hashlib
import ipaddress
import json
import time
from datetime import datetime, timezone
from importlib.metadata import version
from pathlib import Path

import boto3
import yaml
from botocore.exceptions import ClientError

PORTS = ((988, 988), (1018, 1023))
CONTRACT = "dyec.fsx.tcp_network.v1"


def utc():
    return datetime.now(timezone.utc).isoformat()


def session(region, profile):
    if not region:
        raise ValueError("FSx network inspection requires an explicit region.")
    return boto3.Session(region_name=region, profile_name=profile)


def _resources(cfn, cluster):
    # ParallelCluster puts compute launch templates in nested queue stacks.
    pending, seen, result = [cluster], set(), []
    while pending:
        stack = pending.pop()
        if stack in seen or len(seen) >= 100:
            raise ValueError("Cyclic or excessive nested cluster stack inventory.")
        seen.add(stack)
        rows = [row for page in cfn.get_paginator("list_stack_resources").paginate(StackName=stack)
                for row in page["StackResourceSummaries"]
                if row.get("PhysicalResourceId") and row.get("ResourceStatus") != "DELETE_COMPLETE"]
        result.extend(rows)
        pending.extend(row["PhysicalResourceId"] for row in rows if row["ResourceType"] == "AWS::CloudFormation::Stack")
    return result


def _covers(groups, direction, peers, addresses, low, high):
    """Evaluate the union of attached groups, including existing CIDR allows."""
    for port in range(low, high + 1):
        allowed_addresses = set()
        group_allowed = False
        for group in groups:
            for rule in group[direction]:
                if rule["IpProtocol"] not in ("-1", "tcp", "6"):
                    continue
                if rule["IpProtocol"] != "-1" and not rule.get("FromPort", 65536) <= port <= rule.get("ToPort", -1):
                    continue
                if peers.intersection(pair.get("GroupId") for pair in rule.get("UserIdGroupPairs", [])):
                    allowed_addresses.update(addresses)
                    group_allowed = True
                for entry in rule.get("IpRanges", []):
                    network = ipaddress.ip_network(entry["CidrIp"])
                    allowed_addresses.update(a for a in addresses if ipaddress.ip_address(a) in network)
        if (not addresses and not group_allowed) or (addresses and allowed_addresses != set(addresses)):
            return False
    return True


def inspect_cluster(*, cluster, region, profile=None, filesystem_id=None):
    """Read exact stack/FSx/ENI/instance/template identities; never guess a group."""
    aws = session(region, profile)
    ec2, fsx, cfn = (aws.client(name) for name in ("ec2", "fsx", "cloudformation"))
    resources = _resources(cfn, cluster)
    owned = {r["PhysicalResourceId"] for r in resources if r["ResourceType"] == "AWS::EC2::SecurityGroup"}
    fsids = ([filesystem_id] if filesystem_id else
             [r["PhysicalResourceId"] for r in resources if r["ResourceType"] == "AWS::FSx::FileSystem"])
    if not fsids:
        raise ValueError("Cluster has no stack-owned FSx; supply its exact --filesystem-id for inspection.")
    filesystems = fsx.describe_file_systems(FileSystemIds=sorted(set(fsids)))["FileSystems"]
    if len(filesystems) != len(set(fsids)) or any(f["FileSystemType"] != "LUSTRE" for f in filesystems):
        raise ValueError("Requested FSx identities must all resolve to Lustre filesystems.")
    if any(f.get("LustreConfiguration", {}).get("EfaEnabled") for f in filesystems):
        raise ValueError("This TCP contract does not validate EFA-enabled FSx.")
    instances = [i for page in ec2.get_paginator("describe_instances").paginate(Filters=[
        {"Name": "tag:parallelcluster:cluster-name", "Values": [cluster]},
        {"Name": "instance-state-name", "Values": ["pending", "running", "stopping", "stopped"]},
    ]) for reservation in page["Reservations"] for i in reservation["Instances"]]
    if not instances:
        raise ValueError("No cluster client instances resolved; cannot establish network readiness.")
    clients = [{"identity": i["InstanceId"], "kind": "instance", "vpc_id": i["VpcId"],
                "groups": sorted(g["GroupId"] for g in i["SecurityGroups"]),
                "addresses": [i["PrivateIpAddress"]] if i.get("PrivateIpAddress") else []}
               for i in instances]
    for resource in resources:
        if resource["ResourceType"] != "AWS::EC2::LaunchTemplate":
            continue
        versions = ec2.describe_launch_template_versions(
            LaunchTemplateId=resource["PhysicalResourceId"], Versions=["$Latest"])["LaunchTemplateVersions"]
        if len(versions) != 1:
            raise ValueError("Launch template did not resolve to exactly one latest version.")
        data = versions[0]["LaunchTemplateData"]
        interfaces = data.get("NetworkInterfaces") or [{"Groups": data.get("SecurityGroupIds", [])}]
        for index, interface in enumerate(interfaces):
            groups = sorted(interface.get("Groups", []))
            addresses = []
            if interface.get("NetworkInterfaceId"):
                existing = ec2.describe_network_interfaces(NetworkInterfaceIds=[interface["NetworkInterfaceId"]])["NetworkInterfaces"]
                if len(existing) != 1:
                    raise ValueError("Launch template's explicit ENI did not resolve uniquely.")
                groups = sorted(g["GroupId"] for g in existing[0]["Groups"])
                addresses = [a["PrivateIpAddress"] for a in existing[0]["PrivateIpAddresses"]]
            if not groups:
                raise ValueError(f"Launch template {resource['PhysicalResourceId']} interface {index} has no explicit security groups.")
            clients.append({"identity": f"{resource['PhysicalResourceId']}:{versions[0]['VersionNumber']}:{index}",
                            "kind": "launch_template", "groups": groups, "addresses": addresses})
    storage = []
    for filesystem in filesystems:
        interfaces = ec2.describe_network_interfaces(NetworkInterfaceIds=filesystem["NetworkInterfaceIds"])["NetworkInterfaces"]
        if not interfaces:
            raise ValueError("FSx has no inspectable network interfaces.")
        for interface in interfaces:
            storage.append({"filesystem_id": filesystem["FileSystemId"], "identity": interface["NetworkInterfaceId"],
                            "vpc_id": interface["VpcId"], "groups": sorted(g["GroupId"] for g in interface["Groups"]),
                            "addresses": [a["PrivateIpAddress"] for a in interface["PrivateIpAddresses"]]})
    group_ids = sorted({g for row in clients + storage for g in row["groups"]})
    groups = {g["GroupId"]: g for g in ec2.describe_security_groups(GroupIds=group_ids)["SecurityGroups"]}
    if set(groups) != set(group_ids):
        raise ValueError("Not every attached security group resolved.")
    vpcs = {g["VpcId"] for g in groups.values()}
    if len(vpcs) != 1 or any(row.get("vpc_id") not in vpcs for row in storage + clients if row.get("vpc_id")):
        raise ValueError("FSx/client cross-VPC network requires a separately explicit route contract.")
    gaps = []
    for client in clients:
        for server in storage:
            for owner, peer, direction in ((client, server, "IpPermissions"), (client, server, "IpPermissionsEgress"),
                                            (server, client, "IpPermissions"), (server, client, "IpPermissionsEgress")):
                for low, high in PORTS:
                    if _covers([groups[g] for g in owner["groups"]], direction, set(peer["groups"]), peer["addresses"], low, high):
                        continue
                    writable = sorted(owned.intersection(owner["groups"]))
                    # Never broaden a license/service/shared additional group as an inferred repair target.
                    target = writable[0] if len(writable) == 1 else None
                    sources = sorted(owned.intersection(peer["groups"]))
                    source = sources[0] if len(sources) == 1 else (peer["groups"][0] if len(peer["groups"]) == 1 else None)
                    gaps.append({"owner": owner["identity"], "peer": peer["identity"], "direction": direction,
                                 "target_group": target, "peer_group": source, "peer_groups": peer["groups"], "from_port": low, "to_port": high})
    return {"schema": CONTRACT, "observed_at": utc(), "cluster": cluster, "region": region,
            "vpc_id": next(iter(vpcs)), "status": "PASS" if not gaps else "FAIL", "clients": clients,
            "storage": storage, "security_groups": list(groups.values()), "gaps": gaps,
            "scope": "TCP security-group policy; not proof of NACL, host firewall, service or job health"}


def ensure_cluster(*, cluster, region, profile=None, filesystem_id=None, repair=False):
    before = inspect_cluster(cluster=cluster, region=region, profile=profile, filesystem_id=filesystem_id)
    result = {**before, "repair_requested": repair, "changes": []}
    if not repair or not before["gaps"]:
        return result
    if any(not gap["target_group"] or not gap["peer_group"] for gap in before["gaps"]):
        raise ValueError("Missing rule belongs to custom/ambiguous groups; refusing to choose a repair target.")
    ec2 = session(region, profile).client("ec2")
    planned = sorted({(g["target_group"], g["direction"], g["peer_group"], g["from_port"], g["to_port"])
                      for g in before["gaps"]})
    for target, direction, peer, low, high in planned:
        operation = (ec2.authorize_security_group_ingress if direction == "IpPermissions"
                     else ec2.authorize_security_group_egress)
        permission = {"IpProtocol": "tcp", "FromPort": low, "ToPort": high,
                      "UserIdGroupPairs": [{"GroupId": peer, "Description": "DYEC required TCP Lustre access and callbacks"}]}
        try:
            response = operation(GroupId=target, IpPermissions=[permission])
        except ClientError as exc:
            if exc.response["Error"]["Code"] != "InvalidPermission.Duplicate":
                result.update(status="FAIL", mutation_error=exc.response["Error"],
                              failed_rule={"group_id": target, "direction": direction, "permission": permission})
                return result
            response = {"duplicate": True}
        result["changes"].append({"at": utc(), "group_id": target, "direction": direction,
                                   "permission": permission, "response": response})
    try:
        after = inspect_cluster(cluster=cluster, region=region, profile=profile, filesystem_id=filesystem_id)
    except Exception as exc:
        result.update(status="FAIL", verification_error=str(exc))
        return result
    result.update(status=after["status"], after=after)
    return result


def require_cluster(**kwargs):
    result = ensure_cluster(**kwargs, repair=True)
    if result["status"] != "PASS":
        raise RuntimeError("FSx TCP network contract failed: " + json.dumps(result, default=str))
    return result


def prepare_clients(path, *, cluster, region, profile=None):
    """Create a declarative network foundation before any new client can mount.

    FSx's provider-generated SG does not yet exist. Allow only TCP Lustre ports
    from the explicit compute-subnet CIDRs where ParallelCluster 3.15 places
    managed FSx. Keep the foundation stack across cluster lifetimes. This is
    an intentional subnet policy, not a temporary or silent fallback.
    """
    if version("aws-parallelcluster") != "3.15.0":
        raise ValueError("FSx placement contract requires the pinned ParallelCluster 3.15.0 provider.")
    path = Path(path)
    document = yaml.safe_load(path.read_text())
    if document.get("DevSettings", {}).get("ClusterTemplate") or document.get("LoginNodes"):
        raise ValueError("Custom CloudFormation templates/login nodes require an explicit FSx client network integration.")
    queues = (document.get("Scheduling", {}).get("SlurmQueues") or [])
    if not queues:
        raise ValueError("FSx network preparation requires explicit Slurm queues.")
    if any(resource.get("LaunchTemplateOverrides") for queue in queues for resource in queue.get("ComputeResources", [])):
        raise ValueError("LaunchTemplateOverrides require an explicit FSx client network integration before node launch.")
    networks = [document["HeadNode"]["Networking"]] + [q["Networking"] for q in queues]
    subnet_ids = sorted({s for q in queues for s in q["Networking"]["SubnetIds"]})
    if not subnet_ids:
        raise ValueError("Managed FSx requires explicit compute subnet IDs.")
    aws = session(region, profile)
    ec2, cfn = aws.client("ec2"), aws.client("cloudformation")
    subnets = ec2.describe_subnets(SubnetIds=sorted(set(subnet_ids + [networks[0]["SubnetId"]])))["Subnets"]
    if {s["SubnetId"] for s in subnets} != set(subnet_ids + [networks[0]["SubnetId"]]):
        raise ValueError("Not all configured client/FSx subnets resolved.")
    vpcs = {s["VpcId"] for s in subnets}
    if len(vpcs) != 1:
        raise ValueError("FSx and clients must use the same explicitly configured VPC.")
    vpc = next(iter(vpcs))
    cidrs = sorted({str(ipaddress.ip_network(s["CidrBlock"], strict=True)) for s in subnets if s["SubnetId"] in subnet_ids})
    if not cluster:
        raise ValueError("Network foundation requires the explicit cluster identity.")
    # Do not share this SG across clusters: PCluster grants FSx access to each
    # attached client group, so a shared group would collapse cluster isolation.
    identity = {"schema": CONTRACT, "cluster": cluster, "vpc_id": vpc, "subnets": subnet_ids, "cidrs": cidrs}
    digest = hashlib.sha256(json.dumps(identity, sort_keys=True).encode()).hexdigest()[:16]
    stack = "dyec-fsx-tcp-" + digest
    permissions = [{"IpProtocol": "tcp", "FromPort": low, "ToPort": high, "CidrIp": cidr,
                    "Description": "Required FSx Lustre traffic within its configured placement subnet"}
                   for cidr in cidrs for low, high in PORTS]
    template = {"AWSTemplateFormatVersion": "2010-09-09", "Resources": {"ClientAccess": {
        "Type": "AWS::EC2::SecurityGroup", "Properties": {"GroupDescription": "DYEC TCP Lustre client access before first mount",
        "VpcId": vpc, "SecurityGroupIngress": permissions, "SecurityGroupEgress": permissions,
        "Tags": [{"Key": "dyec:network-contract", "Value": CONTRACT}, {"Key": "Name", "Value": stack}]}}}}
    try:
        existing = cfn.describe_stacks(StackName=stack)["Stacks"][0]
    except ClientError as exc:
        if exc.response["Error"]["Code"] != "ValidationError" or "does not exist" not in exc.response["Error"]["Message"]:
            raise
        cfn.create_stack(StackName=stack, TemplateBody=json.dumps(template),
                         Tags=[{"Key": "dyec:network-contract", "Value": CONTRACT}])
        existing = {"StackStatus": "CREATE_IN_PROGRESS"}
    deadline = time.monotonic() + 600
    while existing["StackStatus"] == "CREATE_IN_PROGRESS" and time.monotonic() < deadline:
        time.sleep(5)
        existing = cfn.describe_stacks(StackName=stack)["Stacks"][0]
    if existing["StackStatus"] != "CREATE_COMPLETE":
        raise RuntimeError(f"FSx network foundation {stack} is not ready: {existing['StackStatus']}")
    actual_template = cfn.get_template(StackName=stack)["TemplateBody"]
    if isinstance(actual_template, str):
        actual_template = yaml.safe_load(actual_template)
    if actual_template != template:
        raise ValueError("Existing FSx network foundation has a different template; refusing silent replacement.")
    group_id = cfn.describe_stack_resource(StackName=stack, LogicalResourceId="ClientAccess")["StackResourceDetail"]["PhysicalResourceId"]
    group = ec2.describe_security_groups(GroupIds=[group_id])["SecurityGroups"][0]
    def rules(key):
        return {(r["IpProtocol"], r.get("FromPort"), r.get("ToPort"), p["CidrIp"])
                for r in group[key] for p in r.get("IpRanges", [])}
    expected = {("tcp", low, high, cidr) for cidr in cidrs for low, high in PORTS}
    if group["VpcId"] != vpc or rules("IpPermissions") != expected or rules("IpPermissionsEgress") != expected:
        raise ValueError("FSx network foundation has drifted; refusing to launch clients.")
    if any(r.get("UserIdGroupPairs") or r.get("Ipv6Ranges") or r.get("PrefixListIds")
           for key in ("IpPermissions", "IpPermissionsEgress") for r in group[key]):
        raise ValueError("FSx network foundation has unexpected additional peer rules.")
    for network in networks:
        attached = network.setdefault("AdditionalSecurityGroups", [])
        if group_id not in attached:
            attached.append(group_id)
    path.write_text(yaml.safe_dump(document, sort_keys=False))
    return {**identity, "observed_at": utc(), "status": "PASS", "stack": stack, "client_security_group": group_id,
            "policy": "TCP 988 and 1018-1023 only; FSx placement subnet CIDRs; attached before node launch"}
