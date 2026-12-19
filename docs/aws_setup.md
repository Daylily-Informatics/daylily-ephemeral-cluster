# What must the site provide?

Start with the [cluster configuration template](../config/daylily_ephemeral_cluster_template.yaml).
Keep a populated site copy outside version control and pass its absolute path
with `--config`. Cluster values are under `ephemeral_cluster.config`.
A template describes fields and structure. It grants no access.

## Map the request to site resources

| Site input | How DYEC uses it |
| --- | --- |
| Named AWS profile, region and availability zone | Select the intended identity and the location of cluster resources |
| Cluster name, template family, subnets and compute settings | Render the registered ParallelCluster template and calculate demand |
| Headnode and compute access | Start instances, mount shared storage and establish managed sessions |
| `reference_s3_uri` | Expose the reference and runtime assets needed by the chosen command |
| `sequencing_data_s3_uri` or `--sequencing-data-s3-uri` | Bind one explicit read-only root in the cluster region |
| Results bucket and `analysis_results_sync_mode` | Bind the cluster's writable results prefix and choose event direction |
| Cluster budget, approved cost center and authorized users | Associate infrastructure spend and job submissions with the correct owners |
| Code access, images and any licensed dependencies | Retrieve the selected source and start the required runtime |

## Supply private settings locally

Populate your own `$HOME/.config/daylily/daylily_cli_global.yaml`
using the [global settings template](../config/daylily_cli_global.yaml).

| Key | Site value |
| --- | --- |
| `daylily.git_ephemeral_cluster_repo` | The explicitly selected DYEC distribution URL supported by this release |
| `daylily.analysis_results_bucket` | Results bucket name, without a URI scheme or prefix |
| `daylily.sentieon_license.mode` | `server` |
| `daylily.sentieon_license.endpoint` | Authorized license host and port in `host:port` form |

Provisioning also requires four site-specific references in the cluster
configuration. Supply `dyec_deploy_key_policy_arn` and
`dyec_deploy_key_secret_arn` for DYEC, and `dayoa_deploy_key_policy_arn`
and `dayoa_deploy_key_secret_arn` for DayOA. Bind each pair to the selected
repository. Keep credential values in the site's credential store. The
distribution supplies no deploy keys or license service.

Use the Secrets Manager prefix `dayec/github-deploy-keys/daylily` for
deploy keys. The managed GitHub token helper, when used, names the secret
`dayec/github-token/daylily-dayoa-dyec`. Its repository allowlist contains
only `Daylily-Informatics/daylily-ephemeral-cluster` and `Daylily-Informatics/daylily-omics-analysis`.
The [release configuration](../CONTRIBUTING.md#prepare-a-paired-release)
sets the exact source versions. The operator supplies access to both repositories.

The results prefix is specific to the final cluster name. Use an empty prefix
for a new cluster. Intentional reattachment to an existing prefix needs the
explicit nonempty-prefix option and the recorded binding. See
[storage roles](dra_fsx_strategy.md).

## Prepare the operator environment

The named profile needs the operations selected for the site. These can
include identity and quota inspection, VPC and EC2 access, CloudFormation,
ParallelCluster, FSx associations, S3, Systems Manager and budget operations.
Additional accounting or reporting features have their own requirements.

The operator shell needs the AWS CLI and Session Manager plugin. The headnode
must be reachable through Systems Manager using the selected platform's
session settings. Use `dyec headnode connect` for interactive sessions.

## Interpret a preflight failure

- **Identity or permission** — restore access for the selected profile.
- **Placement** — match the subnets, template and offered instance types to
  the requested availability zone.
- **Storage** — correct the named prefix, region or role with the access issue.
- **Accounting** — select an existing service or arrange separate approval
  for provisioning one. Preserve the original create state if setup failed.

Continue with the [preflight and create commands](quickest_start.md).
