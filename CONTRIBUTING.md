# Contributing to Daylily Ephemeral Cluster

Start from a checkout with the [DYEC environment](docs/DAY_EC_ENVIRONMENT.md).
Describe the operator's task, current behavior and intended result. Link the
affected command or resource from the [source map](docs/portable-components.md).

## Preserve the public interface

Operators and automated integrations use `dyec`. Keep argument handling,
errors and machine-readable outcomes in the same command path. Supply
explicit configuration for site resources. Avoid embedding working account
details, credentials, run records or private data in examples or fixtures.

A workflow integration should identify the repository and release, command,
input schema, runtime, compatibility constraints and durable output paths.
Maintain the source catalog and package resources together. A release
selection and a previous validation result are different facts.

## Prepare a paired release

The public repositories are `Daylily-Informatics/daylily-ephemeral-cluster`
and `Daylily-Informatics/daylily-omics-analysis`. Match deployment settings
and credential scope to both names. The 26.0.0 catalog selects DayOA 24.0.0.

Bind the released workflow URL, `default_ref`, `dayoa_git_tags` and each
command's `git_tag` to the selected workflow revision. Set the catalog
build ID to the paired DYEC release. Keep the source and packaged catalogs
in sync. Use numeric release tags for both sources.

Keep the public license and original attribution. Identify applicable
changes in the release notes. Exclude site-only deployment configuration
and operational records from the distribution.

## Include the relevant evidence

Describe what changed, which checks ran and which outcomes remain unknown.
Use small synthetic examples for a local reproducer. Keep cloud-backed
execution and deployment separate from ordinary source changes. See
[testing and debugging](docs/testing_and_debugging.md) for reporting guidance.

Update the relevant maintained guide in the same change.

- [README](README.md) introduces the operator path.
- [Quick start](docs/quickest_start.md) covers release selection and cluster setup.
- [Operations](docs/operations.md) covers an existing cluster.
- [CLI reference](docs/cli_reference.md) links commands to outcomes.
- [Overview](docs/overview.md) defines responsibilities and storage boundaries.

Preserve license notices and source attribution. Keep project discussions,
private plans and real execution evidence outside the distributable source.
