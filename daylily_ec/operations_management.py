"""Bounded provider-owned health and reviewed cluster-budget creation."""
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any


def observed_at():
    return datetime.now(timezone.utc).isoformat().replace('+00:00', 'Z')


def registry_health(client: Any, *, region: str, table_name: str, usage_table_name: str):
    rows = []
    for name in (table_name, usage_table_name):
        row = {'table_name': name, 'region': region, 'observed_at': observed_at()}
        try:
            table = client.describe_table(TableName=name)['Table']
            # A bounded read proves the caller can actually read each table;
            # an empty response is a valid healthy empty database.
            sample = client.scan(TableName=name, Limit=1, ConsistentRead=True)
            row.update(provider_status=table['TableStatus'], readable=True,
                       empty=not sample.get('Items') and not sample.get('LastEvaluatedKey'),
                       approximate_item_count=table.get('ItemCount'),
                       table_bytes=table.get('TableSizeBytes'),
                       status='healthy' if table['TableStatus'] == 'ACTIVE' else 'degraded')
        except Exception as exc:
            code = getattr(exc, 'response', {}).get('Error', {}).get('Code', type(exc).__name__)
            row.update(status='unavailable', readable=False, error_code=str(code))
        rows.append(row)
    return {'schema_version': 'dyec.cost_center_registry_health.v1', 'read_only': True,
            'ok': all(r['status'] == 'healthy' for r in rows), 'observed_at': observed_at(), 'tables': rows}


def create_cluster_budget(client, *, account_id, cluster, monthly_cap_usd, owner_emails, dry_run=False):
    from daylily_ec.aws.budgets import _build_budget_dict, _positive_decimal, _notification_dict, _subscriber_dict
    if not cluster or cluster != cluster.strip() or not owner_emails:
        raise ValueError('Exact cluster and at least one owner email are required')
    if any('@' not in email or any(c in email for c in '\r\n') for email in owner_emails):
        raise ValueError('Owner emails are invalid')
    amount = str(_positive_decimal(monthly_cap_usd, label='monthly cap'))
    expected = _build_budget_dict(cluster, amount, cluster)
    try:
        client.describe_budget(AccountId=account_id, BudgetName=cluster)
    except Exception as exc:
        if getattr(exc, 'response', {}).get('Error', {}).get('Code') != 'NotFoundException':
            raise
    else:
        raise ValueError('Budget already exists; review an update instead')
    if not dry_run:
        client.create_budget(AccountId=account_id, Budget=expected, NotificationsWithSubscribers=[{
            'Notification': _notification_dict(75),
            'Subscribers': [_subscriber_dict(email) for email in sorted(set(owner_emails))]}])
        actual = client.describe_budget(AccountId=account_id, BudgetName=cluster)['Budget']
        if (actual.get('CostFilters') != expected['CostFilters'] or
                Decimal(actual['BudgetLimit']['Amount']) != Decimal(amount) or
                actual['BudgetLimit']['Unit'] != 'USD' or actual.get('TimeUnit') != 'MONTHLY'):
            raise RuntimeError('Created budget did not satisfy its exact cluster/cap contract')
    return {'schema_version': 'dyec.cluster_budget_create.v1', 'ok': True, 'budget_name': cluster,
            'monthly_cap_usd': amount, 'unit': 'USD', 'dry_run': dry_run,
            'created': not dry_run, 'observed_at': observed_at()}


def accounting_health(ctx, *, region):
    """Observe all explicitly tagged regional providers; never select one to mutate."""
    import time
    from daylily_ec.aws.slurm_accounting import list_accounting_stacks_for_health, HEALTHY_STACK_STATUSES
    stacks = list_accounting_stacks_for_health(ctx, region=region)
    providers = []
    for stack in stacks:
        outputs = {r['OutputKey']:r.get('OutputValue','') for r in stack.get('Outputs',[])}
        row = {'stack_name':stack['StackName'], 'region':region,
               'provider_status':stack['StackStatus'], 'instance_id':outputs.get('AccountingInstanceId'),
               'database_name':outputs.get('AccountingDatabaseName'), 'query_verified':False,
               'observed_at':observed_at()}
        try:
            if stack['StackStatus'] not in HEALTHY_STACK_STATUSES or not row['instance_id']:
                raise ValueError('Accounting provider is not available')
            # Accounting EC2 is not a DayOA headnode; this fixed SSM probe
            # uses ubuntu plus targeted sudo and never reads a secret.
            ssm = ctx.client('ssm')
            command = ssm.send_command(InstanceIds=[row['instance_id']], DocumentName='AWS-RunShellScript',
                Parameters={'commands':["sudo -iu ubuntu bash -il -c \"sudo mysql --protocol=socket --batch --skip-column-names -e 'SELECT 1'\""],
                            'executionTimeout':['30']}, TimeoutSeconds=45)['Command']['CommandId']
            result = None
            for _ in range(30):
                try:
                    result = ssm.get_command_invocation(CommandId=command, InstanceId=row['instance_id'])
                except ssm.exceptions.InvocationDoesNotExist:
                    time.sleep(2); continue
                if result['Status'] in {'Success','Failed','Cancelled','TimedOut'}: break
                time.sleep(2)
            row['query_verified'] = bool(result and result['Status']=='Success' and
                result.get('ResponseCode')==0 and result.get('StandardOutputContent','').strip()=='1')
            row['status'] = 'healthy' if row['query_verified'] else 'unavailable'
            row['command_id'] = command
            if not row['query_verified']: row['error_code'] = 'DATABASE_QUERY_UNVERIFIED'
        except Exception as exc:
            row.update(status='unavailable', error_code=getattr(exc,'response',{}).get('Error',{}).get('Code',type(exc).__name__))
        row['observed_at'] = observed_at()
        providers.append(row)
    return {'schema_version':'dyec.slurm_accounting_health.v1', 'read_only':True,
            'ok':all(p['status']=='healthy' for p in providers), 'region':region,
            'observed_at':observed_at(), 'providers':providers, 'empty':not providers}


