# Install DYEC in an existing Python environment

Use a dedicated Python environment that satisfies the
[package metadata](../pyproject.toml). This source targets Python 3.10 or
later and pins AWS ParallelCluster 3.15.0 and `cli-core-yo` 2.2.0.
Package metadata owns the complete dependency list.

For development, point `DYEC_CHECKOUT` at an absolute checkout path and
install it using the intended environment's interpreter.

```bash
python -m pip install --editable "${DYEC_CHECKOUT:?Set the checkout root}"
dyec --help
```

The installed console entry point is `dyec`. The
[checkout environment](DAY_EC_ENVIRONMENT.md) provides the Conda-based
installation route. Use one environment for the selected revision.

## What is installed?

The package contains the command implementation and resource payload.
The catalog and cluster templates belong to that same release. When
developing changes to either resource, update the source and packaged
copies together. Keep site values in the operator's configuration.

The workflow checkout, its licensed tools, AWS identity, Session Manager
plugin and cloud resources are separate prerequisites. A Python installation
does not provision a cluster. Continue with [the quick start](quickest_start.md).
