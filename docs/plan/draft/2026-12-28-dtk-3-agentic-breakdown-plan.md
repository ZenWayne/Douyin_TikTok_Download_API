# DTK-3 需求规格与实施计划：阶段二 Agentic 动态拆帧 MCP 工具集与多模态制作流程拆解

- **关联需求**：Plane `DTK-3` — `feat(workflow-lab,breakdown): 实现阶段二 Agentic 动态拆帧 MCP 工具集与多模态制作流程拆解`
- **前置依赖**：`DTK-1`（已完成：`src/dtk/workflow_lab/acp/`）、`DTK-2`（已完成：`workflow_lab_items`、`src/dtk/workflow_lab/media.py`、`src/dtk/workflow_lab/transcript.py`、`/api/v1/workflow-lab`）
- **日期**：2026-12-28
- **总路线图**：[2026-12-28-acp-video-workflow-lab-roadmap.md](./2026-12-28-acp-video-workflow-lab-roadmap.md)
- **开发规范**：[docs/dev-rules/README.md](../../dev-rules/README.md)
- **`needs_design` 判定**：`false`
  - **判定理由**：本单仅交付纯后端视频切镜检测与接触表渲染、实验室内置动态拆帧 HTTP MCP 服务、阶段二 Agentic 拆片编排器与 Schema、`/api/v1/workflow-lab` 后端 REST 接口及单元测试，不涉及任何前端页面、UI 组件交互、视觉布局或原型设计（Web 控制台工作台 UI 明确归属下游 `DTK-5`）。Gate 1 审批通过后可直接进入 `04-Dev`。

---

## 1. 背景与目标

在 `DTK-2` 已完成阶段一（ACP 多模态带时间戳逐字稿导出与人工确认）的基础上，落地视频工作流实验室（Workflow Lab）的**阶段二：Agentic 动态拆帧与多模态制作流程拆解管线**。

本单摒弃死板的固定均匀抽帧方案，改为「宏观概览 + Agent 自主局部加密抽帧」的两步探索式拆片闭环：
1. **初始宏观感知**：通过 `ffmpeg` 场景切点检测（`select='gt(scene,0.28)',showinfo`）配合最小间隔过滤与保底均匀锚点提取初始关键帧，渲染带精确 `MM:SS.mmm` 时间戳烧录的概览接触表 `overview_grid.jpg`；
2. **实验室内置拆帧 HTTP MCP 注入**：通过 `DTK-1` 的 `AcpSessionManager.create_session(..., mcp_servers=[HttpMcpServer(...)])` 向本轮 ACP 会话注入仅监听本机回环 `127.0.0.1:<ephemeral_port>`、携带一次性作用域 Bearer Token（严格绑定当前 `item_id`）的内置拆帧 MCP 端点；
3. **Agentic 动态放大精读**：多模态 ACP Agent 在阅读阶段一逐字稿与 `overview_grid.jpg` 后，自主调用 `extract_frames_range(start_sec, end_sec, fps, max_frames, reason)` 与 `extract_frame_at(timestamp_sec, reason)`，对前 3 秒黄金钩子、快切转场、特效细节与高潮段落按 `1–6 fps` 局部放大抽帧并精读画面，全程记录 `zoom_history` 供前端可视化展示放大轨迹；
4. **导演级制作流程拆解固化**：Agent 通过 `save_shot_breakdown(breakdown)` 提交（或写入 `breakdown.json` / 回复 JSON 兜底）严格通过 Pydantic 校验的宏观制作拆解与逐镜制作工艺表，持久化至 `workflow_lab_items.breakdown_json`，并提供受鉴权的关键帧图片读取接口。

---

## 2. 范围边界与 Non-Goals

### 2.1 本单交付范围（In-Scope）

