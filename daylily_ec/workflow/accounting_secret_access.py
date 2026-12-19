"""Establish exact headnode secret access before an accounting update consumes it.

The same policy remains in the generated ParallelCluster configuration, so the
subsequent stack update owns the attachment. On failure we retain that narrow
grant for explicit recovery; we never detach policies or restart services here.
"""

from __future__ import annotations

import shlex
from typing import TYPE_CHECKING

from daylily_ec.aws.context import AWSContext
from daylily_ec.aws.ssm import resolve_remote_user, run_shell
from daylily_ec.pcluster.runner import describe_cluster

if TYPE_CHECKING:
    from daylily_ec.workflow.attach_slurm_accounting import PreparedSlurmAccountingUpdate


class AccountingSecretAccessError(RuntimeError):
    """Bounded non-secret failure before fleet or database mutation."""


def ensure_headnode_accounting_secret_access(
    prepared: PreparedSlurmAccountingUpdate,
    *,
    profile: str | None,
    pcluster_executable: str = "pcluster",
) -> None:
    """Grant only the resolved secret to the stack-owned headnode, then prove access."""
    try:
        _ensure_access(prepared, profile=profile, pcluster_executable=pcluster_executable)
    except AccountingSecretAccessError:
        raise
    except Exception:
        # Provider and SSM exceptions must not leak secret responses or connection data.
        raise AccountingSecretAccessError(
            "Headnode accounting secret access could not be established and verified. "
            "No accounting update was submitted by this access gate. Any exact policy "
            "attachment already made is retained for recovery; inspect IAM and headnode access."
        ) from None


def _ensure_access(
    prepared: PreparedSlurmAccountingUpdate,
    *,
    profile: str | None,
    pcluster_executable: str,
) -> None:
    secret = prepared.password_secret_arn
    policy = prepared.client_secret_read_policy_arn
    if not secret or not policy:
        raise ValueError("Explicit accounting secret and client policy identities are required")
    ctx = AWSContext.build_region(prepared.region, profile=profile)
    if not secret.startswith(f"arn:aws:secretsmanager:{prepared.region}:{ctx.account_id}:secret:"):
        raise ValueError("Accounting secret account/region mismatch")
    if not policy.startswith(f"arn:aws:iam::{ctx.account_id}:policy/"):
        raise ValueError("Accounting policy account mismatch")
    description = describe_cluster(
        prepared.cluster_name, prepared.region, profile=profile, executable=pcluster_executable
    )
    if not description.success:
        raise ValueError("Cannot describe exact headnode")
    payload = description.json_body
    if payload.get("clusterName") != prepared.cluster_name:
        raise ValueError("Cluster response identity mismatch")
    status = payload.get("clusterStatus")
    if status not in {"CREATE_COMPLETE", "UPDATE_COMPLETE"} and not (
        status == "UPDATE_FAILED"
        and payload.get("cloudFormationStackStatus") == "UPDATE_ROLLBACK_COMPLETE"
    ):
        raise ValueError("Cluster must be stable before granting accounting access")
    instance_id = payload["headNode"]["instanceId"]
    stack_arn = payload["cloudformationStackArn"]
    role = ctx.client("cloudformation").describe_stack_resource(
        StackName=stack_arn, LogicalResourceId="RoleHeadNode"
    )["StackResourceDetail"]["PhysicalResourceId"]
    instances = ctx.client("ec2").describe_instances(InstanceIds=[instance_id])["Reservations"]
    if len(instances) != 1 or len(instances[0]["Instances"]) != 1:
        raise ValueError("Headnode identity is not singular")
    instance = instances[0]["Instances"][0]
    if instance["InstanceId"] != instance_id or instance["VpcId"] != prepared.consumer_vpc_id:
        raise ValueError("Headnode identity/VPC mismatch")
    profile_arn = instance["IamInstanceProfile"]["Arn"]
    iam = ctx.client("iam")
    instance_profile = iam.get_instance_profile(
        InstanceProfileName=profile_arn.rsplit("/", 1)[1]
    )["InstanceProfile"]
    if instance_profile["Arn"] != profile_arn or [
        item["RoleName"] for item in instance_profile["Roles"]
    ] != [role]:
        raise ValueError("Headnode role is not owned by exact cluster stack")
    version = iam.get_policy(PolicyArn=policy)["Policy"]["DefaultVersionId"]
    document = iam.get_policy_version(PolicyArn=policy, VersionId=version)["PolicyVersion"][
        "Document"
    ]
    if document.get("Statement") != [{
        "Effect": "Allow", "Action": ["secretsmanager:GetSecretValue"], "Resource": secret
    }]:
        raise ValueError("Accounting client policy must grant only the exact secret read")

    # IAM can propagate asynchronously. Do this before any fleet stop or Slurm update,
    # not concurrently with the Chef step that consumes the password.
    remote_user = resolve_remote_user(instance_id, prepared.region, profile=profile, as_user="auto")
    iam.attach_role_policy(RoleName=role, PolicyArn=policy)
    expected_caller = f"arn:aws:sts::{ctx.account_id}:assumed-role/{role}/{instance_id}"
    script = "\n".join([
        "set -euo pipefail",
        "set +x",
        "caller=$(sudo -H aws sts get-caller-identity "
        f"--region {shlex.quote(prepared.region)} --query Arn --output text)",
        f"test \"$caller\" = {shlex.quote(expected_caller)}",
        "accounting_access_verified=false",
        "for attempt in {1..30}; do",
        "  if sudo -H aws secretsmanager get-secret-value "
        f"--region {shlex.quote(prepared.region)} --secret-id {shlex.quote(secret)} "
        "--query ARN --output text --cli-connect-timeout 5 --cli-read-timeout 5 "
        ">/dev/null 2>/dev/null; then",
        "    accounting_access_verified=true",
        "    break",
        "  fi",
        "  sleep 5",
        "done",
        "if [ \"$accounting_access_verified\" != true ]; then",
        "  echo DYEC_ACCOUNTING_SECRET_ACCESS_UNAVAILABLE >&2",
        "  false",
        "fi",
        # The SSM transport sources this script and records its return code after
        # it returns. An explicit exit 0 skips that receipt assignment.
        "echo DYEC_ACCOUNTING_SECRET_ACCESS_VERIFIED",
    ])
    try:
        result = run_shell(
            instance_id, prepared.region, script, profile=profile, as_user=remote_user,
            timeout=600, comment="DYEC exact accounting secret access gate",
        )
    except Exception:
        raise AccountingSecretAccessError(
            "The exact headnode policy is attached, but its SSM secret-access probe "
            "failed. No accounting update was submitted by this gate. Inspect the "
            "headnode AWS CLI, caller identity and secret permission before retrying."
        ) from None
    if (
        result.response_code != 0
        or "DYEC_ACCOUNTING_SECRET_ACCESS_VERIFIED" not in result.stdout.splitlines()
    ):
        raise ValueError("Headnode secret access not verified")
