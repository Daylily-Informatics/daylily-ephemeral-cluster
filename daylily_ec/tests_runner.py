"""Local test and command-catalog orchestration for the DYEC CLI."""

from __future__ import annotations

import contextlib
import io
import json
import shlex
import shutil
import subprocess
import sys
import time
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Optional, Sequence
from urllib.parse import urlparse

from daylily_ec.analysis_identity import analysis_source_path, validate_analysis_segment
from daylily_ec.manifest_set import load_analysis_inputs, validation_receipt
from daylily_ec.repositories import (
    AnalysisCommand,
    RepositoryCatalog,
    load_repository_catalog,
)
from daylily_ec.resources import resource_path
from daylily_ec.run_mounts import (
    MOUNT_PURPOSE_RUN,
    MOUNT_PURPOSE_SEQUENCING,
    RunMountRecord,
    list_run_mounts,
    normalize_s3_uri,
)
from daylily_ec.workflow.export_data import normalize_s3_uri as normalize_export_s3_uri
from daylily_ec.workflow.export_data import validate_export_destination_s3_uri
from daylily_ec.workflow.dyr_preflight import (
    DyrPreflightOptionsError,
    normalize_dyr_preflight_options,
)


class TestsRunnerError(RuntimeError):
    """Raised when a DYEC tests subcommand cannot complete its contract."""


COVERAGE_GATE_OVERRIDE_FLAGS = ("--no-cov", "--cov-fail-under")
DEFAULT_COMMAND_CATALOG_PARALLEL = 16
RUN_DRA_CREATE_WAIT_TIMEOUT_SECONDS = 90 * 60

SKIP_VALUE_FLAGS = {"-j", "--jobs", "-T", "--timestamp", "--rerun-triggers"}
STRIP_FLAGS = {
    "-p",
    "--printshellcmds",
    "-k",
    "--keep-going",
    "-n",
    "--dry-run",
    "--conda-create-envs-only",
    "--rerun-incomplete",
}

SHELL_CONTROL_TOKENS = {";"}


@dataclass(frozen=True)
class CommandCatalogOptions:
    cluster: str
    profile: str
    region: str
    command_codes: str
    evidence_s3_uri: str
    dry_run_only: bool = False
    parallel: int = DEFAULT_COMMAND_CATALOG_PARALLEL
    jobs: Optional[int] = None
    executing_entity: str = "ubuntu"
    output_dir: Optional[Path] = None
    stamp: Optional[str] = None
    timeout_minutes: int = 360
    poll_interval_seconds: int = 30
    catalog_config: Optional[Path] = None


@dataclass(frozen=True)
class WorkflowLaunchMetadata:
    session_name: str = ""
    run_dir: str = ""
    repo_path: str = ""
    dy_command: str = ""
    status_attempt_id: str = ""


@dataclass(frozen=True)
class RenderedPhase:
    command_id: str
    command_type: str
    phase: str
    analysis_id: str
    session_name: str
    dy_command: str
    workflow_argv: tuple[str, ...]
    export_destination_s3_uri: str
    inputs_json: Optional[str] = None
    inputs_receipt_path: Optional[str] = None


@dataclass
class PhaseResult:
    phase: RenderedPhase
    launch_rc: int = 0
    status_payload: dict[str, Any] = field(default_factory=dict)
    launch_stdout: str = ""
    launch_stderr: str = ""
    launch_metadata: WorkflowLaunchMetadata = field(default_factory=WorkflowLaunchMetadata)
    observation_issues: list[dict[str, Any]] = field(default_factory=list)

    @property
    def controller_exit_code(self) -> Optional[int]:
        value = self.status_payload.get("controller_exit_code")
        return value if isinstance(value, int) else None

    @property
    def day_run_exit_code(self) -> Optional[int]:
        value = self.status_payload.get("day_run_exit_code")
        return value if isinstance(value, int) else None

    @property
    def snakemake_exit_code(self) -> Optional[int]:
        value = self.status_payload.get("snakemake_exit_code")
        return value if isinstance(value, int) else None

    @property
    def succeeded(self) -> bool:
        if self.launch_rc != 0:
            return False
        if not self.status_payload:
            return True
        return (
            self.controller_exit_code == 0
            and self.day_run_exit_code == 0
            and self.snakemake_exit_code == 0
        )