1. **基础切镜探测、接触表渲染与安全有界抽帧**（`src/dtk/workflow_lab/frames.py`）
2. **实验室内置拆帧 HTTP MCP 服务与作用域鉴权注册表**（`src/dtk/workflow_lab/lab_mcp.py`）
3. **阶段二 Agentic 拆片编排器与数据 Schema**（`src/dtk/workflow_lab/breakdown.py`）
4. **REST 接口与配置/生命周期集成**（`src/dtk/api/v1/workflow_lab.py`、`src/dtk/core/config.py`、`src/dtk/api/app.py`、`src/dtk/workflow_lab/__init__.py`、`src/dtk/i18n/locales/en.json`、`src/dtk/i18n/locales/zh.json`）
5. **单元测试（合成切镜视频 + Mock ACP Agent 真实调用内置 HTTP MCP）**（`tests/unit/workflow_lab/test_agentic_breakdown.py`）

### 2.2 明确 Non-Goals（下游边界）

- **不做**数据库表结构变更与新 Alembic 迁移：`DTK-2` 已在 `workflow_lab_items`（`0018_workflow_lab_items.py`）预留 `breakdown_status`（`CHECK IN ('idle','pending','running','done','failed','cancelled')`）与 `breakdown_json`（`JSONB`）列；阶段二所有结构化结果、`zoom_history`、`overview_grid_file` 与失败原因均落入 `breakdown_json`（并在 API 序列化层同步投影 `breakdown_error` 便捷字段）。
- **不做** `/home/wayne/tools/video_maker` 只读扫描、底座能力缺口对齐与导演 Skill 草稿校验/ZIP 导出（归属 `DTK-4`）；**严禁修改 `/home/wayne/tools/video_maker` 任何代码**。
- **不做**任何 `web/` 前端页面、组件或前端 i18n 改动（归属 `DTK-5`）。
- **不引入** Pillow（`PIL`）或任何第三方付费 LLM SDK / API Key：实测环境未安装 Pillow，本单完全复用 `ffmpeg` 内置 `select`/`showinfo`/`scale`/`drawtext`/`tile` 滤镜完成切镜与接触表渲染，零新增 Python 依赖。
- **不新增** `RUNTIME_SETTINGS` 键（避免触发 `tests/unit/test_repo_hygiene.py` 对 `web/pages/Settings.tsx` 分组同步门禁）；新增配置统一置于 `BootstrapSettings`。
- **PR 边界**：仅向 `ZenWayne/Douyin_TikTok_Download_API` 的 `main` 分支发起 PR，严禁提向上游 `Evil0ctal/Douyin_TikTok_Download_API`。

---

## 3. 代码实证调研与仓库门禁约束

基于仓库当前代码实测，本单设计严格对齐以下既有实现与自动化门禁：

1. **ACP 引擎原生支持 HTTP MCP 注入与前缀自动授权**（`src/dtk/workflow_lab/acp/protocol.py`、`src/dtk/workflow_lab/acp/engine.py`）：
   - `HttpMcpServer(name, url, headers)` 的 `to_wire_dict()` 已输出标准 ACP `{"type": "http", "name": ..., "url": ..., "headers": [{"name": ..., "value": ...}]}`，并由 `AcpSessionManager.create_session(..., mcp_servers=...)` 透传至 `session/new`；
   - `PermissionPolicy(auto_approve_workspace=True, auto_approve_mcp_prefixes=(...))` 已在 `engine.py` 中对匹配前缀的 MCP 工具调用自动放行（同时继续拦截 `execute`/shell 类高危命令）；
   - `ImageInput(mime_type="image/jpeg", file_path=overview_grid_path)` 已在 `prepare_prompt_blocks()` 中实现能力协商：当 Agent 声明 `promptCapabilities.image=true` 时内联发送 base64 图片块，否则无错降级为工作区绝对路径文本引用。
2. **工作区与媒体安全复用**（`src/dtk/workflow_lab/media.py`、`src/dtk/workflow_lab/transcript.py`）：
   - 复用 `resolve_workspace_dir`、`resolve_media_root`、`resolve_media_file`、`prepare_item_workspace`、`probe_video`、`atomic_write_json` 及 `_run_media_command` 模式（全部采用 `asyncio.create_subprocess_exec` 显式参数数组，禁止 shell 拼接）；
   - 复用 `TranscriptResult` 与 `TRANSCRIPT_FILENAME`（`transcript.json`），阶段二启动前校验 `item.transcript_status == "done"` 且 `item.transcript_json` 非空。
