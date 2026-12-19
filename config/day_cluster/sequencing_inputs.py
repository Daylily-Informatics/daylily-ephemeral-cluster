#!/usr/bin/env python3
"""Node-local read-only sequencing projection and privileged bounded HSM release.

Installed root-owned by cluster bootstrap. No AWS calls, data reads, or recursive
permission changes. The private view is never a workflow input path.
"""
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import time

PUBLIC = Path("/fsx/sequencing_run_data")
PRIVATE_PARENT = Path("/run/daylily-sequencing-private")
PRIVATE = PRIVATE_PARENT / "data"
# The old name still protects prefixes marked by earlier DYEC releases.
CACHE_WRITEBACK_MARKERS = (".dyec_rw", ".atlas_rw")


def mounts():
    rows = []
    for line in Path("/proc/self/mountinfo").read_text().splitlines():
        left, right = line.split(" - ", 1)
        fields = left.split()
        decode = lambda value: re.sub(r"\\([0-7]{3})", lambda m: chr(int(m[1], 8)), value)
        rows.append(dict(device=fields[2], root=decode(fields[3]),
                         path=Path(decode(fields[4])), options=fields[5].split(","),
                         propagation=fields[6:],
                         kind=right.split()[0], source=right.split()[1]))
    return rows


def exact(rows, path):
    matches = [r for r in rows if r["path"] == path]
    if len(matches) != 1:
        observed = [{**r, "path": str(r["path"])} for r in rows
                    if r["path"] in (Path("/fsx"), PUBLIC, PRIVATE)]
        raise RuntimeError(f"Expected one mount at {path}; found {len(matches)}; "
                           f"sequencing mountinfo={json.dumps(observed, sort_keys=True)}")
    return matches[0]


def verify(*, require_receipt=True):
    rows = mounts()
    fsx, public, private = [exact(rows, p) for p in (Path("/fsx"), PUBLIC, PRIVATE)]
    if (fsx["kind"] != "lustre" or public["kind"] != "lustre" or private["kind"] != "lustre"
            or len({r["device"] for r in (fsx, public, private)}) != 1
            or len({r["source"] for r in (fsx, public, private)}) != 1
            or fsx["root"] != "/" or public["root"] != "/sequencing_run_data"
            or private["root"] != public["root"]
            or "ro" not in public["options"] or "rw" not in private["options"]
            or any(field.startswith(("shared:", "master:", "propagate_from:"))
                   for row in (public, private) for field in row.get("propagation", []))):
        raise RuntimeError("Sequencing mount identity or read-only/private-view contract mismatch")
    parent = PRIVATE_PARENT.lstat()
    if (PRIVATE_PARENT.resolve(strict=True) != PRIVATE_PARENT or parent.st_uid != 0
            or stat.S_IMODE(parent.st_mode) != 0o700):
        raise RuntimeError("Private sequencing view parent must be root-owned mode 0700")
    identity = {"fsx_source": fsx["source"], "device": fsx["device"], "input_root": public["root"]}
    if require_receipt:
        receipt = PRIVATE_PARENT / "bootstrap.json"
        if receipt.is_symlink() or receipt.stat().st_uid != 0:
            raise RuntimeError("Unsafe bootstrap receipt")
        if json.loads(receipt.read_text()) != identity:
            raise RuntimeError("Bootstrap receipt does not match the mounted filesystem")
    return {"path": str(PUBLIC), "private_view_verified": True,
            "read_only_enforced": True, "fsx_source": fsx["source"], "device": fsx["device"]}


