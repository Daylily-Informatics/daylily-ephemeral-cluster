# How does a workflow address read-only sequencing data?

Supply the cluster's regional S3 input root through
`--sequencing-data-s3-uri` or `sequencing_data_s3_uri` in the site config.
The sequencing association is named `sequencing-run-data`. DYEC binds its
read-only projection on the headnode and each compute node. The source
remains under its original owner.

## Map one key

For a source root and object like these, remove the configured prefix once.
The example values are illustrative.

```text
Source root     s3://example-inputs/basecalls/
Object          s3://example-inputs/basecalls/instrument/year/run/file.dat
Relative key    instrument/year/run/file.dat
Workflow path   /fsx/sequencing_run_data/instrument/year/run/file.dat
```

Keep the instrument, date and run components, including nested folders. When
using the mounted read-only input contract, the mount path is
`/fsx/sequencing_run_data/` and the source URI is the configured root. There
is no per-run mount ID for this startup projection.

The initial metadata import makes file names visible. A read hydrates the
selected content and consumes FSx capacity. A file listing alone cannot tell
whether the source run finished. Keep the source's completion record and
required input declarations with the run. Avoid scanning the whole root to
locate missing data.

## Release cached contents after their last use

On the owning headnode, set `INPUT_PATH` to an absolute file or directory
within the recorded projection. After the last consumer has finished, an
operator can request explicit eviction.

```bash
dyec mounts release-cache "${INPUT_PATH:?Select the exact cached path}"
```

A directory request can be narrowed with `--pattern`. Release applies to
regular files, leaves names in place and preserves the source objects. A
later read can hydrate them again. Request acceptance alone gives no count
of bytes freed. Do not change permissions on the imported tree or expose
its privileged maintenance view to a workflow.

The writable results tree has a [different release operation](s3_bucket_lifecycle.md).