@dataclass(frozen=True)
class CommandCatalogResult:
    rc: int
    output_dir: Path
    evidence_prefix_s3_uri: str
    command_ids: tuple[str, ...]
    dry_run_only: bool
    phases: tuple[PhaseResult, ...]

    def to_payload(self) -> dict[str, Any]:
        return {
            "rc": self.rc,
            "output_dir": str(self.output_dir),
            "evidence_prefix_s3_uri": self.evidence_prefix_s3_uri,
            "command_ids": list(self.command_ids),
            "dry_run_only": self.dry_run_only,
            "phases": [
                {
                    "command_id": phase.phase.command_id,
                    "command_type": phase.phase.command_type,
                    "phase": phase.phase.phase,
                    "analysis_id": phase.phase.analysis_id,
                    "session_name": phase.phase.session_name,
                    "launch_rc": phase.launch_rc,
                    "controller_exit_code": phase.controller_exit_code,
                    "day_run_exit_code": phase.day_run_exit_code,
                    "snakemake_exit_code": phase.snakemake_exit_code,
                    "observation_issues": phase.observation_issues,
                    "observation": phase.status_payload.get("observation"),
                    "export_destination_s3_uri": phase.phase.export_destination_s3_uri,
                    "run_dir": phase.launch_metadata.run_dir,
                    "repo_path": phase.launch_metadata.repo_path,
                }
                for phase in self.phases
            ],
        }


LaunchFunc = Callable[[list[str]], int]
StatusFunc = Callable[[WorkflowLaunchMetadata, RenderedPhase], dict[str, Any]]
MountListFunc = Callable[..., list[RunMountRecord]]


def run_pytest(*, coverage: bool, pytest_args: Sequence[str]) -> int:
    """Run pytest through the current Python interpreter."""
    args = list(pytest_args)
    if not args:
        args = ["-q"]
    if coverage:
        _reject_coverage_gate_overrides(args)
    cmd = [sys.executable, "-m", "pytest"]
    if coverage:
        cmd.extend(["--cov=daylily_ec", "--cov-branch", "--cov-fail-under=80"])
    cmd.extend(args)
    return subprocess.run(cmd).returncode


def _reject_coverage_gate_overrides(pytest_args: Sequence[str]) -> None:
    offenders = [
        arg
        for arg in pytest_args
        if arg == "--no-cov" or arg == "--cov-fail-under" or arg.startswith("--cov-fail-under=")
    ]
    if offenders:
        raise TestsRunnerError(
            "dyec tests pytest --coverage owns the coverage source and 80% fail-under gate; "
            "do not pass pytest-cov override flags: " + ", ".join(offenders)
        )


def parse_command_codes(
    command_codes: str, catalog: RepositoryCatalog
) -> tuple[AnalysisCommand, ...]:
    """Resolve a command-code string to catalog commands."""
    requested = str(command_codes or "").strip()
    if not requested:
        raise TestsRunnerError("--command-codes is required.")
    tokens = [token for token in requested.replace(",", " ").split() if token]
    commands: list[AnalysisCommand] = []
    seen: set[str] = set()
    for token in tokens:
        try:
            command = catalog.get_command(token)
        except KeyError as exc:
            raise TestsRunnerError(str(exc)) from exc
        if command.command_id in seen:
            raise TestsRunnerError(f"Duplicate command id: {command.command_id}")
        seen.add(command.command_id)
        commands.append(command)
    return tuple(commands)


def command_ids(commands: Iterable[AnalysisCommand]) -> tuple[str, ...]:
    return tuple(command.command_id for command in commands)


def ordered_commands(commands: Sequence[AnalysisCommand]) -> tuple[AnalysisCommand, ...]:
    """Preserve the operator's explicit command order."""
    return tuple(commands)


def split_shell_command(command: str) -> list[str]:
    """Split a catalog command while preserving shell control punctuation."""
    lexer = shlex.shlex(command, posix=True, punctuation_chars=True)
    lexer.whitespace_split = True
    return list(lexer)


def join_shell_command(tokens: Sequence[str]) -> str:
    """Join shell tokens without quoting supported control punctuation."""
    parts: list[str] = []
    for token in tokens:
        if token in SHELL_CONTROL_TOKENS:
            if not parts:
                parts.append(token)
            else:
                parts[-1] = f"{parts[-1]}{token}"
            continue
        parts.append(shlex.quote(token))
    return " ".join(parts)


