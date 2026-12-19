from __future__ import annotations

import base64
import hashlib
import json
import random
import re
import subprocess
import zlib
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

import daylily_ec.aws.ssm as ssm_module
from daylily_ec.aws.ssm import (
    HeadNodeTarget,
    SessionManagerPluginMissingError,
    SsmCommandFailedError,
    SsmError,
    SsmInstanceUnavailableError,
    require_session_manager_plugin,
    resolve_headnode_instance_id,
    resolve_remote_user,
    run_shell,
    start_session,
    wait_for_ssm_online,
    write_remote_text,
)

SESSION_PROFILE_UBUNTU = (
    "cd /home/ubuntu && { stty -ixon -ixoff 2>/dev/null || true; "
    "exec /bin/bash -ilc 'if [[ -f ~/.bashrc ]]; then source ~/.bashrc; fi; exec /bin/bash -i'; }"
)


def _decode_ssm_payload(payload: str) -> str:
    encoded = payload.split("DAYLILY_SSM_B64=", 1)[1].split("\n", 1)[0]
    return base64.b64decode(encoded).decode("utf-8")


def _install_lossless_transport(
    monkeypatch,
    *,
    stdout: bytes = b"ok\n",
    stderr: bytes = b"",
    exit_code: int = 0,
    inline_packet: bool = False,
) -> list[str]:
    """Make the private Run Command transport return verified captured output."""

    payloads: list[str] = []

    def fake_run_payload(_instance_id, _client, payload, **_kwargs):
        payloads.append(payload)
        output_dir_match = re.search(r"^output_dir=(/tmp/daylily-ssm-output-[0-9a-f]{32})$", payload, re.MULTILINE)
        if output_dir_match:
            output_dir = output_dir_match.group(1)
            manifest = {
                "schema_version": ssm_module.LOSSLESS_OUTPUT_SCHEMA,
                "exit_code": exit_code,
                "stdout": {
                    "path": f"{output_dir}/stdout",
                    "bytes": len(stdout),
                    "sha256": hashlib.sha256(stdout).hexdigest(),
                },
                "stderr": {
                    "path": f"{output_dir}/stderr",
                    "bytes": len(stderr),
                    "sha256": hashlib.sha256(stderr).hexdigest(),
                },
            }
            if inline_packet:
                packet = dict(manifest)
                packet["stdout_b64"] = base64.b64encode(stdout).decode("ascii")
                packet["stderr_b64"] = base64.b64encode(stderr).decode("ascii")
                encoded_packet = base64.b64encode(
                    zlib.compress(
                        json.dumps(packet, sort_keys=True, separators=(",", ":")).encode("utf-8"),
                        9,
                    )
                ).decode("ascii")
                assert len(encoded_packet) <= ssm_module.LOSSLESS_OUTPUT_INLINE_PACKET_BYTES
                return ssm_module.SsmCommandResult(
                    command_id="cmd-main",
                    instance_id="i-abc123",
                    status="Success",
                    response_code=0,
                    stdout=ssm_module.LOSSLESS_OUTPUT_PACKET_MARKER + encoded_packet + "\n",
                    stderr="",
                )
            return ssm_module.SsmCommandResult(
                command_id="cmd-main",
                instance_id="i-abc123",
                status="Success",
                response_code=0,
                stdout=ssm_module.LOSSLESS_OUTPUT_MANIFEST_MARKER + json.dumps(manifest) + "\n",
                stderr="",
            )
        decoded = _decode_ssm_payload(payload)
        chunk_match = re.search(
            r"python3 - (?P<path>/tmp/daylily-ssm-output-[0-9a-f]{32}/(?:stdout|stderr)) "
            r"(?P<offset>[0-9]+) (?P<count>[0-9]+) <<'PY'",
            decoded,
        )
        if chunk_match:
            data = stdout if chunk_match.group("path").endswith("/stdout") else stderr
            offset = int(chunk_match.group("offset"))
            count = int(chunk_match.group("count"))
            chunk = data[offset : offset + count]
            return ssm_module.SsmCommandResult(
                command_id="cmd-chunk",
                instance_id="i-abc123",
                status="Success",
                response_code=0,
                stdout=(
                    ssm_module.LOSSLESS_OUTPUT_CHUNK_MARKER
                    + base64.b64encode(chunk).decode("ascii")
                    + "\n"
                ),
                stderr="",
            )
        assert "rm -f -- /tmp/daylily-ssm-output-" in decoded
        return ssm_module.SsmCommandResult(
            command_id="cmd-clean",
            instance_id="i-abc123",
            status="Success",
            response_code=0,
            stdout="",
            stderr="",
        )

    monkeypatch.setattr(ssm_module, "_run_command_payload", fake_run_payload)
    monkeypatch.setattr(
        ssm_module.uuid,
        "uuid4",
        lambda: SimpleNamespace(hex="0123456789abcdef0123456789abcdef"),
    )
    return payloads


