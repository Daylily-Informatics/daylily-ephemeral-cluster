# Which copy of the results is durable?

Start with the creation record for the selected cluster. The
`analysis_results_binding` identifies the filesystem, results prefix,
association and event direction. An older cluster with no automatic export
uses a separate explicit export path.

## Mirrored clusters

Use a fresh results prefix for the cluster. The initial admission rule accepts
an empty prefix or a single root `.hold` object. Deliberate reattachment uses
the explicit `--allow-nonempty-analysis-results-prefix` option for that
request. Preserve the same association on recovery.

| Mode at create time | From FSx to S3 | From S3 to FSx |
| --- | --- | --- |
| `bidirectional` | Changes propagate after file close | New, changed and deleted objects propagate to the mounted namespace |
| `export-only` | Changes propagate after file close | S3-originated updates do not import automatically |

**An unlink in the results tree can delete the corresponding S3 object.**
Coordinate writes to a file from one side at a time. Preserve any required
link targets separately when a result contains a symbolic link to an input.
The link alone does not deliver the target.

Do not run an explicit FSx export task or detach the startup association on
an automatically exporting filesystem. The controller success record reports
workflow completion. The asynchronous storage service and any downstream
delivery operation have their own outcomes.

## Keep the cluster and evict exported contents

Use `dyec workflow release-cache` for eligible mirrored **results** only.
The following request uses an exact terminal live attempt and analysis root.

```bash
dyec --json workflow release-cache \
  --profile "$AWS_PROFILE" --region "$REGION" --cluster "$CLUSTER" \
  --analysis-root "$ANALYSIS_ROOT" --attempt-id "$ATTEMPT_ID"
```

Retain the returned task identity. Repeating the same request reconciles its
task. A release leaves names and S3 objects intact. Recently changed files
can remain cached while export is pending. The separate
[input cache command](sequencing_input_contract.md) operates on source data.

## Preserve results on an older filesystem

Where the recorded filesystem lacks automatic export, use
`dyec exports preflight` and `dyec export` with the exact completed analysis
root, destination URI and authorized target. Use the final result of the
export task and its recorded mapping. A task ID alone only records the
submission. Reference and input mounts are never output sources.

## Retire a cluster

Preview the scope using the exact saved state and cluster name.

```bash
dyec --json delete --dry-run --profile "$AWS_PROFILE" --region "$REGION" \
  --cluster-name "$CLUSTER" --state-file "$STATE_FILE"
```

Live deletion is destructive and requires separate authority for the named
resources. Keep the required work, ownership and preservation decisions
with that request. For a mirror, the normal retirement path closes admission
to new writers, accounts for running work and waits for the native export
queue to drain. Its `DRAINED` receipt applies to that association. Retain
any interruption or failure against the same resource. A cache release is
independent of retirement. The final deletion result records resource
disposition, separate from the drain and any downstream receipt.
