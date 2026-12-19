#!/usr/bin/env python3
"""Native FSx health observer and bounded Slurm recovery policy (stdlib only).

Raw benchmark files and analysis roots are never opened by this service.
Compute snapshots cross the existing trusted ParallelCluster root-only NFS share;
the evaluator and incident receipts reside on headnode EBS, outside Lustre.
"""
import argparse
import fcntl
import ipaddress
import json
import os
from pathlib import Path
import re
import socket
import subprocess
import tempfile
import time
import uuid

CONFIG = Path('/etc/daylily/fsx-node-health.json')
LOCAL = Path('/var/lib/daylily/fsx-node-health')
SHARED = Path('/opt/slurm/var/dyec-fsx-health')
SCONTROL = '/opt/slurm/bin/scontrol'
SCHEMA = 'dyec.fsx.node_health.v1'
ACK = 'replace-compute-nodes-and-interrupt-jobs-preserve-fsx-and-controller-locks'
OBSERVER_REVISION = 3
SNAPSHOT_MAX_BYTES = 4 * 1024 * 1024
AGGREGATE_MAX_BYTES = 64 * 1024 * 1024
LUSTRE_FRAME = re.compile(r'\[(?:lustre|ptlrpc|osc|mdc|lmv|ldlm|obdclass|lov|mgc|lnet|libcfs)\]')


def compact_snapshot(row):
    """Keep comparison evidence compact; full stacks remain in node snapshots.

    Revision 3 wire format is unchanged. Sanitize older revision-3 producers
    too: an unanchored ll_ match included ordinary do_syscall_64 frames.
    """
    compact = {key: value for key, value in row.items() if key not in ('jobs', 'kernel_events')}
    compact['jobs'] = {}
    for jid, job in row.get('jobs', {}).items():
        saved = {key: value for key, value in job.items() if key not in ('members', 'blocked')}
        saved['blocked'] = []
        for task in job.get('blocked', []):
            # A saved compact task carries only a previously verified marker.
            if not (LUSTRE_FRAME.search(task.get('stack', '')) or task.get('lustre_frame_verified') is True):
                continue
            saved['blocked'].append({**{k: v for k, v in task.items() if k != 'stack'},
                                     'lustre_frame_verified': True})
        compact['jobs'][jid] = saved
    return compact


def connection_class(states):
    """IDLE is a quiescent import, not evidence of a lost connection."""
    values = set(states.values())
    if not values:
        return 'UNKNOWN'
    if 'DISCONN' in values:
        return 'DISCONNECTED'
    if values <= {'FULL', 'IDLE'}:
        return 'HEALTHY'
    if values <= {'FULL', 'IDLE', 'NEW', 'CONNECTING', 'REPLAY', 'REPLAY_LOCKS',
                  'REPLAY_WAIT', 'RECOVER', 'EVICTED', 'CLOSED'}:
        return 'TRANSITIONAL'
    return 'UNKNOWN'


def read_json(path, max_bytes=SNAPSHOT_MAX_BYTES):
    if path.is_symlink() or path.stat().st_uid != 0 or path.stat().st_mode & 0o022:
        raise ValueError('untrusted health file: ' + str(path))
    if path.stat().st_size > max_bytes:
        raise ValueError('health file exceeds byte limit: ' + str(max_bytes))
    return json.loads(path.read_text())


def atomic(path, data):
    # Parent is a bootstrap-created root-only directory, never an analysis root.
    encoded = json.dumps(data, sort_keys=True, allow_nan=False) + '\n'
    limit = AGGREGATE_MAX_BYTES if path in (LOCAL/'state.json', LOCAL/'status.json') else SNAPSHOT_MAX_BYTES
    if len(encoded.encode('utf-8')) > limit:
        raise ValueError('health output exceeds byte limit: ' + str(limit))
    with tempfile.NamedTemporaryFile(mode='w', dir=path.parent, delete=False) as f:
        tmp = Path(f.name)
        try:
            f.write(encoded)
            f.flush()
            os.fsync(f.fileno())
            os.replace(str(tmp), str(path))
            directory_fd = os.open(str(path.parent), os.O_DIRECTORY)
            try:
                os.fsync(directory_fd)
            finally:
                os.close(directory_fd)
        finally:
            if tmp.exists():
                tmp.unlink()


