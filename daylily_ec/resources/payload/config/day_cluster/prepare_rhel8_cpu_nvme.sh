#!/bin/bash
# Explicit first-boot handoff from the qualified AMI's empty local RAID to
# ParallelCluster storage. Never run on a headnode or FPGA queue.
set -Eeuo pipefail
if [ "$#" -ne 3 ]; then
  echo 'Usage: prepare_rhel8_cpu_nvme.sh prepare|verify EXPECTED_AMI CPU_QUEUE' >&2
  exit 64
fi
. /etc/parallelcluster/cfnconfig
python3 - "$@" "${cfn_node_type:?}" "${cfn_scheduler_queue_name:?}" "${cfn_ephemeral_dir:?}" "$0" <<'PY'
import datetime
import hashlib
import json
import os
import pathlib
import re
import shutil
import subprocess
import sys

mode, expected_ami, queue, node_type, actual_queue, scratch, script = sys.argv[1:]
if mode not in ('prepare', 'verify') or os.getuid() != 0:
    raise SystemExit('Expected explicit prepare/verify mode and bootstrap root context')
if (node_type != 'ComputeFleet' or queue != actual_queue or scratch != '/scratch'
        or not re.fullmatch(r'i(96|128|192|384)nvme', queue)
        or not re.fullmatch(r'ami-[0-9a-f]+', expected_ami)):
    raise SystemExit('CPU NVMe handoff node, queue, AMI or mount contract mismatch')


def command(*argv):
    return subprocess.check_output(list(argv), universal_newlines=True).strip()


token = command('curl', '-fsS', '--connect-timeout', '2', '--max-time', '10',
                '-X', 'PUT', '-H', 'X-aws-ec2-metadata-token-ttl-seconds: 900',
                'http://169.254.169.254/latest/api/token')


def metadata(name):
    return command('curl', '-fsS', '--connect-timeout', '2', '--max-time', '10',
                   '-H', 'X-aws-ec2-metadata-token: ' + token,
                   'http://169.254.169.254/latest/meta-data/' + name)


ami = metadata('ami-id')
instance = metadata('instance-id')
boot = pathlib.Path('/proc/sys/kernel/random/boot_id').read_text().strip()
if ami != expected_ami or os.cpu_count() != int(re.fullmatch(r'i([0-9]+)nvme', queue).group(1)):
    raise SystemExit('Actual AMI or CPU count differs from the explicit queue')
if metadata('instance-type').startswith(('f1.', 'f2.')):
    raise SystemExit('FPGA instances are prohibited from CPU scratch handoff')

state_dir = pathlib.Path('/var/lib/daylily/cpu-nvme-handoff')
receipt_path = state_dir / (instance + '-' + boot + '.json')
helper = pathlib.Path('/opt/daylily/bin/prepare_rhel8_cpu_nvme.sh')
unit = pathlib.Path('/etc/systemd/system/handle_ephemeral.service')
vendor = pathlib.Path('/usr/libexec/handle_ephemeral.py')


def mounts():
    return json.loads(command('findmnt', '--json', '--list', '--output',
                              'TARGET,SOURCE,FSTYPE,MAJ:MIN'))['filesystems']


def instance_disks():
    disks = sorted({str(p.resolve()) for p in pathlib.Path('/dev/disk/by-id').glob('nvme*Instance_Storage*')})
    if not disks:
        raise RuntimeError('No explicit EC2 NVMe instance-store devices found')
    for disk in disks:
        if (not re.fullmatch(r'/dev/nvme[0-9]+n1', disk)
                or command('lsblk', '-dn', '-o', 'TYPE', disk) != 'disk'
                or ' '.join(command('lsblk', '-dn', '-o', 'MODEL', disk).split())
                != 'Amazon EC2 NVMe Instance Storage'):
            raise RuntimeError('Unexpected instance-store device: ' + disk)
        if list(pathlib.Path('/sys/class/block', pathlib.Path(disk).name).glob('*p[0-9]*')):
            raise RuntimeError('Partitioned instance store is not an approved vendor layout')
    # Root/boot ancestry must be disjoint from the complete instance-store set.
    for mount in mounts():
        if mount['target'] in ('/', '/boot', '/boot/efi'):
            source = mount['source']
            if not source.startswith('/dev/'):
                raise RuntimeError('Unexpected root/boot block source')
            ancestors = command('lsblk', '-s', '-r', '-n', '-p', '-o', 'NAME', source).splitlines()
            if set(disks).intersection(str(pathlib.Path(p.strip()).resolve()) for p in ancestors):
                raise RuntimeError('Instance-store selection overlaps root/boot')
    return disks