def setup():
    deadline = time.monotonic() + 7200
    while not PUBLIC.is_dir():
        if time.monotonic() >= deadline:
            raise RuntimeError("Sequencing DRA path is still absent after 7200 seconds; preserve cluster and inspect")
        time.sleep(30)
    if PUBLIC.resolve(strict=True) != PUBLIC:
        raise RuntimeError("Sequencing path must not be a symlink")
    fsx = exact(mounts(), Path("/fsx"))
    if fsx["kind"] != "lustre" or fsx["root"] != "/":
        raise RuntimeError("/fsx must be the exact Lustre root mount")
    if PRIVATE_PARENT.exists():
        st = PRIVATE_PARENT.lstat()
        if PRIVATE_PARENT.is_symlink() or st.st_uid != 0 or stat.S_IMODE(st.st_mode) != 0o700:
            raise RuntimeError("Unsafe private mount parent")
    else:
        PRIVATE_PARENT.mkdir(mode=0o700)
    PRIVATE.mkdir(mode=0o700, exist_ok=True)
    if PRIVATE.resolve(strict=True) != PRIVATE:
        raise RuntimeError("Private mount path must not be a symlink")
    rows = mounts()
    existing = [r for r in rows if r["path"] in (PUBLIC, PRIVATE)]
    if existing:
        # Existing or partially configured views must prove the full receipt;
        # never repair an unknown mount stack by adding another bind.
        return verify()
    # A bind inherits the source's shared peer group. Isolate the public view
    # before making its second alias, or mounting over the source can propagate
    # onto the writable alias and stack unexpected mounts at the private path.
    subprocess.run(["mount", "--bind", str(PUBLIC), str(PUBLIC)], check=True)
    subprocess.run(["mount", "--make-private", str(PUBLIC)], check=True)
    subprocess.run(["mount", "--bind", str(PUBLIC), str(PRIVATE)], check=True)
    subprocess.run(["mount", "--make-private", str(PRIVATE)], check=True)
    subprocess.run(["mount", "-o", "remount,bind,ro", str(PUBLIC)], check=True)
    result = verify(require_receipt=False)
    receipt = PRIVATE_PARENT / "bootstrap.json"
    if receipt.is_symlink():
        raise RuntimeError("Unsafe bootstrap receipt")
    receipt.write_text(json.dumps({"fsx_source": result["fsx_source"], "device": result["device"],
                                   "input_root": "/sequencing_run_data"}))
    receipt.chmod(0o600)
    return verify()


def release(paths):
    if not paths or len(paths) > 1 or sum(len(os.fsencode(p)) + 1 for p in paths) > 32768:
        raise ValueError("Release requires a bounded request of exactly one input file")
    verify()
    rows = mounts()
    private_paths = []
    for raw in paths:
        path = Path(raw)
        if ".." in path.parts or not path.is_absolute():
            raise ValueError("Invalid sequencing path")
        relative = path.relative_to(PUBLIC)
        if not relative.parts:
            raise ValueError("HSM release requires files, not the root")
        target = PRIVATE / relative
        for ancestor in (path.parent, *path.parent.parents):
            if ancestor == PUBLIC.parent:
                break
            if any(os.path.lexists(ancestor / marker) for marker in CACHE_WRITEBACK_MARKERS):
                raise ValueError("Writable marker in sequencing inputs")
        if path.resolve(strict=True) != path or target.resolve(strict=True) != target:
            raise ValueError("Symlinks cannot be released")
        for value, expected in ((path, PUBLIC), (target, PRIVATE)):
            covering = max((r for r in rows if value == r["path"] or r["path"] in value.parents),
                           key=lambda r: len(r["path"].parts))
            if covering["path"] != expected:
                raise ValueError("Unexpected nested mount")
        st, public_st = target.lstat(), path.lstat()
        if (not stat.S_ISREG(st.st_mode) or st.st_nlink != 1
                or (st.st_dev, st.st_ino) != (public_st.st_dev, public_st.st_ino)):
            raise ValueError("Only identical single-link regular input files may be released")
        private_paths.append(str(target))
    subprocess.run(["lfs", "hsm_release", *private_paths], check=True, timeout=120)
    return {"files_accepted": len(private_paths)}


if __name__ == "__main__":
    try:
        if os.geteuid() != 0:
            raise PermissionError("Run through the privileged DYEC input helper")
        action = sys.argv[1]
        if action == "setup" and len(sys.argv) == 2:
            result = setup()
        elif action == "check" and len(sys.argv) == 2:
            result = verify()
        elif action == "release":
            result = release(sys.argv[2:])
        else:
            raise ValueError("Expected setup, check, or release <files...>")
        print(json.dumps(result))
    except Exception as exc:
        print(str(exc), file=sys.stderr)
        sys.exit(1)
