# Operate an existing cluster

Use the profile, region, cluster name and saved state from the original
request. The examples use Bash. The short argument array carries the same
cluster identity through the selected operations.

```bash
cluster_args=(
  --profile "${AWS_PROFILE:?Select the owning profile}"
  --region "${REGION:?Select the cluster region}"
  --cluster "${CLUSTER:?Select the cluster}"
)
```

## Identify state or open a shell

Choose the command that answers the question. The state command reads the
stored creation attempt. Describe reports provider state. Connect opens a
managed interactive session.

```bash
dyec state show --state-file "${STATE_FILE:?Select the saved state}"
dyec --json cluster describe "${cluster_args[@]}"
dyec headnode connect "${cluster_args[@]}"
```

Use the account selected for the recorded platform. For a standard DayOA
headnode, work as `ubuntu` in a Bash login shell. Do not use a root session.
If a requested repair requires headnode reconfiguration, use
`dyec headnode configure` with the explicit cluster context and exact
`--state-file`. That operation changes the headnode. Preserve any
selected controller release and commit as a pair.

## Inspect controllers or jobs

These are one-time observations. The monitor accepts `--clusters` in the
plural and can select more than one cluster in a region.

```bash
dyec cluster monitor --profile "$AWS_PROFILE" --region "$REGION" \
  --clusters "$CLUSTER" --monitor-type controller --activity active
dyec headnode jobs "${cluster_args[@]}"
```

For the outcome of one controller use [workflow status](monitoring_and_troubleshooting.md).
A suspended controller still owns its underlying process. Suspending,
stopping a workflow and canceling scheduled jobs have different effects.
Each intervention requires the exact target and appropriate ownership.

## Keep one writer for each analysis

A managed launch owns its session, attempt and analysis lock. Leave that
ownership with the controller. For manual access, use the
[analysis-root coordination contract](analysis_root_agent_locking.md).
If a launch response is interrupted, use its session or existing continuation
identity to determine the outcome before dispatching any further work.

## Account for work

The cluster budget identifies infrastructure spend. A Slurm cost center
identifies submitted work and must be active for the requesting user or
group. Keep both with the launch. The cost center can have its own validity
period. A change to a spending limit is a distinct action from a launch.

Use CPU count, partition and the supported machine shape for job placement.
This scheduler does not admit memory reservation flags such as `--mem`,
`--mem-per-cpu` or `--mem-per-gpu`. Application memory settings remain part
of the workflow's own configuration.

## Preserve a result

Follow the cluster's [recorded storage mode](s3_bucket_lifecycle.md). Preserve
the exact native workflow outcome, storage receipt and any separate delivery
record. Historical and mirrored storage require different retirement steps.