def save(receipt):
    receipt['observed_at'] = datetime.datetime.now(datetime.timezone.utc).isoformat()
    temporary = receipt_path.with_suffix('.tmp')
    with temporary.open('x') as handle:
        json.dump(receipt, handle, indent=2, sort_keys=True)
        handle.write('\n')
    temporary.chmod(0o600)
    os.replace(str(temporary), str(receipt_path))


def verify_ready(receipt):
    if (receipt['instance_id'] != instance or receipt['boot_id'] != boot
            or receipt['ami_id'] != ami or receipt['queue'] != queue
            or receipt['state'] not in ('handed_off', 'ready')
            or receipt['devices'] != instance_disks()
            or not unit.is_symlink() or os.readlink(str(unit)) != '/dev/null'):
        raise RuntimeError('Current node differs from its explicit storage handoff receipt')
    matches = [m for m in mounts() if m['target'] == '/scratch']
    lvm = pathlib.Path('/dev/vg.01/lv_ephemeral')
    if (len(matches) != 1 or matches[0]['fstype'] != 'ext4' or not lvm.exists()
            or pathlib.Path(matches[0]['source']).resolve() != lvm.resolve()):
        raise RuntimeError('Native ParallelCluster LVM is not mounted at /scratch')
    pvs = json.loads(command('pvs', '--reportformat', 'json', '-o', 'pv_name,vg_name'))
    members = sorted(str(pathlib.Path(row['pv_name'].strip()).resolve())
                     for row in pvs['report'][0]['pv'] if row['vg_name'].strip() == 'vg.01')
    if members != receipt['devices']:
        raise RuntimeError('Native scratch LVM contains unexpected physical devices')
    capacity = os.statvfs('/scratch')
    receipt.update(state='ready', scratch_source=matches[0]['source'],
                   scratch_total_bytes=capacity.f_blocks * capacity.f_frsize,
                   scratch_available_bytes=capacity.f_bavail * capacity.f_frsize)
    save(receipt)
    print(json.dumps(receipt, sort_keys=True))


if mode == 'verify':
    verify_ready(json.loads(receipt_path.read_text()))
    raise SystemExit(0)
if receipt_path.exists():
    # A repeated prepare may only verify a fully created, already-owned LVM.
    # Never replay a partial metadata-clearing operation.
    verify_ready(json.loads(receipt_path.read_text()))
    raise SystemExit(0)
if float(pathlib.Path('/proc/uptime').read_text().split()[0]) > 1800:
    raise SystemExit('First-boot storage handoff window expired')
if subprocess.run(['pgrep', '-x', 'slurmd'], stdout=subprocess.DEVNULL).returncode != 1:
    raise SystemExit('Scientific worker daemon exists; refusing storage handoff')
if (unit.is_symlink() or hashlib.sha256(unit.read_bytes()).hexdigest()
        != '751dfdc435ae4ac3261843791b087931631548b843d4e298f87f6270aba17db8'
        or hashlib.sha256(vendor.read_bytes()).hexdigest()
        != '59e293efb5ec41a971b4b82288c8d88f0f8d62fc90aa7f8151be9a10e9d6673f'):
    raise SystemExit('Vendor RAID unit/script differs from the reviewed qualified AMI')