def command(argv, timeout=8):
    p = subprocess.run(argv, universal_newlines=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                       timeout=timeout, env={**os.environ, 'LC_ALL': 'C', 'PATH': '/opt/slurm/bin:/usr/sbin:/usr/bin:/sbin:/bin'})
    if p.returncode:
        raise RuntimeError('%s rc=%d: %s' % (argv[0], p.returncode, p.stderr[:500]))
    if len(p.stdout) > 4 * 1024 * 1024:
        raise ValueError('command output exceeds bound')
    return p.stdout


def config():
    c = read_json(CONFIG)
    if c['schema'] != SCHEMA or c['role'] not in ('HeadNode', 'ComputeFleet'):
        raise ValueError('invalid policy schema/role')
    if c['mode'] not in ('observe', 'recover', 'disabled'):
        raise ValueError('invalid policy mode')
    if not re.fullmatch(r'[A-Za-z0-9_-]+', c['mount_name']):
        raise ValueError('invalid filesystem mount identity')
    for key in ('sample_seconds', 'confirm_seconds', 'grace_seconds', 'cooldown_seconds', 'stale_seconds',
                'shared_grace_seconds', 'shared_stop_after_seconds', 'canary_timeout_seconds'):
        if type(c[key]) != int or c[key] < 300:
            raise ValueError('invalid timing: ' + key)
    if c['confirm_seconds'] < 2*c['sample_seconds'] or c['grace_seconds'] < 2*c['sample_seconds']:
        raise ValueError('confirmation and grace require at least two sample intervals')
    if c['shared_stop_after_seconds'] <= c['shared_grace_seconds']:
        raise ValueError('shared outage stop deadline must exceed canary grace')
    if c['mode'] == 'recover' and c['recovery_authorization'] != ACK:
        raise ValueError('recovery authorization is missing')
    return c


def imports(mount):
    rows = {}
    for kind in ('osc', 'mdc'):
        raw = command(['lctl', 'get_param', '%s.%s-*.import' % (kind, mount)])
        source = None
        for line in raw.splitlines():
            if re.fullmatch(r'(osc|mdc)\..*\.import=', line):
                source = line[:-1]
            match = re.match(r'\s*state:\s*([A-Z_]+)', line)
            if match and source:
                rows[source] = match[1]
        if not any(k.startswith(kind+'.') for k in rows):
            raise ValueError('no parsed ' + kind + ' import states')
    return rows


def processes():
    jobs = {}
    started = time.monotonic()
    count = 0
    for proc in Path('/proc').iterdir():
        if not proc.name.isdecimal():
            continue
        try:
            cg = (proc/'cgroup').read_text()
            match = re.search(r'(?:/|-)job[_-](\d+)(?:/|\.|$)', cg)
            if not match:
                continue
            jid = match[1]
            stat = (proc/'stat').read_text().rsplit(')', 1)[1].split()
            io = dict(line.split(':', 1) for line in (proc/'io').read_text().splitlines())
            job = jobs.setdefault(jid, {'members': [], 'cpu_ticks': 0, 'io_bytes': 0, 'blocked': []})
            job['members'].append([int(proc.name), int(stat[19])])
            job['cpu_ticks'] += int(stat[11]) + int(stat[12])
            job['io_bytes'] += sum(int(io[k]) for k in ('rchar', 'wchar', 'read_bytes', 'write_bytes'))
            for task in (proc/'task').iterdir():
                count += 1
                if count > 20000 or time.monotonic()-started > 20:
                    raise ValueError('process observation bound exceeded')
                ts = (task/'stat').read_text().rsplit(')', 1)[1].split()
                if ts[0] not in ('D', 'I', 'S'):
                    continue
                stack = (task/'stack').read_text()
                if LUSTRE_FRAME.search(stack):
                    job['blocked'].append({'pid': int(proc.name), 'tid': int(task.name),
                                           'start_ticks': int(ts[19]),
                                           'cpu_ticks': int(ts[11]) + int(ts[12]),
                                           'wait_channel': (task/'wchan').read_text().strip(),
                                           'stack': stack[:4000]})
        except (FileNotFoundError, ProcessLookupError):
            # A racing exited process cannot supply evidence of a stalled task.
            continue
    for job in jobs.values():
        job['members'].sort()
    return jobs


