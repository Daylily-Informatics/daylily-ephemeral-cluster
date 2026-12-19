# What does DYEC own?

A cluster can be retired after the work and preservation steps finish. The
selected source versions, input bindings and native results remain the record
of the run. New clusters keep the reference, sequencing and results namespaces
separate.

| Owner | Responsibility | Record to retain |
| --- | --- | --- |
| Site operator | Choose the account, region, subnets, budget, cost center and storage | Site configuration and the exact release selection |
| `dyec create` | Render the chosen template, provision the cluster, configure the headnode and complete requested accounting | Final create result and saved state for that attempt |
| ParallelCluster and FSx | Mount the configured storage and propagate selected events | Association identities, prefixes and sync mode in the cluster binding |
| DYEC controller | Select the checkout, stage declared inputs, own the session and record native attempts | Cluster, analysis ID, session, source commit and attempt |
| Workflow repository | Build the job graph and produce results | Effective command, engine exit and output records |
| Downstream consumer | Register or deliver selected artifacts as required | The consumer's own registration or delivery result |

## Which outcome does each step establish?

```mermaid
flowchart TD
  create[Create requested] --> ready{Final DYEC result}
  ready -->|Failure| retain[Keep state for recovery]
  ready -->|Success| render[Render pinned request]
  render --> dry[Launch dry controller]
  dry --> proof{Eligible dry proof}
  proof -->|No| inspect[Inspect the same attempt]
  proof -->|Yes| live[Continue in the same checkout]
  live --> outcome{Native controller and workflow exits}
  outcome -->|Failure or unknown| inspect
  outcome -->|Success| complete[Workflow complete]
  complete --> release[Use the recorded storage contract]
  release --> preserve[Preservation and retirement]
  release --> delivery[Separate registration or delivery if requested]
```

The dry-to-live transition applies to a managed Daylily Omics Analysis
(DayOA) command. Other managers report their own native outcomes. Use the
[launch guide](pipeline_manager_launches.md) for the distinction.

## How is a run located?

The stored binding gives the root for a new mirrored analysis. It follows
`/fsx/analysis_results/<cluster-name>/<analysis-id>/`. The executing entity
remains part of the controller record. An earlier filesystem may use a
different recorded root. Keep that identity with its original receipts.

An operator and an orchestrator both use the [public CLI](cli_reference.md).
DYEC accepts explicit files for inputs and any supplied identity evidence.
It does not require a separate identity service to decide what to run.
