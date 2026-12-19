#!/usr/bin/env bash
# Run preflight with a populated site configuration. Creation is a separate operation.
set -euo pipefail
exec dyec preflight \
  --profile "${AWS_PROFILE:?Select an AWS profile}" \
  --region-az "${REGION_AZ:?Select an availability zone}" \
  --config "${CLUSTER_CONFIG:?Supply the path to the site configuration}" \
  --sequencing-data-s3-uri "${SEQUENCING_URI:?Supply the read-only sequencing input prefix}"