def _assert_flow_control_guard_command(mock_popen: MagicMock) -> None:
    guard_cmd = mock_popen.call_args.args[0]
    assert guard_cmd[1] == "-c"
    assert "stty" in guard_cmd[2]
    assert "-ixon" in guard_cmd[2]
    assert "-ixoff" in guard_cmd[2]
    assert "/dev/tty" in guard_cmd[2]
    assert "time.sleep(0.1)" in guard_cmd[2]


class TestRequireSessionManagerPlugin:
    @patch("daylily_ec.aws.ssm.shutil.which", return_value="/usr/local/bin/session-manager-plugin")
    def test_present(self, _mock_which):
        require_session_manager_plugin()

    @patch("daylily_ec.aws.ssm.shutil.which", return_value=None)
    def test_missing(self, _mock_which):
        with pytest.raises(SessionManagerPluginMissingError):
            require_session_manager_plugin()


class TestResolveHeadnodeInstanceId:
    @patch("daylily_ec.aws.ssm.subprocess.run")
    def test_resolves_headnode(self, mock_run):
        mock_run.return_value = subprocess.CompletedProcess(
            args=[],
            returncode=0,
            stdout='{"headNode":{"instanceId":"i-abc123"}}',
            stderr="/opt/daylily/miniconda3/envs/DAY-EC/lib/python3.11/site-packages/pcluster/api/controllers/common.py:20: UserWarning: pkg_resources is deprecated as an API.\n",
        )

        result = resolve_headnode_instance_id("cluster-a", "us-west-2", profile="dev")

        assert result == HeadNodeTarget(
            cluster_name="cluster-a",
            region="us-west-2",
            instance_id="i-abc123",
        )

    @patch("daylily_ec.aws.ssm.subprocess.run")
    def test_falls_back_to_describe_cluster_instances(self, mock_run):
        mock_run.side_effect = [
            subprocess.CompletedProcess(
                args=[],
                returncode=0,
                stdout='{"headNode":{}}',
                stderr="",
            ),
            subprocess.CompletedProcess(
                args=[],
                returncode=0,
                stdout='{"instances":[{"nodeType":"HeadNode","instanceId":"i-abc123"}]}',
                stderr="",
            ),
        ]

        result = resolve_headnode_instance_id("cluster-a", "us-west-2", profile="dev")

        assert result.instance_id == "i-abc123"
        assert mock_run.call_count == 2

    @patch("daylily_ec.aws.ssm.subprocess.run")
    def test_missing_headnode_raises(self, mock_run):
        mock_run.side_effect = [
            subprocess.CompletedProcess(
                args=[],
                returncode=0,
                stdout='{"headNode":{}}',
                stderr="",
            ),
            subprocess.CompletedProcess(
                args=[],
                returncode=0,
                stdout='{"instances":[]}',
                stderr="",
            ),
        ]

        with pytest.raises(RuntimeError):
            resolve_headnode_instance_id("cluster-a", "us-west-2")


class TestWaitForSsmOnline:
    @patch("daylily_ec.aws.ssm.time.sleep", return_value=None)
    @patch("daylily_ec.aws.ssm.boto3.Session")
    def test_waits_until_online(self, mock_session_cls, _mock_sleep):
        client = MagicMock()
        client.describe_instance_information.side_effect = [
            {"InstanceInformationList": []},
            {"InstanceInformationList": [{"PingStatus": "Online"}]},
        ]
        mock_session_cls.return_value.client.return_value = client

        wait_for_ssm_online("i-abc123", "us-west-2", timeout=5, poll_interval=0)

        assert client.describe_instance_information.call_count == 2

    @patch("daylily_ec.aws.ssm.time.sleep", return_value=None)
    @patch("daylily_ec.aws.ssm.time.time", side_effect=[0, 0, 1, 4])
    @patch("daylily_ec.aws.ssm.boto3.Session")
    def test_times_out_when_instance_never_becomes_online(
        self,
        mock_session_cls,
        _mock_time,
        _mock_sleep,
    ):
        client = MagicMock()
        client.describe_instance_information.return_value = {"InstanceInformationList": []}
        mock_session_cls.return_value.client.return_value = client

        with pytest.raises(SsmInstanceUnavailableError, match="did not become available in SSM"):
            wait_for_ssm_online("i-abc123", "us-west-2", timeout=3, poll_interval=0)


