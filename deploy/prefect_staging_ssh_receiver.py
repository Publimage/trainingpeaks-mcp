#!/usr/bin/python3
"""Restricted entry point for the dedicated Prefect staging SSH key."""

import os
import re
import subprocess
import sys


STATUS_UNITS = (
    "ironman-prefect-server.service",
    "ironman-prefect-worker.service",
    "ironman-manager-staging-readback.service",
)


def main():
    command = os.environ.get("SSH_ORIGINAL_COMMAND")
    if len(sys.argv) == 1 and command == "receipt":
        return subprocess.run(
            [
                "/opt/ironman-manager-staging/venv/bin/python",
                "-B",
                "/usr/local/libexec/ironman-prefect-staging-receipt.py",
            ],
            cwd="/",
            env={
                "PATH": "/usr/bin:/bin",
                "LC_ALL": "C",
                "HOME": "/var/lib/ironman-stage-ops",
                "DO_NOT_TRACK": "1",
                "PREFECT_API_URL": "http://127.0.0.1:4200/api",
                "PYTHONPATH": "/opt/ironman-manager-staging/src-workos/src:/opt/ironman-manager-staging/src-workos",
            },
            check=False,
            timeout=30,
        ).returncode

    release = re.fullmatch(r"(deploy|rollback) ([0-9a-f]{64}) ([0-9a-f]{64})", command or "")
    prepare = re.fullmatch(r"(prepare) ([1-9][0-9]{0,9}) ([0-9a-f]{40}) ([0-9a-f]{64})", command or "")
    action = release or prepare
    if len(sys.argv) == 1 and action:
        return subprocess.run(
            ["/usr/bin/sudo", "-n", "/usr/local/libexec/ironman-prefect-staging-release.py",
             *action.groups()],
            cwd="/",
            env={"PATH": "/usr/bin:/bin", "LC_ALL": "C"},
            check=False,
            timeout=125,
        ).returncode

    if command != "status" or len(sys.argv) != 1:
        print("Operation denied", file=sys.stderr)
        return 64

    return subprocess.run(
        [
            "/usr/bin/systemctl",
            "show",
            "--no-pager",
            "--property=Id,ActiveState,SubState",
            *STATUS_UNITS,
        ],
        env={"PATH": "/usr/bin:/bin", "LC_ALL": "C"},
        check=False,
        timeout=15,
    ).returncode


if __name__ == "__main__":
    sys.exit(main())
