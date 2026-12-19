# Inspect the checkout and prepare a cluster

Use [DYEC 26.0.0 with DayOA 24.0.0](../CONTRIBUTING.md#prepare-a-paired-release).
Preflight reads your AWS configuration and account. The final section
creates billable resources. For an existing cluster, use its saved state
and go to [operations](operations.md).

## 1. Inspect the local source

Activate the [checkout environment](DAY_EC_ENVIRONMENT.md). The version
command reports the installed build.

```bash
cd "${DYEC_CHECKOUT:?Set DYEC_CHECKOUT to the checkout root}"
source "$DYEC_CHECKOUT/activate"
dyec --help
dyec --json version
```

Read the [catalog source](../config/daylily_pipeline_command_catalog.yaml)
for the three development commands. Each requires a site configuration.

## 2. Choose a command

Set `DYEC_VERSION` to the exact release you intend to use. Pick a command ID
from the catalog for that build.

```bash
dyec --json catalog list --dyec-version "${DYEC_VERSION:?Select a release}"
```

With the selected ID, inspect its input, platform, source and runtime
requirements before choosing a cluster.

```bash
dyec --json catalog show "${COMMAND_ID:?Select a listed command}" \
  --dyec-version "$DYEC_VERSION"
```

A release can contain commands with different assessment histories. Use the
selected row's actual requirements. An unreleased checkout carries no public
qualification simply because it contains a catalog.

## 3. Select the infrastructure

Complete [AWS setup](aws_setup.md). Set the following shell variables to
your approved values. These examples use Bash arrays so preflight and
creation share the same site inputs.

| Variable | Value |
| --- | --- |
| `AWS_PROFILE` | Named profile for the intended account |
| `REGION_AZ` | Availability zone for the chosen subnets |
| `REGION` | AWS region for subsequent cluster operations |
| `CLUSTER_CONFIG` | Absolute path to your populated cluster YAML |
| `SEQUENCING_URI` | Full regional S3 prefix for read-only inputs |
| `CLUSTER_TYPE` | Template family supported by the requested workload |

```bash
site_args=(
  --profile "${AWS_PROFILE:?Select an AWS profile}"
  --region-az "${REGION_AZ:?Select an availability zone}"
  --config "${CLUSTER_CONFIG:?Supply a site configuration}"
  --sequencing-data-s3-uri "${SEQUENCING_URI:?Supply an input prefix}"
)
dyec preflight "${site_args[@]}"
```

If preflight fails, correct the reported site input, permission or capacity
issue. Keep the same target when resolving that failure.

## 4. Create a cluster when authorized

This example leaves the recurring heartbeat and FSx node observations off.
The command normally enables a heartbeat and observes node health. Choose
those policies deliberately. The example assumes the requested Slurm
accounting service already exists in the region.

```bash
dyec create "${site_args[@]}" \
  --cluster-type "${CLUSTER_TYPE:?Select a compatible template}" \
  --heartbeat off --fsx-node-health-mode disabled
```

The definitive result comes from `dyec create` after its post-create steps,
including the requested accounting setup. A provider stack can be complete
while DYEC is still provisioning. On failure, keep the recorded state and
recovery result. A base cluster can remain billable.

On success, retain the cluster name, region, saved state file and storage
bindings. Use them to [access the headnode](operations.md) or
[prepare a catalog run](pipeline_manager_launches.md).