class TestRunShell:
    def test_start_bounded_command_rejects_oversized_non_shell_request(self):
        client = MagicMock()

        with pytest.raises(SsmError, match="Refusing oversized SSM Run Command request"):
            ssm_module.start_bounded_command(
                client,
                instance_id="i-abc123",
                document_name="AWS-ConfigureAWSPackage",
                parameters={"input": ["x" * ssm_module.MAX_RUN_COMMAND_PAYLOAD_BYTES]},
                comment="test oversized request",
            )

        client.send_command.assert_not_called()

    @patch("daylily_ec.aws.ssm.boto3.Session")
    def test_large_script_is_staged_in_bounded_verified_chunks(self, mock_session_cls, monkeypatch):
        client = MagicMock()
        mock_session_cls.return_value.client.return_value = client
        payloads: list[str] = []

        def fake_run_payload(_instance_id, _client, payload, **_kwargs):
            payloads.append(payload)
            encoded = payload.split("DAYLILY_SSM_B64=", 1)[1].split("\n", 1)[0]
            decoded = base64.b64decode(encoded).decode("utf-8")
            marker = "__DAYLILY_SSM_PAYLOAD_SHA256__="
            if marker in decoded:
                expected = decoded.split('test "$actual" = ', 1)[1].split("\n", 1)[0]
                return ssm_module.SsmCommandResult(
                    command_id="cmd-verify",
                    instance_id="i-abc123",
                    status="Success",
                    response_code=0,
                    stdout=f"{marker}{expected}\n",
                    stderr="",
                )
            return ssm_module.SsmCommandResult(
                command_id="cmd-stage",
                instance_id="i-abc123",
                status="Success",
                response_code=0,
                stdout="",
                stderr="",
            )

        monkeypatch.setattr(ssm_module, "_run_command_payload", fake_run_payload)
        monkeypatch.setattr(ssm_module.uuid, "uuid4", lambda: SimpleNamespace(hex="fixed"))
        monkeypatch.setattr(
            ssm_module,
            "_run_lossless_script",
            lambda *_args, **_kwargs: ssm_module.SsmCommandResult(
                command_id="cmd-main",
                instance_id="i-abc123",
                status="Success",
                response_code=0,
                stdout="complete\n",
                stderr="",
            ),
        )

        result = run_shell(
            "i-abc123",
            "us-west-2",
            "echo payload\n" * 12_000,
            profile="dev",
        )

        assert result.command_id == "cmd-main"
        assert len(payloads) > 4
        assert all(len(payload.encode("utf-8")) <= ssm_module.MAX_RUN_COMMAND_PAYLOAD_BYTES for payload in payloads)
        decoded_payloads = [
            base64.b64decode(payload.split("DAYLILY_SSM_B64=", 1)[1].split("\n", 1)[0]).decode("utf-8")
            for payload in payloads
        ]
        assert any("/tmp/daylily-ssm-fixed/payload.sh" in payload for payload in decoded_payloads)
        assert any("sha256sum /tmp/daylily-ssm-fixed/payload.sh" in payload for payload in decoded_payloads)
        assert any("rmdir -- /tmp/daylily-ssm-fixed" in payload for payload in decoded_payloads)

    @patch("daylily_ec.aws.ssm.boto3.Session")
    def test_success(self, mock_session_cls, monkeypatch):
        client = MagicMock()
        mock_session_cls.return_value.client.return_value = client
        payloads = _install_lossless_transport(monkeypatch)

        result = run_shell("i-abc123", "us-west-2", "echo hi", profile="dev")

        assert result.command_id == "cmd-main"
        assert result.stdout == "ok\n"
        main_payload = payloads[0]
        assert 'chown ubuntu "$tmp"' in main_payload
        assert "sudo -iu ubuntu /bin/bash -ilc" in main_payload
        assert 'source "$f" || exit $?' in main_payload
        assert "source ~/.bashrc" in main_payload
        assert "source ~/.bashrc || exit $?" in main_payload
        assert "source '\"$tmp\"" in main_payload
        assert main_payload.startswith("set +e +u\n")
        assert ">\"$stdout_path\" 2>\"$stderr_path\"" in main_payload
        decoded = _decode_ssm_payload(main_payload)
        assert "Daylily SSM payload must run as ubuntu" in decoded
        assert 'if [ "$actual_user" != "ubuntu" ]; then' in decoded

    @patch("daylily_ec.aws.ssm.boto3.Session")
    def test_returns_complete_output_beyond_ssm_inline_limits(self, mock_session_cls, monkeypatch):
        client = MagicMock()
        mock_session_cls.return_value.client.return_value = client
        stdout = (b"stdout-line\n" * 3_000) + b"stdout-tail\n"
        stderr = (b"stderr-line\n" * 1_000) + b"stderr-tail\n"
        payloads = _install_lossless_transport(
            monkeypatch,
            stdout=stdout,
            stderr=stderr,
        )

        result = run_shell("i-abc123", "us-west-2", "produce a lot", profile="dev")

        assert len(stdout) > 24_000
        assert len(stderr) > 8_000
        assert result.stdout.encode("utf-8", errors="surrogateescape") == stdout
        assert result.stderr.encode("utf-8", errors="surrogateescape") == stderr
        assert sum(
            ssm_module.LOSSLESS_OUTPUT_CHUNK_MARKER in _decode_ssm_payload(payload)
            for payload in payloads[1:]
        ) >= 4

    @patch("daylily_ec.aws.ssm.boto3.Session")
    def test_prefers_one_compressed_packet_when_it_fits(self, mock_session_cls, monkeypatch):
        client = MagicMock()
        mock_session_cls.return_value.client.return_value = client
        stdout = b"queue-row|running|node-a\n" * 12_000
        stderr = b"warning-free\n" * 1_000
        payloads = _install_lossless_transport(
            monkeypatch,
            stdout=stdout,
            stderr=stderr,
            inline_packet=True,
        )

        result = run_shell("i-abc123", "us-west-2", "produce queue", profile="dev")

        assert len(stdout) > 24_000
        assert len(stderr) > 8_000
        assert result.stdout.encode("utf-8", errors="surrogateescape") == stdout
        assert result.stderr.encode("utf-8", errors="surrogateescape") == stderr
        assert not any(
            ssm_module.LOSSLESS_OUTPUT_CHUNK_MARKER in _decode_ssm_payload(payload)
            for payload in payloads[1:]
        )

    @patch("daylily_ec.aws.ssm.boto3.Session")
    def test_failure_preserves_complete_stdout_and_stderr(self, mock_session_cls, monkeypatch):
        client = MagicMock()
        mock_session_cls.return_value.client.return_value = client
        stdout = b"diagnostic stdout\n" * 2_100
        stderr = b"diagnostic stderr\n" * 900
        _install_lossless_transport(monkeypatch, stdout=stdout, stderr=stderr, exit_code=17)

        with pytest.raises(SsmCommandFailedError) as error:
            run_shell("i-abc123", "us-west-2", "false", profile="dev")

        assert error.value.result.response_code == 17
        assert error.value.result.stdout.encode("utf-8", errors="surrogateescape") == stdout
        assert error.value.result.stderr.encode("utf-8", errors="surrogateescape") == stderr

    @patch("daylily_ec.aws.ssm.boto3.Session")
    def test_explicit_ec2_user_success(self, mock_session_cls, monkeypatch):
        client = MagicMock()
        mock_session_cls.return_value.client.return_value = client
        payloads = _install_lossless_transport(monkeypatch)

        result = run_shell(
            "i-abc123",
            "us-west-2",
            "echo hi",
            profile="dev",
            as_user="ec2-user",
        )

        assert result.command_id == "cmd-main"
        command = payloads[0]
        assert 'chown ec2-user "$tmp"' in command
        assert "sudo -iu ec2-user /bin/bash -ilc" in command
        assert "source '\"$tmp\"" in command
        assert "source ~/.bashrc" in command
        assert "source ~/.bashrc || exit $?" in command
        decoded = _decode_ssm_payload(command)
        assert "Daylily SSM payload must run as ec2-user" in decoded
        assert 'if [ "$actual_user" != "ec2-user" ]; then' in decoded

    @patch("daylily_ec.aws.ssm.boto3.Session")
    def test_explicit_startup_repair_mode_skips_strict_resourcing(self, mock_session_cls, monkeypatch):
        client = MagicMock()
        mock_session_cls.return_value.client.return_value = client
        payloads = _install_lossless_transport(monkeypatch)

        result = run_shell(
            "i-abc123",
            "us-west-2",
            "echo repair",
            profile="dev",
            require_startup_success=False,
        )

        assert result.command_id == "cmd-main"
        command = payloads[0]
        assert (
            "sudo -H -u ubuntu /bin/bash --noprofile --norc --login -i -c"
            in command
        )
        assert "sudo -iu ubuntu" not in command
        assert "source ~/.bashrc" not in command
        assert "source ~/.bash_profile" not in command
        assert "DAYLILY_EC_HEADNODE_BOOTSTRAPPED" not in command
        decoded = _decode_ssm_payload(command)
        assert "echo repair" in decoded

    @patch("daylily_ec.aws.ssm.boto3.Session")
    def test_auto_user_uses_rhel_platform_ec2_user(self, mock_session_cls, monkeypatch):
        client = MagicMock()
        client.describe_instance_information.return_value = {
            "InstanceInformationList": [
                {
                    "PlatformName": "Red Hat Enterprise Linux",
                    "PlatformVersion": "8.10",
                }
            ]
        }
        mock_session_cls.return_value.client.return_value = client
        payloads = _install_lossless_transport(monkeypatch)

        result = run_shell(
            "i-abc123",
            "us-west-2",
            "echo hi",
            profile="dev",
            as_user="auto",
        )

        assert result.command_id == "cmd-main"
        client.describe_instance_information.assert_called_once()
        command = payloads[0]
        assert "sudo -iu ec2-user /bin/bash -ilc" in command
        assert "source '\"$tmp\"" in command
        assert "source ~/.bashrc" in command
        assert "source ~/.bashrc || exit $?" in command

    @patch("daylily_ec.aws.ssm.time.sleep", return_value=None)
    @patch("daylily_ec.aws.ssm.boto3.Session")
    def test_no_timeout_omits_send_command_timeout_and_waits_until_success(
        self,
        mock_session_cls,
        _mock_sleep,
        monkeypatch,
    ):
        client = MagicMock()
        mock_session_cls.return_value.client.return_value = client
        payloads = _install_lossless_transport(monkeypatch, stdout=b"done\n")

        result = run_shell(
            "i-abc123",
            "us-west-2",
            "sleep 900",
            profile="dev",
            timeout=None,
            poll_interval=0,
        )

        assert result.command_id == "cmd-main"
        assert result.stdout == "done\n"
        assert payloads

    @pytest.mark.parametrize("as_user", [None, "root", "ssm-user"])
    @patch("daylily_ec.aws.ssm.boto3.Session")
    def test_rejects_unsupported_users(self, mock_session_cls, as_user):
        with pytest.raises(SsmError, match="must run as one of ubuntu, ec2-user"):
            run_shell("i-abc123", "us-west-2", "echo hi", profile="dev", as_user=as_user)
        mock_session_cls.assert_not_called()

    @patch("daylily_ec.aws.ssm.boto3.Session")
    def test_failure_raises(self, mock_session_cls):
        client = MagicMock()
        client.send_command.return_value = {"Command": {"CommandId": "cmd-1"}}
        client.get_command_invocation.return_value = {
            "Status": "Failed",
            "ResponseCode": 1,
            "StandardOutputContent": "",
            "StandardErrorContent": "boom",
        }
        mock_session_cls.return_value.client.return_value = client

        with pytest.raises(SsmCommandFailedError):
            run_shell("i-abc123", "us-west-2", "false", profile="dev")

    @patch("daylily_ec.aws.ssm.time.sleep", return_value=None)
    @patch("daylily_ec.aws.ssm.time.time", side_effect=[0, 0, 5])
    @patch("daylily_ec.aws.ssm.boto3.Session")
    def test_pending_status_timeout_raises(
        self,
        mock_session_cls,
        _mock_time,
        _mock_sleep,
    ):
        client = MagicMock()
        client.send_command.return_value = {"Command": {"CommandId": "cmd-1"}}
        client.get_command_invocation.return_value = {
            "Status": "InProgress",
            "ResponseCode": -1,
            "StandardOutputContent": "",
            "StandardErrorContent": "",
        }
        mock_session_cls.return_value.client.return_value = client

        with pytest.raises(TimeoutError, match="did not complete"):
            run_shell(
                "i-abc123", "us-west-2", "sleep 10", profile="dev", timeout=3, poll_interval=0
            )

    @patch("daylily_ec.aws.ssm.time.time", side_effect=[0, 5])
    @patch("daylily_ec.aws.ssm.boto3.Session")
    def test_invocation_missing_timeout_raises(self, mock_session_cls, _mock_time):
        class InvocationDoesNotExist(Exception):
            pass

        client = MagicMock()
        client.send_command.return_value = {"Command": {"CommandId": "cmd-1"}}
        client.exceptions = SimpleNamespace(InvocationDoesNotExist=InvocationDoesNotExist)
        client.get_command_invocation.side_effect = InvocationDoesNotExist()
        mock_session_cls.return_value.client.return_value = client

        with pytest.raises(TimeoutError, match="did not start"):
            run_shell("i-abc123", "us-west-2", "echo hi", profile="dev", timeout=3, poll_interval=0)


