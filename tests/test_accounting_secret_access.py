from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from daylily_ec.workflow import accounting_secret_access as access


@pytest.fixture
def scenario(monkeypatch):
    secret = "arn:aws:secretsmanager:us-west-2:123456789012:secret:accounting"
    policy = "arn:aws:iam::123456789012:policy/accounting-client"
    profile_arn = "arn:aws:iam::123456789012:instance-profile/headnode"
    prepared = SimpleNamespace(
        cluster_name="cluster-a", region="us-west-2", consumer_vpc_id="vpc-a",
        password_secret_arn=secret, client_secret_read_policy_arn=policy,
    )
    iam = Mock()
    iam.get_instance_profile.return_value = {"InstanceProfile": {
        "Arn": profile_arn, "Roles": [{"RoleName": "headnode-role"}],
    }}
    iam.get_policy.return_value = {"Policy": {"DefaultVersionId": "v1"}}
    iam.get_policy_version.return_value = {"PolicyVersion": {"Document": {"Statement": [{
        "Effect": "Allow", "Action": ["secretsmanager:GetSecretValue"], "Resource": secret,
    }]}}}
    ec2 = Mock()
    ec2.describe_instances.return_value = {"Reservations": [{"Instances": [{
        "InstanceId": "i-head", "VpcId": "vpc-a", "IamInstanceProfile": {"Arn": profile_arn},
    }]}]}
    cfn = Mock()
    cfn.describe_stack_resource.return_value = {"StackResourceDetail": {
        "PhysicalResourceId": "headnode-role",
    }}
    ctx = SimpleNamespace(account_id="123456789012", client=lambda service: {
        "iam": iam, "ec2": ec2, "cloudformation": cfn,
    }[service])
    monkeypatch.setattr(access.AWSContext, "build_region", lambda *a, **k: ctx)
    body = {
        "clusterName": "cluster-a",
        "clusterStatus": "CREATE_COMPLETE", "cloudformationStackArn": "exact-stack",
        "headNode": {"instanceId": "i-head"},
    }
    monkeypatch.setattr(access, "describe_cluster", lambda *a, **k: SimpleNamespace(
        success=True, json_body=body,
    ))
    remote = Mock(return_value=SimpleNamespace(
        response_code=0, stdout="DYEC_ACCOUNTING_SECRET_ACCESS_VERIFIED\n",
    ))
    monkeypatch.setattr(access, "resolve_remote_user", lambda *_args, **_kwargs: "ubuntu")
    monkeypatch.setattr(access, "run_shell", remote)
    return SimpleNamespace(prepared=prepared, iam=iam, remote=remote, body=body)


def test_exact_policy_precedes_actual_headnode_access_probe(scenario):
    scenario.remote.side_effect = lambda *a, **k: (
        scenario.iam.attach_role_policy.assert_called_once_with(
            RoleName="headnode-role", PolicyArn=scenario.prepared.client_secret_read_policy_arn,
        ) or SimpleNamespace(response_code=0, stdout="DYEC_ACCOUNTING_SECRET_ACCESS_VERIFIED\n")
    )
    access.ensure_headnode_accounting_secret_access(scenario.prepared, profile="test")
    script = scenario.remote.call_args.args[2]
    assert "--query ARN" in script
    assert ">/dev/null 2>/dev/null" in script
    assert "assumed-role/headnode-role/i-head" in script
    assert scenario.remote.call_args.kwargs["as_user"] == "ubuntu"
    assert "restart" not in script
    assert "exit 0" not in script
    assert "accounting_access_verified=true" in script


@pytest.mark.parametrize("bad_state", ["UPDATE_IN_PROGRESS", "UPDATE_ROLLBACK_FAILED"])
def test_unstable_cluster_never_gets_permission_mutation(scenario, bad_state):
    scenario.body["clusterStatus"] = bad_state
    with pytest.raises(access.AccountingSecretAccessError):
        access.ensure_headnode_accounting_secret_access(scenario.prepared, profile="test")
    scenario.iam.attach_role_policy.assert_not_called()


def test_completed_rollback_can_be_repaired(scenario):
    scenario.body.update(clusterStatus="UPDATE_FAILED", cloudFormationStackStatus="UPDATE_ROLLBACK_COMPLETE")
    access.ensure_headnode_accounting_secret_access(scenario.prepared, profile="test")
    scenario.iam.attach_role_policy.assert_called_once()


def test_broad_policy_is_rejected_before_attachment(scenario):
    scenario.iam.get_policy_version.return_value["PolicyVersion"]["Document"]["Statement"][0]["Resource"] = "*"
    with pytest.raises(access.AccountingSecretAccessError):
        access.ensure_headnode_accounting_secret_access(scenario.prepared, profile="test")
    scenario.iam.attach_role_policy.assert_not_called()


def test_role_mismatch_is_rejected_before_attachment(scenario):
    scenario.iam.get_instance_profile.return_value["InstanceProfile"]["Roles"] = [{"RoleName": "other"}]
    with pytest.raises(access.AccountingSecretAccessError):
        access.ensure_headnode_accounting_secret_access(scenario.prepared, profile="test")
    scenario.iam.attach_role_policy.assert_not_called()


def test_probe_failure_is_closed_and_does_not_expose_secret(scenario):
    scenario.remote.side_effect = RuntimeError("secret-value-must-never-escape")
    with pytest.raises(access.AccountingSecretAccessError) as caught:
        access.ensure_headnode_accounting_secret_access(scenario.prepared, profile="test")
    assert "secret-value-must-never-escape" not in str(caught.value)
    scenario.iam.detach_role_policy.assert_not_called()
