"""Headnode bootstrap helpers for the Daylily control plane."""

from __future__ import annotations

import getpass
import os
import re
import shlex
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

import boto3

from daylily_ec.aws.budgets import (
    CLUSTER_THRESHOLDS,
    GLOBAL_BUDGET_NAME,
    GLOBAL_THRESHOLDS,
    budget_exists,
    create_budget,
    create_notifications,
    update_tags_file,
)

DEFAULT_CONTACT_EMAIL = ""
CFNCONFIG_PATH = Path("/etc/parallelcluster/cfnconfig")
CLUSTER_CONFIG_PATH = Path("/opt/parallelcluster/shared/cluster-config.yaml")
BUDGET_TAGS_PATH = Path(
    "/fsx/references/runtime_assets/budget_tags/pcluster-project-budget-tags.tsv"
)
SQUEUE_FORMAT = "%i  %P  %C  %t  %N  %c  %T  %m  %M  %D  %j"
EMAIL_REGEX = re.compile(r"^[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}$")


@dataclass
class BudgetSummary:
    name: str
    exists: bool
    total_budget: str = ""
    used_budget: str = ""
    percent_used: float | None = None


@dataclass
class HeadnodeState:
    region: str = ""
    project: str = ""
    cost_center: str = ""
    skip_project_check: bool = False
    sequencing_data_s3_uri: str = ""
    reference_s3_uri: str = ""
    day_contact_email: str = DEFAULT_CONTACT_EMAIL
    aws_profile: str = ""
    aws_account_id: str = ""
    cluster_name_hint: str = ""
    region_az_hint: str = ""
    valid_projects: list[str] = field(default_factory=list)
    budget_summary: BudgetSummary | None = None
    warnings: list[str] = field(default_factory=list)


def _warn(message: str) -> None:
    print(message, file=sys.stderr)