def accounting_jobs(*, profile, region, cluster, hours=24, limit=500):
    """Bounded sacct evidence and non-secret attachment settings on one headnode."""
    import json
    from daylily_ec.aws.ssm import resolve_headnode_instance_id, run_shell
    target=resolve_headnode_instance_id(cluster,region,profile=profile)
    script = '''python3 - <<'DYEC_ACCOUNTING_PY'
import subprocess,json,datetime
start=(datetime.datetime.now(datetime.timezone.utc)-datetime.timedelta(hours=HOURS)).strftime('%Y-%m-%dT%H:%M:%S')
fields=['JobIDRaw','State','ElapsedRaw','AllocCPUS','CPUTimeRAW','Account','Submit','Start','End']
p=subprocess.run(['sacct','-X','-S',start,'--parsable2','--noheader','--format='+','.join(fields)],capture_output=True,text=True,timeout=45)
rows=[dict(zip(fields,line.split('|'))) for line in p.stdout.splitlines() if line.strip()] if p.returncode==0 else []
config=subprocess.run(['scontrol','show','config'],capture_output=True,text=True,timeout=15)
allowed={'AccountingStorageHost','AccountingStoragePort','AccountingStorageType','AccountingStorageUser'}
attachment={}
for line in config.stdout.splitlines():
    key,sep,value=line.partition('=')
    if sep and key.strip() in allowed: attachment[key.strip()]=value.strip()
print('DYEC_ACCOUNTING_JSON='+json.dumps({'ok':p.returncode==0,'sacct_verified':p.returncode==0,'jobs':rows[:LIMIT],'truncated':len(rows)>LIMIT,'total_observed':len(rows),'attachment':attachment,'error':None if p.returncode==0 else 'sacct query failed'}))
DYEC_ACCOUNTING_PY
'''.replace('HOURS',str(hours)).replace('LIMIT',str(limit))
    result=run_shell(target.instance_id,region,script,profile=profile,as_user='ubuntu',timeout=90,
                     comment='Read bounded Slurm accounting history')
    lines=[line.partition('=')[2] for line in result.stdout.splitlines() if line.startswith('DYEC_ACCOUNTING_JSON=')]
    if result.response_code!=0 or len(lines)!=1: raise RuntimeError('Accounting job probe did not return one complete receipt')
    receipt=json.loads(lines[0])
    return {**receipt,'schema_version':'dyec.slurm_accounting_jobs.v1','read_only':True,
            'cluster':cluster,'region':region,'hours':hours,'limit':limit,'observed_at':observed_at()}


def wait_accounting_attachment(*, profile, region, cluster):
    """Require the submitted update and a successful accounting query to finish."""
    from daylily_ec.pcluster.monitor import wait_for_cluster_update
    result = wait_for_cluster_update(cluster, region, profile=profile, timeout=5400,
                                     update_start_timeout=300, poll_interval=30)
    if not result.success or result.final_status != 'UPDATE_COMPLETE':
        raise RuntimeError('Accounting update did not reach verified UPDATE_COMPLETE')
    receipt = accounting_jobs(profile=profile, region=region, cluster=cluster, hours=1, limit=1)
    attachment = receipt.get('attachment', {})
    if (not receipt.get('sacct_verified') or
        attachment.get('AccountingStorageType') != 'accounting_storage/slurmdbd' or
        not attachment.get('AccountingStorageHost')):
        raise RuntimeError('Accounting attachment/query is not verified after update')
    return {'terminal_verified': True, 'provider_status': result.final_status,
            'accounting_verification': receipt}


def cluster_budget_status(ctx, *, profile, region, cluster, cluster_details):
    """Read one cluster budget without requiring an unrelated cost-center binding."""
    import shlex
    from daylily_ec.cost_controls import _budget_section
    observed = observed_at()
    command = shlex.join(['dyec','--json','aws','budget','status',cluster,
                          '--profile',profile,'--region',region])
    budget, alerts = _budget_section(budgets_client=ctx.client('budgets'),
        account_id=ctx.account_id, budget_name=cluster, observed_at=observed, source_command=command)
    tags = {row['key']:row['value'] for row in cluster_details.get('tags',[])}
    return {'schema_version':'dyec.cluster_budget_status.v1', 'read_only':True,
        'ok':budget['complete'], 'cluster':cluster, 'region':region, 'observed_at':observed,
        'cluster_budget':budget, 'enforcement':tags.get('aws-parallelcluster-enforce-budget'),
        'alerts':alerts}
