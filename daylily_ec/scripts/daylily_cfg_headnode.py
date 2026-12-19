"""Configure a Daylily headnode from the operator machine without a PEM."""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

from daylily_ec.aws.ssm import resolve_headnode_instance_id, wait_for_ssm_online
from daylily_ec.headnode_config_inputs import resolve_headnode_deploy_key_inputs
from daylily_ec.scripts.common import CommandError, need_cmd, resolve_cluster, resolve_region
from daylily_ec.workflow.create_cluster import (
    configure_headnode,
    resolve_configured_headnode_repo_spec,
)


def _load_repo_overrides(path: str | None) -> dict[str, str]:
    if not path:
        return {}
    override_path = Path(path)
    if not override_path.is_file():
        raise CommandError(f"Repository overrides file not found: {override_path}")
    overrides: dict[str, str] = {}
    for raw_line in override_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or ":" not in line:
            continue
        repo_key, git_ref = line.split(":", 1)
        overrides[repo_key.strip()] = git_ref.strip()
    return overrides


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Configure a ParallelCluster head node via SSM.",
    )
    parser.add_argument("--region", required=False, help="AWS region")
    parser.add_argument(
        "--profile",
        default=os.environ.get("AWS_PROFILE"),
        help="AWS CLI profile (default: $AWS_PROFILE)",
    )
    parser.add_argument("--cluster", help="Cluster name (prompted if omitted)")
    parser.add_argument(
        "--repo-overrides",
        help="File containing repo overrides (format: repo-key:git-ref per line)",
    )
    parser.add_argument(
        "--state-file",
        help=(
            "Exact local DYEC create-state JSON to use for deploy-key references "
            "(required unless both exact deploy-key options are supplied)"
        ),
    )
    parser.add_argument(
        "--dyec-deploy-key-secret-arn",
        default=None,
        help=(
            "Optional exact Secrets Manager ARN for the DYEC deploy key; provide together "
            "with --dayoa-deploy-key-secret-arn to override the state-backed default"
        ),
    )
    parser.add_argument(
        "--dayoa-deploy-key-secret-arn",
        default=None,
        help=(
            "Optional exact Secrets Manager ARN for the DayOA deploy key; provide together "
            "with --dyec-deploy-key-secret-arn to override the state-backed default"
        ),
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help=(
            "Delete the exact DAYOA and DAY-EC Conda prefixes, including partial metadata, clean local "
            "Conda caches, and rebuild the pinned toolchain under an exclusive maintenance lock"
        ),
    )
    return parser


def _explicit_deploy_key_value(value: str | None, *, option_name: str) -> str:
    """Normalize one direct key option without confusing omission and blanks."""
    if value is None:
        return ""
    cleaned = value.strip()
    if not cleaned:
        raise CommandError(f"{option_name} must be non-empty")
    return cleaned


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if not args.profile:
        raise CommandError("AWS profile is required. Set AWS_PROFILE or use --profile.")

    # Validate the authority source before probing local tools or looking up a
    # cluster.  Missing, partial, and blank credential inputs are local command
    # errors; no provider discovery may hide them.
    dyec_key_arn = _explicit_deploy_key_value(
        args.dyec_deploy_key_secret_arn,
        option_name="--dyec-deploy-key-secret-arn",
    )
    dayoa_key_arn = _explicit_deploy_key_value(
        args.dayoa_deploy_key_secret_arn,
        option_name="--dayoa-deploy-key-secret-arn",
    )
    if bool(dyec_key_arn) != bool(dayoa_key_arn):
        raise CommandError(
            "Provide both --dyec-deploy-key-secret-arn and "
            "--dayoa-deploy-key-secret-arn, or provide neither to use the cluster state."
        )
    if not dyec_key_arn and not args.state_file:
        raise CommandError(
            "Supply an exact --state-file or both exact deploy-key options; "
            "automatic state discovery is not allowed."
        )

    need_cmd("aws")
    need_cmd("pcluster")

    region = resolve_region(args.profile, args.region)
    cluster_name = resolve_cluster(args.profile, region, args.cluster)
    deploy_key_inputs = resolve_headnode_deploy_key_inputs(
        cluster_name=cluster_name,
        region=region,
        state_file=Path(args.state_file) if args.state_file else None,
        dyec_deploy_key_secret_arn=dyec_key_arn,
        dayoa_deploy_key_secret_arn=dayoa_key_arn,
    )
    overrides = _load_repo_overrides(args.repo_overrides)
    try:
        dyec_repo_spec = resolve_configured_headnode_repo_spec(
            deploy_key_auth=True
        )
    except RuntimeError as exc:
        raise CommandError(f"Unable to resolve the running DYEC release: {exc}") from exc
    target = resolve_headnode_instance_id(cluster_name, region, profile=args.profile)
    wait_for_ssm_online(target.instance_id, region, profile=args.profile, timeout=120)

    ok = configure_headnode(
        cluster_name=cluster_name,
        head_node_instance_id=target.instance_id,
        region=region,
        profile=args.profile,
        dyec_deploy_key_secret_arn=deploy_key_inputs.dyec_secret_arn,
        dyec_deploy_key_region=region,
        dyec_repo_url=dyec_repo_spec.url,
        dyec_repo_ref=dyec_repo_spec.ref,
        dayoa_deploy_key_secret_arn=deploy_key_inputs.dayoa_secret_arn,
        dayoa_deploy_key_region=region,
        repo_overrides=overrides or None,
        force=args.force,
    )
    if not ok:
        raise CommandError(f"Headnode configuration failed for cluster '{cluster_name}'.")
    if deploy_key_inputs.state_path is not None:
        print(
            "Using deploy-key references from state "
            f"{deploy_key_inputs.state_path} and config {deploy_key_inputs.config_path}."
        )
    print(f"Headnode configured via SSM for cluster '{cluster_name}'.")
    return 0


if __name__ == "__main__":  # pragma: no cover
    try:
        raise SystemExit(main())
    except CommandError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        raise SystemExit(1)
