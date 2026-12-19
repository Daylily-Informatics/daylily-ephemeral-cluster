# Where does a Nextflow run fit on a DYEC cluster?

A workflow repository can use the cluster's storage and scheduler while
keeping control of its own runtime. A repository entry alone does not
imply that the selected release includes a runnable Nextflow recipe.

## Choose a compatible execution contract

Select the exact repository revision and the engine, executor, profile and
container versions that it supports. Read the selected release's native
instructions before using its launch command. An example from another
revision does not establish compatibility.

- Resolve the declared files using the [input mapping](sequencing_input_contract.md).
- Keep the checkout, work directory, trace, workflow logs and published
  output under the analysis root recorded for this run.
- Use the site's CPU-based Slurm placement and accounting contract. A
  profile that emits memory reservation flags needs an appropriate
  scheduler configuration before it can be used here.
- If the selected executor runs locally in an allocation, its tasks share
  that allocation. A distributed executor submits separate scheduler jobs.
  Keep the chosen executor with the run record.

## Resume or finish

Use the workflow manager's own session identity, task cache and work tree
for a supported resume. Preserve the exact configuration, source and input
bindings. An unrelated cached run cannot establish this run's outcome.

A direct Nextflow launch reports its own exit and task outcomes. DYEC
cluster activity provides the scheduler view. DayOA dry-proof continuation
applies only to the corresponding managed DayOA controller. Apply the
cluster's recorded [results policy](s3_bucket_lifecycle.md) to the output
tree, including any required targets of symbolic links.
