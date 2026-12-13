"""Agent tools for project and environment management."""

import os
import re
import uuid
import json
from datetime import datetime
from typing import Optional

from app.core.config import settings
from app.services.ai.agent.tool_registry import Tool
from app.models.schemas import SECRET_MASK, _HEADER_NAME, _VARIABLE_NAME, check_base_url, check_environment_values
from app.services.storage import store



_LEGACY_SECRET_SEGMENTS = frozenset({
    "authorization", "apikey", "token", "secret", "password",
    "passwd", "cookie", "credential", "credentials", "bearer",
})
_LEGACY_SECRET_COMPOUNDS = (
    "api_key", "api-key", "access_key", "access-key",
    "private_key", "private-key", "auth_key", "auth-key",
    "auth_config", "auth-config",
    "client_secret", "client-secret",
)


def _is_legacy_secret_name(raw_name: str) -> bool:
    camel_split = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", raw_name)
    camel_split = re.sub(r"([A-Z]+)([A-Z][a-z])", r"\1_\2", camel_split)
    lowered = camel_split.lower()
    if any(comp in lowered for comp in _LEGACY_SECRET_COMPOUNDS):
        return True
    parts = [p for p in re.split(r"[^a-z0-9]+", lowered) if p]
    return any(p in _LEGACY_SECRET_SEGMENTS for p in parts)


def redact_project_dict(proj_obj) -> dict:
    """Dump a ProjectInfo to JSON-safe dict with legacy environment & environments secrets masked."""
    from app.models.schemas import SECRET_MASK

    dumped = proj_obj.model_dump(mode="json")
    known_secrets: set[str] = set()
    if proj_obj.environments and proj_obj.environments.environments:
        for env_cfg in proj_obj.environments.environments:
            for sk in (env_cfg.secret_keys or []):
                if isinstance(sk, str) and sk.strip():
                    known_secrets.add(sk.strip().lower())
    legacy_env = dumped.get("environment")
    if isinstance(legacy_env, dict):
        for map_key in ("headers", "variables"):
            mapping = legacy_env.get(map_key)
            if isinstance(mapping, dict):
                for k, v in list(mapping.items()):
                    raw_k = str(k).strip()
                    kl = raw_k.lower()
                    if v and (kl in known_secrets or _is_legacy_secret_name(raw_k)):
                        mapping[k] = SECRET_MASK
    envs_block = dumped.get("environments")
    if isinstance(envs_block, dict) and isinstance(envs_block.get("environments"), list):
        for env_item in envs_block["environments"]:
            if not isinstance(env_item, dict):
                continue
            for map_key in ("headers", "variables"):
                mapping = env_item.get(map_key)
                if isinstance(mapping, dict):
                    for k, v in list(mapping.items()):
                        raw_k = str(k).strip()
                        kl = raw_k.lower()
                        if v and (kl in known_secrets or _is_legacy_secret_name(raw_k)):
                            mapping[k] = SECRET_MASK
    return dumped


def _as_strings(values: Optional[dict]) -> dict:
    """JMeter headers and variables are strings; models often send 1000 or false."""
    return {str(k): v if isinstance(v, str) else json.dumps(v, ensure_ascii=False) for k, v in (values or {}).items()}


async def create_project(name: str, description: str = "", base_url: str = "", headers: dict = None, variables: dict = None) -> dict:
    """Create a new test project.

    Args:
        name: Project name.
        description: Project description.
        base_url: Base URL for the project's API.
        headers: Global headers for all requests.
        variables: Project-level variables.
    """
    str_headers = _as_strings(headers)
    str_variables = _as_strings(variables)
    try:
        base_url = check_base_url(base_url) or ""
        check_environment_values(str_variables, _VARIABLE_NAME, "变量")
        check_environment_values(str_headers, _HEADER_NAME, "请求头")
    except ValueError as exc:
        return {"error": str(exc)}

    project_id = str(uuid.uuid4())[:8]
    now = datetime.now()

    from app.models.schemas import ProjectInfo, ProjectEnvironment

    env = ProjectEnvironment(
        base_url=base_url,
        headers=str_headers,
        variables=str_variables,
    )

    from app.services.execution_lifecycle import default_environments
    project = ProjectInfo(
        id=project_id,
        name=name,
        description=description,
        environment=env,
        environments=default_environments(env),
        created_at=now,
        updated_at=now,
    )

    # A new ID is create-only: collisions and policy failures must not publish
    # cache entries or silently turn an existing project into a new project.
    from app.services.db_store import db_store as _db
    await _db.create_project({
        "id": project_id,
        "name": name,
        "description": description,
        "base_url": base_url,
        "environment_data": env.model_dump(),
        "environments_data": project.environments.model_dump(context={'reveal_secrets': True}),
        "created_at": now,
    })

    # Create project directory
    project_dir = os.path.join(settings.TEST_PLANS_DIR, project_id)
    store.set_project(project_id, project)
    os.makedirs(project_dir, exist_ok=True)

    return {
        "project_id": project_id,
        "name": name,
        "base_url": base_url,
        "test_plans_dir": project_dir,
        "message": f"Project '{name}' created with ID {project_id}",
    }


