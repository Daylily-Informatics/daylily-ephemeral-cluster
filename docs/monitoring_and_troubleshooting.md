# What happened to my controller?

Start from the exact cluster and session returned at launch. A command that
successfully reads status can report a failed workflow. Interpret the
reported attempt and each available exit code.

## Read a session

Set `SESSION` to the recorded controller session. Select a log stream for
the symptom being investigated.

```bash
dyec --json workflow status \
  --profile "$AWS_PROFILE" --region "$REGION" --cluster "$CLUSTER" \
  --session "${SESSION:?Select the recorded session}"
```

```bash
dyec workflow logs \
  --profile "$AWS_PROFILE" --region "$REGION" --cluster "$CLUSTER" \
  --session "$SESSION" --stream controller --lines 100
```

The `tmux` stream shows the terminal, `controller` shows the launcher and
`snakemake` targets the attributed engine log. For an engine problem, use
`--stream snakemake --match "Error in rule"` to locate a literal match.
Use the exact recorded checkout and controller PID for a supported manual
session. Do not pick a session by directory modification time.

## Choose the next action

| Observation | Interpretation and action |
| --- | --- |
| Provider shows a stack but create is running | Report provisioning until DYEC finishes the requested stages. |
| Accounting setup failed | Keep the create failure and its recovery state. The base cluster can still exist. |
| Source path is absent | Use the recorded source prefix, relative key and association. Determine whether the original import is pending or failed. |
| Controller request timed out | Preserve its ID and reconcile the same launch. An unknown status leaves the outcome open. |
| Empty queue | Read the terminal controller record. A controller may be staging, finishing, waiting or failed. |
| Failed workflow | Identify the first attributable error and its rule or job. Preserve successful work and the original attempt. |
| Terminal dry result with no eligible proof | Inspect the dry outcome. Do not submit a second controller to force continuation. |
| File change still pending in S3 | Use the existing [storage mode](s3_bucket_lifecycle.md). Automatic export is asynchronous. |
| Unknown writer or lock owner | Follow [analysis-root coordination](analysis_root_agent_locking.md). |

For the recorded analysis root rather than a single session, request its
full status.

```bash
dyec analysis status full \
  --profile "$AWS_PROFILE" --region "$REGION" --cluster "$CLUSTER" \
  --analysis-root "${ANALYSIS_ROOT:?Select the recorded analysis root}"
```

## Which exit codes apply?

For managed DayOA work, keep the controller, DayOA and engine results
separate. A successful terminal run has all three applicable exits at zero.
A direct manual run may have no DYEC controller exit. Record unavailable
values explicitly. A successful dry run, a live run, result preservation
and delivery each have their own disposition.
