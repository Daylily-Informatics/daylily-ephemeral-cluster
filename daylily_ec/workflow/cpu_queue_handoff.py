"""Read-only gates for an explicit bootstrap-only DRAIN update of empty CPU queues."""

from __future__ import annotations

import json
import re

from daylily_ec.aws.ssm import resolve_remote_user, run_shell

MARKER = "__DYEC_CPU_HANDOFF_QUEUE_PROOF__="


def preserve_fsx(*, profile: str, region: str, cluster: str,
                 file_system_id: str, capacity_gib: int) -> dict:
    import boto3

    if (not re.fullmatch(r"fs-[0-9a-f]{17}", file_system_id or "")
            or isinstance(capacity_gib, bool) or not isinstance(capacity_gib, int)
            or capacity_gib < 1):
        raise ValueError("Running CPU handoff requires an exact FSx identity and physical capacity.")
    rows = boto3.Session(profile_name=profile, region_name=region).client("fsx").describe_file_systems(
        FileSystemIds=[file_system_id])["FileSystems"]
    if len(rows) != 1:
        raise ValueError("Exact preserved FSx lookup did not return one filesystem.")
    row = rows[0]
    tags = {tag["Key"]: tag["Value"] for tag in row.get("Tags", [])}
    if (row["FileSystemId"] != file_system_id or row["StorageCapacity"] != capacity_gib
            or row["FileSystemType"] != "LUSTRE" or row["Lifecycle"] != "AVAILABLE"
            or tags.get("aws:cloudformation:stack-name") != cluster):
        raise ValueError("Preserved FSx identity, physical capacity, lifecycle or cluster binding differs.")
    return {"file_system_id": file_system_id, "capacity_gib": row["StorageCapacity"],
            "lifecycle": row["Lifecycle"], "resource_arn": row["ResourceARN"]}


def probe_empty_cpu_queues(*, profile: str, region: str, cluster: str,
                           instance_id: str, queues: list[str],
                           protected_job_ids: list[str] | None = None) -> dict:
    """Observe selected CPU jobs/workers and the continued state of unselected jobs."""
    import boto3

    if (not queues or any(not re.fullmatch(r"i(96|128|192|384)nvme", q) for q in queues)
            or any(not re.fullmatch(r"[0-9]+", j) for j in protected_job_ids or [])):
        raise ValueError("Supply explicit CPU queue names and simple protected Slurm job IDs.")
    ec2 = boto3.Session(profile_name=profile, region_name=region).client("ec2")
    workers = []
    for page in ec2.get_paginator("describe_instances").paginate(Filters=[
        {"Name": "tag:parallelcluster:cluster-name", "Values": [cluster]},
        {"Name": "tag:parallelcluster:node-type", "Values": ["Compute"]},
        {"Name": "tag:parallelcluster:queue-name", "Values": queues},
        {"Name": "instance-state-name", "Values": ["pending", "running", "stopping", "stopped", "shutting-down"]},
    ]):
        for reservation in page["Reservations"]:
            for node in reservation["Instances"]:
                workers.append({"instance_id": node["InstanceId"], "state": node["State"]["Name"]})
    config = {"queues": queues, "protected_job_ids": protected_job_ids or []}
    script = "CONFIG = " + repr(config) + "\n" + r'''
import datetime,json,re,subprocess
raw=subprocess.check_output(['/opt/slurm/bin/squeue','-h','-o','%i|%P|%T|%N'],universal_newlines=True,timeout=20)
lines=raw.splitlines()
if len(lines)>1000:raise RuntimeError('Job inventory exceeds the running-handoff bound')
rows=[]
for line in lines:
 fields=line.split('|')
 if len(fields)!=4 or not re.fullmatch(r'[0-9]+',fields[0]):raise RuntimeError('Unsupported or malformed Slurm job inventory')
 rows.append(dict(zip(('job_id','partition','state','nodes'),fields)))
protected={}
if CONFIG['protected_job_ids']:
 raw=subprocess.check_output(['/opt/slurm/bin/sacct','-n','-X','-P','-j',','.join(CONFIG['protected_job_ids']),'--format=JobIDRaw,State,ExitCode'],universal_newlines=True,timeout=20)
 for line in raw.splitlines():
  fields=line.strip().split('|')
  if fields and fields[-1]=='':fields.pop()
  if len(fields)!=3 or fields[0] not in CONFIG['protected_job_ids'] or fields[0] in protected:raise RuntimeError('Malformed protected-job accounting evidence')
  state=fields[1].split()[0]
  if state not in ('RUNNING','CONFIGURING','PENDING','COMPLETING','COMPLETED') or (state=='COMPLETED' and fields[2]!='0:0'):raise RuntimeError('Unselected job did not remain active or complete successfully')
  protected[fields[0]]={'state':state,'exit_code':fields[2]}
 if set(protected)!=set(CONFIG['protected_job_ids']):raise RuntimeError('Protected-job accounting evidence is incomplete')
selected=[row for row in rows if set(row['partition'].split(',')) & set(CONFIG['queues'])]
print('__DYEC_CPU_HANDOFF_QUEUE_PROOF__='+json.dumps({'observed_at':datetime.datetime.now(datetime.timezone.utc).isoformat(),'selected_jobs':selected,'all_active_jobs':rows,'protected_jobs':protected}))
'''
    remote_user = resolve_remote_user(instance_id, region, profile=profile, as_user="auto")
    shell = "python3 - <<'DYEC_CPU_Q_PROOF_PY'\n" + script + "\nDYEC_CPU_Q_PROOF_PY\n"
    result = run_shell(instance_id, region, shell, profile=profile, as_user=remote_user,
                       timeout=180, comment="DYEC CPU-only DRAIN handoff read-only queue proof")
    if len(result.stdout.encode()) > 256_000:
        raise ValueError("CPU queue proof output is oversized.")
    lines = [line[len(MARKER):] for line in result.stdout.splitlines() if line.startswith(MARKER)]
    if len(lines) != 1:
        raise ValueError("Expected exactly one native CPU queue proof marker.")
    proof = json.loads(lines[0])
    if not isinstance(proof.get("selected_jobs"), list) or not isinstance(proof.get("all_active_jobs"), list):
        raise ValueError("CPU queue proof is missing native job evidence.")
    proof.update(queues=queues, live_selected_workers=workers, instance_id=instance_id,
                 ssm_command_id=result.command_id,
                 eligible=not proof["selected_jobs"] and not workers)
    return proof