3. **内置 MCP 服务承载架构选型（回环 `127.0.0.1:0` 独立 ASGI 服务）**：
   - 若直接挂载到主 FastAPI 端口，在单元测试（`ASGITransport` 无真实监听端口）中无法被 Mock ACP 子进程回调，且在生产/K3s 环境会将内部拆帧端点暴露至主服务端口；
   - 因此 `LabMcpHttpServer` 采用 **仅绑定 `127.0.0.1:0`（OS 分配临时空闲端口）的独立回环 Starlette + `uvicorn.Server`（禁用信号接管 `install_signal_handlers = lambda: None`）**，对外不可达、不污染主 OpenAPI 文档，且在单测与生产中均可被本地 ACP 子进程通过真实 HTTP JSON-RPC 2.0 回调；同时暴露 `build_lab_mcp_asgi_app(registry)` 便于直接单元测试。
4. **源码纯英文、双语 OpenAPI 与安全门禁**（`tests/unit/test_repo_hygiene.py`、`test_openapi_completeness.py`、`test_i18n.py`、`test_public_endpoints.py`）：
   - `src/dtk/**/*.py` 与 `tests/**/*.py` 中**严禁出现任何 CJK 字符**（含注释、docstring、提示词模板与测试断言）；中文翻译仅写入 `src/dtk/i18n/locales/zh.json`；
   - `/api/v1/workflow-lab` 已位于 `src/dtk/api/public_endpoints.py` 的 `PROTECTED_PREFIXES`，所有新增端点强制 `Depends(manage_pool)`；
   - 所有新增路由必须提供英文 `summary`、完整 docstring、`openapi_extra={I18N_KEY: ...}`、所有 Path/Query/Body 字段 `description=`，并在 `en.json` 与 `zh.json` 对称补齐对应 `openapi.op.*`、`openapi.param.*`、`openapi.field.*`。
5. **FFmpeg 能力实测**：
   - 本地环境 `ffmpeg` 已包含 `select`、`showinfo`、`drawtext`（libfreetype）与 `tile` 滤镜；为兼容无默认字体的精简容器，接触表渲染在 `drawtext` 失败时自动回退为无文字叠加的纯 `scale+tile` 渲染并记录告警日志，不中断管线。

---

## 4. 详细技术设计

### 4.1 基础切镜探测、接触表渲染与安全有界抽帧（`src/dtk/workflow_lab/frames.py`）

#### 常量与安全预算
- `FRAMES_SUBDIR = "frames"`、`OVERVIEW_GRID_FILENAME = "overview_grid.jpg"`
- `DEFAULT_SCENE_THRESHOLD = 0.28`、`DEFAULT_MIN_SCENE_GAP_SEC = 0.8`
- `DEFAULT_MAX_OVERVIEW_FRAMES = 16`、`DEFAULT_FALLBACK_ANCHOR_COUNT = 8`、`DEFAULT_TILE_WIDTH = 360`
- `MIN_FPS = 0.2`、`MAX_FPS = 6.0`
- `DEFAULT_MAX_FRAMES_PER_CALL = 24`、`DEFAULT_MAX_TOTAL_FRAMES = 96`
- `SAFE_FRAME_FILENAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}\.(?:jpg|jpeg|png|webp)$", re.IGNORECASE)`

#### 核心模型与工具函数
1. **`ExtractedFrame(BaseModel)`**：
   - `filename: str`（工作区内文件名，如 `init_01_00m00s000.jpg`、`zoom_01_01_00m00s500.jpg`、`snap_02_00m02s100.jpg`）
   - `timestamp_ms: int`（`ge=0`）
   - `timestamp_label: str`（格式化为 `MM:SS.mmm`）
   - `width: int | None`、`height: int | None`、`file_size_bytes: int`
   - `source: Literal["scene_cut", "anchor", "range_zoom", "single_frame"]`
