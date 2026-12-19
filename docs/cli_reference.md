# Which DYEC command owns the operation?

Use the installed `dyec` command for shell and programmatic callers.
The selected command's `--help` describes its arguments. For operations
that support JSON, put `--json` before the command group. Use the documented
return value and reported state for that operation.

The [26.0.0 catalog](../README.md) uses DayOA 24.0.0. Check each
command's validation status before selecting it.

| Task | Public command | Meaning of the result |
| --- | --- | --- |
| Select a release | `dyec --json version` | Installed version and build context |
| Inspect a command | `dyec catalog list`, `dyec catalog show` | Available entries for the requested DYEC version and their input contracts |
| Assess the site | `dyec preflight` | Readiness of the requested configuration for provisioning |
| Provision | `dyec create` | Final create outcome, including the requested post-create stages |
| Locate state | `dyec state show`, `dyec cluster describe` | Saved attempt or current provider state |
| Access the headnode | `dyec headnode connect`, `dyec headnode configure` | Interactive session or explicit configuration change |
| Observe the fleet | `dyec cluster monitor`, `dyec headnode jobs` | Infrastructure, controllers or scheduled activity at observation time |
| Render a command | `dyec catalog render` | Selected effective command and configuration, without dispatch |
| Start a dry controller | `dyec catalog launch --dry-run` | Controller launch and identity for later status |
| Continue a dry attempt | `dyec workflow launch` | Native continuation decision bound to the dry attempt and proof |
| Read an attempt | `dyec workflow status`, `dyec workflow logs` | Attributed controller status or a selected log stream |
| Inspect one analysis | `dyec analysis status full` | Recorded state for the given analysis root |
| Coordinate manual work | `dyec analysis visit`, `dyec analysis lock`, `dyec analysis guard` | Access record or ownership of the selected operation |
| Check a source binding | `dyec mounts list`, `dyec mounts verify` | Association and mount state for a specific source |
| Evict cached input or results | `dyec mounts release-cache`, `dyec workflow release-cache` | Cache request or task state for the selected path |
| Preserve an older unmapped result | `dyec exports preflight`, `dyec export` | Explicit export for a filesystem without automatic export |
| Preview retirement | `dyec delete --dry-run` | Proposed deletion scope only |

## How do I use this table?

- For an empty site, follow [AWS setup](aws_setup.md) and [quick start](quickest_start.md).
- For an existing cluster, start from its recorded [operating context](operations.md).
- For an uncertain launch, use the [troubleshooting guide](monitoring_and_troubleshooting.md) and retain the existing session.
- For a new analysis, follow [dry-run and continuation semantics](pipeline_manager_launches.md).
- Before retiring storage, identify the [applicable preservation contract](s3_bucket_lifecycle.md).
