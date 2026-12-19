# Where is each responsibility implemented?

This map is for contributors. The [public CLI](cli_reference.md) is the
interface for operators and integrations. Internal Python modules can change
as the implementation evolves.

| Area | Source | Public behavior |
| --- | --- | --- |
| Command routing | [CLI](../daylily_ec/cli.py) | Resolves each operation and its supported options |
| Workload definitions | [Command catalog](../config/daylily_pipeline_command_catalog.yaml) | Describes release-specific inputs, runtime selection and commands |
| Infrastructure | [Cluster template](../config/daylily_ephemeral_cluster_template.yaml) | Supplies site-configurable cluster settings |
| Storage layout | [Storage renderer](../daylily_ec/render/storage.py) | Maps reference, sequencing and results associations |
| Billing context | [Cost context](../daylily_ec/cost_context.py) | Keeps the cluster budget distinct from the Slurm cost center |
| Analysis inputs | [Manifest handling](../daylily_ec/manifest_set.py) | Reads the workflow's declared input contract |
| Continuation | [Workflow continuation](../daylily_ec/workflow_continuation.py) | Binds a live request to an eligible dry attempt |
| Execution records | [Execution status](../daylily_ec/execution_status.py) | Interprets the recorded DayOA attempt |
| Observations | [Cluster monitor](../daylily_ec/cluster_monitor.py) | Collects selected controller, cluster or job activity |
| Accounting | [Slurm adapter](../daylily_ec/slurm/sacct.py) | Reads scheduler accounting data |

For interpreting outcomes, see [architecture](overview.md). For a proposed
change, see the [contributor guide](../CONTRIBUTING.md).