def probe(c):
    row = {'schema': SCHEMA, 'observer_revision': OBSERVER_REVISION,
           'release': c['boot_config_uri'], 'cluster': c['cluster'], 'mount_name': c['mount_name'],
           'hostname': socket.gethostname().split('.')[0], 'instance_id': c['instance_id'],
           'private_ip': c['private_ip'], 'boot_id': Path('/proc/sys/kernel/random/boot_id').read_text().strip(),
           'collected_at': time.time(), 'uptime': float(Path('/proc/uptime').read_text().split()[0])}
    try:
        row.update(imports=imports(c['mount_name']), jobs=processes(), status='complete')
        row['connection_class'] = connection_class(row['imports'])
        if row['connection_class'] != 'HEALTHY':
            try:
                row['kernel_events'] = command(['journalctl', '-k', '--since=-15min', '--no-pager', '-n', '200', '--grep=Lustre|LNet'])[-20000:]
            except Exception as exc:
                row['kernel_events_unavailable'] = str(exc)[:500]
    except Exception as exc:
        row.update(status='UNKNOWN', reason=type(exc).__name__ + ': ' + str(exc)[:500])
    atomic(LOCAL/'snapshot.json', row)
    return row


def publish(c):
    row = read_json(LOCAL/'snapshot.json')
    if not re.fullmatch(r'[A-Za-z0-9_-]+', row['hostname']):
        raise ValueError('invalid hostname')
    # Publishing has its own service. A stuck NFS write cannot stop local probes.
    atomic(SHARED/'inbox'/(row['hostname']+'.json'), row)


def fields(line):
    return dict(re.findall(r'(\w+)=([^\s]+)', line))


def nodes():
    return {r['NodeName']: r for r in map(fields, command([SCONTROL, 'show', 'nodes', '--oneliner']).splitlines()) if 'NodeName' in r}


def active_jobs(node):
    rows = command(['/opt/slurm/bin/squeue', '-h', '-w', node, '-t', 'RUNNING,COMPLETING', '-o', '%A']).splitlines()
    if any(not r.strip().isdigit() for r in rows):
        raise ValueError('unsupported Slurm job identity')
    return set(r.strip() for r in rows)


def journal(event):
    event = {'recorded_at': time.time(), **event}
    # Immutable incident/action files are never rotated away automatically.
    atomic(LOCAL/'events'/('%d-%s.json' % (time.time_ns(), uuid.uuid4().hex)), event)


def stable(previous, row, allocated):
    if (not previous or previous.get('status') != 'complete' or previous['boot_id'] != row['boot_id']
            or previous.get('observer_revision') != OBSERVER_REVISION
            or row.get('observer_revision') != OBSERVER_REVISION):
        return []
    common_targets = {k for k, v in row['imports'].items() if v == 'DISCONN'
                      and previous['imports'].get(k) == 'DISCONN'}
    if not common_targets:
        return []
    result = []
    for jid in allocated:
        now = row['jobs'].get(jid)
        old = previous['jobs'].get(jid)
        if not now or not old:
            continue
        # A sibling can exit, log progress, or keep consuming CPU while this
        # thread remains blocked. Aggregate job counters are telemetry only.
        old_tasks = {(p['pid'], p['tid'], p['start_ticks']): p for p in old['blocked']}
        for p in now['blocked']:
            prior = old_tasks.get((p['pid'], p['tid'], p['start_ticks']))
            if (prior and p['cpu_ticks'] == prior['cpu_ticks']
                    and p['wait_channel'] not in ('', '0')
                    and p['wait_channel'] == prior['wait_channel']):
                for target in common_targets:
                    result.append('%s:%s:%s:%s:%s' % (jid, p['pid'], p['tid'], p['start_ticks'], target))
    return sorted(result)