2. **`OverviewGridResult(BaseModel)`**：
   - `overview_grid_file: str = "overview_grid.jpg"`
   - `overview_grid_bytes: int`
   - `scene_cut_timestamps_ms: list[int]`
   - `initial_keyframes: list[ExtractedFrame]`
   - `grid_cols: int`、`grid_rows: int`
3. **`FrameBudget`**：
   - 维护单次拆片会话的 `max_total_frames`、`max_frames_per_call`、`used_frames` 与 `remaining` 属性；提供受控扣减与超预算拒绝，防止恶意或循环调用撑爆磁盘。
4. **`detect_scene_cuts(video_path, *, duration_sec, threshold=0.28, min_gap_sec=0.8)`**：
   - 执行 `ffmpeg -hide_banner -v info -i <video> -vf "select='gt(scene,0.28)',showinfo" -f null -`；
   - 从 `stderr` 解析 `pts_time:([0-9]+(?:\.[0-9]+)?)`，按 `min_gap_sec` 去重合并并钳位至 `[0, duration_sec]`。
5. **`select_overview_timestamps(scene_cuts_sec, *, duration_sec, min_anchors=8, max_frames=16)`**：
   - 始终保留 `0.0s` 首帧钩子；当切点数量不足 `min_anchors` 时补充均匀分布的保底锚点；超过 `max_frames` 时按时间均匀下采样同时保留首尾及高覆盖切点，返回有序 `(timestamp_sec, source)` 列表。
6. **`generate_overview_grid(video_path, workspace_dir, *, probe, threshold=0.28, max_frames=16)`**：
   - 清理旧 `frames/init_*.jpg` 与 `overview_grid.jpg`；
   - 逐点提取初始关键帧至 `workspace_dir/frames/init_<idx:02d>_<ts_slug>.jpg`；
   - 使用 `ffmpeg` 滤镜图将初始关键帧缩放至 `360px` 宽、烧录 `MM:SS.mmm` 时间戳标签（带半透明黑底），并拼接为 `tile=<cols>x<rows>:padding=4:margin=4:color=0x18181B` 原子输出至 `workspace_dir/overview_grid.jpg`；若 `drawtext` 在无字体环境下失败，自动降级为无文字版 `scale+tile` 渲染。
7. **`extract_frames_range(video_path, workspace_dir, *, start_sec, end_sec, fps, max_frames, duration_sec, budget, call_index)`**：
   - 严格校验：`0 <= start_sec < end_sec <= duration_sec + 0.05`（超出即抛出 `InvalidParam`）、`0.2 <= fps <= 6.0`、`1 <= max_frames <= budget.max_frames_per_call`、`budget.remaining > 0`；
   - 实际抽取帧数上限为 `min(max_frames, budget.remaining)`；
   - 调用 `ffmpeg -y -v error -ss <start_sec> -i <video> -t <span_sec> -vf "fps=<fps>,scale='min(960,iw)':-2" -frames:v <limit> -q:v 3` 输出至临时子目录，再原子归档为 `frames/zoom_<call_index:02d>_<idx:02d>_<ts_slug>.jpg`，扣减 `budget` 并返回 `list[ExtractedFrame]`。
8. **`extract_frame_at(video_path, workspace_dir, *, timestamp_sec, duration_sec, budget, call_index)`**：
   - 严格校验 `0 <= timestamp_sec <= duration_sec + 0.05` 与 `budget.remaining >= 1`；
   - 提取单帧高清图（`scale='min(1280,iw)':-2`, `-q:v 2`）至 `frames/snap_<call_index:02d>_<ts_slug>.jpg`，扣减 `budget` 并返回 `ExtractedFrame`。
