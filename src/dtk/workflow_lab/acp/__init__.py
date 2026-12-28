"""Local ACP (Agent Client Protocol) JSON-RPC 2.0 over stdio engine."""

from __future__ import annotations

from dtk.workflow_lab.acp.agents import (
    BUILTIN_ACP_AGENTS,
    AcpAgentDefinition,
    AcpAgentStatus,
    AcpAgentStore,
    probe_agent,
)
from dtk.workflow_lab.acp.engine import (
    STDERR_RING_MAX_BYTES,
    AcpEngineError,
    AcpProcessClient,
    AcpSessionManager,
    ManagedAcpSession,
    PendingPermission,
    PromptResult,
    StderrRingBuffer,
)
from dtk.workflow_lab.acp.protocol import (
    ACP_PROTOCOL_VERSION,
    AcpSessionEvent,
    AgentCapabilities,
    AudioInput,
    DeliveryMode,
    HttpMcpServer,
    ImageInput,
    InitializeResult,
    PermissionDecision,
    PermissionPolicy,
    PreparedPrompt,
    PromptCapabilities,
    PromptInput,
    TextInput,
)

__all__ = [
    "ACP_PROTOCOL_VERSION",
    "BUILTIN_ACP_AGENTS",
    "STDERR_RING_MAX_BYTES",
    "AcpAgentDefinition",
    "AcpAgentStatus",
    "AcpAgentStore",
    "AcpEngineError",
    "AcpProcessClient",
    "AcpSessionEvent",
    "AcpSessionManager",
    "AgentCapabilities",
    "AudioInput",
    "DeliveryMode",
    "HttpMcpServer",
    "ImageInput",
    "InitializeResult",
    "ManagedAcpSession",
    "PendingPermission",
    "PermissionDecision",
    "PermissionPolicy",
    "PreparedPrompt",
    "PromptCapabilities",
    "PromptInput",
    "PromptResult",
    "StderrRingBuffer",
    "TextInput",
    "probe_agent",
]
