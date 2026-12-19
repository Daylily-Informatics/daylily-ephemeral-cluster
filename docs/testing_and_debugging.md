# Isolate a DYEC issue for maintainers

Start with the smallest reproducible description of the observed failure.
A local packaging problem, a rejected request and a remote workflow failure
have different owners.

| Symptom | Relevant context |
| --- | --- |
| CLI resolves to the wrong version | Selected Python environment, installation method and source revision |
| Catalog entry unavailable | Installed DYEC version, selected catalog build and command ID |
| Preparation or rendering rejected | Input schema, intended argument names and the reported field error |
| Provisioning failed | Failing stage and native outcome, with identifying details removed |
| Launch interrupted | Existing session state and whether the controller recorded an attempt |
| Job failed | Controller, workflow and engine exit fields plus a minimal redacted error |
| Storage operation pending | Type of binding, operation requested and current native lifecycle |

For an active run use [the operations guide](operations.md) and
[controller troubleshooting](monitoring_and_troubleshooting.md). A status
timeout does not justify a competing launch.

## Keep a reproducer local when possible

Use a synthetic configuration for a parsing or rendering issue. For a
packaging change, describe the selected checkout or package. For a CLI
change, cover the intended public command and the expected failure behavior
in the relevant test source. Separate offline examples from operations that
contact live services or create billable resources.

An issue report can include a minimal synthetic input and command with
placeholder values. Omit production state files, account identities,
signed links, secret values, real sample information and raw run logs.
See [contributing](../CONTRIBUTING.md).