9. **`resolve_frame_file(workspace_dir, filename)`**：
   - 正则校验 `SAFE_FRAME_FILENAME_RE`（禁止 `/`、`\`、`..` 及空字节）；
   - `overview_grid.jpg` 映射至 `workspace_dir/overview_grid.jpg`，其余映射至 `workspace_dir/frames/<filename>`；
   - `resolve()` 后校验 `relative_to(workspace_dir.resolve())` 且 `is_file()`（防符号链接越界），不存在则抛出 `NotFound`。

---

### 4.2 实验室内置拆帧 HTTP MCP 服务（`src/dtk/workflow_lab/lab_mcp.py`）

#### 作用域隔离与鉴权
- **`LAB_MCP_SERVER_NAME = "workflow_lab_frames"`**
- **`LabMcpSessionScope`**：单次阶段二会话的隔离上下文，包含 `token`（`secrets.token_urlsafe(32)`）、`item_id`、`workspace_dir`、`video_path`、`probe`、`post_metadata`、`transcript`、`overview`、`budget`、`zoom_history`、`submitted_breakdown`、`call_counter`、`lock`。
- **`LabMcpRegistry`**：维护 `token -> LabMcpSessionScope` 映射；校验 HTTP 请求头 `Authorization: Bearer <token>` 时使用 `hmac.compare_digest` 常量时间比对，缺失或过期/无效返回 HTTP `401`；每次阶段二任务结束或异常退出时在 `finally:` 中立即 `unregister_scope(token)`。

#### MCP Streamable HTTP 协议与 4 个工具合同
- 端点路径：`POST /mcp`（支持 `initialize`、`notifications/initialized` 返回 `202`、`ping`、`tools/list`、`tools/call`）与 `DELETE /mcp`（会话关闭确认）。
- 工具清单：
  1. **`get_video_context()`**：
     - 返回文本 JSON 块：`item_id`、`post_metadata`、`media_probe`、`transcript`（阶段一已确认逐字稿）、`overview_grid_file`、`overview_grid_path`、`scene_cut_timestamps_ms`、`initial_keyframes`、`frame_budget`。
  2. **`extract_frames_range(start_sec: float, end_sec: float, fps: float = 2.0, max_frames: int = 8, reason: str = "")`**：
     - 在 `scope.lock` 下执行 `frames.extract_frames_range(...)`；
     - 记录一条 `ZoomHistoryEntry`（含 `call_index`, `tool="extract_frames_range"`, `reason`, `start_sec`, `end_sec`, `fps`, `frames`, `called_at`）；
     - 返回 MCP `content` 数组：首块为 `type: "text"` JSON（含 `frames` 元数据、每帧绝对路径 `workspace_paths`、`budget_remaining`），后续附带 `type: "image"`（`mimeType: "image/jpeg"`, `data: <base64>`，单次内联上限 8 张以防上下文膨胀，全量帧路径均在首块 JSON 中提供）。
     - 参数越界或预算耗尽时返回标准 MCP `isError: true` 错误文本，供 Agent 调整区间重试而不中断会话。
  3. **`extract_frame_at(timestamp_sec: float, reason: str = "")`**：
     - 在 `scope.lock` 下执行 `frames.extract_frame_at(...)`；
     - 记录一条 `ZoomHistoryEntry`（`tool="extract_frame_at"`）；
     - 返回 `text` 元数据块 + `image` base64 块。
  4. **`save_shot_breakdown(breakdown: dict)`**：
     - 使用 `ShotBreakdownResult.model_validate(breakdown)` 强校验；
     - 若校验失败返回 `isError: true` 与精简字段级错误原因，引导 Agent 在同回合修正重提；
     - 校验通过则写入 `scope.submitted_breakdown` 并原子同步至 `workspace_dir/breakdown.json`，返回 `{"saved": true, "shot_count": len(validated.shots)}`。

#### 回环服务器生命周期（`LabMcpHttpServer`）
- `ensure_started()`：预绑定 `socket` 到 `("127.0.0.1", 0)`，启动 `uvicorn.Server` 后台任务服务 `build_lab_mcp_asgi_app(registry)`（禁用 signal handler，关闭 access log），等待端口就绪；
- `build_acp_server_config(token) -> HttpMcpServer`：生成 `HttpMcpServer(name="workflow_lab_frames", url=f"http://127.0.0.1:{port}/mcp", headers=(("Authorization", f"Bearer {token}"),))`；
- `shutdown()`：置 `server.should_exit = True` 并等待后台任务与 socket 释放。

---

### 4.3 阶段二 Agentic 拆片编排器与数据 Schema（`src/dtk/workflow_lab/breakdown.py`）

#### 核心 Pydantic Schema
1. **`ProductionMethod`**（Literal）：
   - `"live_action"`（实拍）
   - `"t2i_i2v"`（文生图 + 图生视频）
   - `"first_last_frame"`（首尾帧接续）
   - `"cg_3d_previs"`（3D CG 预演）
   - `"motion_graphics"`（包装动效）
2. **宏观层 Schema**：
   - `HookAnalysis`: `duration_ms`, `visual_hook`, `audio_or_speech_hook`, `retention_mechanism`
   - `PacingRhythm`: `average_shot_duration_ms`, `cuts_per_minute`, `rhythm_pattern`, `climax_timestamps_ms`
   - `ParameterizableVariable`: `name`, `category`, `observed_value`, `reusable_slot_description`, `is_fixed_skeleton`
3. **逐镜层 Schema（`ShotBreakdownItem`）**：
   - `shot_index`（`ge=1`）、`start_ms`（`ge=0`）、`end_ms`（`ge=0`, 校验 `end_ms >= start_ms`）
   - `keyframe_files: list[str]`
   - `shot_scale`、`camera_movement`、`lighting_and_composition`、`subject_action`
   - `transcript_text`、`caption_and_sfx`、`transition`
   - `production_method: ProductionMethod`
4. **完整拆解结构（`ShotBreakdownResult`）**：
   - `hook_analysis: HookAnalysis`
   - `narrative_structure: str`
   - `pacing_rhythm: PacingRhythm`
   - `visual_style_recipe: str`
   - `audio_editing_recipe: str`
   - `parameterizable_variables: list[ParameterizableVariable]`
   - `shots: list[ShotBreakdownItem]`（`min_length=1`，按 `(start_ms, end_ms, shot_index)` 自动排序规范化）
5. **持久化包络（`BreakdownArtifactPayload`，写入 `workflow_lab_items.breakdown_json`）**：
   - `overview_grid_file: str | None`
   - `scene_cut_timestamps_ms: list[int]`
   - `initial_keyframes: list[ExtractedFrame]`
   - `zoom_history: list[ZoomHistoryEntry]`
   - `frames_used: int`、`frames_budget: int`
   - `result: ShotBreakdownResult | None`
   - `error: str | None`

#### 编排器（`BreakdownPipelineService`）
- **启动校验（`start_breakdown(db, item, *, agent_id, force=False)`）**：
  1. 校验 `agent_id` 存在于 `acp_manager.agent_store`；
  2. 防并发重入：拒绝同一 `item_id` 并发运行阶段二（若 `force=False` 且状态为 `pending`/`running` 也拒绝），且要求阶段一非运行中；
  3. 前置条件校验：`item.transcript_status == "done"` 且 `item.transcript_json` 非空；
  4. 校验源视频在磁盘存在（复用 `resolve_media_root` / `resolve_media_file`）；
  5. 更新 `acp_agent_id = agent_id`、`active_acp_session_id = None`、`breakdown_status = "pending"`，提交并关闭旧 ACP 会话，启动后台 `asyncio.Task`。
- **后台执行流（`_run_breakdown_task`）**：
  1. 准备/复核工作区 `video.mp4`、`post_meta.json`、`transcript.json` 与 `media_probe`；
  2. 生成场景切点与 `overview_grid.jpg`；
  3. 启动（或复用）回环 `LabMcpHttpServer`，注册本次会话作用域 `scope`；
  4. 调用 `acp_manager.create_session(...)` 注入 `mcp_servers=[mcp_server_config]`，并配置 `PermissionPolicy(auto_approve_workspace=True, auto_approve_mcp_prefixes=("workflow_lab_frames", "get_video_context", "extract_frames_range", "extract_frame_at", "save_shot_breakdown"), timeout_seconds=...)`；
  5. 落库 `breakdown_status = "running"`、`active_acp_session_id = session_id` 与初始 `breakdown_json`（含 `overview_grid_file` 与 `initial_keyframes`）；
  6. 构造英文多模态提示词（`TextInput` + `ImageInput(mime_type="image/jpeg", file_path=overview_grid_path)`），明确指引 Agent：
     - 先阅读 `overview_grid.jpg` 与阶段一逐字稿（也可调 `get_video_context`）；
     - 自主调用 `extract_frames_range` / `extract_frame_at` 对前 3 秒黄金钩子、快切/转场与高潮细节加密抽帧；
     - 调用 `save_shot_breakdown` 提交完整结构化拆解（同时支持写 `breakdown.json` 或回复 JSON 兜底解析）；
  7. 校验并持久化最终 `BreakdownArtifactPayload`（含完整 `zoom_history` 与 `result`）至 `item.breakdown_json` 和 `workspace_dir/breakdown.json`，标记 `breakdown_status = "done"`；
  8. `finally:` 注销一次性 MCP Token；异常或取消时保留已生成的 `overview_grid_file` 与部分 `zoom_history`，写入 `error` 并标记 `failed` / `cancelled`。

---

### 4.4 REST 接口、配置与生命周期集成

1. **新增 REST 接口（`src/dtk/api/v1/workflow_lab.py`）**：
   - `POST /api/v1/workflow-lab/items/{item_id}/analyze-frames`（`status_code=202`, `Depends(manage_pool)`, `openapi_extra={I18N_KEY: "workflow_lab_items_analyze_frames", **ACCEPTED_RESPONSES}`）：
     - 请求体 `WorkflowLabAnalyzeFramesRequest(agent_id: str, force: bool = False)`；
     - 异步启动阶段二拆帧编排并返回更新后的序列化条目（客户端通过 `GET /api/v1/workflow-lab/acp/sessions/{active_acp_session_id}/events` 订阅实时 SSE 进度）。
   - `GET /api/v1/workflow-lab/items/{item_id}/frames/{filename}`（`Depends(manage_pool)`, `openapi_extra={I18N_KEY: "workflow_lab_items_frame_get"}`）：
     - 安全解析 `overview_grid.jpg` 或 `frames/<filename>`，通过 `FileResponse` 返回图片（带 `Cache-Control: private, max-age=3600`），越界/非法文件名返回 `400`，不存在返回 `404`。
   - 联动更新：
     - `_serialize_item(item)` 增加 `"breakdown_error"`（从 `item.breakdown_json.get("error")` 派生，与 `transcript_error` 保持一致）；
     - `DELETE /api/v1/workflow-lab/items/{item_id}` 删除前同步取消 `workflow_lab_breakdown` 与 `workflow_lab_transcripts` 任务。
2. **新增 `BootstrapSettings` 配置（`src/dtk/core/config.py`）**：
   - `workflow_lab_breakdown_timeout_seconds: int = Field(default=600, ge=10)`
   - `workflow_lab_max_frames_per_call: int = Field(default=24, ge=1, le=60)`
   - `workflow_lab_max_total_frames: int = Field(default=96, ge=4, le=500)`
3. **应用装配与关闭清理（`src/dtk/api/app.py`）**：
   - `create_app()` 初始化 `app.state.workflow_lab_breakdown = BreakdownPipelineService(...)`；
   - `lifespan` 的 `finally:` 中调用 `await app.state.workflow_lab_breakdown.shutdown()`（置于 `acp_manager.shutdown()` 之前）。
4. **双语 OpenAPI 词条（`src/dtk/i18n/locales/en.json`、`zh.json`）**：
   - 补齐 `openapi.op.workflow_lab_items_analyze_frames`、`openapi.op.workflow_lab_items_frame_get`、`openapi.param.filename`（若缺失）及新请求体字段词条。

---

## 5. 分步实施计划

| 步骤 | 改动文件 | 职责与依赖 | 验证命令 |
| --- | --- | --- | --- |
| 1 | `src/dtk/workflow_lab/frames.py` | 实现切镜检测、`overview_grid.jpg` 接触表渲染（含无字体 `drawtext` 降级）、`FrameBudget`、`extract_frames_range`、`extract_frame_at` 与 `resolve_frame_file` | `uv run pytest tests/unit/workflow_lab/test_agentic_breakdown.py -k frames -q` |
| 2 | `src/dtk/workflow_lab/lab_mcp.py` | 依赖步骤 1；实现 `LabMcpRegistry`（一次性 Bearer Token）、4 个 MCP 工具与回环 `LabMcpHttpServer`（`127.0.0.1:0`） | `uv run pytest tests/unit/workflow_lab/test_agentic_breakdown.py -k mcp -q` |
| 3 | `src/dtk/workflow_lab/breakdown.py`、`src/dtk/workflow_lab/__init__.py` | 依赖步骤 1、2；实现宏观+逐镜 Pydantic Schema、`build_breakdown_prompt`、`BreakdownPipelineService` 及包导出 | `uv run pytest tests/unit/workflow_lab/test_agentic_breakdown.py -k pipeline -q` |
| 4 | `src/dtk/core/config.py`、`src/dtk/api/app.py`、`src/dtk/api/v1/workflow_lab.py`、`src/dtk/i18n/locales/en.json`、`src/dtk/i18n/locales/zh.json` | 依赖步骤 3；接入配置项、FastAPI lifespan 装配、新增 `analyze-frames` 与 `frames/{filename}` 路由及双语 OpenAPI 词条 | `uv run pytest tests/unit/test_openapi_completeness.py tests/unit/test_openapi_contract.py tests/unit/test_i18n.py tests/unit/test_public_endpoints.py -q` |
| 5 | `tests/unit/workflow_lab/test_agentic_breakdown.py` | 全链路单测：合成多色块切镜测试视频 + Mock ACP 子进程真实回调回环 HTTP MCP（调用 `get_video_context`、`extract_frames_range`、`extract_frame_at`、`save_shot_breakdown`）+ 越界/帧数上限/总预算/跨项 Token 隔离/路径穿越/API 鉴权覆盖 | 见下方全量验收命令 |

---

## 6. 验收标准与测试矩阵

### 6.1 核心测试用例覆盖（`tests/unit/workflow_lab/test_agentic_breakdown.py`）
1. **切镜探测与接触表渲染**：使用 `ffmpeg` 合成多色块硬切测试视频（如红→绿→蓝→黄 4 段，每段 1.5s），验证 `detect_scene_cuts` 检出切点、`generate_overview_grid` 产出非空 `overview_grid.jpg` 与初始关键帧。
2. **有界动态抽帧与安全防护**：验证 `extract_frames_range` 与 `extract_frame_at` 的时间戳越界（负数、`start >= end`、`end > duration`）、非法 `fps`、单次帧数超 `max_frames_per_call`、跨多次调用总预算耗尽（`FrameBudget`）及 `resolve_frame_file` 路径穿越（`../`、绝对路径、越界软链）均被严格拦截。
3. **内置 HTTP MCP 作用域鉴权与多模态返回**：验证缺失/伪造/已注销 Bearer Token 返回 `401`；合法 Token 调用 `tools/list`、`get_video_context`、`extract_frames_range`（返回 `text` 元数据 + `image` base64 块 + 记录 `zoom_history`）、`extract_frame_at` 与 `save_shot_breakdown`（含非法 Schema 返回 `isError: true` 后重试成功）。
4. **端到端 Stage 2 Agentic 编排**：通过 Mock ACP stdio 子进程读取 `session/new` 注入的 `mcpServers[0]`（URL + Bearer Token），真实发起 HTTP MCP 调用完成动态抽帧并提交拆解，验证 `breakdown_status == "done"`、`breakdown_json` 完整持久化 `overview_grid_file`、`zoom_history`、`shots[]` 及 MCP Token 事后自动失效。
5. **REST 接口与鉴权**：验证未认证访问 `POST /analyze-frames` 与 `GET /frames/{filename}` 被拒；认证后可触发阶段二、读取 `overview_grid.jpg` 与动态帧图片，并在删除工作项时正确取消任务与清理目录。

### 6.2 自动化门禁命令
```bash
uv run ruff check src tests && uv run ruff format --check src tests && uv run mypy && git diff --check
uv run pytest tests/unit tests/replay -q
```
