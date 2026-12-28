# DTK-1 需求规格与实施计划：ACP JSON-RPC 2.0 stdio 多模态引擎底座

- **关联需求**：Plane `DTK-1` — `feat(acp): 实现 ACP JSON-RPC 2.0 stdio 多模态引擎、本机 Agent 自动探测与会话事件流底座`
- **日期**：2026-12-28
- **总路线图**：[2026-12-28-acp-video-workflow-lab-roadmap.md](./2026-12-28-acp-video-workflow-lab-roadmap.md)
- **开发规范**：[docs/dev-rules/README.md](../../dev-rules/README.md)
- **`needs_design` 判定**：`false`
  - **判定理由**：本单仅交付纯后端 ACP 多模态协议引擎、本机 Agent 探测/配置持久化、FastAPI 调试与事件流 REST/SSE 接口及对应单元测试，不涉及任何前端页面、UI 组件、视觉布局或交互原型（Web 控制台工作台 UI 明确归属下游 `DTK-5`）。Gate 1 审批通过后可直接进入 `04-Dev`。

---

## 1. 背景与目标

为研发自用的「视频工作流实验室（Workflow Lab）」构建纯本机 **ACP（Agent Client Protocol, JSON-RPC 2.0 over stdio）多模态引擎底座**。通过标准 ACP 协议统一驱动本机已安装的多模态 AI Agent CLI（`agy acp`、`gemini --acp`、`opencode acp`、`codex-acp`、`claude-code-acp` 及自定义命令），无需引入任何第三方付费 LLM SDK 或 API Key，作为下游 `DTK-2`（阶段一逐字稿导出）和 `DTK-3`（阶段二 Agentic 动态拆帧分析）的统一执行底座。

---

## 2. 范围边界与 Non-Goals

### 2.1 本单交付范围（In-Scope）

1. **本机 ACP Agent 预设探测与自定义管理**（`src/dtk/workflow_lab/acp/agents.py`）
2. **ACP JSON-RPC 2.0 over stdio 协议模型与编解码**（`src/dtk/workflow_lab/acp/protocol.py`）
3. **ACP 多模态会话引擎与子进程生命周期管理**（`src/dtk/workflow_lab/acp/engine.py`）
4. **管理与调试 REST / SSE 接口**（`src/dtk/api/v1/workflow_lab_acp.py`，挂载至 `/api/v1/workflow-lab/acp`，接入现有鉴权与双语 OpenAPI）
5. **FastAPI `lifespan` 集成与安全路由保护**（`src/dtk/api/app.py`、`src/dtk/api/routes/__init__.py`、`src/dtk/api/public_endpoints.py`、`src/dtk/core/config.py`）
6. **单元测试与 Mock stdio ACP 测试桩**（`tests/unit/workflow_lab/test_acp_engine.py`）

### 2.2 明确 Non-Goals（下游边界）

- **不做**音视频 `ffmpeg`/`ffprobe` 处理与逐字稿业务管线（归属 `DTK-2`）。
- **不做**内置拆帧 HTTP MCP Server 工具集与镜头拆解业务（归属 `DTK-3`）；本单仅在 `session/new` 中提供标准 `mcpServers` 注入接口与权限自动放行能力。
- **不做** `/home/wayne/tools/video_maker` 只读扫描、能力缺口报告与 Skill 草稿校验/ZIP 导出（归属 `DTK-4`）；严禁修改 `/home/wayne/tools/video_maker`。
- **不做**任何 `web/` 前端页面、组件或前端 i18n 改动（归属 `DTK-5`）。
- **不新增**数据库表或 Alembic 迁移，也不新增 `RUNTIME_SETTINGS` 键（避免触发 `tests/unit/test_repo_hygiene.py` 对 `web/pages/Settings.tsx` 分组同步的要求）；自定义 Agent 配置以原子写入 JSON 文件持久化于本地工作目录。
- **PR 边界**：仅向 `ZenWayne/Douyin_TikTok_Download_API` 的 `main` 分支发起 PR，严禁提向上游 `Evil0ctal/Douyin_TikTok_Download_API`。

---

## 3. 代码实证调研与仓库门禁约束

基于当前代码库实测，本单实现必须严格遵守以下既有约定与自动化门禁：

1. **源码纯英文铁律**（`tests/unit/test_repo_hygiene.py::TestSourceLanguage`）：
   - `src/dtk/**/*.py` 与 `tests/**/*.py`（非白名单文件）中**严禁出现任何 CJK 字符**（含注释、docstring、日志与测试断言）；所有中文文案仅写入 `src/dtk/i18n/locales/zh.json`。
