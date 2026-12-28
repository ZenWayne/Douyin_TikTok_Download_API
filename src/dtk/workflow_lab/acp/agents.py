"""Built-in ACP agent presets, PATH probing, and custom agent persistence.

Subprocesses are always launched via ``asyncio.create_subprocess_exec`` with an
explicit argument list, never through a shell. This module validates agent
definitions at the boundary and stores custom entries atomically on disk.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Final

from dtk.core.errors import InvalidParam, NotFound
from dtk.core.logging import get_logger

log = get_logger(__name__)

AGENT_ID_PATTERN: Final[re.Pattern[str]] = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
CUSTOM_AGENTS_FILENAME: Final[str] = "acp_agents.json"


@dataclass(frozen=True, slots=True)
class AcpAgentDefinition:
    """Declarative launch specification for a local ACP agent CLI."""

    id: str
    name: str
    command: str
    args: tuple[str, ...] = ()
    env: dict[str, str] = field(default_factory=dict)
    builtin: bool = False

    def to_storage_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "command": self.command,
            "args": list(self.args),
            "env": dict(self.env),
        }


@dataclass(frozen=True, slots=True)
class AcpAgentStatus:
    """Agent definition enriched with live local availability probe results."""

    agent: AcpAgentDefinition
    available: bool
    resolved_path: str | None

    def to_api_dict(self) -> dict[str, Any]:
        """Serialize for HTTP responses without exposing raw env values."""
        return {
            "id": self.agent.id,
            "name": self.agent.name,
            "command": self.agent.command,
            "args": list(self.agent.args),
            "env_keys": sorted(self.agent.env.keys()),
            "builtin": self.agent.builtin,
            "available": self.available,
            "resolved_path": self.resolved_path,
        }


BUILTIN_ACP_AGENTS: Final[tuple[AcpAgentDefinition, ...]] = (
    AcpAgentDefinition(
        id="agy",
        name="Antigravity (agy)",
        command="agy",
        args=("acp",),
        builtin=True,
    ),
    AcpAgentDefinition(
        id="gemini",
        name="Gemini CLI",
        command="gemini",
        args=("--acp",),
        builtin=True,
    ),
    AcpAgentDefinition(
        id="opencode",
        name="OpenCode",
        command="opencode",
        args=("acp",),
        builtin=True,
    ),
    AcpAgentDefinition(
        id="codex",
        name="Codex ACP",
        command="codex-acp",
        args=(),
        builtin=True,
    ),
    AcpAgentDefinition(
        id="claude-code",
        name="Claude Code ACP",
        command="claude-code-acp",
        args=(),
        builtin=True,
    ),
)

BUILTIN_AGENT_IDS: Final[frozenset[str]] = frozenset(a.id for a in BUILTIN_ACP_AGENTS)


def _reject_control_chars(value: str, *, field_name: str) -> str:
    if "\x00" in value or "\r" in value or "\n" in value:
        raise InvalidParam(
            f"{field_name} must not contain NUL or newline characters",
            details={"field": field_name},
        )
    return value


def validate_custom_agent(
    *,
    agent_id: str,
    name: str,
    command: str,
    args: list[str] | tuple[str, ...] | None = None,
    env: dict[str, str] | None = None,
) -> AcpAgentDefinition:
    """Validate and normalize a custom ACP agent definition."""
    clean_id = agent_id.strip()
    if not AGENT_ID_PATTERN.match(clean_id):
        raise InvalidParam(
            "agent id must match ^[a-z0-9][a-z0-9_-]{0,63}$",
            details={"field": "id"},
        )
    if clean_id in BUILTIN_AGENT_IDS:
        raise InvalidParam(
            "cannot override a built-in ACP agent preset",
            details={"field": "id", "agent_id": clean_id},
        )

    clean_name = _reject_control_chars(name.strip(), field_name="name")
    if not clean_name:
        raise InvalidParam("name must not be empty", details={"field": "name"})

    clean_command = _reject_control_chars(command.strip(), field_name="command")
    if not clean_command:
        raise InvalidParam("command must not be empty", details={"field": "command"})

    clean_args: list[str] = []
    for item in args or ():
        if not isinstance(item, str):
            raise InvalidParam("args entries must be strings", details={"field": "args"})
        if "\x00" in item:
            raise InvalidParam("args entries must not contain NUL bytes", details={"field": "args"})
        clean_args.append(item)

    clean_env: dict[str, str] = {}
    for key, val in (env or {}).items():
        if not isinstance(key, str) or not isinstance(val, str):
            raise InvalidParam("env keys and values must be strings", details={"field": "env"})
        clean_key = _reject_control_chars(key.strip(), field_name="env")
        if not clean_key or "=" in clean_key:
            raise InvalidParam("invalid environment variable name", details={"field": "env"})
        if "\x00" in val:
            raise InvalidParam("env values must not contain NUL bytes", details={"field": "env"})
        clean_env[clean_key] = val

    return AcpAgentDefinition(
        id=clean_id,
        name=clean_name,
        command=clean_command,
        args=tuple(clean_args),
        env=clean_env,
        builtin=False,
    )


def resolve_executable(command: str, *, path_env: str | None = None) -> str | None:
    """Resolve an executable from PATH or verify an explicit file path.

    Preserves symlinks (via ``os.path.abspath`` rather than ``Path.resolve``)
    so Python virtualenvs and version-manager shims keep their expected argv[0]
    and environment activation.
    """
    if not command:
        return None
    if os.path.sep in command or (os.path.altsep and os.path.altsep in command):
        candidate = Path(command)
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return os.path.abspath(str(candidate))
        return None
    found = shutil.which(command, path=path_env)
    return os.path.abspath(found) if found else None


def probe_agent(agent: AcpAgentDefinition, *, path_env: str | None = None) -> AcpAgentStatus:
    """Probe whether an agent's command is locally executable."""
    resolved = resolve_executable(agent.command, path_env=path_env)
    return AcpAgentStatus(
        agent=agent,
        available=resolved is not None,
        resolved_path=resolved,
    )