class TestWriteRemoteText:
    @pytest.mark.parametrize("as_user", [None, "root", "ssm-user"])
    @patch("daylily_ec.aws.ssm.run_shell")
    def test_rejects_unsupported_users(self, mock_run_shell, as_user):
        with pytest.raises(SsmError, match="must run as one of ubuntu, ec2-user"):
            write_remote_text(
                "i-abc123",
                "us-west-2",
                "~/test.txt",
                "hello\n",
                profile="dev",
                as_user=as_user,
            )
        mock_run_shell.assert_not_called()

    @patch("daylily_ec.aws.ssm.run_shell")
    def test_expands_home_path(self, mock_run_shell):
        mock_run_shell.return_value = MagicMock()

        write_remote_text(
            "i-abc123",
            "us-west-2",
            "~/.config/daylily/test.yaml",
            "hello: world\n",
            profile="dev",
        )

        script = mock_run_shell.call_args.args[2]
        assert "/home/ubuntu/.config/daylily/test.yaml" in script

    @patch("daylily_ec.aws.ssm.run_shell")
    def test_expands_ec2_user_home_path(self, mock_run_shell):
        mock_run_shell.return_value = MagicMock()

        write_remote_text(
            "i-abc123",
            "us-west-2",
            "~/.config/daylily/test.yaml",
            "hello: world\n",
            profile="dev",
            as_user="ec2-user",
        )

        script = mock_run_shell.call_args.args[2]
        assert "/home/ec2-user/.config/daylily/test.yaml" in script
        assert mock_run_shell.call_args.kwargs["as_user"] == "ec2-user"

    @patch("daylily_ec.aws.ssm.run_shell")
    def test_large_content_uses_chunkable_script_instead_of_one_environment_value(
        self, mock_run_shell, monkeypatch
    ):
        mock_run_shell.return_value = MagicMock()
        monkeypatch.setattr(ssm_module.uuid, "uuid4", lambda: SimpleNamespace(hex="fixed"))
        content = random.Random(4).randbytes(128_000).hex()

        write_remote_text(
            "i-abc123",
            "us-west-2",
            "~/large.txt",
            content,
            profile="dev",
        )

        script = mock_run_shell.call_args.args[2]
        encoded = base64.b64encode(zlib.compress(content.encode("utf-8"))).decode("ascii")
        assert len(script.encode("utf-8")) > ssm_module.MAX_RUN_COMMAND_PAYLOAD_BYTES
        assert "DAYLILY_REMOTE_B64" not in script
        assert "export " not in script
        assert "<<'__DAYLILY_REMOTE_TEXT_fixed__'" in script
        assert encoded in script
        assert mock_run_shell.call_args.kwargs["as_user"] == "ubuntu"