2. **无占位符铁律**（`tests/unit/test_repo_hygiene.py::TestNoLeftoverPlaceholders`）：
   - `src/dtk/` 下不得出现 `TODO`、`FIXME`、`XXX` 或非抽象 `NotImplementedError`。
3. **双语 OpenAPI 与 i18n 完备性**（`tests/unit/test_openapi_completeness.py`、`test_openapi_contract.py`、`test_i18n.py`）：
   - 每个 FastAPI route 必须提供英文 `summary`、完整 docstring `description`、`openapi_extra={I18N_KEY: "..."}`；
   - 每个 Path/Query 参数与 Pydantic 请求模型字段必须声明 `description=`；
   - `src/dtk/i18n/locales/en.json` 与 `zh.json` 必须对称补充 `openapi.tag.workflow_lab_acp`、`openapi.op.*`、`openapi.param.*`、`openapi.field.*`，确保中英文键集合完全一致且中文 OpenAPI 文档中无英文回退；
   - JSON 响应统一通过 `dtk.api.routes.support.ok()` 包装为 `DtkResponse` envelope；SSE 端点返回 `StreamingResponse(media_type="text/event-stream")`（参考 `src/dtk/api/routes/tasks.py`）。
4. **安全与鉴权体系**（`src/dtk/api/routes/support.py`、`src/dtk/api/public_endpoints.py`）：
   - 将 `/api/v1/workflow-lab` 加入 `PROTECTED_PREFIXES`，确保永远无法通过 `api.public_endpoints` 匿名暴露；
   - 读取 Agent 列表、订阅 SSE 事件、取消会话与响应权限请求采用 `manage_pool`（`operator` 及以上角色，API key 需 `admin` 或 `identity:manage`）；
   - 新增/删除自定义本地可执行 Agent 命令属于高敏感宿主配置操作，采用 `admin_only`（`admin` 角色 + `admin` scope）。
5. **配置加载**（`src/dtk/core/config.py`）：
   - 在 `BootstrapSettings` 新增只读引导项：
     - `workflow_lab_data_dir: str = "data/workflow_lab"`（用于存放自定义 Agent 配置文件 `acp_agents.json` 等研发数据）
     - `acp_idle_timeout_seconds: int = 300`（空闲子进程回收超时，默认 5 分钟）
     - `acp_permission_timeout_seconds: int = 60`（手动权限审批超时，默认 60 秒）

---

## 4. 详细技术设计

### 4.1 本机 ACP Agent 预设探测与自定义存储（`src/dtk/workflow_lab/acp/agents.py`）

- **内置预设清单（`BUILTIN_ACP_AGENTS`）**：
  | `id` | `name` | `command` | `args` | `builtin` |
  | --- | --- | --- | --- | --- |
  | `agy` | `Antigravity (agy)` | `agy` | `["acp"]` | `true` |
  | `gemini` | `Gemini CLI` | `gemini` | `["--acp"]` | `true` |
  | `opencode` | `OpenCode` | `opencode` | `["acp"]` | `true` |
  | `codex` | `Codex ACP` | `codex-acp` | `[]` | `true` |
  | `claude-code` | `Claude Code ACP` | `claude-code-acp` | `[]` | `true` |
- **自动探测**：
  - 使用 `shutil.which(agent.command)` 解析本机 `PATH`（若 `command` 本身为绝对路径则检查文件存在且具备可执行权限 `os.access(path, os.X_OK)`），返回 `available: bool` 与 `resolved_path: str | None`。
- **自定义 Agent 持久化（`AcpAgentStore`）**：
  - 持久化路径：`<workflow_lab_data_dir>/acp_agents.json`（临时文件 + `os.replace` 原子写入，并发读写以 `asyncio.Lock` 串行化）。
  - 校验规则：
    - `id`：匹配 `^[a-z0-9][a-z0-9_-]{0,63}$`，禁止覆盖内置预设 ID（冲突返回 `InvalidParam` / 400）；
    - `command`：非空、不含 NUL 或换行字符；
    - `args`：`list[str]`，每项不含 NUL；
    - `env`：`dict[str, str]`，键值不含 NUL；对外序列化列表响应时仅暴露 `env_keys: list[str]`（不回显明文敏感值）。
  - `delete(agent_id)`：若为内置 ID 抛出 `InvalidParam`；若不存在抛出 `NotFound`；否则从存储中移除并原子落盘。

