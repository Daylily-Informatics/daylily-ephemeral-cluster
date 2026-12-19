# How do I launch a workflow and keep one analysis root?

For this [paired release](../CONTRIBUTING.md#prepare-a-paired-release),
set `DYEC_VERSION=26.0.0` and `DAYOA_TAG=24.0.0`. The public run reports
are development commands. No completed validation runs are recorded.

Choose a released catalog and a compatible workflow revision. DYEC owns the
managed session, staging and storage binding. Daylily Omics Analysis (DayOA)
owns the workflow and the `dy-r` wrapper. Use the workflow repository's
own instructions for targets, data requirements and licensed dependencies.

## Prepare a DayOA command

Use [catalog discovery](quickest_start.md) to select `COMMAND_ID` for
`DYEC_VERSION`. Set `DAYOA_TAG` to the intended workflow release. Retain
both versions in the run record. A catalog assessment can predate the
workflow tag selected for the new analysis.

For a managed DayOA run, set `INPUTS_JSON` to the absolute path of the
complete `dayoa.analysis_inputs.v1` document. It carries the declared inputs,
relationships, settings and provenance. The controller stages the document
at `config/controller_analysis_units_inputs.json` within the selected
checkout. Keep the recorded [input projection](sequencing_input_contract.md)
with the analysis. A catalog row that declares a preparation step needs
the output of that step. Do not infer inputs from the contents of a mount.

Use the profile, region and cluster from the create record. Choose one
analysis ID, owner and active cost center. In Bash, prepare the request for
a managed DayOA row that uses the site's normal staging transport.

```bash
request=(
  "${COMMAND_ID:?Select a DayOA command}"
  --dyec-version "${DYEC_VERSION:?Select the DYEC release}"
  --git-tag "${DAYOA_TAG:?Select the DayOA release}"
  --profile "${AWS_PROFILE:?Select the profile}"
  --region "${REGION:?Select the region}"
  --cluster "${CLUSTER:?Select the cluster}"
  --analysis-id "${ANALYSIS_ID:?Choose one analysis ID}"
  --executing-entity "${EXECUTING_ENTITY:?Supply the owner}"
  --cost-center "${COST_CENTER:?Supply an active cost center}"
  --inputs-json "${INPUTS_JSON:?Supply the input document}"
  --dry-run
)
dyec --json catalog render "${request[@]}"
```

Render resolves the planned command without dispatching it. If the declared
payload needs an S3 relay, specify the approved `--payload-staging-s3-uri`
in this request. Keep the same option for the dry launch.

## Dispatch the dry controller

Use the same reviewed request. A dry launch starts a controller on the
selected headnode and uses the existing cluster. Save the returned session,
analysis root and checkout identity.

```bash
dyec --json catalog launch "${request[@]}"
```

Read [status for that session](monitoring_and_troubleshooting.md). A
native dry proof records an eligible terminal attempt with successful
controller, DayOA and engine exits, and zero submitted jobs. Keep the
attempt UUID and proof digest provided by the controller. Wait for
`continuation_readiness.ready` on that attempt before continuing.

## Continue the same checkout

The live operation submits work. Use `dyec workflow launch` with the
same profile, cluster, analysis ID, owner, activation settings, cost
context and source pin. Keep the existing checkout and staged input file.
Pass the exact live `--dy-command`, a single literal `dy-r` invocation
derived by removing only the standalone `-n` from the dry command.
For standard activation set `--genome` to the input's `settings.genome_build`.

These options belong together on that invocation. Supply values from the
dry result and retain one continuation UUID for the request.

```text
--reuse-existing-analysis-dir
--input-contract none
--no-input-staging
--reuse-local-git-ref
--reuse-local-git-commit <checkout commit from the dry attempt>
--continue-from-dry-attempt <dry attempt UUID>
--expect-dry-proof-sha256 <native proof digest>
--continuation-id <retained request UUID>
```

Do not pass a second `--inputs-json` to the continuation. The literal
workflow command still refers to the staged input file. Keep cache-release
selection consistent across attempts. A different terminal session can use
the same analysis root. Changed source, settings or input bindings need a
new dry plan. After an interrupted launch, reconcile the original intent
instead of creating another analysis.

## Other workflow managers

Use each manager's documented entry point with an explicitly selected
repository, release, runtime and output location. Keep native records for
that engine. The [Nextflow integration guide](running_nextflow_workflows.md)
explains which parts of this process remain shared.
