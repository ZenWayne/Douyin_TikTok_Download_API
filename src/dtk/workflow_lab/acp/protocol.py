"""ACP (Agent Client Protocol) JSON-RPC 2.0 wire types and multimodal helpers.

Implements the data structures and prompt-block negotiation logic for ACP over
newline-delimited JSON-RPC 2.0 stdio streams.
"""

from __future__ import annotations

import base64
import json
import mimetypes
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final, Literal

from dtk.core.errors import InvalidParam

ACP_PROTOCOL_VERSION: Final[int] = 1
JSONRPC_VERSION: Final[str] = "2.0"

DeliveryMode = Literal["inline", "path_fallback"]
PermissionDecision = Literal["allow", "deny", "cancel"]


@dataclass(frozen=True, slots=True)
class PromptCapabilities:
    """Multimodal prompt capabilities advertised by an ACP agent."""

    image: bool = False
    audio: bool = False
    embedded_context: bool = False

    @classmethod
    def from_raw(cls, raw: Mapping[str, Any] | None) -> PromptCapabilities:
        if not isinstance(raw, Mapping):
            return cls()
        return cls(
            image=bool(raw.get("image", False)),
            audio=bool(raw.get("audio", False)),
            embedded_context=bool(raw.get("embeddedContext", False)),
        )

    def to_dict(self) -> dict[str, bool]:
        return {
            "image": self.image,
            "audio": self.audio,
            "embedded_context": self.embedded_context,
        }


@dataclass(frozen=True, slots=True)
class AgentCapabilities:
    """Top-level capabilities parsed from an ``initialize`` response."""

    load_session: bool = False
    prompt: PromptCapabilities = field(default_factory=PromptCapabilities)
    raw: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_raw(cls, raw: Mapping[str, Any] | None) -> AgentCapabilities:
        if not isinstance(raw, Mapping):
            return cls()
        return cls(
            load_session=bool(raw.get("loadSession", False)),
            prompt=PromptCapabilities.from_raw(raw.get("promptCapabilities")),
            raw=dict(raw),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "load_session": self.load_session,
            "prompt": self.prompt.to_dict(),
        }


@dataclass(frozen=True, slots=True)
class InitializeResult:
    """Structured result of an ACP ``initialize`` handshake."""

    protocol_version: int
    agent_info: dict[str, Any]
    capabilities: AgentCapabilities

    @classmethod
    def from_raw(cls, raw: Mapping[str, Any]) -> InitializeResult:
        version_raw = raw.get("protocolVersion", ACP_PROTOCOL_VERSION)
        try:
            protocol_version = int(version_raw)
        except (TypeError, ValueError):
            protocol_version = ACP_PROTOCOL_VERSION
        agent_info_raw = raw.get("agentInfo")
        agent_info = dict(agent_info_raw) if isinstance(agent_info_raw, Mapping) else {}
        capabilities = AgentCapabilities.from_raw(raw.get("agentCapabilities"))
        return cls(
            protocol_version=protocol_version,
            agent_info=agent_info,
            capabilities=capabilities,
        )


@dataclass(frozen=True, slots=True)
class HttpMcpServer:
    """HTTP MCP server descriptor injected into ``session/new``."""

    name: str
    url: str
    headers: tuple[tuple[str, str], ...] = ()

    def to_wire_dict(self) -> dict[str, Any]:
        return {
            "type": "http",
            "name": self.name,
            "url": self.url,
            "headers": [{"name": k, "value": v} for k, v in self.headers],
        }


@dataclass(frozen=True, slots=True)
class TextInput:
    """Plain text prompt block."""

    text: str


@dataclass(frozen=True, slots=True)
class ImageInput:
    """Image prompt block supplied as base64 data and/or a local file path."""

    mime_type: str
    data_b64: str | None = None
    file_path: Path | None = None


@dataclass(frozen=True, slots=True)
class AudioInput:
    """Audio prompt block supplied as base64 data and/or a local file path."""

    mime_type: str
    data_b64: str | None = None
    file_path: Path | None = None


PromptInput = TextInput | ImageInput | AudioInput


