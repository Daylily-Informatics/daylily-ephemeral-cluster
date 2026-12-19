"""Render the single ParallelCluster-owned FSx lifecycle for new clusters."""

from pathlib import Path

import yaml


def configure_managed_fsx(path, *, deployment_type, capacity_gib, throughput_mbps_per_tib):
    path = Path(path)
    document = yaml.safe_load(path.read_text())
    entries = [s for s in document.get("SharedStorage", [])
               if s.get("StorageType") == "FsxLustre" and s.get("MountDir", "").rstrip("/") == "/fsx"]
    if len(entries) != 1:
        raise ValueError("New clusters require exactly one ParallelCluster-managed /fsx filesystem.")
    settings = entries[0]["FsxLustreSettings"]
    if "FileSystemId" in settings:
        raise ValueError("New cluster creation cannot attach an externally provisioned FSx filesystem.")
    if deployment_type not in {"SCRATCH_2", "PERSISTENT_2"}:
        raise ValueError("Unsupported managed FSx deployment type.")
    settings.update(DeploymentType=deployment_type, StorageCapacity=capacity_gib,
                    StorageType="SSD", DeletionPolicy="Delete")
    if deployment_type == "PERSISTENT_2":
        if throughput_mbps_per_tib not in {125, 250, 500, 1000}:
            raise ValueError("Persistent 2 requires an explicit supported throughput tier.")
        settings.update(PerUnitStorageThroughput=throughput_mbps_per_tib,
                        AutomaticBackupRetentionDays=0)
    else:
        settings.pop("PerUnitStorageThroughput", None)
    path.write_text(yaml.safe_dump(document, sort_keys=False))