def render_dy_command(
    command: str,
    *,
    jobs: int,
    dry_run: bool,
    keep_going: bool = True,
    restart_times: int = 1,
    warmup: bool = False,
) -> str:
    """Normalize Snakemake flags in a catalog dy_command string."""
    tokens = split_shell_command(command)
    rendered: list[str] = []
    skip_next = False
    for token in tokens:
        if skip_next:
            skip_next = False
            continue
        if token in SKIP_VALUE_FLAGS:
            skip_next = True
            continue
        if token.startswith("-j") and token != "-j":
            continue
        if token.startswith("--jobs="):
            continue
        if token.startswith("-T") and token != "-T":
            continue
        if token.startswith("--timestamp="):
            continue
        if token.startswith("--rerun-triggers="):
            continue
        if token in STRIP_FLAGS:
            continue
        rendered.append(token)
    rendered.extend(["-j", str(jobs), "-p"])
    if keep_going:
        rendered.append("-k")
    rendered.extend(
        [
            "-T",
            str(restart_times),
            "--rerun-triggers",
            "mtime",
            "--rerun-incomplete",
        ]
    )
    if dry_run:
        rendered.append("-n")
    if warmup:
        rendered.append("--conda-create-envs-only")
    rendered_command = join_shell_command(rendered)
    try:
        return normalize_dyr_preflight_options(rendered_command)
    except DyrPreflightOptionsError as exc:
        raise TestsRunnerError(str(exc)) from exc


def render_catalog_dy_command(
    command: AnalysisCommand,
    *,
    jobs: Optional[int],
    dry_run: bool,
    warmup: bool = False,
) -> str:
    """Render a catalog command with runtime config plus runner-normalized flags."""
    command.require_source_release()
    dy_command = (
        getattr(command, "dryrun_dy_command", command.dy_command) if dry_run else command.dy_command
    )
    return render_dy_command(
        dy_command,
        jobs=command.jobs if jobs is None else jobs,
        dry_run=dry_run,
        keep_going=command.keep_going,
        restart_times=command.restart_times,
        warmup=warmup,
    )


def selected_dayoa_version(commands: Sequence[AnalysisCommand]) -> str:
    for command in commands:
        command.require_source_release()
    tags = sorted({command.git_tag for command in commands})
    if not tags:
        raise TestsRunnerError("At least one catalog command is required.")
    if len(tags) == 1:
        return tags[0]
    return "mixed-" + "-".join(tags)


def build_evidence_prefix(
    *,
    evidence_s3_uri: str,
    cluster: str,
    dayoa_version: str,
    stamp: str,
) -> str:
    root = normalize_export_s3_uri(evidence_s3_uri)
    return f"{root}{cluster}/command_catalog_results/{dayoa_version}-{stamp}/"


def export_destination_for_phase(
    *,
    evidence_prefix_s3_uri: str,
    executing_entity: str,
    analysis_id: str,
) -> str:
    destination = f"{evidence_prefix_s3_uri}{executing_entity}/{analysis_id}/"
    return validate_export_destination_s3_uri(
        destination,
        source_path=analysis_source_path(
            executing_entity=executing_entity,
            analysis_id=analysis_id,
            headnode=True,
        ),
    )


def default_output_dir(stamp: str) -> Path:
    return Path("docs") / "plans" / f"{stamp}_dyec_tests_command_catalog_logs"


