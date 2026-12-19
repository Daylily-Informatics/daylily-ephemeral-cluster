# Daylily Ephemeral Cluster

Daylily Ephemeral Cluster (DYEC) provisions short-lived AWS ParallelCluster
clusters, prepares FSx for Lustre, starts pinned workflows on Slurm and records
what happened to each run. Operators and automated clients use the same
`dyec` command line. The workflow repository owns its scientific code.

DYEC 26.0.0 pairs with [DayOA 24.0.0](https://github.com/Daylily-Informatics/daylily-omics-analysis/tree/24.0.0).
The schema 8 [catalog](config/daylily_pipeline_command_catalog.yaml) lists
`illumina_run_qc`, `ont_run_qc` and `ultima_run_qc`. All three are development
commands with validation pending. The pins establish the source versions.
Operators supply site settings and credentials.

Use the [quick start](docs/quickest_start.md) to inspect this checkout
locally. The cloud examples describe operation after
[release configuration](CONTRIBUTING.md#prepare-a-paired-release)
and [site setup](docs/aws_setup.md). They make no claim of a completed run.

## Where do inputs and results go?

```mermaid
flowchart LR
  ref[Reference data in S3] --> references["/fsx/references"]
  source[Configured S3 input prefix] --> data["/fsx/sequencing_run_data<br/>read only"]
  cli["Operator or service<br/>dyec CLI"] --> cluster[ParallelCluster and Slurm]
  cluster --> run["Controller and checkout<br/>one analysis root"]
  references --> run
  data --> run
  run --> results["/fsx/analysis_results<br/>cluster and analysis ID"]
  results -->|Automatic export| bucket[Cluster results prefix in S3]
  bucket -->|Bidirectional mode only| results
```

New clusters expose input filenames before all file contents have been read.
On the results side, file changes propagate asynchronously. **Deleting a
mirrored file can delete its S3 object.** See the
[storage contract](docs/dra_fsx_strategy.md) before moving or removing files.

## Pick the guide for your task

| Task | Guide |
| --- | --- |
| Understand what DYEC owns | [Architecture and outcomes](docs/overview.md) |
| Install from a checkout or Python environment | [Environment](docs/DAY_EC_ENVIRONMENT.md) · [Pip installation](docs/pip_install.md) |
| Supply your site configuration | [AWS setup](docs/aws_setup.md) |
| Find a command and interpret its result | [CLI reference](docs/cli_reference.md) |
| Prepare a pinned workflow and continue a dry run | [Pipeline launches](docs/pipeline_manager_launches.md) |
| Observe an existing cluster or recover a controller | [Operations](docs/operations.md) · [Troubleshooting](docs/monitoring_and_troubleshooting.md) |
| Preserve results and retire a cluster | [S3 lifecycle](docs/s3_bucket_lifecycle.md) |
| Contribute code or documentation | [Contributing](CONTRIBUTING.md) · [Source map](docs/portable-components.md) |

Based on Daylily Informatics' Daylily Ephemeral Cluster.
See the [GNU GPL, version 3](LICENSE).