class AcpAgentStore:
    """Persistence and lookup registry for built-in and custom ACP agents."""

    def __init__(self, data_dir: str | Path) -> None:
        self._data_dir = Path(data_dir)
        self._file_path = self._data_dir / CUSTOM_AGENTS_FILENAME
        self._lock = asyncio.Lock()

    @property
    def file_path(self) -> Path:
        return self._file_path

    def _load_custom_sync(self) -> dict[str, AcpAgentDefinition]:
        if not self._file_path.exists():
            return {}
        try:
            raw = json.loads(self._file_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            log.warning("acp.agents.load_failed", path=str(self._file_path), error=str(exc))
            return {}
        if not isinstance(raw, list):
            return {}
        custom: dict[str, AcpAgentDefinition] = {}
        for entry in raw:
            if not isinstance(entry, dict):
                continue
            try:
                definition = validate_custom_agent(
                    agent_id=str(entry.get("id", "")),
                    name=str(entry.get("name", "")),
                    command=str(entry.get("command", "")),
                    args=entry.get("args") if isinstance(entry.get("args"), list) else [],
                    env=entry.get("env") if isinstance(entry.get("env"), dict) else {},
                )
            except InvalidParam:
                continue
            custom[definition.id] = definition
        return custom

    def _save_custom_sync(self, custom: dict[str, AcpAgentDefinition]) -> None:
        self._data_dir.mkdir(parents=True, exist_ok=True)
        payload = [custom[k].to_storage_dict() for k in sorted(custom)]
        serialized = json.dumps(payload, indent=2, ensure_ascii=True) + "\n"
        fd, tmp_name = tempfile.mkstemp(
            prefix=".acp_agents_",
            suffix=".tmp",
            dir=str(self._data_dir),
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(serialized)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp_name, self._file_path)
        except Exception:
            if os.path.exists(tmp_name):
                os.unlink(tmp_name)
            raise

    async def list_agents(self, *, path_env: str | None = None) -> list[AcpAgentStatus]:
        """List all built-in and custom agents with live availability probes."""
        async with self._lock:
            custom = self._load_custom_sync()
        ordered: list[AcpAgentDefinition] = list(BUILTIN_ACP_AGENTS)
        ordered.extend(custom[k] for k in sorted(custom))
        return [probe_agent(agent, path_env=path_env) for agent in ordered]

    async def get_agent(self, agent_id: str) -> AcpAgentDefinition:
        """Fetch an agent definition by id or raise NotFound."""
        for builtin in BUILTIN_ACP_AGENTS:
            if builtin.id == agent_id:
                return builtin
        async with self._lock:
            custom = self._load_custom_sync()
        found = custom.get(agent_id)
        if found is None:
            raise NotFound("ACP agent not found", details={"agent_id": agent_id})
        return found

    async def upsert_custom_agent(
        self,
        *,
        agent_id: str,
        name: str,
        command: str,
        args: list[str] | tuple[str, ...] | None = None,
        env: dict[str, str] | None = None,
        path_env: str | None = None,
    ) -> AcpAgentStatus:
        """Validate and persist a custom ACP agent definition."""
        definition = validate_custom_agent(
            agent_id=agent_id,
            name=name,
            command=command,
            args=args,
            env=env,
        )
        async with self._lock:
            custom = self._load_custom_sync()
            custom[definition.id] = definition
            self._save_custom_sync(custom)
        return probe_agent(definition, path_env=path_env)

    async def delete_custom_agent(self, agent_id: str) -> None:
        """Delete a custom ACP agent; refuse built-in presets."""
        if agent_id in BUILTIN_AGENT_IDS:
            raise InvalidParam(
                "built-in ACP agent presets cannot be deleted",
                details={"field": "agent_id", "agent_id": agent_id},
            )
        async with self._lock:
            custom = self._load_custom_sync()
            if agent_id not in custom:
                raise NotFound("ACP agent not found", details={"agent_id": agent_id})
            del custom[agent_id]
            self._save_custom_sync(custom)


__all__ = [
    "AGENT_ID_PATTERN",
    "BUILTIN_ACP_AGENTS",
    "BUILTIN_AGENT_IDS",
    "CUSTOM_AGENTS_FILENAME",
    "AcpAgentDefinition",
    "AcpAgentStatus",
    "AcpAgentStore",
    "probe_agent",
    "resolve_executable",
    "validate_custom_agent",
]