### 4.2 协议模型与 NDJSON 编解码（`src/dtk/workflow_lab/acp/protocol.py`）

- **JSON-RPC 2.0 基础结构**：
  - `JsonRpcRequest(jsonrpc="2.0", id, method, params)`
  - `JsonRpcNotification(jsonrpc="2.0", method, params)`
  - `JsonRpcResponse(jsonrpc="2.0", id, result | error)`
  - `JsonRpcError(code, message, data)`
- **ACP 核心类型**：
  - `PromptCapabilities(image: bool = False, audio: bool = False, embedded_context: bool = False)`
  - `AgentCapabilities(load_session: bool = False, prompt: PromptCapabilities)`
  - `InitializeResult(protocol_version: int, agent_info: dict[str, Any], capabilities: AgentCapabilities)`
  - `McpServerConfig`：支持 HTTP MCP Server 注入（`{"type": "http", "name": ..., "url": ..., "headers": [...]}`）以及 stdio/sse 透传字典。
  - **多模态输入块**：
    - `TextInput(text: str)`
    - `ImageInput(mime_type: str, data_b64: str | None = None, file_path: Path | None = None)`
    - `AudioInput(mime_type: str, data_b64: str | None = None, file_path: Path | None = None)`
  - **交付结果标记**：
    - `PreparedPrompt(blocks: list[dict[str, Any]], delivery_mode: Literal["inline", "path_fallback"], fallback_reasons: list[str])`
    - 规则：当 `image` 或 `audio` 块对应的 `PromptCapabilities` 为 `True` 时，优先读取内联 base64（若仅传 `file_path` 则异步读文件编码 base64）并组装标准 `{"type": "image"|"audio", "mimeType": ..., "data": ...}`；若目标 Agent 不支持对应内联能力，则自动降级为文本块 `[Attached <kind>: <abs_path> (mimeType=<mime>)]`（若仅提供了 base64 而无 `file_path`，则自动落盘到 `<cwd>/.acp_attachments/<uuid>.<ext>` 后引用绝对路径），同时返回 `delivery_mode="path_fallback"`，保证**不报错、不丢附件**。
  - **会话事件模型 (`AcpSessionEvent`)**：
    - `seq: int`、`session_id: str`、`timestamp: str`、`event_type: str`（映射 `agent_message_chunk`、`agent_thought_chunk`、`tool_call`、`tool_call_update`、`permission_requested`、`permission_resolved`、`turn_completed`、`session_cancelled`、`process_exited`、`error` 等）、`payload: dict[str, Any]`。
  - **权限策略 (`PermissionPolicy`)**：
    - `auto_approve_workspace: bool = True`
    - `auto_approve_mcp_prefixes: tuple[str, ...] = ()`
    - `timeout_seconds: float = 60.0`

### 4.3 ACP 多模态引擎与生命周期管理（`src/dtk/workflow_lab/acp/engine.py`）

- **`StderrRingBuffer`（64 KiB 环形缓冲）**：
  - 后台协程持续消费子进程 `stderr`，按 UTF-8 文本或字节尾部截断保留最新 `65536` 字节，供错误诊断和退出日志附带。
- **`AcpProcessClient`（单子进程 JSON-RPC 2.0 客户端）**：
  - 启动：严格使用 `asyncio.create_subprocess_exec(resolved_cmd, *args, stdin=PIPE, stdout=PIPE, stderr=PIPE, cwd=str(cwd), env=merged_env, start_new_session=True, limit=16 * 1024 * 1024)`（16 MiB `StreamReader` 行上限，避免多模态或长 JSON 触发 `LimitOverrunError`）。
  - 写入锁：`asyncio.Lock` 序列化 stdin NDJSON 写入，确保并发回复权限与发送请求不交错。
  - 读取循环（`_stdout_loop`）：按行解析 JSON-RPC 消息并分发：
    1. 含 `id` 且含 `result`/`error`：匹配挂起的客户端请求 `Future`；
    2. 含 `id` 且含 `method`（双向请求，重点 `session/request_permission`）：派发给权限处理器，按策略自动放行或挂起等待人工审批/超时取消并回写 JSON-RPC 响应；
    3. 无 `id` 且含 `method == "session/update"`：标准化为 `AcpSessionEvent` 写入会话环形缓冲并扇出到所有 SSE 订阅者。
  - 核心方法：
    - `initialize() -> InitializeResult`（握手并缓存 `AgentCapabilities`）
    - `new_session(cwd: Path, mcp_servers: list[dict[str, Any]] | None = None) -> str`
    - `load_session(session_id: str, cwd: Path, mcp_servers: list[dict[str, Any]] | None = None) -> None`
    - `prompt(session_id: str, inputs: Sequence[PromptInput], *, timeout: float | None = None) -> PromptResult`
    - `cancel(session_id: str) -> None`（发送 `session/cancel` notification 并解除该会话挂起的权限请求）
    - `close() -> None`（先关闭 stdin，对独立进程组发 `SIGTERM`，等待宽限期后对残留进程组发 `SIGKILL`，最后 `await proc.wait()` 确保零孤儿/零僵尸）。
