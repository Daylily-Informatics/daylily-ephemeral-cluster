"""Public control surface for the versioned native cluster health policy."""
import json
import shlex

import typer
from cli_core_yo import output
from daylily_ec._registry_v2 import register_group_commands, required_policy
from daylily_ec.aws.ssm import resolve_headnode_instance_id, run_shell

ACK = 'replace-compute-nodes-and-interrupt-jobs-preserve-fsx-and-controller-locks'


def invoke(action, cluster, region, profile, acknowledge='', node=None):
    target = resolve_headnode_instance_id(cluster, region, profile=profile)
    argv = ['sudo', '-n', '/usr/local/sbin/dyec-fsx-node-health', action, '--expected-cluster', cluster]
    if acknowledge:
        argv += ['--acknowledge', acknowledge]
    if node:
        argv += ['--node', node]
    result = run_shell(target.instance_id, region, shlex.join(argv), profile=profile,
                       as_user='ubuntu', timeout=90, comment='DYEC native FSx health '+action)
    if result.response_code != 0 or result.status != 'Success':
        raise typer.BadParameter('Native FSx health command failed; install the tagged bootstrap first. '+result.stdout[-1500:]+result.stderr[-500:])
    # Startup shell diagnostics may precede the single command JSON response.
    rows = [json.loads(line) for line in result.stdout.splitlines() if line.startswith('{')]
    if len(rows) != 1:
        raise typer.BadParameter('Missing or ambiguous health response')
    output.emit_json(rows[0])


def status(cluster: str = typer.Option(..., '--cluster'), region: str = typer.Option(..., '--region'),
           profile: str = typer.Option(..., '--profile')):
    """Read policy mode, last evaluation, per-node observations and action state."""
    invoke('status', cluster, region, profile)


def enable(cluster: str = typer.Option(..., '--cluster'), region: str = typer.Option(..., '--region'),
           profile: str = typer.Option(..., '--profile'),
           acknowledge: str = typer.Option(..., '--acknowledge', help='Exact destructive recovery acknowledgement from fsx node-health plan.')):
    """Enable standing infrastructure recovery authority on this exact cluster."""
    if acknowledge != ACK:
        raise typer.BadParameter('Required acknowledgement: '+ACK)
    invoke('enable', cluster, region, profile, acknowledge)


def disable(cluster: str = typer.Option(..., '--cluster'), region: str = typer.Option(..., '--region'),
            profile: str = typer.Option(..., '--profile')):
    """Stop policy decisions. Existing quarantine reservations remain for review."""
    invoke('disable', cluster, region, profile)


def retry_shared(cluster: str = typer.Option(..., '--cluster'), region: str = typer.Option(..., '--region'),
                 profile: str = typer.Option(..., '--profile'), node: str = typer.Option(..., '--node'),
                 acknowledge: str = typer.Option(..., '--acknowledge')):
    """Release one held node as a canary after shared-outage cost containment."""
    if acknowledge != ACK:
        raise typer.BadParameter('Required acknowledgement: '+ACK)
    invoke('retry-shared', cluster, region, profile, acknowledge, node)


def plan():
    """Print the release policy, deployment route and exact recovery effect."""
    from daylily_ec.resources import resource_path
    policy = json.loads(resource_path('config/day_cluster/fsx_node_health_policy.json').read_text())
    output.emit_json({'policy': policy, 'enable_acknowledgement': ACK,
                     'create_options': '--fsx-node-health-mode recover --acknowledge-fsx-node-replacement',
                     'effect': 'Quarantine on the first fresh DISCONN observation. Confirm stalled jobs before setting DOWN. Shared incidents use one canary; if recovery is not established by the deadline, stop affected nodes with reservations retained to suppress replacement churn. ParallelCluster owns instance removal. Unpublished scratch is lost; FSx and controller locks are untouched.',
                     'limits': 'One node action per five minutes. Shared canary grace 15 minutes; cost containment starts at 30 minutes and processes confirmed nodes gradually. Unknown evidence never authorizes a node stop. No automatic job requeue or forced node RESUME.',
                     'shared_retry': 'dyec fsx node-health retry-shared --cluster CLUSTER --region REGION --profile PROFILE --node EXACT_HELD_NODE --acknowledge '+ACK})


def register(registry):
    policy = required_policy(supports_json=True, long_running=True)
    register_group_commands(registry, 'fsx/node-health', 'Native cluster FSx node health and bounded recovery.', [
        ('status', status, policy), ('plan', plan, required_policy(supports_json=True)),
        ('enable', enable, policy), ('disable', disable, policy),
        ('retry-shared', retry_shared, policy),
    ])
