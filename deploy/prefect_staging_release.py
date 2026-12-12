#!/usr/bin/python3
"""Activate and roll back approved copies of the staging n8n ingress."""

import fcntl
import hashlib
import os
from pathlib import Path
import re
import socket
import stat
import subprocess
import sys
import tempfile
import time


SOURCE = Path("/opt/ironman-manager-staging/readback-lab/prefect_staging_n8n_ingress.py")
STATE = Path("/etc/ironman-release/n8n-readback")
UNIT = "ironman-manager-staging-readback.service"
DIGEST = re.compile(r"[0-9a-f]{64}")


def digest(content):
    return hashlib.sha256(content).hexdigest()


def trusted_file(path):
    metadata = path.lstat()
    if not stat.S_ISREG(metadata.st_mode) or metadata.st_uid != 0 or metadata.st_mode & 0o022:
        raise ValueError("File is not under administrative control")
    if metadata.st_size > 128 * 1024:
        raise ValueError("Unexpected source size")
    return path.read_bytes()


def replace(path, content, mode):
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as draft:
        temporary = Path(draft.name)
        try:
            os.fchmod(draft.fileno(), mode)
            draft.write(content)
            draft.flush()
            os.fsync(draft.fileno())
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)


def restart():
    for command in ("restart", "is-active"):
        subprocess.run(
            ["/usr/bin/systemctl", command, UNIT], check=True, timeout=30,
            env={"PATH": "/usr/bin:/bin", "LC_ALL": "C"},
        )
    listener = socket.inet_aton("172.18.0.1")[::-1].hex().upper() + ":222B"
    for _ in range(40):
        sockets = (line.split() for line in Path("/proc/net/tcp").read_text().splitlines()[1:])
        if any(fields[1] == listener and fields[3] == "0A" for fields in sockets):
            return
        time.sleep(0.5)
    raise TimeoutError("Staging listener did not bind")


def activate(source, state, operation, expected, target, *, read=trusted_file, check=restart):
    if operation not in ("deploy", "rollback") or not all(
        DIGEST.fullmatch(value) for value in (expected, target)
    ) or expected == target:
        raise ValueError("Invalid release request")

    before = read(source)
    if digest(before) != expected:
        raise ValueError("Active source differs from requested baseline")
    if operation == "rollback":
        replacement = read(state / "previous.py")
    else:
        replacement = read(state / "approved" / (target + ".py"))
    if digest(replacement) != target:
        raise ValueError("Release source does not match requested digest")
    compile(replacement, str(source), "exec")

    mode = stat.S_IMODE(source.stat().st_mode)
    # Record the current source before touching the runtime.
    replace(state / "recovery.py", before, 0o600)
    try:
        replace(source, replacement, mode)
        check()
        if digest(read(source)) != target:
            raise ValueError("Active file did not match the release")
        replace(state / "previous.py", before, 0o600)
    except Exception:
        replace(source, before, mode)
        check()
        raise
    print(operation + "_verified " + target)


def main(args):
    if os.geteuid() != 0 or socket.gethostname() != "ironman-prefect-staging" or len(args) != 3:
        return 64
    try:
        for directory in set(SOURCE.parents) | set(STATE.parents) | {STATE}:
            metadata = directory.lstat()
            if not stat.S_ISDIR(metadata.st_mode) or metadata.st_uid != 0 or metadata.st_mode & 0o022:
                raise ValueError("Unsafe release path")
        info = STATE.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o077:
            raise ValueError("Unsafe release state directory")
        with (STATE / "release.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            activate(SOURCE, STATE, *args)
    except (OSError, ValueError, SyntaxError, subprocess.SubprocessError) as error:
        print(f"Release stopped: {type(error).__name__}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
