"""Command line entry point for the cluster upgrade automation."""

from __future__ import annotations

import json
import os
import re
import subprocess

from scripts.cluster_upgrade.cli import Deps, main
from scripts.cluster_upgrade.forge import GiteaClient
from scripts.cluster_upgrade.model import RunStop

_TOPOLOGY_UNIT = "infrastructure/units/public/proxmox/talos-vms"
_CONTROLLER = "talos-controller-01"
_PLACEHOLDER = "<controller-ip>"
_APPLICATIONS = ("kubectl", "get", "applications", "-A", "-o", "json")
_LOCK_RELEASE_ERROR = "Error releasing the state lock"
_LOCK_LOCK_INFO = "failed to retrieve s3 lock info"
_LOCK_NO_SUCH_KEY = "NoSuchKey"
_APPLIED_UNIT = re.compile(r"cd (\S+) && terragrunt apply")


def controller_ip() -> str:
    """Read the controller address from the live topology outputs."""
    output = subprocess.check_output(
        [
            "terragrunt",
            "output",
            "-json",
            "ip_addresses",
            f"--working-dir={_TOPOLOGY_UNIT}",
        ],
        text=True,
    )
    return str(json.loads(output)[_CONTROLLER])


def shell_run(command: str, controller: str) -> int:
    """Run a runbook command in a shell with its controller address filled in.

    Stream stdout and stderr as the process writes them. Keep the same text
    for the lock-release check after the process exits.
    """
    if _PLACEHOLDER in command:
        command = command.replace(_PLACEHOLDER, controller)
    chunks: list[str] = []
    with subprocess.Popen(
        command,
        shell=True,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
    ) as process:
        assert process.stdout is not None
        for line in process.stdout:
            print(line, end="", flush=True)
            chunks.append(line)
        returncode = process.wait()
    output = "".join(chunks)
    unit = _APPLIED_UNIT.search(command)
    if (
        returncode != 0
        and unit is not None
        and _LOCK_RELEASE_ERROR in output
        and _LOCK_LOCK_INFO in output
        and _LOCK_NO_SUCH_KEY in output
        and _state_is_readable(unit.group(1))
    ):
        return 0
    return returncode


def _state_is_readable(unit: str) -> bool:
    """Return True when the unit state can be pulled from the backend."""
    result = subprocess.run(
        [
            "terragrunt",
            "state",
            "pull",
            f"--working-dir={unit}",
        ],
        text=True,
        capture_output=True,
        check=False,
    )
    return result.returncode == 0


def capture(command: str) -> str:
    """Return stdout from a command that prints version data."""
    result = subprocess.run(
        command, shell=True, text=True, capture_output=True, check=False
    )
    if result.returncode != 0:
        raise RunStop(f"command failed with {result.returncode}: {command}")
    return result.stdout


def read_health() -> str:
    """Return the Argo CD Application list as JSON."""
    return subprocess.check_output(_APPLICATIONS, text=True)


def bootstrap() -> int:
    """Build dependencies from the environment and run the upgrade."""
    missing = [
        name
        for name in ("FORGE_URL", "FORGE_TOKEN", "FORGE_REPO")
        if name not in os.environ
    ]
    if missing:
        print(f"{', '.join(missing)} is not set")
        return 1
    forge = GiteaClient(
        os.environ["FORGE_URL"],
        os.environ["FORGE_TOKEN"],
        os.environ["FORGE_REPO"],
    )
    controller = controller_ip()

    def run(command: str) -> int:
        return shell_run(command, controller)

    return main(
        Deps(
            forge=forge,
            run=run,
            capture=capture,
            read_health=read_health,
        )
    )


if __name__ == "__main__":
    raise SystemExit(bootstrap())