- **`AcpSessionManager`（全局会话注册表与空闲回收器）**：
  - 挂载于 `app.state.acp_manager`，由 `dtk.api.app.lifespan` 启动空闲回收后台任务并在退出时 `await acp_manager.shutdown()`。
  - 维护 `sessions: dict[str, ManagedAcpSession]`，每个会话包含：
    - 绑定的 `AcpProcessClient`、`agent_id`、`cwd`、`capabilities`、`permission_policy`；
    - 内存环形事件缓冲（`deque(maxlen=2000)`）与多订阅者广播机制（支持 `subscribe(session_id, after_seq=0)`）；
    - 挂起权限请求表 `pending_permissions: dict[str, PendingPermission]`，提供 `resolve_permission(session_id, request_id, *, decision, option_id=None)`；
    - `last_activity_at` 时间戳，空闲超过 `acp_idle_timeout_seconds` 且无进行中回合时由 reaper 自动回收关闭。

### 4.4 REST 与 SSE 接口（`src/dtk/api/v1/workflow_lab_acp.py`）

挂载前缀：`/api/v1/workflow-lab/acp`，tag：`workflow_lab_acp`，注册于 `src/dtk/api/routes/__init__.py` 的 `ROUTERS`（位于 `content.router` 之前，避免被通配路由遮蔽）。

| 方法与路径 | 鉴权 Guard | 功能与返回 |
| --- | --- | --- |
| `GET /api/v1/workflow-lab/acp/agents` | `manage_pool` | 列出内置 + 自定义 Agent，含实时 `PATH` 探测结果（`available`、`resolved_path`、`builtin`、`env_keys`） |
| `POST /api/v1/workflow-lab/acp/agents` | `admin_only` | 创建或校验并保存自定义 ACP Agent（返回 `201`，附带探测结果） |
| `DELETE /api/v1/workflow-lab/acp/agents/{agent_id}` | `admin_only` | 删除自定义 ACP Agent（拒绝删除内置预设返回 `400`；不存在返回 `404`） |
| `GET /api/v1/workflow-lab/acp/sessions/{session_id}/events` | `manage_pool` | SSE 流式订阅会话事件（支持 `?after_seq=`、`?timeout=` 与 `Last-Event-ID`，15s 心跳，会话不存在返回 `404`） |
| `POST /api/v1/workflow-lab/acp/sessions/{session_id}/cancel` | `manage_pool` | 触发 `session/cancel` 中止当前回合 |
| `POST /api/v1/workflow-lab/acp/sessions/{session_id}/permissions/{request_id}` | `manage_pool` | 手动批准（`allow` + 可选 `option_id`）或拒绝/取消（`deny` / `cancel`）挂起的 `session/request_permission` |

---

## 5. 分步实施计划