class TestResolveRemoteUser:
    @pytest.mark.parametrize(
        ("platform_name", "expected_user"),
        [
            ("Ubuntu", "ubuntu"),
            ("Red Hat Enterprise Linux", "ec2-user"),
            ("Amazon Linux", "ec2-user"),
            ("Rocky Linux", "ec2-user"),
            ("AlmaLinux", "ec2-user"),
        ],
    )
    @patch("daylily_ec.aws.ssm.boto3.Session")
    def test_auto_maps_supported_platforms(self, mock_session_cls, platform_name, expected_user):
        client = MagicMock()
        client.describe_instance_information.return_value = {
            "InstanceInformationList": [
                {
                    "PlatformName": platform_name,
                    "PlatformVersion": "8.10",
                }
            ]
        }
        mock_session_cls.return_value.client.return_value = client

        assert (
            resolve_remote_user("i-abc123", "us-west-2", profile="dev", as_user="auto")
            == expected_user
        )

    @patch("daylily_ec.aws.ssm.boto3.Session")
    def test_auto_rejects_unknown_platform(self, mock_session_cls):
        client = MagicMock()
        client.describe_instance_information.return_value = {
            "InstanceInformationList": [{"PlatformName": "Debian GNU/Linux"}]
        }
        mock_session_cls.return_value.client.return_value = client

        with pytest.raises(SsmError, match="Unable to determine supported SSM remote user"):
            resolve_remote_user("i-abc123", "us-west-2", profile="dev", as_user="auto")