def reserve(name, node):
    command([SCONTROL, 'create', 'reservation', 'ReservationName='+name, 'Nodes='+node,
             'Users=root', 'StartTime=now', 'Duration=INFINITE', 'Flags=MAINT,IGNORE_JOBS'])


def delete_reservation(name):
    command([SCONTROL, 'delete', 'ReservationName='+name])


def target_states(snapshot):
    """Client-specific import names normalize to the same FSx target identity."""
    result = {}
    for name, value in snapshot.get('imports', {}).items():
        match = re.search(r'-(OST[0-9A-Fa-f]+|MDT[0-9A-Fa-f]+)-', name)
        if match:
            result[match[1]] = value
    return result


def shared_outage(c, state, observed, now):
    disconnected = [name for name, e in observed.items()
                    if e.get('valid') and e.get('connection_class') == 'DISCONNECTED']
    held = [name for name, e in observed.items() if e.get('shared_hold')]
    incident = state.get('shared_incident')
    uncertain_fleet = any(not e.get('valid') for e in observed.values())
    if len(disconnected) < 2 and not incident and not (disconnected and uncertain_fleet):
        return None, disconnected
    if not incident:
        incident = {'started_at': now, 'targets': [], 'canary': None,
                    'phase': 'SHARED_UNRESOLVED'}
        journal({'event': 'shared_outage_opened', 'nodes': disconnected})
    targets = set(incident['targets'])
    for name in disconnected:
        targets.update(k for k, v in target_states(observed[name]['snapshot']).items() if v == 'DISCONN')
    incident['targets'] = sorted(targets)
    witnesses = {target: [] for target in targets}
    try:
        head = target_states({'imports': imports(c['mount_name'])})
        incident['head_imports'] = head
        incident.pop('head_error', None)
        for target in targets:
            if head.get(target) == 'FULL':
                witnesses[target].append('headnode')
    except Exception as exc:
        incident['head_error'] = str(exc)[:500]
    for name, entry in observed.items():
        if not entry.get('valid'):
            continue
        values = target_states(entry['snapshot'])
        for target in targets:
            if values.get(target) == 'FULL':
                witnesses[target].append(name)
    # FULL is positive connection evidence; IDLE alone is not a witness for
    # destructive shared-outage decisions. It remains healthy for ordinary use.
    reachable = bool(targets) and all(witnesses.values())
    canary = incident.get('canary')
    if canary and canary['outcome'] == 'PENDING':
        current = observed.get(canary['node'], {})
        snap = current.get('snapshot', {})
        if (current.get('valid') and snap.get('instance_id') != canary['instance_id']
                and current.get('connection_class') == 'HEALTHY'):
            if (canary.get('healthy_boot') != snap['boot_id']
                    or snap['collected_at']-canary.get('healthy_last_at', 0) > c['stale_seconds']):
                canary.update(healthy_boot=snap['boot_id'], healthy_since=snap['collected_at'])
            elif snap['collected_at']-canary['healthy_since'] >= c['confirm_seconds']:
                canary['outcome'] = 'HEALTHY'
            canary['healthy_last_at'] = snap['collected_at']
        else:
            canary.pop('healthy_boot', None)
            canary.pop('healthy_since', None)
            canary.pop('healthy_last_at', None)
            if now-canary['requested_at'] >= c['canary_timeout_seconds']:
                canary['outcome'] = 'NO_HEALTHY_REPLACEMENT_OBSERVED'
    old_phase = incident['phase']
    if not disconnected and not held and all(e.get('valid') and e.get('connection_class') == 'HEALTHY' for e in observed.values()):
        journal({'event': 'shared_outage_closed', 'incident': incident})
        state['shared_incident'] = None
        return None, disconnected
    if now-incident['started_at'] >= c['shared_stop_after_seconds'] and not (reachable and canary and canary['outcome'] == 'HEALTHY'):
        incident['phase'] = 'COST_CONTAINMENT'
    elif canary and canary['outcome'] == 'HEALTHY':
        incident['phase'] = 'GRADUAL_RECOVERY' if reachable else 'SHARED_UNRESOLVED'
    elif canary:
        incident['phase'] = 'WAITING_FOR_CANARY'
    else:
        incident['phase'] = 'CLIENT_FAULTS' if reachable else 'SHARED_UNRESOLVED'
    incident.update(witnesses=witnesses, targets_reachable=reachable,
                    stop_deadline=incident['started_at']+c['shared_stop_after_seconds'])
    if incident['phase'] != old_phase:
        journal({'event': 'shared_outage_phase', 'incident': incident})
    state['shared_incident'] = incident
    return incident, disconnected


