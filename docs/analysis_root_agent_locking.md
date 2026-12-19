# Coordinate access to one analysis root

Use the exact analysis root from the saved attempt. A managed controller
owns its lock. Manual contributors and automated callers use the same
`dyec analysis` commands. Keep the same caller identity for the duration
of the operation.

## Read a recorded attempt

This example records an intent for a manual read on an existing cluster.
Set `ANALYSIS_ROOT` to the complete path in the controller record.

```bash
dyec analysis visit --profile "$AWS_PROFILE" --region "$REGION" \
  --cluster "$CLUSTER" --analysis-root "${ANALYSIS_ROOT:?Select a root}" \
  --mode read --intent "Inspect the recorded controller outcome"
```

A read, log inspection or non-deleting export can record a visit while
another caller holds a write lock. A visit does not transfer ownership.

## Coordinate authorized manual writes

On the owning headnode, inspect `dyec analysis lock status --analysis-root
"$ANALYSIS_ROOT"` to resolve an ownership question. For authorized work on
an unlocked root, acquire the appropriate scope. Use a meaningful intent.

```bash
dyec analysis lock acquire --analysis-root "$ANALYSIS_ROOT" \
  --operation write --intent "${INTENT:?Describe this change}"
```

Keep the lock through the protected action. Use `dyec analysis guard` with
the selected operation scope when wrapping a protected shell command. Once
the protected work is finished, the owning caller releases its lock.

```bash
dyec analysis lock release --analysis-root "$ANALYSIS_ROOT"
```

An unlock, cancellation or deletion needs its own scope and authorization.
If another owner is present, coordinate with that owner. The native takeover
process requires an explicit request, approval and recorded reason. Never
remove the lock directory manually.