| 步骤 | 改动文件 | 核心内容 | 依赖 |
| --- | --- | --- | --- |
| **Step 1：配置与路由安全边界** | `src/dtk/core/config.py`<br>`src/dtk/api/public_endpoints.py` | 在 `BootstrapSettings` 增加 `workflow_lab_data_dir`、`acp_idle_timeout_seconds`、`acp_permission_timeout_seconds`；在 `PROTECTED_PREFIXES` 加入 `"/api/v1/workflow-lab"` | 无 |
| **Step 2：Agent 预设与存储层** | `src/dtk/workflow_lab/__init__.py`<br>`src/dtk/workflow_lab/acp/__init__.py`<br>`src/dtk/workflow_lab/acp/agents.py` | 实现 5 个内置预设、`shutil.which` 探测、安全参数校验与 `AcpAgentStore` 原子 JSON CRUD | Step 1 |
| **Step 3：ACP 协议与多模态组装** | `src/dtk/workflow_lab/acp/protocol.py` | 实现 JSON-RPC 2.0 编解码、`AgentCapabilities` 解析、多模态块（`text`/`image`/`audio`）内联直传与路径降级、权限响应构造与事件结构 | Step 2 |
| **Step 4：ACP stdio 引擎与会话管理** | `src/dtk/workflow_lab/acp/engine.py` | 实现 `StderrRingBuffer`（64 KiB）、`AcpProcessClient`（`initialize` / `session/new` / `session/load` / `session/prompt` / `session/cancel` / `session/update` / `session/request_permission`）、进程组零孤儿清理、`AcpSessionManager`（环形事件缓存、SSE 扇出、空闲回收） | Step 3 |
| **Step 5：REST/SSE 路由、Lifespan 与双语 i18n** | `src/dtk/api/v1/__init__.py`<br>`src/dtk/api/v1/workflow_lab_acp.py`<br>`src/dtk/api/routes/__init__.py`<br>`src/dtk/api/app.py`<br>`src/dtk/i18n/locales/en.json`<br>`src/dtk/i18n/locales/zh.json` | 挂载 `/api/v1/workflow-lab/acp` 6 个端点；在 `lifespan` 初始化并优雅关闭 `acp_manager`；补齐对称中英文 OpenAPI 词条 | Step 4 |
| **Step 6：单元测试与全量门禁验证** | `tests/unit/workflow_lab/__init__.py`<br>`tests/unit/workflow_lab/test_acp_engine.py` | 编写轻量 Python Mock stdio ACP 子进程脚本及全覆盖单测（探测、CRUD、握手、多模态内联/降级、MCP 注入、流式更新与 SSE、权限自动/手动/超时、取消、stderr 64 KiB 缓冲、空闲回收与零孤儿进程）；执行全量 lint、mypy 与 pytest | Step 5 |

---

## 6. 验证计划与验收标准

### 6.1 定向单元测试覆盖清单（`tests/unit/workflow_lab/test_acp_engine.py`）

1. **Agent 探测与 CRUD**：内置 5 个预设探测（`PATH` mock）、自定义 Agent 新增/持久化重载/删除、拒绝覆盖或删除内置 Agent、非法 ID/命令校验、列表隐藏 `env` 明文值。
2. **协议握手与能力协商**：Mock ACP 子进程返回不同 `promptCapabilities`（全支持 / 仅文本 / 仅图片），验证解析与缓存。
3. **会话创建与 MCP 注入**：验证 `session/new` 透传隔离 `cwd` 与 `mcpServers`（含 HTTP MCP Server 描述）。
4. **多模态 Prompt 组装与降级**：
   - 支持 `image`/`audio` 时发送标准 base64 内联块且返回 `delivery_mode == "inline"`；
   - 不支持时自动降级为带本地绝对路径的文本块且返回 `delivery_mode == "path_fallback"`（包括无文件路径时自动落盘到 `cwd/.acp_attachments/`），不报错不丢附件。
5. **流式 `session/update` 与 SSE 订阅**：验证 `agent_message_chunk`、`agent_thought_chunk`、`tool_call`、`tool_call_update` 的顺序缓冲、历史补发（`after_seq`）与实时 SSE 推送。
6. **权限请求处理**：
   - 命中隔离工作区或白名单 MCP 工具前缀时自动批准；
   - 非自动放行请求挂起并触发事件，经 REST 接口手动批准/拒绝后继续执行；
   - 审批超时自动回传 `cancelled`，不死锁。
7. **取消、诊断与零孤儿回收**：
   - `session/cancel` 中止进行中的回合；
   - 写入超过 64 KiB 的 stderr 数据后缓冲严格保留最新 64 KiB；
   - 空闲超时自动回收子进程；`shutdown()` 后子进程（及其子孙进程组）完全退出零残留。
8. **HTTP 鉴权与 OpenAPI 守卫**：
   - 未认证/低权限角色被拒；`/api/v1/workflow-lab/*` 不可被 `api.public_endpoints` 公开；
   - `test_openapi_completeness.py`、`test_openapi_contract.py`、`test_i18n.py`、`test_repo_hygiene.py` 全部绿灯。

### 6.2 验收命令

```bash
uv run ruff check src tests && uv run ruff format --check src tests && uv run mypy && git diff --check
uv run pytest tests/unit/workflow_lab/test_acp_engine.py -q
uv run pytest tests/unit tests/replay -q
```