@dataclass(frozen=True, slots=True)
class PreparedPrompt:
    """Wire-ready ACP prompt blocks plus multimodal delivery metadata."""

    blocks: list[dict[str, Any]]
    delivery_mode: DeliveryMode
    fallback_reasons: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class AcpSessionEvent:
    """Normalized streaming event recorded for an ACP session."""

    seq: int
    session_id: str
    event_type: str
    payload: dict[str, Any]
    timestamp: str = field(default_factory=lambda: datetime.now(UTC).isoformat())

    def to_dict(self) -> dict[str, Any]:
        return {
            "seq": self.seq,
            "session_id": self.session_id,
            "event_type": self.event_type,
            "timestamp": self.timestamp,
            "payload": self.payload,
        }


@dataclass(frozen=True, slots=True)
class PermissionPolicy:
    """Auto-approval and timeout rules for ``session/request_permission``."""

    auto_approve_workspace: bool = True
    auto_approve_mcp_prefixes: tuple[str, ...] = ()
    timeout_seconds: float = 60.0


def encode_jsonrpc_line(payload: Mapping[str, Any]) -> bytes:
    """Serialize a JSON-RPC 2.0 object to a single NDJSON UTF-8 line."""
    return (json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")


def decode_jsonrpc_line(raw_line: bytes) -> dict[str, Any] | None:
    """Parse one NDJSON line into a dict, returning None for blank lines."""
    text = raw_line.decode("utf-8", errors="replace").strip()
    if not text:
        return None
    parsed = json.loads(text)
    if not isinstance(parsed, dict):
        raise ValueError("JSON-RPC message must be a JSON object")
    return parsed


def build_request(request_id: int | str, method: str, params: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "jsonrpc": JSONRPC_VERSION,
        "id": request_id,
        "method": method,
        "params": dict(params),
    }


def build_notification(method: str, params: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "jsonrpc": JSONRPC_VERSION,
        "method": method,
        "params": dict(params),
    }


def build_response(request_id: int | str, result: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "jsonrpc": JSONRPC_VERSION,
        "id": request_id,
        "result": dict(result),
    }


def build_error_response(
    request_id: int | str,
    code: int,
    message: str,
    data: Any = None,
) -> dict[str, Any]:
    err: dict[str, Any] = {"code": code, "message": message}
    if data is not None:
        err["data"] = data
    return {
        "jsonrpc": JSONRPC_VERSION,
        "id": request_id,
        "error": err,
    }


def _extension_for_mime(mime_type: str, default_ext: str) -> str:
    guessed = mimetypes.guess_extension(mime_type.split(";")[0].strip(), strict=False)
    if guessed:
        return guessed
    return default_ext


def _materialize_attachment(
    *,
    kind: Literal["image", "audio"],
    mime_type: str,
    data_b64: str | None,
    file_path: Path | None,
    cwd: Path,
) -> Path:
    if file_path is not None:
        return file_path.resolve()
    if data_b64 is None:
        raise InvalidParam(
            f"{kind} prompt block must provide either data_b64 or file_path",
            details={"field": kind},
        )
    raw_bytes = base64.b64decode(data_b64, validate=True)
    attach_dir = cwd.resolve() / ".acp_attachments"
    attach_dir.mkdir(parents=True, exist_ok=True)
    ext = _extension_for_mime(mime_type, ".bin")
    target = attach_dir / f"{kind}_{uuid.uuid4().hex[:12]}{ext}"
    target.write_bytes(raw_bytes)
    return target.resolve()


def _read_base64(
    *,
    kind: Literal["image", "audio"],
    data_b64: str | None,
    file_path: Path | None,
) -> str:
    if data_b64 is not None:
        return data_b64
    if file_path is None:
        raise InvalidParam(
            f"{kind} prompt block must provide either data_b64 or file_path",
            details={"field": kind},
        )
    return base64.b64encode(file_path.read_bytes()).decode("ascii")


def prepare_prompt_blocks(
    inputs: Sequence[PromptInput],
    *,
    capabilities: PromptCapabilities,
    cwd: Path,
) -> PreparedPrompt:
    """Convert typed prompt inputs into wire ACP blocks with graceful fallback.

    When the target agent advertises inline ``image`` / ``audio`` capability,
    binary attachments are sent as standard ACP base64 blocks. Otherwise they
    degrade without error to explicit absolute-path text references, persisting
    in-memory base64 payloads inside ``<cwd>/.acp_attachments/`` so no
    attachment is ever dropped.
    """
    blocks: list[dict[str, Any]] = []
    fallback_reasons: list[str] = []

    for item in inputs:
        if isinstance(item, TextInput):
            blocks.append({"type": "text", "text": item.text})
            continue

        if isinstance(item, ImageInput):
            if capabilities.image:
                encoded = _read_base64(
                    kind="image",
                    data_b64=item.data_b64,
                    file_path=item.file_path,
                )
                blocks.append(
                    {
                        "type": "image",
                        "mimeType": item.mime_type,
                        "data": encoded,
                    }
                )
            else:
                resolved = _materialize_attachment(
                    kind="image",
                    mime_type=item.mime_type,
                    data_b64=item.data_b64,
                    file_path=item.file_path,
                    cwd=cwd,
                )
                fallback_reasons.append("agent_lacks_inline_image")
                blocks.append(
                    {
                        "type": "text",
                        "text": f"[Attached image: {resolved} (mimeType={item.mime_type})]",
                    }
                )
            continue

        if isinstance(item, AudioInput):
            if capabilities.audio:
                encoded = _read_base64(
                    kind="audio",
                    data_b64=item.data_b64,
                    file_path=item.file_path,
                )
                blocks.append(
                    {
                        "type": "audio",
                        "mimeType": item.mime_type,
                        "data": encoded,
                    }
                )
            else:
                resolved = _materialize_attachment(
                    kind="audio",
                    mime_type=item.mime_type,
                    data_b64=item.data_b64,
                    file_path=item.file_path,
                    cwd=cwd,
                )
                fallback_reasons.append("agent_lacks_inline_audio")
                blocks.append(
                    {
                        "type": "text",
                        "text": f"[Attached audio: {resolved} (mimeType={item.mime_type})]",
                    }
                )
            continue

        raise InvalidParam("unsupported prompt input block", details={"type": type(item).__name__})

    delivery_mode: DeliveryMode = "path_fallback" if fallback_reasons else "inline"
    return PreparedPrompt(
        blocks=blocks,
        delivery_mode=delivery_mode,
        fallback_reasons=tuple(dict.fromkeys(fallback_reasons)),
    )


def select_permission_option_id(
    options: Sequence[Mapping[str, Any]],
    *,
    preferred_kinds: Sequence[str],
) -> str | None:
    """Pick the first optionId matching one of the preferred ACP option kinds."""
    for wanted in preferred_kinds:
        for opt in options:
            if opt.get("kind") == wanted and isinstance(opt.get("optionId"), str):
                return str(opt["optionId"])
    return None


def build_permission_outcome(
    decision: PermissionDecision,
    *,
    options: Sequence[Mapping[str, Any]] = (),
    option_id: str | None = None,
) -> dict[str, Any]:
    """Construct the ``result`` object for ``session/request_permission``."""
    if decision == "cancel":
        return {"outcome": {"outcome": "cancelled"}}

    if decision == "allow":
        chosen = option_id or select_permission_option_id(
            options, preferred_kinds=("allow_once", "allow_always")
        )
        if chosen is None and options:
            first_id = options[0].get("optionId")
            if isinstance(first_id, str):
                chosen = first_id
        return {
            "outcome": {
                "outcome": "selected",
                "optionId": chosen or "allow",
            }
        }

    # decision == "deny"
    chosen = option_id or select_permission_option_id(
        options, preferred_kinds=("reject_once", "reject_always")
    )
    if chosen is not None:
        return {
            "outcome": {
                "outcome": "selected",
                "optionId": chosen,
            }
        }
    return {"outcome": {"outcome": "cancelled"}}


__all__ = [
    "ACP_PROTOCOL_VERSION",
    "JSONRPC_VERSION",
    "AcpSessionEvent",
    "AgentCapabilities",
    "AudioInput",
    "DeliveryMode",
    "HttpMcpServer",
    "ImageInput",
    "InitializeResult",
    "PermissionDecision",
    "PermissionPolicy",
    "PreparedPrompt",
    "PromptCapabilities",
    "PromptInput",
    "TextInput",
    "build_error_response",
    "build_notification",
    "build_permission_outcome",
    "build_request",
    "build_response",
    "decode_jsonrpc_line",
    "encode_jsonrpc_line",
    "prepare_prompt_blocks",
    "select_permission_option_id",
]
