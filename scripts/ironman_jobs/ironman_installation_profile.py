"""Host-only portable coordinates for the existing IRONMAN deployment.

No runtime/service installation, execution, credential or authority migration.
Keep the existing reviewed YAML as template; never consume model/client input.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

DEFAULT_WORK_POOL = "ironman-prefect-staging-process"


def validate_work_pool(value: str) -> str:
    if type(value) is not str or re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", value) is None:
        raise PermissionError("PREFECT_WORK_POOL_PIN_INVALID")
    return value


@dataclass(frozen=True)
class InstallationProfile:
    work_pool_name: str
    source_directory: Path

    def __post_init__(self):
        validate_work_pool(self.work_pool_name)
        path = self.source_directory
        if not isinstance(path, Path) or not path.is_absolute() or ".." in path.parts:
            raise PermissionError("INSTALLATION_SOURCE_PATH_INVALID")

    @classmethod
    def from_host_file(cls, path: Path) -> InstallationProfile:
        from scripts.ironman_jobs.ironman_authorization import _json, read_host_file

        body = _json(read_host_file(path, 65536))
        if (type(body) is not dict or set(body) != {"schema", "work_pool_name", "source_directory"}
                or body["schema"] != "IRONMAN_INSTALLATION_PROFILE_V1"
                or type(body["source_directory"]) is not str):
            raise PermissionError("INSTALLATION_PROFILE_INVALID")
        return cls(body["work_pool_name"], Path(body["source_directory"]))

    def render_deployment(self, template_path: Path) -> dict:
        """Change two coordinates of the existing reviewed template, no deploy."""
        import yaml

        # The trusted host supplies a repository-reviewed template path.
        template = yaml.safe_load(template_path.read_text(encoding="utf-8"))
        if (
            type(template) is not dict
            or template.get("name") != "ironman-unified-changeset-v1"
            or template.get("build") != [] or template.get("push") != []
            or type(template.get("pull")) is not list or len(template["pull"]) != 1
            or type(template.get("deployments")) is not list or len(template["deployments"]) != 1
        ):
            raise PermissionError("INSTALLATION_TEMPLATE_INVALID")
        step = template["pull"][0]
        deployment = template["deployments"][0]
        if (
            type(step) is not dict or set(step) != {"prefect.deployments.steps.set_working_directory"}
            or type(step["prefect.deployments.steps.set_working_directory"]) is not dict
            or set(step["prefect.deployments.steps.set_working_directory"]) != {"directory"}
            or type(deployment) is not dict
            or deployment.get("entrypoint") != "scripts/ironman_jobs/ironman_unified_prefect_flow.py:unified_changeset_flow"
            or deployment.get("parameters") != {"mode": "preview"}
            or deployment.get("schedules") != []
            or type(deployment.get("work_pool")) is not dict
            or set(deployment["work_pool"]) != {"name", "work_queue_name", "job_variables"}
            or deployment["work_pool"]["work_queue_name"] is not None
            or deployment["work_pool"]["job_variables"] != {}
        ):
            raise PermissionError("INSTALLATION_TEMPLATE_INVALID")
        step["prefect.deployments.steps.set_working_directory"]["directory"] = str(self.source_directory)
        deployment["work_pool"]["name"] = self.work_pool_name
        return template