async def list_projects() -> dict:
    """List the projects in the app, with how many test plans each has."""
    counts: dict[str, int] = {}
    for plan in store.test_plans.values():
        counts[plan.project_id] = counts.get(plan.project_id, 0) + 1
    return {"projects": [{"id": pid, "name": project.name, "description": project.description,
                          "test_plan_count": counts.get(pid, 0)} for pid, project in store.projects.items()]}


async def get_project_info(project_id: str) -> dict:
    """Get a project's redacted environment, environments metadata, and test plans.

    Args:
        project_id: Project ID.
    """
    project = store.get_project(project_id)
    if project is None:
        return {"error": f"Project not found: {project_id}"}
    redacted = redact_project_dict(project)
    return {
        "id": project_id,
        "name": project.name,
        "description": project.description,
        "environment": redacted.get("environment") or {},
        "environments": redacted.get("environments"),
        "test_plans": [{"test_plan_id": plan.id, "name": plan.name, "jmx_path": plan.jmx_path}
                       for plan in store.test_plans.values() if plan.project_id == project_id],
    }


async def update_project_env(
    project_id: str,
    base_url: str = None,
    headers: dict = None,
    variables: dict = None,
) -> dict:
    """Update a project's environment configuration.

    Args:
        project_id: Project ID.
        base_url: New base URL.
        headers: New global headers.
        variables: New project variables.
    """
    if project_id not in store.projects:
        return {"error": f"Project not found: {project_id}"}

    try:
        if base_url is not None:
            base_url = check_base_url(base_url) or ""
        if headers is not None:
            check_environment_values(_as_strings(headers), _HEADER_NAME, "请求头")
        if variables is not None:
            check_environment_values(_as_strings(variables), _VARIABLE_NAME, "变量")
    except ValueError as exc:
        return {"error": str(exc)}

    proj = store.projects[project_id].model_copy(deep=True)
    if hasattr(proj, 'environment') and proj.environment:
        if base_url is not None:
            proj.environment.base_url = base_url
        def _merge_preserving_masked(existing: dict | None, incoming: dict) -> dict[str, str]:
            merged = dict(existing or {})
            for k, v in _as_strings(incoming).items():
                if v == SECRET_MASK and k in merged:
                    continue
                merged[k] = v
            return merged

        if headers is not None:
            proj.environment.headers = _merge_preserving_masked(proj.environment.headers, headers)
        if variables is not None:
            proj.environment.variables = _merge_preserving_masked(proj.environment.variables, variables)
        # Runs apply the active environment, so that is where the change has to land too.
        from app.services.execution_lifecycle import active_environment
        _, active = active_environment(proj)
        if active is not None:
            if base_url is not None:
                active.base_url = base_url
            if headers is not None:
                active.headers = _merge_preserving_masked(active.headers, headers)
            if variables is not None:
                active.variables = _merge_preserving_masked(active.variables, variables)
        proj.updated_at = datetime.now()
        from app.services.db_store import db_store as _db
        env_data = proj.environment.model_dump()
        persisted = await _db.update_project(project_id, {
            "base_url": env_data.get("base_url", ""),
            "environment_data": env_data,
            "environments_data": (proj.environments.model_dump(context={'reveal_secrets': True})
                                  if proj.environments else None),
            "storage_version": proj.storage_version,
        })
        if persisted is None:
            raise LookupError(f'Project not registered: {project_id}')
        proj.storage_version = persisted.get('storage_version', proj.storage_version)
        store.set_project(project_id, proj)

    effective_base_url = (
        proj.environment.base_url
        if hasattr(proj, 'environment') and proj.environment
        else base_url
    )
    return {
        "project_id": project_id,
        "base_url": effective_base_url,
        "message": f"Environment updated for project {project_id}",
    }


# Tool definitions
project_tools = [
    Tool(
        name="create_project",
        description="Create a new test project with environment configuration.",
        parameters={
            "type": "object",
            "properties": {
                "name": {"type": "string", "description": "Project name"},
                "description": {"type": "string", "description": "Project description"},
                "base_url": {"type": "string", "description": "Base URL of the target API"},
                "headers": {"type": "object", "description": "Global request headers"},
                "variables": {"type": "object", "description": "Project-level variables"},
            },
            "required": ["name"],
        },
        handler=create_project,
        risk='draft',
    ),
    Tool(
        name="list_projects",
        description="List all test projects.",
        parameters={
            "type": "object",
            "properties": {},
        },
        handler=list_projects,
    ),
    Tool(
        name="get_project_info",
        description="Get detailed info about a specific project.",
        parameters={
            "type": "object",
            "properties": {
                "project_id": {"type": "string", "description": "Project ID"},
            },
            "required": ["project_id"],
        },
        handler=get_project_info,
    ),
    Tool(
        name="update_project_env",
        description="Update a project's environment (base URL, headers, variables).",
        parameters={
            "type": "object",
            "properties": {
                "project_id": {"type": "string", "description": "Project ID"},
                "base_url": {"type": "string", "description": "New base URL"},
                "headers": {"type": "object", "description": "New global headers"},
                "variables": {"type": "object", "description": "New project variables"},
            },
            "required": ["project_id"],
        },
        handler=update_project_env,
        risk='write',
    ),
]
