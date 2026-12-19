# Set up a DYEC checkout

Use a shell with Git and Conda available. Set `DYEC_CHECKOUT` to the absolute
path of the chosen checkout. Source the activation script in Bash or Zsh so the
environment applies to that shell.

```bash
cd "${DYEC_CHECKOUT:?Set DYEC_CHECKOUT to the checkout root}"
source "$DYEC_CHECKOUT/activate"
dyec --json version
```

The checkout activation uses the `DAY-EC` Conda environment. The
[environment definition](../environment.yaml) and
[Python package metadata](../pyproject.toml) declare the dependencies.
For an independently managed Python environment, see [pip installation](pip_install.md).

## Which version belongs where?

| Selection | Where it applies |
| --- | --- |
| Installed DYEC version | Local CLI and matching catalog build, selected with `--dyec-version` |
| Controller source | DYEC release and corresponding commit installed on the headnode |
| Workflow version | Explicit `--git-tag` and resolved commit in the workflow checkout |
| Catalog validation history | The versions and inputs used in the recorded assessment |

Use a released numeric version where the command requires a release. A
development checkout can have different version information from a release
built from a tag. Supply the corresponding version explicitly, without
borrowing a version from another checkout.

The AWS CLI and Session Manager plugin are separate operator prerequisites
for cloud work. [AWS setup](aws_setup.md) covers prerequisites and site files.
The selected workflow supplies its own runtime, profiles and tools.