def evaluate(c):
    state_path = LOCAL/'state.json'
    state = read_json(state_path, AGGREGATE_MAX_BYTES)
    # Compact old oversized aggregates without dropping reservations/incidents.
    for old in state.get('nodes', {}).values():
        if old.get('snapshot'):
            old['snapshot'] = compact_snapshot(old['snapshot'])
        old['candidates'] = {key: value for key, value in old.get('candidates', {}).items()
                             if any(key.startswith('%s:%s:%s:%s:' % (jid, t['pid'], t['tid'], t['start_ticks']))
                                    for jid, j in (old.get('snapshot') or {}).get('jobs', {}).items()
                                    for t in j.get('blocked', []))}
    now = time.time()
    topology = nodes()
    selected = {}
    for name, node in topology.items():
        # CLOUD and an assigned IP distinguish compute nodes from placeholders.
        if 'CLOUD' not in node.get('State', '') or not re.fullmatch(r'[A-Za-z0-9_-]+', name):
            continue
        try:
            ipaddress.ip_address(node['NodeAddr'])
        except ValueError:
            continue
        selected[name] = node
    observed = {}
    for name, old in state['nodes'].items():
        if name not in selected and old.get('reservation'):
            # Only a prior DOWN intent authorizes removal during replacement.
            if old.get('replacement_requested') and not old.get('shared_hold') and c['mode'] == 'recover':
                journal({'event': 'retired_node_reservation_cleanup', 'node': name, 'reservation': old['reservation']})
                delete_reservation(old['reservation'])
                old.update(reservation=None, reserved_at=None)
            else:
                observed[name] = {**old, 'phase': 'UNKNOWN', 'fresh': False, 'valid': False,
                                  'reason': 'quarantined node no longer has a live Slurm address'}
    for name, node in selected.items():
        previous = state['nodes'].get(name, {})
        if previous.get('replacement_requested') and not previous.get('shared_hold') and previous.get('reservation') and c['mode'] == 'recover':
            if 'DOWN' in node['State']:
                journal({'event': 'down_reservation_cleanup', 'node': name, 'reservation': previous['reservation']})
                delete_reservation(previous['reservation'])
                previous.update(reservation=None, reserved_at=None)
        entry = {'phase': 'UNKNOWN', 'candidates': {}, 'reservation': previous.get('reservation'),
                 'snapshot': previous.get('snapshot'),
                 'reserved_at': previous.get('reserved_at'), 'replacement_requested': previous.get('replacement_requested'),
                 'shared_hold': previous.get('shared_hold', False),
                 'fresh': False, 'valid': False}
        try:
            row = read_json(SHARED/'inbox'/(name+'.json'))
            row = compact_snapshot(row)
            if (row['schema'] != SCHEMA or row['cluster'] != c['cluster'] or row['mount_name'] != c['mount_name']
                    or row['hostname'] != name or row['private_ip'] != node['NodeAddr']
                    or row['instance_id'] != node.get('InstanceId')
                    or not re.fullmatch(r'i-[0-9a-f]+', row['instance_id'])
                    or not 0 <= now-row['collected_at'] <= c['stale_seconds']
                    or row.get('observer_revision') != OBSERVER_REVISION
                    or row['status'] != 'complete'):
                raise ValueError('stale, incomplete or mismatched observation')
            entry['snapshot'] = row
            entry['fresh'] = True
            entry['valid'] = True
            old = previous.get('snapshot')
            if old and row['collected_at'] <= old['collected_at']:
                # Re-reading the same sample must not advance confirmation/grace.
                entry = {**previous, 'fresh': False, 'valid': True}
                observed[name] = entry
                continue
            contiguous = old and 0 < row['collected_at']-old['collected_at'] <= c['stale_seconds']
            same_boot = old and old['boot_id'] == row['boot_id'] and old['instance_id'] == row['instance_id']
            if old and not same_boot and not entry['reservation']:
                entry.update(replacement_requested=None, reserved_at=None)
            keys = stable(old if contiguous and same_boot else None, row, active_jobs(name))
            entry['candidates'] = {key: previous.get('candidates', {}).get(key, old['collected_at']) for key in keys}
            entry['connection_class'] = connection_class(row['imports'])
            entry['phase'] = 'SUSPECT' if keys else entry['connection_class']
            if keys and max(row['collected_at']-t for t in entry['candidates'].values()) >= c['confirm_seconds']:
                entry['phase'] = 'CONFIRMED'
            if entry['reservation'] and not entry['shared_hold'] and entry['phase'] == 'HEALTHY' and c['mode'] == 'recover':
                # Remove only this policy's recorded reservation; never RESUME nodes.
                journal({'event': 'release_reservation_intent', 'node': name, 'reservation': entry['reservation'], 'snapshot': row})
                delete_reservation(entry['reservation'])
                entry.update(reservation=None, reserved_at=None, replacement_requested=None)
        except Exception as exc:
            entry['valid'] = False
            entry['fresh'] = False
            entry['reason'] = type(exc).__name__+': '+str(exc)[:500]
        observed[name] = entry
    incident, disconnected = shared_outage(c, state, observed, now)
    reasons = []
    if any(not e.get('valid') for e in observed.values()):
        reasons.append('incomplete_fleet_evidence')
    if incident and incident['phase'] in ('SHARED_UNRESOLVED', 'WAITING_FOR_CANARY', 'COST_CONTAINMENT'):
        reasons.append(incident['phase'].lower())
    status = {'schema': SCHEMA, 'evaluated_at': now, 'mode': c['mode'], 'cluster': c['cluster'],
              'observer_revision': OBSERVER_REVISION,
              'circuit_breaker': bool(reasons), 'circuit_breaker_reasons': reasons,
              'shared_incident': incident, 'disconnected_nodes': disconnected, 'nodes': observed}
    state['nodes'] = observed
    atomic(state_path, state)
    atomic(LOCAL/'status.json', status)
    # Quarantine at the first fresh DISCONN observation, before stall confirmation.
    for name, entry in observed.items():
        if c['mode'] != 'recover':
            continue
        if entry.get('shared_hold'):
            # Retirements keep reservations so pending demand cannot churn nodes.
            # Only positive head/client target evidence releases these holds.
            if (incident and incident['targets_reachable'] and incident.get('canary')
                    and incident['canary']['outcome'] == 'HEALTHY'
                    and now-state['last_replacement_at'] >= c['cooldown_seconds']):
                journal({'event': 'release_shared_hold', 'node': name, 'reservation': entry['reservation']})
                delete_reservation(entry['reservation'])
                entry.update(shared_hold=False, reservation=None, reserved_at=None)
                state['last_replacement_at'] = now
                atomic(state_path, state)
            else:
                entry['phase'] = 'STOPPED_SHARED_OUTAGE'
            continue
        if not entry.get('fresh') or name not in selected:
            continue
        if entry.get('replacement_requested'):
            entry['phase'] = 'REPLACEMENT_REQUESTED'
            continue
        if entry.get('connection_class') != 'DISCONNECTED':
            continue
        if 'DOWN' in selected[name]['State'] or 'DRAIN' in selected[name]['State']:
            entry['phase'] = 'ALREADY_UNSCHEDULABLE'
            continue
        if not entry['reservation']:
            reservation = 'dyec-fsx-'+uuid.uuid4().hex[:20]
            journal({'event': 'quarantine_intent', 'node': name, 'observation': entry, 'reservation': reservation})
            entry.update(reservation=reservation, reserved_at=now, phase='QUARANTINE_PENDING')
            atomic(state_path, state)
            reserve(reservation, name)
            entry['phase'] = 'QUARANTINED'
            journal({'event': 'quarantined', 'node': name, 'reservation': reservation})
    # One destructive node action per cooldown, with existing job/instance fences.
    for name, entry in observed.items():
        if (c['mode'] != 'recover' or not entry.get('fresh') or name not in selected
                or entry['phase'] != 'CONFIRMED' or entry.get('replacement_requested')
                or not entry.get('reservation') or entry.get('shared_hold')
                or now-entry['reserved_at'] < c['grace_seconds']):
            continue
        if 'DOWN' in selected[name]['State'] or 'DRAIN' in selected[name]['State']:
            entry['phase'] = 'ALREADY_UNSCHEDULABLE'
            continue
        retire = bool(incident and incident['phase'] == 'COST_CONTAINMENT')
        if retire and '-dy-' not in name:
            entry['phase'] = 'STATIC_NODE_REQUIRES_OPERATOR'
            continue
        if incident and not retire:
            canary = incident.get('canary')
            if canary and canary['outcome'] != 'HEALTHY':
                entry['phase'] = 'WAITING_FOR_CANARY'
                continue
            if not incident['targets_reachable'] and now-incident['started_at'] < c['shared_grace_seconds']:
                entry['phase'] = 'SHARED_OUTAGE_GRACE'
                continue
            if canary and not incident['targets_reachable']:
                entry['phase'] = 'SHARED_OUTAGE_GRACE'
                continue
        if now-state['last_replacement_at'] < c['cooldown_seconds']:
            entry['phase'] = 'RATE_LIMITED'
            continue
        current = nodes()[name]
        if (current['NodeAddr'] != entry['snapshot']['private_ip']
                or current.get('InstanceId') != entry['snapshot']['instance_id'] or 'DOWN' in current['State']):
            entry['phase'] = 'IDENTITY_OR_STATE_CHANGED'
            continue
        reservation = fields(command([SCONTROL, 'show', 'reservation', entry['reservation'], '--oneliner']))
        if reservation.get('Nodes') != name or 'MAINT' not in reservation.get('Flags', ''):
            raise ValueError('policy reservation missing or changed')
        affected_jobs = [command([SCONTROL, 'show', 'job', jid, '--oneliner']) for jid in sorted(active_jobs(name))]
        action = 'stop_shared_outage' if retire else 'replace'
        journal({'event': 'replacement_intent', 'action': action, 'node': name, 'observation': entry,
                 'affected_jobs': affected_jobs, 'node_record': current, 'incident': incident,
                 'authorization': c['recovery_authorization'],
                 'effect': 'Slurm DOWN interrupts node jobs; ParallelCluster owns instance removal'})
        entry.update(replacement_requested=now, shared_hold=retire)
        state['last_replacement_at'] = now
        if incident and not retire and not incident.get('canary'):
            incident['canary'] = {'node': name, 'instance_id': entry['snapshot']['instance_id'],
                                  'requested_at': now, 'outcome': 'PENDING'}
            incident['phase'] = 'WAITING_FOR_CANARY'
        atomic(state_path, state)
        command([SCONTROL, 'update', 'NodeName='+name, 'State=DOWN', 'Reason=DYEC_sustained_Lustre_fault'])
        down = nodes()[name]
        if 'DOWN' not in down['State']:
            raise ValueError('DOWN transition not observed; reservation retained')
        if not retire:
            delete_reservation(entry['reservation'])
            entry.update(reservation=None, reserved_at=None)
        entry['phase'] = 'STOPPED_SHARED_OUTAGE' if retire else 'REPLACEMENT_REQUESTED'
        journal({'event': 'replacement_requested', 'action': action, 'node': name,
                 'instance_id': entry['snapshot']['instance_id']})
        break
    state['nodes'] = observed
    atomic(state_path, state)
    status['nodes'] = observed
    status['shared_incident'] = incident
    if incident and incident['phase'] == 'WAITING_FOR_CANARY':
        status['circuit_breaker'] = True
        if 'waiting_for_canary' not in status['circuit_breaker_reasons']:
            status['circuit_breaker_reasons'].append('waiting_for_canary')
    atomic(LOCAL/'status.json', status)
    return status


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('action', choices=('probe', 'publish', 'evaluate', 'status', 'enable', 'disable', 'retry-shared'))
    parser.add_argument('--acknowledge', default='')
    parser.add_argument('--expected-cluster')
    parser.add_argument('--node')
    args = parser.parse_args()
    if os.geteuid() != 0:
        raise SystemExit('health service requires targeted sudo/root service authority')
    c = config()
    if args.expected_cluster is not None and args.expected_cluster != c['cluster']:
        raise ValueError('installed policy cluster differs from requested cluster')
    if args.action == 'status':
        status = read_json(LOCAL/'status.json', AGGREGATE_MAX_BYTES)
        age = time.time()-status.get('evaluated_at', 0)
        print(json.dumps({'configuration': c, 'status': status, 'status_age_seconds': age,
                          'observation_status': 'STALE' if age > c['stale_seconds'] else 'CURRENT'}, sort_keys=True))
        return
    if args.action == 'publish':
        publish(c)
        return
    # One native instance per node, including CLI configuration changes.
    with (LOCAL/'service.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if args.action == 'retry-shared':
            if c['role'] != 'HeadNode' or c['mode'] != 'recover' or args.acknowledge != ACK:
                raise ValueError('shared retry requires headnode recover mode and explicit acknowledgement')
            state = read_json(LOCAL/'state.json', AGGREGATE_MAX_BYTES)
            incident = state.get('shared_incident')
            entry = state['nodes'].get(args.node)
            if not incident or not entry or not entry.get('shared_hold') or not entry.get('reservation'):
                raise ValueError('exact node must have a policy-owned shared-outage hold')
            head = target_states({'imports': imports(c['mount_name'])})
            if not incident['targets'] or any(head.get(t) != 'FULL' for t in incident['targets']):
                raise ValueError('headnode must have FULL connections to all incident targets before a canary retry')
            reservation = fields(command([SCONTROL, 'show', 'reservation', entry['reservation'], '--oneliner']))
            if reservation.get('Nodes') != args.node or 'MAINT' not in reservation.get('Flags', ''):
                raise ValueError('policy reservation missing or changed')
            now = time.time()
            journal({'event': 'shared_canary_retry_intent', 'node': args.node,
                     'incident': incident, 'authorization': args.acknowledge})
            incident.update(started_at=now, phase='WAITING_FOR_CANARY', canary={
                'node': args.node, 'instance_id': entry['snapshot']['instance_id'],
                'requested_at': now, 'outcome': 'PENDING'})
            atomic(LOCAL/'state.json', state)
            delete_reservation(entry['reservation'])
            entry.update(shared_hold=False, reservation=None, reserved_at=None)
            atomic(LOCAL/'state.json', state)
            print(json.dumps({'node': args.node, 'action': 'shared_canary_released',
                              'other_holds_preserved': True, 'instance_creation': 'ParallelCluster demand-driven'}))
            return
        if args.action in ('enable', 'disable'):
            if c['role'] != 'HeadNode':
                raise ValueError('policy mode changes belong on the headnode')
            if args.action == 'enable' and args.acknowledge != ACK:
                raise ValueError('explicit destructive recovery acknowledgement required: '+ACK)
            c['mode'] = 'recover' if args.action == 'enable' else 'disabled'
            c['recovery_authorization'] = args.acknowledge if args.action == 'enable' else ''
            journal({'event': 'policy_mode_changed', 'mode': c['mode'], 'authorization': c['recovery_authorization']})
            atomic(CONFIG, c)
            print(json.dumps({'mode': c['mode'], 'existing_reservations_preserved': True}))
            return
        if args.action == 'probe':
            if c['role'] != 'ComputeFleet':
                raise ValueError('compute probe invoked on non-compute node')
            probe(c)
        elif args.action == 'evaluate':
            if c['role'] != 'HeadNode':
                raise ValueError('evaluator invoked on non-headnode')
            if c['mode'] != 'disabled':
                evaluate(c)


if __name__ == '__main__':
    try:
        main()
    except Exception as exc:
        print(json.dumps({'status': 'UNKNOWN', 'error': type(exc).__name__+': '+str(exc)[:1000]}))
        raise SystemExit(1)
