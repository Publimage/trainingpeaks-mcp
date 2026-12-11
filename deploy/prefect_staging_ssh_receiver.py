#!/usr/bin/python3
"""Read-only entry point for the dedicated Prefect staging SSH key."""

import os
import subprocess
import sys


STATUS_UNITS = (
    "ironman-prefect-server.service",
    "ironman-prefect-worker.service",
    "ironman-manager-staging-readback.service",
)


def main():
    if os.environ.get("SSH_ORIGINAL_COMMAND") != "status" or len(sys.argv) != 1:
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