def _read_text(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _parse_shell_assignment(text: str, key: str) -> str:
    pattern = re.compile(rf"^{re.escape(key)}\s*=\s*(.+?)\s*$", re.MULTILINE)
    match = pattern.search(text)
    if not match:
        return ""
    value = match.group(1).strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in {"'", '"'}:
        value = value[1:-1]
    return value


def _extract_cluster_config_value(tag_name: str, text: str) -> str:
    lines = text.splitlines()
    for idx, line in enumerate(lines):
        if re.search(rf"\bKey:\s*{re.escape(tag_name)}\b", line):
            for follow in lines[idx + 1 : idx + 4]:
                match = re.search(r"\bValue:\s*['\"]?([^'\"]+)['\"]?\s*$", follow)
                if match:
                    return match.group(1).strip()
    return ""


def _extract_reference_s3_uri(text: str) -> str:
    match = re.search(r"Script:\s*s3://([^/\s]+)", text)
    return match.group(1).strip() if match else ""


def _read_region(cfnconfig_path: Path = CFNCONFIG_PATH) -> str:
    if not cfnconfig_path.is_file():
        return ""
    return _parse_shell_assignment(_read_text(cfnconfig_path), "cfn_region")


def _read_cluster_project(cluster_config_path: Path = CLUSTER_CONFIG_PATH) -> str:
    if not cluster_config_path.is_file():
        return ""
    return _extract_cluster_config_value(
        "aws-parallelcluster-project",
        _read_text(cluster_config_path),
    )


def _read_reference_s3_uri(cluster_config_path: Path = CLUSTER_CONFIG_PATH) -> str:
    if not cluster_config_path.is_file():
        return ""
    return _extract_reference_s3_uri(_read_text(cluster_config_path))


def _read_budget_tags(tags_path: Path = BUDGET_TAGS_PATH) -> dict[str, list[str]]:
    if not tags_path.is_file():
        return {}
    tags: dict[str, list[str]] = {}
    for raw_line in _read_text(tags_path).splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "\t" not in line:
            continue
        project, users = line.split("\t", 1)
        tags[project.strip()] = [item.strip() for item in users.split(",") if item.strip()]
    return tags


def _derive_region_az_and_cluster_name(project: str) -> tuple[str, str]:
    match = re.match(r"^da-([^-]+-[^-]+-[^-]+)-(.*)$", project)
    if not match:
        return "", ""
    return match.group(1), match.group(2)


def _build_budget_summary(budget: dict[str, Any]) -> BudgetSummary:
    total_budget = str(((budget.get("BudgetLimit") or {}).get("Amount") or ""))
    used_budget = str(
        (((budget.get("CalculatedSpend") or {}).get("ActualSpend") or {}).get("Amount") or "")
    )
    percent_used = None
    try:
        if total_budget and used_budget:
            percent_used = (float(used_budget) / float(total_budget)) * 100.0
    except (TypeError, ValueError, ZeroDivisionError):
        percent_used = None
    return BudgetSummary(
        name=str(budget.get("BudgetName") or ""),
        exists=True,
        total_budget=total_budget,
        used_budget=used_budget,
        percent_used=percent_used,
    )


def _resolve_project(
    project: Optional[str],
    *,
    skip_project_check: bool,
    valid_projects: dict[str, list[str]],
    user_name: str,
    warnings: list[str],
    cluster_project: str,
) -> str:
    resolved = project or cluster_project
    if not resolved:
        warnings.append("Unable to detect a cluster budget from the headnode cluster config.")
        return ""
    if skip_project_check or not valid_projects:
        return resolved
    if user_name in valid_projects.get(resolved, []):
        return resolved

    allowed = sorted(
        project_name for project_name, users in valid_projects.items() if user_name in users
    )
    warnings.append(
        f"Cluster budget '{resolved}' is not valid for user '{user_name}'. "
        "The detected cluster budget is retained for inspection only."
    )
    if allowed:
        warnings.append(f"Valid cluster budgets for '{user_name}': {', '.join(allowed)}")
    return resolved


def _build_session(region: str, profile: str):
    if profile:
        return boto3.Session(profile_name=profile, region_name=region)
    return boto3.Session(region_name=region)


def collect_headnode_state(
    *,
    project: Optional[str] = None,
    profile: Optional[str] = None,
    skip_project_check: bool = False,
    cfnconfig_path: Path = CFNCONFIG_PATH,
    cluster_config_path: Path = CLUSTER_CONFIG_PATH,
    budget_tags_path: Path = BUDGET_TAGS_PATH,
) -> HeadnodeState:
    warnings: list[str] = []
    region = _read_region(cfnconfig_path)
    if not region:
        warnings.append(f"AWS ParallelCluster region not found at {cfnconfig_path}.")

    cluster_project = _read_cluster_project(cluster_config_path)
    if not cluster_project:
        warnings.append(f"Cluster-budget tag not found at {cluster_config_path}.")

    reference_s3_uri = _read_reference_s3_uri(cluster_config_path)
    if not reference_s3_uri:
        warnings.append(f"Reference bucket not found at {cluster_config_path}.")

    valid_projects = _read_budget_tags(budget_tags_path)
    if not skip_project_check and not valid_projects:
        warnings.append(f"Budget tags file not found at {budget_tags_path}.")

    user_name = getpass.getuser()
    resolved_project = _resolve_project(
        project,
        skip_project_check=skip_project_check,
        valid_projects=valid_projects,
        user_name=user_name,
        warnings=warnings,
        cluster_project=cluster_project,
    )

    resolved_profile = profile or os.environ.get("AWS_PROFILE", "")
    sequencing_uri = ""
    if cluster_config_path.is_file():
        import yaml
        configuration = yaml.safe_load(_read_text(cluster_config_path)) or {}
        sources = [a.get("DataRepositoryPath", "") for storage in configuration.get("SharedStorage", [])
                   for a in (storage.get("FsxLustreSettings") or {}).get("DataRepositoryAssociations", [])
                   if a.get("FileSystemPath") == "/sequencing_run_data/"]
        if sources:
            if len(sources) != 1:
                raise ValueError("Multiple sequencing startup bindings in cluster configuration")
            from daylily_ec.sequencing_data import normalize_sequencing_uri
            sequencing_uri = normalize_sequencing_uri(sources[0])
    state = HeadnodeState(
        sequencing_data_s3_uri=sequencing_uri,
        region=region,
        project=resolved_project,
        skip_project_check=skip_project_check,
        reference_s3_uri=reference_s3_uri,
        day_contact_email=os.environ.get("DAY_CONTACT_EMAIL", DEFAULT_CONTACT_EMAIL),
        aws_profile=resolved_profile,
        cluster_name_hint=_derive_region_az_and_cluster_name(resolved_project)[1],
        region_az_hint=_derive_region_az_and_cluster_name(resolved_project)[0],
        valid_projects=sorted(
            project_name for project_name, users in valid_projects.items() if user_name in users
        ),
        warnings=warnings,
    )

    if skip_project_check or not region:
        return state

    try:
        session = _build_session(region, resolved_profile)
        sts = session.client("sts")
        identity = sts.get_caller_identity()
        state.aws_account_id = str(identity.get("Account") or "")
        budgets_client = session.client("budgets", region_name=region)
        budgets_response = budgets_client.describe_budgets(AccountId=state.aws_account_id)
        for budget in budgets_response.get("Budgets", []):
            if budget.get("BudgetName") == state.project:
                state.budget_summary = _build_budget_summary(budget)
                break
        if state.budget_summary is None:
            state.budget_summary = BudgetSummary(name=state.project, exists=False)
    except Exception as exc:  # pragma: no cover - boto3 failures vary by environment
        state.warnings.append(f"Unable to inspect AWS budgets: {exc}")

    return state


def build_shell_code(state: HeadnodeState) -> str:
    from daylily_ec.cost_context import resolve_cost_context

    repo_root = os.environ.get("DAYLILY_EC_REPO_ROOT", "")
    lines = []
    if repo_root:
        lines.append(f"export DAYLILY_EC_REPO_ROOT={shlex.quote(repo_root)}")

    cost_context = resolve_cost_context(
        cluster=state.project,
        cluster_budget_name=state.project,
        cost_center=state.cost_center or None,
    )
    lines.extend(
        [
            f'export DAY_CONTACT_EMAIL="${{DAY_CONTACT_EMAIL:-{DEFAULT_CONTACT_EMAIL}}}"',
            f"export DYEC_CLUSTER_BUDGET_NAME={shlex.quote(cost_context.cluster_budget)}",
            f"export DYEC_COST_CENTER_NAME={shlex.quote(cost_context.cost_center)}",
            f"export DYEC_COST_CONTEXT_SHA256={shlex.quote(cost_context.context_sha256)}",
            "unset PROJECT DAY_PROJECT DAYLILY_COST_CENTER TOTAL_BUDGET USED_BUDGET PERCENT_USED",
            f"export DAY_AWS_REGION={shlex.quote(state.region)}",
            'export APPTAINER_HOME="${APPTAINER_HOME:-/fsx/tmp/apptainer_home/${USER:-$(id -un)}}"',
            'export DAYLILY_APPTAINER_CACHE="${DAYLILY_APPTAINER_CACHE:-/fsx/resources/environments/apptainer}"',
            'export DAYLILY_CONTAINER_CACHE="${DAYLILY_CONTAINER_CACHE:-/fsx/resources/environments/containers/${USER:-$(id -un)}/$(hostname)}"',
            'export APPTAINER_CACHEDIR="${APPTAINER_CACHEDIR:-$DAYLILY_APPTAINER_CACHE}"',
            'export SINGULARITY_CACHEDIR="${SINGULARITY_CACHEDIR:-$APPTAINER_CACHEDIR}"',
            'export DAY_BIOME="AWSPC"',
            'export DAY_ROOT="${PWD}"',
            'export ORIG_PATH="${ORIG_PATH:-${PATH:-}}"',
            'export ORIG_PS1="${ORIG_PS1:-${PS1:-}}"',
            f"sequencing_data_s3_uri={shlex.quote(state.sequencing_data_s3_uri)}",
            f"reference_s3_uri={shlex.quote(state.reference_s3_uri)}",
            'if [ -n "${DAYLILY_EC_REPO_ROOT:-}" ]; then',
            '    alias dy-b="${DAYLILY_EC_REPO_ROOT}/bin/init_dayec"',
            '    alias day-build-env="${DAYLILY_EC_REPO_ROOT}/bin/init_dayec"',
            "else",
            "    alias dy-b='bin/init_dayec'",
            "    alias day-build-env='bin/init_dayec'",
            "fi",
            "sqq() {",
            f"    local sq_cmd=\"squeue -o '{SQUEUE_FORMAT}'\"",
            '    if [ "$#" -eq 0 ]; then',
            '        eval "$sq_cmd"',
            "    else",
            '        eval "$sq_cmd -j \\"$(echo "$@" | tr \' \' \',\')\\""',
            "    fi",
            "}",
            "alias sq=sqq",
        ]
    )
    return "\n".join(lines) + "\n"


def _shell_emit_fatal_errors(state: HeadnodeState) -> list[str]:
    errors: list[str] = []
    if not state.region:
        errors.append("Headnode region is required before shell context can be emitted.")
    if not state.project:
        errors.append("Headnode cluster budget is required before shell context can be emitted.")
    if not state.reference_s3_uri:
        errors.append("Reference S3 URI is required before shell context can be emitted.")
    if not state.skip_project_check and not state.valid_projects:
        errors.append(
            "Budget-tag cluster-budget membership is required before shell context can be emitted."
        )
    return errors


def _prompt(prompt: str, default: str = "") -> str:
    import typer

    return typer.prompt(prompt, default=default, show_default=bool(default)).strip()


def _confirm(prompt: str, default: bool = False) -> bool:
    import typer

    return bool(typer.confirm(prompt, default=default))


def _prompt_email(default: str) -> str:
    while True:
        email = _prompt("Enter an email for budget alerts", default)
        if EMAIL_REGEX.match(email):
            return email
        print("Invalid email format. Please use string@string.string format.")


def _prompt_bucket_name(reference_s3_uri: str) -> str:
    bucket_url = _prompt(
        "Enter S3 bucket URL", f"s3://{reference_s3_uri}" if reference_s3_uri else ""
    )
    if bucket_url.startswith("s3://"):
        bucket_url = bucket_url[5:]
    return bucket_url.strip().strip("/")


def _create_missing_budgets(
    state: HeadnodeState,
    *,
    project_name: str,
    region_az: str,
    cluster_name: str,
    bucket_name: str,
) -> BudgetSummary:
    session = _build_session(state.region, state.aws_profile)
    sts = session.client("sts")
    identity = sts.get_caller_identity()
    account_id = str(identity.get("Account") or "")
    budgets_client = session.client("budgets", region_name=state.region)
    s3_client = session.client("s3", region_name=state.region)

    budget_email = _prompt_email(state.day_contact_email)
    global_allowed = _prompt("Enter csv of allowed user names for global budget", "")
    global_amount = _prompt("Enter global budget amount", "200")

    if not budget_exists(budgets_client, account_id, GLOBAL_BUDGET_NAME):
        create_budget(
            budgets_client,
            account_id,
            GLOBAL_BUDGET_NAME,
            global_amount,
            cluster_name,
        )
        create_notifications(
            budgets_client,
            account_id,
            GLOBAL_BUDGET_NAME,
            GLOBAL_THRESHOLDS,
            budget_email,
        )
        update_tags_file(
            s3_client,
            bucket_name,
            GLOBAL_BUDGET_NAME,
            global_allowed.replace(" ", ""),
            state.region,
        )

    allowed_users = _prompt(
        "Enter csv string of allowed user names for cluster budget",
        "",
    )
    budget_amount = _prompt("Enter cluster budget amount", "200")
    create_budget(
        budgets_client,
        account_id,
        cluster_name,
        budget_amount,
        cluster_name,
    )
    create_notifications(
        budgets_client,
        account_id,
        cluster_name,
        CLUSTER_THRESHOLDS,
        budget_email,
    )
    update_tags_file(
        s3_client,
        bucket_name,
        cluster_name,
        allowed_users.replace(" ", ""),
        state.region,
    )

    refreshed = budgets_client.describe_budgets(AccountId=account_id)
    for budget in refreshed.get("Budgets", []):
        if budget.get("BudgetName") == cluster_name:
            return _build_budget_summary(budget)
    return BudgetSummary(name=cluster_name, exists=True)


def _print_state(state: HeadnodeState) -> None:
    if state.project:
        print(f"Cluster budget: {state.project}")
        print(f"Cost center: {state.cost_center or f'{state.project}-ccenter'}")
    if state.region:
        print(f"Region: {state.region}")
    if state.aws_profile:
        print(f"AWS Profile: {state.aws_profile}")
    if state.reference_s3_uri:
        print(f"Reference bucket: {state.reference_s3_uri}")
    if state.sequencing_data_s3_uri:
        print(f"Sequencing inputs: {state.sequencing_data_s3_uri} -> /fsx/sequencing_run_data/ (read-only)")
    if state.valid_projects and not state.skip_project_check:
        print(
            f"Valid cluster budgets for {getpass.getuser()}: "
            f"{', '.join(state.valid_projects)}"
        )
    if state.budget_summary:
        if state.budget_summary.exists:
            print(
                f"Budget {state.budget_summary.name}: "
                f"total={state.budget_summary.total_budget} "
                f"used={state.budget_summary.used_budget}"
            )
            if state.budget_summary.percent_used is not None:
                print(f"Percent used: {state.budget_summary.percent_used:.2f}%")
        else:
            print(f"Budget {state.budget_summary.name} was not found.")


def run_headnode_init(
    *,
    cluster_budget_name: Optional[str] = None,
    project: Optional[str] = None,
    cost_center: Optional[str] = None,
    profile: Optional[str] = None,
    skip_cluster_budget_check: bool = False,
    non_interactive: bool = False,
    emit_shell: bool = False,
    cfnconfig_path: Path = CFNCONFIG_PATH,
    cluster_config_path: Path = CLUSTER_CONFIG_PATH,
    budget_tags_path: Path = BUDGET_TAGS_PATH,
) -> int:
    if cluster_budget_name and project and cluster_budget_name != project:
        _warn(
            "Error: --cluster-budget-name and deprecated --project disagree; "
            "provide one exact cluster budget identity."
        )
        return 2
    if project:
        _warn("Warning: --project is deprecated; use --cluster-budget-name.")
    state = collect_headnode_state(
        project=cluster_budget_name or project,
        profile=profile,
        skip_project_check=skip_cluster_budget_check,
        cfnconfig_path=cfnconfig_path,
        cluster_config_path=cluster_config_path,
        budget_tags_path=budget_tags_path,
    )
    if state.project:
        from daylily_ec.aws.cost_centers import CostCenterError
        from daylily_ec.cost_context import resolve_cost_context

        try:
            context = resolve_cost_context(
                cluster=state.project,
                cluster_budget_name=state.project,
                cost_center=cost_center,
            )
        except (CostCenterError, ValueError) as exc:
            _warn(f"Error: {exc}")
            return 2
        state.cost_center = context.cost_center

    if emit_shell and non_interactive:
        for warning in state.warnings:
            _warn(f"Warning: {warning}")
        fatal_errors = _shell_emit_fatal_errors(state)
        if fatal_errors:
            for error in fatal_errors:
                _warn(f"Error: {error}")
            return 1
        sys.stdout.write(build_shell_code(state))
        return 0

    _print_state(state)
    for warning in state.warnings:
        _warn(f"Warning: {warning}")

    if (
        not non_interactive
        and not skip_cluster_budget_check
        and state.project
        and state.budget_summary is not None
        and not state.budget_summary.exists
    ):
        if _confirm(f"Create missing budget '{state.project}' now?", default=False):
            region_az = state.region_az_hint or _prompt("Enter the region+AZ for the budget", "")
            cluster_name = state.cluster_name_hint or _prompt(
                "Enter the cluster name for budget tagging",
                "",
            )
            bucket_name = _prompt_bucket_name(state.reference_s3_uri)
            if region_az and cluster_name and bucket_name:
                try:
                    state.budget_summary = _create_missing_budgets(
                        state,
                        project_name=state.project,
                        region_az=region_az,
                        cluster_name=cluster_name,
                        bucket_name=bucket_name,
                    )
                    print(f"Created budget '{state.project}'.")
                except Exception as exc:
                    _warn(f"Warning: failed to create budget '{state.project}': {exc}")
            else:
                _warn(
                    "Warning: missing region+AZ, cluster name, or bucket name; skipping budget creation."
                )

    if emit_shell:
        fatal_errors = _shell_emit_fatal_errors(state)
        if fatal_errors:
            for error in fatal_errors:
                _warn(f"Error: {error}")
            return 1
        sys.stdout.write(build_shell_code(state))
        return 0

    print('To apply shell context, run: eval "$(dyec headnode init --emit-shell)"')
    return 0


__all__ = [
    "BUDGET_TAGS_PATH",
    "CFNCONFIG_PATH",
    "CLUSTER_CONFIG_PATH",
    "DEFAULT_CONTACT_EMAIL",
    "HeadnodeState",
    "BudgetSummary",
    "build_shell_code",
    "collect_headnode_state",
    "run_headnode_init",
]