def write_json(path: Path, payload: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def run_command_catalog(
    options: CommandCatalogOptions,
    *,
    launch_func: Optional[LaunchFunc] = None,
    status_func: Optional[StatusFunc] = None,
    mount_list_func: MountListFunc = list_run_mounts,
) -> CommandCatalogResult:
    """Run the command-catalog prep-test orchestration."""
    if options.parallel < 1:
        raise TestsRunnerError("--parallel must be at least 1.")
    if options.jobs is not None and options.jobs < 1:
        raise TestsRunnerError("--jobs must be at least 1.")
    if options.timeout_minutes < 1:
        raise TestsRunnerError("--timeout-minutes must be at least 1.")
    if options.poll_interval_seconds < 1:
        raise TestsRunnerError("--poll-interval-seconds must be at least 1.")

    cluster = validate_analysis_segment(options.cluster, field_name="cluster")
    executing_entity = validate_analysis_segment(
        options.executing_entity,
        field_name="executing_entity",
    )
    stamp = options.stamp or time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
    catalog = load_repository_catalog(options.catalog_config)
    selected = ordered_commands(parse_command_codes(options.command_codes, catalog))
    dayoa_version = selected_dayoa_version(selected)
    output_dir = options.output_dir or default_output_dir(stamp)
    output_dir.mkdir(parents=True, exist_ok=True)
    evidence_prefix = build_evidence_prefix(
        evidence_s3_uri=options.evidence_s3_uri,
        cluster=cluster,
        dayoa_version=dayoa_version,
        stamp=stamp,
    )

    write_json(
        output_dir / "command_registry.json",
        {
            "command_ids": list(command_ids(selected)),
            "dayoa_version": dayoa_version,
            "dry_run_only": options.dry_run_only,
            "evidence_prefix_s3_uri": evidence_prefix,
            "jobs": options.jobs,
            "parallel": options.parallel,
        },
    )

    run_mounts, _ = inspect_run_mounts(
        selected,
        catalog=catalog,
        cluster=cluster,
        profile=options.profile,
        region=options.region,
        mount_list_func=mount_list_func,
    )
    write_run_mounts(output_dir, run_mounts)

    all_phases: list[RenderedPhase] = []
    results: list[PhaseResult] = []
    effective_launch_func = launch_func or default_launch_func

    def run_ready_commands(commands_to_run: Sequence[AnalysisCommand]) -> None:
        if not commands_to_run:
            return
        manifests = prepare_command_inputs(commands_to_run, output_dir=output_dir)
        phases = render_phases(
            commands_to_run,
            manifests=manifests,
            evidence_prefix_s3_uri=evidence_prefix,
            executing_entity=executing_entity,
            profile=options.profile,
            region=options.region,
            cluster=cluster,
            jobs=options.jobs,
            dry_run_only=options.dry_run_only,
            output_dir=output_dir,
            stamp=stamp,
        )
        all_phases.extend(phases)
        write_phase_plan(output_dir / "phase_plan.json", all_phases)
        results.extend(
            execute_phases(
                phases,
                dry_run_only=options.dry_run_only,
                parallel=options.parallel,
                launch_func=effective_launch_func,
                status_func=status_func,
                timeout_minutes=options.timeout_minutes,
                poll_interval_seconds=options.poll_interval_seconds,
                output_dir=output_dir,
            )
        )

    initially_ready = [
        command
        for command in selected
        if not command.requires_run_mount
        or run_profile_source(command, catalog) in run_mounts
    ]
    run_ready_commands(initially_ready)

    rc = 0 if all(result.succeeded for result in results) else 1
    final = CommandCatalogResult(
        rc=rc,
        output_dir=output_dir,
        evidence_prefix_s3_uri=evidence_prefix,
        command_ids=command_ids(selected),
        dry_run_only=options.dry_run_only,
        phases=tuple(results),
    )
    write_json(output_dir / "summary.json", final.to_payload())
    return final


def default_launch_func(argv: list[str]) -> int:
    from daylily_ec.scripts.daylily_run_omics_analysis_headnode import main as launch_main

    return int(launch_main(argv))


def catalog_role_uris(catalog: RepositoryCatalog) -> dict[str, str]:
    reference_uri = ""
    control_data_uri = ""
    for location in catalog.test_data_locations:
        if location.mount_path in {"/fsx/data", "/fsx/references"}:
            reference_uri = role_root_uri(
                mount_path=location.mount_path,
                data_root=location.data_root,
                s3_uri=location.s3_uri,
            )
        elif location.mount_path == "/fsx/control_data":
            control_data_uri = role_root_uri(
                mount_path=location.mount_path,
                data_root=location.data_root,
                s3_uri=location.s3_uri,
            )
    missing = []
    if not reference_uri:
        missing.append("/fsx/data")
    if not control_data_uri:
        missing.append("/fsx/control_data")
    if missing:
        raise TestsRunnerError("Catalog is missing test data locations for: " + ", ".join(missing))
    return {
        "reference_s3_uri": reference_uri,
        "control_data_s3_uri": control_data_uri,
    }


def role_root_uri(*, mount_path: str, data_root: str, s3_uri: str) -> str:
    relative = str(data_root).removeprefix(mount_path).strip("/")
    parsed = urlparse(normalize_s3_uri(s3_uri))
    key = parsed.path.lstrip("/").rstrip("/")
    if relative and key.endswith(relative):
        key = key[: -len(relative)].rstrip("/")
    return f"s3://{parsed.netloc}/{key}/" if key else f"s3://{parsed.netloc}/"


def inspect_run_mounts(
    commands: Sequence[AnalysisCommand],
    *,
    catalog: RepositoryCatalog,
    cluster: str,
    profile: str,
    region: str,
    mount_list_func: MountListFunc,
) -> tuple[dict[str, RunMountRecord], dict[str, list[AnalysisCommand]]]:
    run_commands = [command for command in commands if command.requires_run_mount]
    if not run_commands:
        return {}, {}
    from dataclasses import replace
    from daylily_ec.sequencing_data import SEQUENCING_ROOT, sequencing_path
    existing = mount_list_func(
        cluster_name=cluster, fsx_file_system_id=None, region=region,
        profile=profile, purpose=MOUNT_PURPOSE_SEQUENCING,
    )
    if len(existing) != 1:
        raise TestsRunnerError("Expected exactly one startup sequencing-input DRA; create a new cluster or select explicit ad hoc tools.")
    binding = existing[0]
    if (binding.lifecycle != "AVAILABLE" or binding.headnode_path.rstrip("/") != SEQUENCING_ROOT
            or binding.auto_export_events or set(binding.auto_import_events) != {"NEW", "CHANGED"}):
        raise TestsRunnerError("Startup sequencing association is not ready or violates its import-only contract.")
    records_by_source = {}
    for command in run_commands:
        source = run_profile_source(command, catalog)
        run_path = sequencing_path(source, source_s3_uri=binding.source_s3_uri)
        records_by_source[source] = replace(
            binding, mount_id="", run_id=run_id_from_source(source),
            source_s3_uri=source, headnode_path=run_path,
            file_system_path=run_path.removeprefix("/fsx"),
            association_file_system_path=binding.file_system_path,
            association_headnode_path=binding.headnode_path,
            requested_source_s3_uri=binding.source_s3_uri,
        )
    return records_by_source, {}



def write_run_mounts(output_dir: Path, run_mounts: Mapping[str, RunMountRecord]) -> None:
    write_json(
        output_dir / "run_mounts.json",
        {source: record_to_payload(record) for source, record in sorted(run_mounts.items())},
    )


def run_profile_source(
    command: AnalysisCommand, catalog: Optional[RepositoryCatalog] = None
) -> str:
    resolved_catalog = catalog or load_repository_catalog()
    profile = resolved_catalog.test_data_profiles.get(command.test_data_profile)
    if profile is None:
        raise TestsRunnerError(
            f"Command {command.command_id} references unknown profile {command.test_data_profile}."
        )
    source = normalize_s3_uri(profile.source_s3_uri_template)
    if not source:
        raise TestsRunnerError(f"Command {command.command_id} has no run source S3 URI.")
    return source


def run_platform(command: AnalysisCommand) -> str:
    platform = command.input_requirements.required_run_context_values.get("PLATFORM")
    if platform:
        return platform
    if command.compatible_platforms:
        return command.compatible_platforms[0]
    raise TestsRunnerError(f"Command {command.command_id} has no run platform.")


def run_id_from_source(source_s3_uri: str) -> str:
    path = urlparse(normalize_s3_uri(source_s3_uri)).path.rstrip("/")
    value = path.rsplit("/", 1)[-1]
    return validate_analysis_segment(value, field_name="run_id")


def record_to_payload(record: RunMountRecord) -> dict[str, Any]:
    if hasattr(record, "model_dump"):
        return record.model_dump(mode="json")
    return dict(record.__dict__)


def prepare_command_inputs(
    commands: Sequence[AnalysisCommand], *, output_dir: Path,
) -> dict[str, dict[str, str]]:
    """Prepare one explicit JSON fixture per selected command without inference."""
    inputs: dict[str, dict[str, str]] = {}
    for command in commands:
        command_dir = output_dir / command.command_id
        command_dir.mkdir(parents=True, exist_ok=True)
        if command.input_contract == "analysis_inputs_json":
            path = write_inputs_json(command, command_dir)
            inputs[command.command_id] = {
                "inputs_json": str(path),
                "inputs_receipt_path": str(command_dir / "analysis_inputs_validation_receipt.json"),
            }
        elif command.input_contract == "none":
            inputs[command.command_id] = {}
        else:
            raise TestsRunnerError(
                f"Unsupported input contract for {command.command_id}: {command.input_contract}; "
                "select an analysis_inputs_json recipe."
            )
    return inputs


def write_inputs_json(command: AnalysisCommand, output_dir: Path) -> Path:
    """Copy the complete explicit JSON document and retain its native binding."""
    if command.input_contract != "analysis_inputs_json":
        raise TestsRunnerError(
            f"Command {command.command_id} does not use the analysis_inputs_json contract."
        )
    explicit_template = command.inputs_json_template
    if not explicit_template:
        raise TestsRunnerError(
            f"Command {command.command_id} requires an explicit inputs_json_template; "
            "DYEC does not synthesize input records, settings or identities."
        )
    try:
        source = resource_path(explicit_template)
        inputs = load_analysis_inputs(source)
    except (FileNotFoundError, ValueError) as exc:
        raise TestsRunnerError(
            f"Invalid JSON inputs template for {command.command_id}: {exc}"
        ) from exc
    destination = output_dir / "controller_analysis_units_inputs.json"
    if destination.exists():
        raise TestsRunnerError(f"Refusing to overwrite JSON inputs: {destination}")
    shutil.copy2(inputs.path, destination)
    write_json(
        output_dir / "analysis_inputs_validation_receipt.json",
        validation_receipt(replace(inputs, path=destination.resolve())),
    )
    return destination


def render_phases(
    commands: Sequence[AnalysisCommand],
    *,
    manifests: Mapping[str, Mapping[str, str]],
    evidence_prefix_s3_uri: str,
    executing_entity: str,
    profile: str,
    region: str,
    cluster: str,
    jobs: Optional[int],
    dry_run_only: bool,
    output_dir: Path,
    stamp: str,
) -> tuple[RenderedPhase, ...]:
    phases: list[RenderedPhase] = []
    if not dry_run_only:
        for command in commands:
            phases.append(
                render_phase(
                    command,
                    phase="warmup",
                    manifests=manifests[command.command_id],
                    evidence_prefix_s3_uri=evidence_prefix_s3_uri,
                    executing_entity=executing_entity,
                    profile=profile,
                    region=region,
                    cluster=cluster,
                    jobs=jobs,
                    output_dir=output_dir,
                    stamp=stamp,
                    warmup=True,
                    dry_run=False,
                )
            )
    for command in commands:
        phases.append(
            render_phase(
                command,
                phase="dryrun",
                manifests=manifests[command.command_id],
                evidence_prefix_s3_uri=evidence_prefix_s3_uri,
                executing_entity=executing_entity,
                profile=profile,
                region=region,
                cluster=cluster,
                jobs=jobs,
                output_dir=output_dir,
                stamp=stamp,
                warmup=False,
                dry_run=True,
            )
        )
    if not dry_run_only:
        for command in commands:
            phases.append(
                render_phase(
                    command,
                    phase="live",
                    manifests=manifests[command.command_id],
                    evidence_prefix_s3_uri=evidence_prefix_s3_uri,
                    executing_entity=executing_entity,
                    profile=profile,
                    region=region,
                    cluster=cluster,
                    jobs=jobs,
                    output_dir=output_dir,
                    stamp=stamp,
                    warmup=False,
                    dry_run=False,
                )
            )
    return tuple(phases)


def render_phase(
    command: AnalysisCommand,
    *,
    phase: str,
    manifests: Mapping[str, str],
    evidence_prefix_s3_uri: str,
    executing_entity: str,
    profile: str,
    region: str,
    cluster: str,
    jobs: Optional[int],
    output_dir: Path,
    stamp: str,
    warmup: bool,
    dry_run: bool,
) -> RenderedPhase:
    analysis_id = validate_analysis_segment(
        f"ccv_{phase}_{command.command_id}_{stamp}",
        field_name="analysis_id",
    )
    session_name = analysis_id
    export_destination = export_destination_for_phase(
        evidence_prefix_s3_uri=evidence_prefix_s3_uri,
        executing_entity=executing_entity,
        analysis_id=analysis_id,
    )
    dy_command = render_catalog_dy_command(
        command,
        jobs=jobs,
        dry_run=dry_run,
        warmup=warmup,
    )
    argv = [
        "workflow",
        "launch",
        "--repository",
        command.repository,
        "--analysis-id",
        analysis_id,
        "--executing-entity",
        executing_entity,
        "--git-tag",
        command.git_tag,
        "--genome",
        command.genome,
        "--dy-command",
        dy_command,
        "--profile",
        profile,
        "--region",
        region,
        "--cluster",
        cluster,
        "--cluster-budget-name",
        cluster,
        "--cost-center",
        f"{cluster}-ccenter",
        "--session-name",
        session_name,
        "--skip-cluster-budget-check",
    ]
    if command.no_containerized:
        argv.append("--no-containerized")
    if not getattr(command, "default_activation", True):
        argv.append("--no-default-activation")
    if dry_run:
        argv.append("--dry-run")
    if command.input_contract == "analysis_inputs_json":
        argv.extend(["--input-contract", "analysis_inputs_json"])
        argv.extend(["--inputs-json", manifests["inputs_json"]])
    elif command.input_contract == "none":
        argv.append("--no-input-staging")
        if "--no-default-activation" not in argv:
            argv.append("--no-default-activation")
        argv.append("--bootstrap-test-config")
    write_json(
        output_dir / command.command_id / f"{phase}_rendered.json",
        {
            "analysis_id": analysis_id,
            "command_type": command.type,
            "day_profile": getattr(command, "day_profile", "slurm"),
            "dy_command": dy_command,
            "workflow_argv": argv,
            "export_destination_s3_uri": export_destination,
        },
    )
    return RenderedPhase(
        command_id=command.command_id,
        command_type=command.type,
        phase=phase,
        analysis_id=analysis_id,
        session_name=session_name,
        dy_command=dy_command,
        workflow_argv=tuple(argv),
        export_destination_s3_uri=export_destination,
        inputs_json=manifests.get("inputs_json"),
        inputs_receipt_path=manifests.get("inputs_receipt_path"),
    )


def write_phase_plan(path: Path, phases: Sequence[RenderedPhase]) -> None:
    write_json(
        path,
        {
            "phases": [
                {
                    "command_id": phase.command_id,
                    "command_type": phase.command_type,
                    "phase": phase.phase,
                    "analysis_id": phase.analysis_id,
                    "dy_command": phase.dy_command,
                    "workflow_argv": list(phase.workflow_argv),
                    "export_destination_s3_uri": phase.export_destination_s3_uri,
                    "inputs_json": phase.inputs_json,
                    "inputs_receipt_path": phase.inputs_receipt_path,
                }
                for phase in phases
            ]
        },
    )


def execute_phases(
    phases: Sequence[RenderedPhase],
    *,
    dry_run_only: bool,
    parallel: int,
    launch_func: LaunchFunc,
    status_func: Optional[StatusFunc],
    timeout_minutes: int,
    poll_interval_seconds: int,
    output_dir: Path,
) -> list[PhaseResult]:
    results: list[PhaseResult] = []
    warmups = [phase for phase in phases if phase.phase == "warmup"]
    dryruns = [phase for phase in phases if phase.phase == "dryrun"]
    lives = [phase for phase in phases if phase.phase == "live"]
    for batch in chunked(warmups, parallel):
        results.extend(
            execute_batch(
                batch,
                launch_func=launch_func,
                status_func=status_func,
                timeout_minutes=timeout_minutes,
                poll_interval_seconds=poll_interval_seconds,
                output_dir=output_dir,
            )
        )
    for batch in chunked(dryruns, parallel):
        results.extend(
            execute_batch(
                batch,
                launch_func=launch_func,
                status_func=status_func,
                timeout_minutes=timeout_minutes,
                poll_interval_seconds=poll_interval_seconds,
                output_dir=output_dir,
            )
        )
    if not dry_run_only:
        dryrun_success = {
            result.phase.command_id
            for result in results
            if result.phase.phase == "dryrun" and result.succeeded
        }
        eligible_lives = [phase for phase in lives if phase.command_id in dryrun_success]
        skipped = [phase for phase in lives if phase.command_id not in dryrun_success]
        for phase in skipped:
            results.append(
                PhaseResult(
                    phase=phase,
                    launch_rc=1,
                    status_payload={
                        "controller_exit_code": 1,
                        "day_run_exit_code": None,
                        "snakemake_exit_code": None,
                        "reason": "dryrun did not succeed",
                    },
                )
            )
        for batch in chunked(eligible_lives, parallel):
            results.extend(
                execute_batch(
                    batch,
                    launch_func=launch_func,
                    status_func=status_func,
                    timeout_minutes=timeout_minutes,
                    poll_interval_seconds=poll_interval_seconds,
                    output_dir=output_dir,
                )
            )
    return results


def execute_batch(
    phases: Sequence[RenderedPhase],
    *,
    launch_func: LaunchFunc,
    status_func: Optional[StatusFunc],
    timeout_minutes: int,
    poll_interval_seconds: int,
    output_dir: Path,
) -> list[PhaseResult]:
    launched = [
        launch_phase(phase, launch_func=launch_func, output_dir=output_dir) for phase in phases
    ]
    if status_func is None:
        return launched
    waited: list[PhaseResult] = []
    for result in launched:
        if result.launch_rc != 0:
            waited.append(result)
            continue
        waited.append(
            wait_for_phase(
                result,
                status_func=status_func,
                timeout_minutes=timeout_minutes,
                poll_interval_seconds=poll_interval_seconds,
            )
        )
    return waited


def launch_phase(
    phase: RenderedPhase,
    *,
    launch_func: LaunchFunc,
    output_dir: Path,
) -> PhaseResult:
    stdout = io.StringIO()
    stderr = io.StringIO()
    with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
        rc = launch_func(list(phase.workflow_argv[2:]))
    launch_stdout = stdout.getvalue()
    launch_stderr = stderr.getvalue()
    metadata = parse_workflow_launch_metadata(launch_stdout)
    phase_dir = output_dir / phase.command_id
    phase_dir.mkdir(parents=True, exist_ok=True)
    (phase_dir / f"{phase.phase}_launch_stdout.txt").write_text(launch_stdout, encoding="utf-8")
    (phase_dir / f"{phase.phase}_launch_stderr.txt").write_text(launch_stderr, encoding="utf-8")
    return PhaseResult(
        phase=phase,
        launch_rc=rc,
        launch_stdout=launch_stdout,
        launch_stderr=launch_stderr,
        launch_metadata=metadata,
    )


def parse_workflow_launch_metadata(stdout: str) -> WorkflowLaunchMetadata:
    values: dict[str, str] = {}
    for line in stdout.splitlines():
        if line.startswith("__DAYLILY_SESSION__="):
            values["session_name"] = line.split("=", 1)[1].strip()
        elif line.startswith("__DAYLILY_RUN_DIR__="):
            values["run_dir"] = line.split("=", 1)[1].strip()
        elif line.startswith("__DAYLILY_REPO_PATH__="):
            values["repo_path"] = line.split("=", 1)[1].strip()
        elif line.startswith("__DAYLILY_DY_COMMAND__="):
            values["dy_command"] = line.split("=", 1)[1].strip()
        elif line.startswith("__DYEC_CONTROLLER_TARGET__="):
            try:
                target = json.loads(line.split("=", 1)[1].strip())
            except json.JSONDecodeError:
                continue
            attempt_id = target.get("status_attempt_id") if isinstance(target, dict) else None
            if isinstance(attempt_id, str):
                values["status_attempt_id"] = attempt_id
    return WorkflowLaunchMetadata(
        session_name=values.get("session_name", ""),
        run_dir=values.get("run_dir", ""),
        repo_path=values.get("repo_path", ""),
        dy_command=values.get("dy_command", ""),
        status_attempt_id=values.get("status_attempt_id", ""),
    )


def wait_for_phase(
    result: PhaseResult,
    *,
    status_func: StatusFunc,
    timeout_minutes: int,
    poll_interval_seconds: int,
) -> PhaseResult:
    deadline = time.time() + timeout_minutes * 60
    while time.time() <= deadline:
        try:
            payload = status_func(result.launch_metadata, result.phase)
        except TimeoutError as exc:
            payload = {"observation": {"available": False, "timed_out": True,
                       "error": str(exc), "observed_at_epoch": time.time()}}
        observation = payload.get("observation")
        if isinstance(observation, dict) and observation.get("timed_out"):
            result.observation_issues.append(dict(observation))
        elif isinstance(payload.get("controller_exit_code"), int):
            result.status_payload = payload
            return result
        time.sleep(poll_interval_seconds)
    result.status_payload = {
        "state": "UNKNOWN",
        "controller_exit_code": None,
        "day_run_exit_code": None,
        "snakemake_exit_code": None,
        "observation": {"available": False, "timed_out": True, "workflow_terminal": False},
        "reason": "monitoring deadline reached; workflow outcome remains unknown",
    }
    return result


def chunked(items: Sequence[RenderedPhase], size: int) -> Iterable[Sequence[RenderedPhase]]:
    for index in range(0, len(items), size):
        yield items[index : index + size]
