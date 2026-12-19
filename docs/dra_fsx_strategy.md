# How does S3 map to FSx for Lustre?

For a new cluster, AWS ParallelCluster 3.15.0 creates the filesystem and its
startup data repository associations (DRAs). Each association maps a path
inside the filesystem to an S3 prefix. The headnode and compute nodes mount
the filesystem at `/fsx`.

| Content | FSx association path | Path seen by the workflow | Data direction |
| --- | --- | --- | --- |
| Reference assets | `/references/` | `/fsx/references/` | From the configured reference source |
| Sequencing inputs | `/sequencing_run_data/` | `/fsx/sequencing_run_data/` | Read-only input, with import of new and changed objects |
| Analysis output | `/analysis_results/` | `/fsx/analysis_results/` | Writable results with the recorded sync mode |

Use the exact source and destination roots recorded at creation. A source
prefix and a results prefix represent distinct ownership and write policies.

## Which identifiers determine the path?

- A reference path follows the asset's key under the configured reference root.
- A sequencing path keeps the **entire key relative to its input prefix**.
  See the [sequencing input contract](sequencing_input_contract.md).
- A new analysis lives at `/fsx/analysis_results/<cluster-name>/<analysis-id>/`.
  The cluster name belongs in the mapped key once. The executing entity is
  separate metadata. The create state's `analysis_results_binding` identifies
  the filesystem, association, roots and policy.
- A workflow checkout, its controller input and durable outputs belong under
  the same analysis root. Retain the workflow's recorded subdirectory.

```mermaid
flowchart LR
  buckets["Reference and input prefixes"] -->|Import metadata| files[Visible paths]
  files -->|Read file| cache[Cached input contents]
  cache -->|Explicit input cache release| files
  files --> work[Workflow]
  work -->|Close output file| root[Analysis results]
  root -->|Asynchronous export| destination[Cluster results prefix]
  destination -->|When bidirectional| root
```

## What about existing filesystems?

Use each cluster's recorded layout. A deliberately attached, non-overlapping
run prefix can have a mount under `/fsx/run_dir_mounts/<mount-id>/`. A
historical analysis root can be keyed by its executing entity. Neither layout
changes the mapping of an active cluster when a newer CLI is installed.

For a missing mount, start from [its recorded association](monitoring_and_troubleshooting.md).
For output and retirement, follow [the S3 lifecycle](s3_bucket_lifecycle.md).