# Stop only these known storage services before validating the final layout.
subprocess.run(['systemctl', 'stop', 'handle_ephemeral.service', 'setup-ephemeral.service'], check=True)
if command('systemctl', 'show', '--property=Restart', '--value', 'setup-ephemeral.service') != 'no':
    raise SystemExit('Native ephemeral unit has unexpected automatic restart behavior')
devices = instance_disks()
holders = {disk: sorted(p.name for p in pathlib.Path('/sys/class/block', pathlib.Path(disk).name, 'holders').iterdir())
           for disk in devices}
if all(len(v) == 1 for v in holders.values()) and len({v[0] for v in holders.values()}) == 1:
    md = next(iter(holders.values()))[0]
    if (not re.fullmatch(r'md[0-9]+', md)
            or pathlib.Path('/sys/class/block', md, 'md/level').read_text().strip() != 'raid0'
            or sorted('/dev/' + p.name for p in pathlib.Path('/sys/class/block', md, 'slaves').iterdir()) != devices):
        raise SystemExit('Unexpected RAID type or member set')
    device = '/dev/' + md
    layout = 'vendor-raid0'
elif len(devices) == 1 and holders[devices[0]] == []:
    # Explicit single-device vendor layout; no MD metadata operation is needed.
    device, layout = devices[0], 'vendor-single-instance-store'
else:
    raise SystemExit('Unexpected or partial vendor instance-store layout')
info = os.stat(device)
identity = '{}:{}'.format(os.major(info.st_rdev), os.minor(info.st_rdev))
matched = [m for m in mounts() if m['maj:min'] == identity]
if (len(matched) != 1 or matched[0]['target'] != '/ephemeral' or matched[0]['fstype'] != 'xfs'
        or pathlib.Path('/ephemeral').is_symlink() or any(m['target'] == '/scratch' for m in mounts())):
    raise SystemExit('Expected sole empty XFS vendor mount at /ephemeral')
for entry in pathlib.Path('/ephemeral').iterdir():
    if entry.name != 'lost+found' or entry.is_symlink() or not entry.is_dir() or any(entry.iterdir()):
        raise SystemExit('Vendor scratch is nonempty; refusing metadata clearing')

state_dir.mkdir(parents=True, mode=0o700, exist_ok=True)
receipt = dict(state='mutating', ami_id=ami, instance_id=instance, boot_id=boot,
               queue=queue, devices=devices, vendor_device=device, vendor_layout=layout,
               vendor_mount=matched[0], command_scope='first-boot empty instance-store handoff only')
save(receipt)
backup = state_dir / (instance + '-' + boot + '.vendor-unit')
with backup.open('xb') as handle:
    handle.write(unit.read_bytes())
backup.chmod(0o600)
helper.parent.mkdir(parents=True, exist_ok=True)
if helper.exists() or helper.is_symlink():
    raise SystemExit('Unexpected existing CPU storage helper')
shutil.copyfile(script, str(helper))
helper.chmod(0o700)
subprocess.run(['systemctl', 'disable', 'handle_ephemeral.service'], check=True)
mask = unit.with_name(unit.name + '.daylily-mask')
os.symlink('/dev/null', str(mask))
os.replace(str(mask), str(unit))
subprocess.run(['systemctl', 'daemon-reload'], check=True)
subprocess.run(['umount', '--', '/ephemeral'], check=True)
if layout == 'vendor-raid0':
    subprocess.run(['mdadm', '--stop', device], check=True)
    for disk in devices:
        if list(pathlib.Path('/sys/class/block', pathlib.Path(disk).name, 'holders').iterdir()):
            raise SystemExit('Instance-store holder remains after exact RAID stop')
    for disk in devices:
        subprocess.run(['mdadm', '--zero-superblock', disk], check=True)
receipt['state'] = 'handed_off'
save(receipt)
print(json.dumps(receipt, sort_keys=True))
# Original ParallelCluster config now creates/formats LVM at /scratch.
PY
