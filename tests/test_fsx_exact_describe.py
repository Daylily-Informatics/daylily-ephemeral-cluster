"""Exact FSx read contract regression source; not executed in this campaign."""
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from botocore.exceptions import ClientError
from daylily_ec.aws.fsx_describe import describe_exact_fsx


ARGS = dict(profile="operator", region="us-west-2", account_id="123456789012", filesystem_id="fs-0123456789abcdef0")


def test_notfound_is_typed_absence_without_cluster_or_metrics_discovery():
    fsx = MagicMock()
    fsx.describe_file_systems.side_effect = ClientError({"Error": {"Code": "FileSystemNotFound"}}, "DescribeFileSystems")
    ctx = SimpleNamespace(account_id=ARGS["account_id"], client=MagicMock(return_value=fsx))
    with patch("daylily_ec.aws.fsx_describe.AWSContext.build_region", return_value=ctx):
        receipt = describe_exact_fsx(**ARGS)
    assert receipt["state"] == "ABSENT" and receipt["exists"] is False
    ctx.client.assert_called_once_with("fsx")
    fsx.describe_file_systems.assert_called_once_with(FileSystemIds=[ARGS["filesystem_id"]])


@pytest.mark.parametrize("code", ["AccessDeniedException", "ThrottlingException", "InternalServerError"])
def test_provider_failure_is_never_translated_to_absence(code):
    fsx = MagicMock()
    fsx.describe_file_systems.side_effect = ClientError({"Error": {"Code": code}}, "DescribeFileSystems")
    ctx = SimpleNamespace(account_id=ARGS["account_id"], client=lambda service: fsx)
    with patch("daylily_ec.aws.fsx_describe.AWSContext.build_region", return_value=ctx):
        with pytest.raises(ClientError) as caught:
            describe_exact_fsx(**ARGS)
        assert caught.value.response["Error"]["Code"] == code


def test_account_mismatch_blocks_exact_fsx_read():
    ctx = SimpleNamespace(account_id="999999999999", client=MagicMock())
    with patch("daylily_ec.aws.fsx_describe.AWSContext.build_region", return_value=ctx):
        with pytest.raises(ValueError, match="account"):
            describe_exact_fsx(**ARGS)
    ctx.client.assert_not_called()


def test_deleting_filesystem_is_present_and_projection_excludes_private_tags():
    fsx = MagicMock()
    fsx.describe_file_systems.return_value = {"FileSystems": [{
        "FileSystemId": ARGS["filesystem_id"],
        "ResourceARN": f"arn:aws:fsx:us-west-2:123456789012:file-system/{ARGS['filesystem_id']}",
        "Lifecycle": "DELETING", "StorageCapacity": 4800, "Tags": [{"Key": "private", "Value": "held"}],
    }]}
    ctx = SimpleNamespace(account_id=ARGS["account_id"], client=lambda service: fsx)
    with patch("daylily_ec.aws.fsx_describe.AWSContext.build_region", return_value=ctx):
        receipt = describe_exact_fsx(**ARGS)
    assert receipt["state"] == "PRESENT"
    assert receipt["filesystem"]["lifecycle"] == "DELETING"
    assert "Tags" not in receipt["filesystem"]


def test_cli_unknown_failure_keeps_concrete_accessdenied_detail(monkeypatch):
    from daylily_ec import fsx_cli
    captured = []
    error = ClientError({"Error": {"Code": "AccessDeniedException", "Message": "exact FSx read denied"}}, "DescribeFileSystems")
    monkeypatch.setattr("daylily_ec.aws.fsx_describe.describe_exact_fsx", MagicMock(side_effect=error))
    monkeypatch.setattr(fsx_cli, "get_context", lambda: SimpleNamespace(json_mode=True))
    monkeypatch.setattr(fsx_cli.output, "emit_json", captured.append)
    with pytest.raises(Exception) as caught:
        fsx_cli.describe(**ARGS, output_file=None)
    assert caught.value.exit_code == 2
    assert captured[0]["state"] == "UNKNOWN"
    assert captured[0]["exists"] is None
    assert captured[0]["error_detail"]["provider_error_code"] == "AccessDeniedException"
