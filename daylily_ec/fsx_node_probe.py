"""Standard-library-only, read-only Ubuntu probe transported by public DYEC."""
import json
import re
import socket
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path


def command(argv, limit=24000, blocked_only=False):
    try:
        result = subprocess.run(argv, capture_output=True, text=True, timeout=8)
        if blocked_only:
            result.stdout = "\n".join(line for line in result.stdout.splitlines()
                                      if len(line.split()) > 1 and line.split()[1].startswith("D"))
        return {"argv": argv, "exit_code": result.returncode,
                "stdout": result.stdout[:limit], "stderr": result.stderr[:2000],
                "truncated": len(result.stdout) > limit,
                "status": "complete" if result.returncode == 0 and len(result.stdout) <= limit else "unavailable"}
    except (OSError, subprocess.TimeoutExpired) as exc:
        return {"argv": argv, "status": "unavailable", "reason": type(exc).__name__}


def observe(mount):
    if not re.fullmatch(r"[A-Za-z0-9_-]+", mount):
        raise ValueError("invalid explicit Lustre mount name")
    started = time.monotonic()
    raw = {
        "mounts": command(["findmnt", "--json", "--types", "lustre", "--output", "SOURCE,TARGET,FSTYPE,OPTIONS"]),
        "client_counters": command(["sudo", "-n", "lctl", "get_param", f"llite.{mount}-*.stats"]),
        "osc_imports": command(["lctl", "get_param", f"osc.{mount}-*.import"]),
        "mdc_imports": command(["lctl", "get_param", f"mdc.{mount}-*.import"]),
        "slurm_config": command(["scontrol", "show", "config"], limit=64000),
        "jobs": command(["squeue", "--noheader", "--nodes", socket.gethostname().split(".")[0], "--format=%i|%j|%T|%M|%N"], limit=16000),
        "blocked_processes": command(["ps", "-eo", "pid=,stat=,wchan:40=,comm="], limit=32000, blocked_only=True),
        "recent_lustre_events": command(["sudo", "-n", "journalctl", "-k", "--since=-30min", "--no-pager", "-n", "1000", "--grep=Lustre|LNet"], limit=16000),
        "scratch_capacity": command(["df", "-B1", "/scratch"]),
    }
    # Do not retain unrelated Slurm configuration (e.g. accounting endpoints).
    slurm = raw["slurm_config"]
    slurm["stdout"] = "\n".join(line.strip() for line in slurm.get("stdout", "").splitlines()
                                   if re.match(r"\s*(AcctGatherFilesystemType|AcctGatherProfileType|JobAcctGatherFrequency|PluginDir)\s*=", line))
    configuration = dict(line.split("=", 1) for line in slurm["stdout"].splitlines() if "=" in line)
    configuration = {k.strip(): v.strip() for k, v in configuration.items()}
    directories = configuration.get("PluginDir", "").split(":")
    plugins = []
    for directory in directories[:16]:
        if not directory.startswith("/"):
            continue
        for filename in ("acct_gather_filesystem_lustre.so", "acct_gather_profile_hdf5.so"):
            path = Path(directory) / filename
            try:
                available = path.is_file() if Path(directory).is_dir() else None
                plugins.append({"path": str(path), "present": available})
            except OSError:
                plugins.append({"path": str(path), "present": None})
    processes = raw["blocked_processes"]
    processes["stdout"] = "\n".join(line for line in processes.get("stdout", "").splitlines()
                                       if len(line.split()) > 1 and line.split()[1].startswith("D"))
    states = []
    for name in ("osc_imports", "mdc_imports"):
        current = None
        for line in raw[name].get("stdout", "").splitlines():
            if re.match(r"^(osc|mdc)\..*\.import=$", line):
                current = line[:-1]
            match = re.match(r"\s*state:\s*([A-Z_]+)", line)
            if match:
                states.append({"source": current, "state": match[1]})
    counters = []
    source = None
    epoch = None
    for line in raw["client_counters"].get("stdout", "").splitlines():
        if line.startswith("llite.") and line.endswith(".stats="):
            source, epoch = line[:-1], None
        elif line.startswith("start_time"):
            epoch = line.split(None, 1)[-1]
        else:
            match = re.fullmatch(r"(\w+)\s+(\d+)\s+samples\s+\[(bytes|usecs?|reqs)\](?:\s+(\d+)\s+(\d+)\s+(\d+)(?:\s+\d+)?)?\s*", line)
            if match and source:
                name, count, unit, minimum, maximum, total = match.groups()
                counters.append({"source": source, "counter": name, "samples": int(count),
                                 "unit": unit, "sum": int(total) if total is not None else None,
                                 "counter_epoch": epoch})
    matching_mounts = []
    mount_error = None
    try:
        mounts = json.loads(raw["mounts"].get("stdout", ""))["filesystems"]
        pending = list(mounts)
        inspected = 0
        while pending:
            m = pending.pop()
            inspected += 1
            if inspected > 128:
                raise ValueError("mount table exceeds observation bound")
            pending.extend(m.get("children", []))
            if re.search(r":/" + re.escape(mount) + r"(?:\[|$)", m["source"]):
                matching_mounts.append(m)
    except (KeyError, ValueError, TypeError):
        mount_error = "mount_observation_unavailable"
    # Capacity probes target an observed exact mount only; no namespace traversal.
    if matching_mounts:
        target = min(matching_mounts, key=lambda m: len(m["target"]))["target"]
        raw["capacity"] = command(["lfs", "df", "-h", target])
        raw["inodes"] = command(["lfs", "df", "-i", target])
    reasons = []
    if not matching_mounts and raw["mounts"]["status"] == "complete" and not mount_error:
        reasons.append("selected_filesystem_not_mounted")
    transitional = {"NEW", "CONNECTING", "REPLAY", "REPLAY_LOCKS", "REPLAY_WAIT", "RECOVER", "EVICTED", "CLOSED"}
    for state in states:
        state["connection_class"] = (
            "DISCONNECTED" if state["state"] == "DISCONN" else
            "HEALTHY" if state["state"] in {"FULL", "IDLE"} else
            "TRANSITIONAL" if state["state"] in transitional else "UNKNOWN"
        )
    if any(s["connection_class"] == "DISCONNECTED" for s in states):
        reasons.append("lustre_import_DISCONN")
    if any(s["connection_class"] == "TRANSITIONAL" for s in states):
        reasons.append("lustre_import_connection_transition")
    if re.search(r"connection.*lost|not connected|timed? out|evict|disconnect", raw["recent_lustre_events"].get("stdout", ""), re.IGNORECASE):
        reasons.append("recent_lustre_error_observed_in_30m_log_window")
    complete = bool(matching_mounts and counters and states) and all(raw[k]["status"] == "complete" for k in ("mounts", "client_counters", "osc_imports", "mdc_imports"))
    missing = [k + "_unavailable" for k in ("mounts", "client_counters", "osc_imports", "mdc_imports") if raw[k]["status"] != "complete"]
    if any(s["connection_class"] == "UNKNOWN" for s in states):
        missing.append("unrecognized_lustre_import_state")
        complete = False
    if not counters:
        missing.append("no_supported_client_counters")
    if not states:
        missing.append("no_import_state_observations")
    boot = Path("/proc/sys/kernel/random/boot_id")
    return {"schema": "dyec.fsx.client.v1", "collected_at_utc": datetime.now(timezone.utc).isoformat(),
            "duration_seconds": time.monotonic() - started, "mount_name": mount,
            "node_boot_id": boot.read_text().strip() if boot.is_file() else None,
            "hostname": command(["hostname"]), "scope": "node_mount_shared",
            "measurement_status": "complete" if complete else "partial",
            "health": "DEGRADED" if reasons else "NO_OBSERVED_FAULT" if complete else "UNKNOWN",
            "reasons": reasons + missing, "mount_error": mount_error, "mounts": matching_mounts,
            "import_states": states, "counters": counters, "raw": raw,
            "profiling": {"configuration": configuration, "plugins": plugins,
                          "measurement_status": slurm["status"], "activation_performed": False},
            "disconnect_transition_count": None,
            "disconnect_note": "Endpoint observation; not an exhaustive failure count. Log access may be unavailable."}


if __name__ == "__main__":
    print("DYEC_FSX_CLIENT_V1_BEGIN")
    print(json.dumps(observe(sys.argv[1]), sort_keys=True))
    print("DYEC_FSX_CLIENT_V1_END")