class TestStartSession:
    @patch("daylily_ec.aws.ssm.require_session_manager_plugin")
    @patch("daylily_ec.aws.ssm.os.isatty", return_value=False)
    @patch("daylily_ec.aws.ssm.subprocess.run")
    def test_validates_session_manager_run_as_ubuntu_and_starts_session(
        self,
        mock_run,
        _mock_isatty,
        _mock_require_plugin,
    ):
        mock_run.side_effect = [
            subprocess.CompletedProcess(
                args=[],
                returncode=0,
                stdout=json.dumps(
                    {
                        "inputs": {
                            "runAsEnabled": True,
                            "runAsDefaultUser": "ubuntu",
                            "shellProfile": {"linux": SESSION_PROFILE_UBUNTU},
                        }
                    }
                ),
                stderr="",
            ),
            subprocess.CompletedProcess(args=[], returncode=0, stdout="", stderr=""),
        ]

        rc = start_session("i-abc123", "us-west-2", profile="dev", as_user="ubuntu")

        assert rc == 0
        assert mock_run.call_count == 2
        assert mock_run.call_args_list[0].args[0][:5] == [
            "aws",
            "ssm",
            "get-document",
            "--name",
            "SSM-SessionManagerRunShell",
        ]
        assert mock_run.call_args_list[1].args[0] == [
            "aws",
            "ssm",
            "start-session",
            "--region",
            "us-west-2",
            "--target",
            "i-abc123",
            "--document-name",
            "SSM-SessionManagerRunShell",
        ]

    @patch("daylily_ec.aws.ssm.require_session_manager_plugin")
    @patch("daylily_ec.aws.ssm.os.execvpe")
    @patch("daylily_ec.aws.ssm.os.isatty", return_value=False)
    @patch("daylily_ec.aws.ssm.subprocess.run")
    def test_can_replace_process_for_interactive_sessions(
        self,
        mock_run,
        _mock_isatty,
        mock_execvpe,
        _mock_require_plugin,
    ):
        class ExecCalled(Exception):
            pass

        mock_run.return_value = subprocess.CompletedProcess(
            args=[],
            returncode=0,
            stdout=json.dumps(
                {
                    "inputs": {
                        "runAsEnabled": True,
                        "runAsDefaultUser": "ubuntu",
                        "shellProfile": {"linux": SESSION_PROFILE_UBUNTU},
                    }
                }
            ),
            stderr="",
        )
        mock_execvpe.side_effect = ExecCalled()

        with pytest.raises(ExecCalled):
            start_session(
                "i-abc123",
                "us-west-2",
                profile="dev",
                as_user="ubuntu",
                replace_process=True,
            )

        assert mock_run.call_count == 1
        executable, argv, env = mock_execvpe.call_args.args
        assert executable == "aws"
        assert argv == [
            "aws",
            "ssm",
            "start-session",
            "--region",
            "us-west-2",
            "--target",
            "i-abc123",
            "--document-name",
            "SSM-SessionManagerRunShell",
        ]
        assert env["AWS_PROFILE"] == "dev"
        assert env["AWS_REGION"] == "us-west-2"

    @patch("daylily_ec.aws.ssm.require_session_manager_plugin")
    @patch("daylily_ec.aws.ssm.os.isatty", return_value=True)
    @patch("daylily_ec.aws.ssm.subprocess.Popen")
    @patch("daylily_ec.aws.ssm.subprocess.run")
    def test_disables_local_software_flow_control_before_session(
        self,
        mock_run,
        mock_popen,
        _mock_isatty,
        _mock_require_plugin,
    ):
        guard = MagicMock()
        mock_popen.return_value = guard
        mock_run.side_effect = [
            subprocess.CompletedProcess(
                args=[],
                returncode=0,
                stdout=json.dumps(
                    {
                        "inputs": {
                            "runAsEnabled": True,
                            "runAsDefaultUser": "ubuntu",
                            "shellProfile": {"linux": SESSION_PROFILE_UBUNTU},
                        }
                    }
                ),
                stderr="",
            ),
            subprocess.CompletedProcess(args=["stty"], returncode=0, stdout="", stderr=""),
            subprocess.CompletedProcess(args=[], returncode=0, stdout="", stderr=""),
        ]

        rc = start_session("i-abc123", "us-west-2", profile="dev", as_user="ubuntu")

        assert rc == 0
        assert mock_run.call_args_list[1].args[0] == ["stty", "-ixon", "-ixoff"]
        assert mock_run.call_args_list[2].args[0][:3] == ["aws", "ssm", "start-session"]
        _assert_flow_control_guard_command(mock_popen)
        guard.terminate.assert_called_once_with()
        guard.wait.assert_called_once_with(timeout=2)

    @patch("daylily_ec.aws.ssm.require_session_manager_plugin")
    @patch("daylily_ec.aws.ssm.os.execvpe")
    @patch("daylily_ec.aws.ssm.os.isatty", return_value=True)
    @patch("daylily_ec.aws.ssm.subprocess.Popen")
    @patch("daylily_ec.aws.ssm.subprocess.run")
    def test_replace_process_keeps_flow_control_guard_running_through_exec(
        self,
        mock_run,
        mock_popen,
        _mock_isatty,
        mock_execvpe,
        _mock_require_plugin,
    ):
        class ExecCalled(Exception):
            pass

        order: list[str] = []
        guard = MagicMock()

        def start_guard(*args, **kwargs):
            order.append("guard")
            return guard

        def exec_session(*args, **kwargs):
            order.append("exec")
            raise ExecCalled()

        mock_popen.side_effect = start_guard
        mock_execvpe.side_effect = exec_session
        mock_run.side_effect = [
            subprocess.CompletedProcess(
                args=[],
                returncode=0,
                stdout=json.dumps(
                    {
                        "inputs": {
                            "runAsEnabled": True,
                            "runAsDefaultUser": "ubuntu",
                            "shellProfile": {"linux": SESSION_PROFILE_UBUNTU},
                        }
                    }
                ),
                stderr="",
            ),
            subprocess.CompletedProcess(args=["stty"], returncode=0, stdout="", stderr=""),
        ]

        with pytest.raises(ExecCalled):
            start_session(
                "i-abc123",
                "us-west-2",
                profile="dev",
                as_user="ubuntu",
                replace_process=True,
            )

        assert order == ["guard", "exec"]
        assert mock_run.call_args_list[1].args[0] == ["stty", "-ixon", "-ixoff"]
        _assert_flow_control_guard_command(mock_popen)
        guard.terminate.assert_not_called()
        guard.wait.assert_not_called()

    @patch("daylily_ec.aws.ssm.require_session_manager_plugin")
    @patch("daylily_ec.aws.ssm.subprocess.run")
    def test_rejects_session_manager_preferences_without_home_cd(
        self,
        mock_run,
        _mock_require_plugin,
    ):
        mock_run.return_value = subprocess.CompletedProcess(
            args=[],
            returncode=0,
            stdout=json.dumps(
                {
                    "inputs": {
                        "runAsEnabled": True,
                        "runAsDefaultUser": "ubuntu",
                        "shellProfile": {"linux": "exec bash -ilc 'source ~/.bashrc'"},
                    }
                }
            ),
            stderr="",
        )

        with pytest.raises(SsmError, match="cd to /home/ubuntu"):
            start_session("i-abc123", "us-west-2", profile="dev", as_user="ubuntu")

    @patch("daylily_ec.aws.ssm.require_session_manager_plugin")
    @patch("daylily_ec.aws.ssm.subprocess.run")
    def test_rejects_session_manager_preferences_without_ubuntu_run_as(
        self,
        mock_run,
        _mock_require_plugin,
    ):
        mock_run.return_value = subprocess.CompletedProcess(
            args=[],
            returncode=0,
            stdout='{"inputs":{"runAsEnabled":false,"runAsDefaultUser":"ssm-user"}}',
            stderr="",
        )

        with pytest.raises(SsmError, match="run shell sessions as ubuntu"):
            start_session("i-abc123", "us-west-2", profile="dev", as_user="ubuntu")

    @patch("daylily_ec.aws.ssm.require_session_manager_plugin")
    @patch("daylily_ec.aws.ssm.subprocess.run")
    def test_rejects_session_manager_preferences_without_login_shell_profile(
        self,
        mock_run,
        _mock_require_plugin,
    ):
        mock_run.return_value = subprocess.CompletedProcess(
            args=[],
            returncode=0,
            stdout='{"inputs":{"runAsEnabled":true,"runAsDefaultUser":"ubuntu","shellProfile":{"linux":"pwd"}}}',
            stderr="",
        )

        with pytest.raises(SsmError, match="source the ubuntu login/interactive bash shell"):
            start_session("i-abc123", "us-west-2", profile="dev", as_user="ubuntu")
