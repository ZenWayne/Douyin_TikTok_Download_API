# DTK-2 需求规格与实施计划：阶段一基于 ACP 多模态的带时间戳逐字稿导出管线

- **关联需求**：Plane `DTK-2` — `feat(workflow-lab,transcript): 实现阶段一基于 ACP 多模态的带时间戳逐字稿导出管线`
- **前置依赖**：`DTK-1`（已完成：`src/dtk/workflow_lab/acp/` 与 `/api/v1/workflow-lab/acp`）
- **日期**：2026-12-28
- **总路线图**：[2026-12-28-acp-video-workflow-lab-roadmap.md](./2026-12-28-acp-video-workflow-lab-roadmap.md)
- **开发规范**：[docs/dev-rules/README.md](../../dev-rules/README.md)
- **`needs_design` 判定**：`false`
  - **判定理由**：本单仅交付纯后端数据模型与 Alembic 迁移、视频探针与音频提取服务、阶段一 ACP 多模态逐字稿导出管线、`/api/v1/workflow-lab` REST 接口及单元测试，不涉及任何前端页面、UI 组件交互、视觉布局或原型设计（Web 控制台工作台 UI 明确归属下游 `DTK-5`）。Gate 1 审批通过后可直接进入 `04-Dev`。

---

## 1. 背景与目标

依托 `DTK-1` 已落地的本机 ACP（Agent Client Protocol, JSON-RPC 2.0 over stdio）多模态引擎，建设视频工作流实验室（Workflow Lab）的**阶段一：带时间戳结构化逐字稿（Transcript）导出管线**。

本单打通以下核心闭环：
1. 从已下载无水印视频（`media_downloads`）或新提交的抖音/TikTok 作品链接创建实验室工作项（`workflow_lab_items`）；
2. 为每个工作项建立隔离分析目录，使用 `ffprobe` 提取视频技术参数、使用 `ffmpeg` 抽取轻量单声道音频（`audio.mp3`）；
3. 通过 `DTK-1` 的 `AcpSessionManager` 驱动本机多模态 ACP Agent 输出严格符合 Pydantic Schema 的带时间戳逐字稿（含开场钩子台词、分段口播/画面字幕/音效点位、BGM 摘要，无口播纯音乐视频也能准确输出 `has_speech=false`）；
4. 支持实时复用 `DTK-1` 的 SSE 会话事件流追踪转写进度，并支持研发人员在进入阶段二拆帧分析前通过 REST 接口人工微调修订逐字稿。

---

## 2. 范围边界与 Non-Goals

### 2.1 本单交付范围（In-Scope）

1. **实验室工作项 ORM 模型与 Alembic 迁移**（`src/dtk/db/models.py`、`src/dtk/db/migrations/versions/0018_workflow_lab_items.py`）
2. **视频探针、隔离工作区与音频预处理**（`src/dtk/workflow_lab/media.py`）
3. **阶段一 ACP 多模态逐字稿导出与人工修订服务**（`src/dtk/workflow_lab/transcript.py`）
4. **工作流实验室 REST 接口**（`src/dtk/api/v1/workflow_lab.py`，挂载至 `/api/v1/workflow-lab`）
5. **配置项、FastAPI `lifespan` 任务生命周期清理与双语 OpenAPI 词条**（`src/dtk/core/config.py`、`src/dtk/api/app.py`、`src/dtk/api/routes/__init__.py`、`src/dtk/i18n/locales/en.json`、`src/dtk/i18n/locales/zh.json`）
6. **单元测试与合成媒体/Mock ACP 覆盖**（`tests/unit/workflow_lab/test_transcript_pipeline.py`、`tests/unit/test_db_models.py`）

### 2.2 明确 Non-Goals（下游边界）

- **不做**阶段二场景切点检测、接触表（contact sheet）、内置动态拆帧 HTTP MCP Server 及逐镜制作工艺拆解（归属 `DTK-3`）；本单仅在 `workflow_lab_items` 表中预留 `breakdown_status`、`breakdown_json` 槽位。
- **不做** `/home/wayne/tools/video_maker` 只读扫描、底座能力缺口对齐与导演 Skill 草稿校验/ZIP 导出（归属 `DTK-4`）；严禁修改 `/home/wayne/tools/video_maker`，本单仅预留 `skill_status`、`capability_gap_json`、`skill_draft_json` 槽位。
- **不做**任何 `web/` 前端页面、组件或前端 i18n 改动（归属 `DTK-5`）。
- **不引入**任何第三方付费 LLM SDK / API Key，不修改现有 `transcriptions` 离线 Whisper sidecar 管线。
- **不新增** `RUNTIME_SETTINGS` 键（避免触发 `tests/unit/test_repo_hygiene.py` 对 `web/pages/Settings.tsx` 分组同步的要求）；新增配置放在 `BootstrapSettings`。
- **PR 边界**：仅向 `ZenWayne/Douyin_TikTok_Download_API` 的 `main` 分支发起 PR，严禁提向上游 `Evil0ctal/Douyin_TikTok_Download_API`。

---

## 3. 代码实证调研与仓库门禁约束

基于仓库当前代码实测，本单必须严格遵守以下既有约定与自动化门禁：

1. **ORM 模型与迁移门禁**（`src/dtk/db/models.py`、`tests/unit/test_db_models.py`）：
   - SQLAlchemy ORM 模型集中定义在 `src/dtk/db/models.py`（`src/dtk/models/content.py` 为 Pydantic 领域模型）；
   - `TestTables.test_every_documented_table_is_mapped` 强制断言 `set(Base.metadata.tables) == set(models.TABLE_NAMES)`，因此新增 `WorkflowLabItem` 后**必须同步更新** `TABLE_NAMES` 与 `__all__`；
   - `TestEncryptedColumns.test_no_plaintext_credential_columns` 禁止任何表出现列名 `{"cookies", "cookie", "url", "password", "proxy_url", "secret"}`，因此链接字段必须命名为 `source_url`（禁止命名为 `url`）；
   - `TestMigrations.test_every_table_is_dropped_by_some_downgrade` 要求迁移文件 `0018_workflow_lab_items.py`（`down_revision = "0017"`）的 `downgrade()` 中显式包含 `op.drop_table("workflow_lab_items")`；
   - 结构体列统一使用 `JSONB(none_as_null=True)`，主键使用 `Uuid(as_uuid=True)` + `server_default=_NEW_UUID`（`gen_random_uuid()`），时间列使用 `DateTime(timezone=True)` + `server_default=_UTC_NOW`。
2. **媒体卷路径与下载联动约定**（`src/dtk/ops/capacity.py`、`src/dtk/api/routes/downloads.py`、`src/dtk/services/download_requests.py`）：
   - 线上下载媒体根目录为 `capacity.MEDIA_PATH`（`/var/lib/dtk/media`），容器环境亦通过 `DTK_MEDIA_DIR` 配置；本单通过 `BootstrapSettings.workflow_lab_media_dir`（或回退读取 `os.environ.get("DTK_MEDIA_DIR")` / `capacity.MEDIA_PATH`）解析媒体根目录，并对所有路径做 `resolved.relative_to(root.resolve())` 防路径穿越校验；
   - `MediaDownload.directory` 存相对路径 `<platform>/<author_uid>/<content_id>`，`MediaDownload.files` 为 JSONB 列表（含 `name`、`kind`、`state`、`content_type` 等）；
   - 从抖音/TikTok URL 联动触发下载直接复用 `dtk.services.download_requests.start()`，不另起一套 URL 解析或下载排队逻辑。
3. **源码纯英文与无占位符铁律**（`tests/unit/test_repo_hygiene.py`、`tests/unit/test_db_models.py::TestSourceIsEnglishOnly`）：
   - `src/dtk/**/*.py` 与 `tests/**/*.py` 中**严禁出现任何 CJK 字符**（含注释、docstring、日志、提示词模板与测试断言）；中文文案仅写入 `src/dtk/i18n/locales/zh.json`；
   - 不得残留 `TODO`、`FIXME`、`XXX` 或非抽象 `NotImplementedError`。
4. **双语 OpenAPI 与鉴权守卫**（`tests/unit/test_openapi_completeness.py`、`test_openapi_contract.py`、`test_i18n.py`、`test_public_endpoints.py`）：
   - `/api/v1/workflow-lab` 已在 `DTK-1` 加入 `PROTECTED_PREFIXES`，所有端点均使用 `manage_pool`（`operator` 及以上角色，API Key 需 `admin` 或 `identity:manage`），禁止匿名访问；
   - 每个路由须声明英文 `summary`、完整 docstring、`openapi_extra={I18N_KEY: "..."}`，所有 Path/Query 参数与 Pydantic 字段须有 `description=`，并在 `en.json` / `zh.json` 对称补齐 `openapi.tag.workflow_lab`、`openapi.op.*`、`openapi.param.*`、`openapi.field.*`。

---

## 4. 详细技术设计

### 4.1 数据模型与迁移（`src/dtk/db/models.py` + `0018_workflow_lab_items.py`）

新增表 `workflow_lab_items`（ORM 类 `WorkflowLabItem`）：

| 列名 | 类型 | 约束 / 默认值 | 说明 |
| --- | --- | --- | --- |
| `id` | `UUID` | PK, `server_default=gen_random_uuid()` | 工作项唯一 ID |
| `download_id` | `UUID \| None` | FK `media_downloads.id` (`ON DELETE SET NULL`), nullable | 关联的媒体下载记录 |
| `platform` | `Text` | NOT NULL, `CHECK IN ('douyin','tiktok','local')` | 来源平台 |
| `content_id` | `Text` | NOT NULL | 平台作品 ID（或本地标识） |
| `source_url` | `Text \| None` | nullable | 原始粘贴链接（命名避开 `url` 禁用词） |
| `title` | `Text` | NOT NULL, default `""` | 作品标题 |
| `author` | `Text \| None` | nullable | 作者昵称/标识 |
| `post_metadata` | `JSONB(none_as_null=True)` | nullable | 作品元数据快照（文案、标签、音乐、统计等） |
| `media_path` | `Text \| None` | nullable | 相对于媒体根目录的视频路径（如 `<dir>/video.mp4`） |
| `workspace_dir` | `Text` | NOT NULL | 相对于 `workflow_lab_data_dir` 的隔离目录（如 `workspaces/<id>`） |
| `media_probe_json` | `JSONB(none_as_null=True)` | nullable | `ffprobe` 探针技术参数 |
| `acp_agent_id` | `Text \| None` | nullable | 最近一次执行选用的 ACP Agent ID |
| `active_acp_session_id` | `Text \| None` | nullable | 最近/进行中的 ACP 会话 ID（供 SSE 事件流订阅） |
| `transcript_status` | `Text` | NOT NULL, default `'idle'`, `CHECK IN ('idle','pending','running','done','failed','cancelled')` | 阶段一逐字稿状态 |
| `breakdown_status` | `Text` | NOT NULL, default `'idle'`, 同上 `CHECK` | 阶段二拆帧状态（`DTK-3` 预留） |
| `skill_status` | `Text` | NOT NULL, default `'idle'`, 同上 `CHECK` | 阶段三 Skill 状态（`DTK-4` 预留） |
| `transcript_error` | `Text \| None` | nullable | 阶段一最近失败/取消原因 |
| `transcript_json` | `JSONB(none_as_null=True)` | nullable | 阶段一结构化逐字稿 |
| `breakdown_json` | `JSONB(none_as_null=True)` | nullable | 阶段二逐镜拆解结果（`DTK-3` 预留） |
| `capability_gap_json` | `JSONB(none_as_null=True)` | nullable | 底座能力缺口表（`DTK-4` 预留） |
| `skill_draft_json` | `JSONB(none_as_null=True)` | nullable | 导演 Skill 草稿包（`DTK-4` 预留） |
| `created_by` | `UUID \| None` | FK `users.id` (`ON DELETE SET NULL`), nullable | 创建人用户 ID |
| `created_at` | `DateTime(timezone=True)` | NOT NULL, `server_default=now()` | 创建时间 |
| `updated_at` | `DateTime(timezone=True)` | NOT NULL, `server_default=now()` | 最后更新时间 |

**索引**：
- `ix_workflow_lab_items_created_at` (`created_at DESC`)
- `ix_workflow_lab_items_platform_content` (`platform`, `content_id`)
- `ix_workflow_lab_items_download_id` (`download_id`)

**Alembic 迁移**：`src/dtk/db/migrations/versions/0018_workflow_lab_items.py`（`revision = "0018"`，`down_revision = "0017"`），创建表、约束与索引；`downgrade()` 显式 `op.drop_table("workflow_lab_items")`。

### 4.2 视频探针、隔离工作区与音频预处理（`src/dtk/workflow_lab/media.py`）

1. **隔离目录与防路径穿越**：
   - `resolve_workspace_dir(data_dir: Path, relative_workspace: str) -> Path`：解析后严格校验 `target.relative_to(workspaces_root)`，拒绝任何 `..` 或越界符号链接。
   - `resolve_media_file(media_root: Path, relative_media_path: str) -> Path`：解析后严格校验 `target.relative_to(media_root.resolve())` 且 `target.is_file()`。
   - `find_download_video_relative_path(download: MediaDownload) -> str | None`：从 `download.files` 中优先选取 `kind == "video"` 且 `state == "done"`（其次 `.mp4`/`.mov`/`.mkv`/`.webm` 后缀且 `state == "done"`）的条目，返回 `<download.directory>/<name>`。
2. **工作区准备（`prepare_item_workspace`）**：
   - 创建 `<workspace_dir>`；
   - 准备 `<workspace_dir>/video.mp4`：指向已校验的源无水印视频的只读符号链接（先清理旧链接，若文件系统不支持 symlink 则回退硬链/受控复制）；
   - 原子写入 `<workspace_dir>/post_meta.json`（包含 `item_id`, `platform`, `content_id`, `source_url`, `title`, `author`, `post_metadata`）。
3. **`ffprobe` 探针（`probe_video`）**：
   - 严格通过 `asyncio.create_subprocess_exec("ffprobe", "-v", "error", "-print_format", "json", "-show_format", "-show_streams", str(video_path))` 执行（带超时控制，默认 30s）；
   - 解析首个 video stream 与 audio stream，输出 Pydantic 模型 `MediaProbeResult`：
     - `duration_ms: int | None`
     - `width: int | None`, `height: int | None`
     - `fps: float | None`（解析 `avg_frame_rate` / `r_frame_rate` 分数字符串）
     - `has_audio: bool`
     - `video_codec: str | None`, `audio_codec: str | None`
     - `file_size_bytes: int`
   - 若 `ffprobe` 不存在或返回非零退出码，抛出结构化 `WorkflowLabMediaError`（携带截断 stderr 诊断信息）。
4. **`ffmpeg` 轻量单声道音频提取（`extract_mono_audio`）**：
   - 仅当 `probe.has_audio` 为 `True` 时执行；
   - `ffmpeg -y -i <video_path> -vn -ac 1 -ar 16000 -b:a 48k -f mp3 <workspace_dir>/audio.mp3`（单声道、16 kHz、48 kbps MP3，先写入 `.audio.mp3.tmp` 后 `os.replace` 原子落盘，超时默认 120s）；
   - 若 `probe.has_audio` 为 `False`，删除残留旧 `audio.mp3` 并返回 `None`（不报错）。

### 4.3 阶段一 ACP 多模态逐字稿导出管线（`src/dtk/workflow_lab/transcript.py`）

1. **结构化逐字稿 Pydantic Schema**：
   ```python
   class TranscriptSegment(BaseModel):
       start_ms: int = Field(ge=0, description="Segment start offset in milliseconds.")
       end_ms: int = Field(ge=0, description="Segment end offset in milliseconds.")
       speaker: str = Field(default="", description="Speaker label or role.")
       text: str = Field(default="", description="Spoken dialogue text in this segment.")
       on_screen_caption: str = Field(default="", description="Visible on-screen caption or subtitle text.")
       audio_cue: str = Field(default="", description="Music beat, SFX, or vocal tone cue.")
       # model_validator: enforce end_ms >= start_ms

   class TranscriptResult(BaseModel):
       has_speech: bool = Field(description="Whether spoken voiceover or dialogue is present.")
       language: str = Field(default="und", description="Primary detected language code.")
       full_text: str = Field(default="", description="Concatenated full spoken transcript.")
       hook_opening_line: str = Field(default="", description="Opening hook line in the first few seconds.")
       bgm_and_sfx_notes: str = Field(default="", description="Summary of background music rhythm and sound effects.")
       segments: list[TranscriptSegment] = Field(default_factory=list, description="Ordered timestamped transcript segments.")
       # model_validator: sort or verify non-decreasing start_ms; normalize whitespace
   ```
2. **后台调度器与并发保护（`TranscriptPipelineService`）**：
   - 挂载于 `app.state.workflow_lab_transcripts`，由 `lifespan` 在关闭时 `await service.shutdown()` 取消所有运行中任务；
   - 按 `item_id` 维护活跃 `asyncio.Task` 表，防止同一工作项并发启动两个阶段一任务（若已在运行中，拒绝重复启动并返回 `400`/`InvalidParam` 或 `409`）；
   - `start_transcription(...)` 在请求上下文内完成前置校验（工作项存在、Agent ID 有效、源视频已就绪或可从关联 `MediaDownload` 解析），将状态置为 `pending`、写入 `acp_agent_id` 并提交数据库事务后，立即启动后台协程执行：
     1. **准备媒体**：`prepare_item_workspace` → `probe_video` → 落库 `media_probe_json` →（若有音轨）`extract_mono_audio`；
     2. **建立 ACP 会话**：调用 `acp_manager.create_session(agent_id=agent_id, cwd=workspace_dir, permission_policy=PermissionPolicy(auto_approve_workspace=True, timeout_seconds=...))`，将 `active_acp_session_id = session.session_id` 与 `transcript_status = "running"` 立即落库，使前端/调用方能立刻通过 `GET /api/v1/workflow-lab/acp/sessions/{session_id}/events` 订阅实时进度；
     3. **组装多模态 Prompt**：
        - `TextInput`（纯英文指令）：明确说明工作区内的 `audio.mp3`（若存在）、`video.mp4`、`post_meta.json` 与 `media_probe_json`，给出精确 JSON Schema，要求 Agent 将最终结构化结果写入工作区 `transcript.json` 并在最终消息中输出同构 JSON；若 `has_audio == False`，明确要求设置 `has_speech: false` 并重点记录画面字幕与节奏摘要；
        - 若 `audio.mp3` 存在且体积 `<= workflow_lab_audio_inline_max_bytes`（默认 `10 * 1024 * 1024`，10 MiB）：追加 `AudioInput(mime_type="audio/mpeg", file_path=audio_path)`，交由 `DTK-1` `prepare_prompt_blocks` 按 `capabilities.prompt.audio` 自动选择内联 base64 直传或路径降级；若超出体积阈值，仅在文本块中提供 `audio.mp3` 绝对路径并记录日志；
     4. **解析与严格校验（双通道回写）**：
        - 优先读取 `<workspace_dir>/transcript.json` 并用 `TranscriptResult.model_validate(...)` 校验；
        - 若文件不存在或非合法 JSON，则从 `PromptResult.text` 提取最后一个 fenced ` ```json ... ``` ` 代码块或顶层 JSON 对象再行校验；
        - 校验通过：原子同步落盘规范化后的 `<workspace_dir>/transcript.json`，更新 DB `transcript_json`、`transcript_status = "done"`、`transcript_error = None`、`updated_at`；
        - 校验失败 / ACP 异常 / 媒体异常 / 任务被取消：分别落库 `transcript_status = "failed"` 或 `"cancelled"` 及 `transcript_error` 摘要（不覆盖已有的历史错误以外的业务字段）。
3. **人工修订（`save_manual_transcript`）**：
   - 校验目标工作项不处于 `running` 状态（避免与运行中转写任务互相覆盖）；
   - 使用 `TranscriptResult.model_validate` 校验修订内容；
   - 更新 `transcript_json`、`transcript_status = "done"`、`transcript_error = None`、`updated_at`，并同步原子写入 `<workspace_dir>/transcript.json`（若工作区存在），确保下游阶段二（`DTK-3`）读取到人工确认版本。

### 4.4 REST 接口（`src/dtk/api/v1/workflow_lab.py`）

挂载前缀：`/api/v1/workflow-lab`，tag：`workflow_lab`，注册于 `src/dtk/api/routes/__init__.py` 的 `ROUTERS`（紧邻 `workflow_lab_acp.router`，位于 `content.router` 之前）。全部端点使用 `manage_pool` 鉴权。

| 方法与路径 | 状态码 | 功能与关键契约 |
| --- | --- | --- |
| `POST /api/v1/workflow-lab/items` | `201` | 创建工作项。支持：① `download_id`（关联已完成 `MediaDownload` 及可选 `ArchivedContent`）；② `source_url`（或 `platform` + `content_id`），优先复用该作品最新的已完成本地下载，否则在 downloader 已配置时调用 `download_requests.start()` 触发下载并绑定 `download_id`；支持可选 `title`、`author` 覆写 |
| `GET /api/v1/workflow-lab/items` | `200` | 分页列出工作项（`limit`, `offset`, `platform`, `transcript_status`，按 `created_at DESC` 排序，返回 `items` 与 `total`） |
| `GET /api/v1/workflow-lab/items/{item_id}` | `200` | 获取单个工作项完整详情（含 `media_probe`、`transcript`、`active_acp_session_id`、各阶段状态与错误信息）；若关联网盘下载刚完成且 `media_path` 尚未回填，自动按 `download_id` 刷新解析 |
| `DELETE /api/v1/workflow-lab/items/{item_id}` | `200` | 删除工作项：取消运行中转写任务、关闭关联 ACP 会话、安全清理 `workspaces/<item_id>` 目录并删除数据库记录（不删除 `media_downloads` 原视频） |
| `POST /api/v1/workflow-lab/items/{item_id}/transcribe` | `202` | 请求体 `{agent_id: str, force: bool = false}`；校验 Agent 存在且源视频就绪，异步启动阶段一 ACP 逐字稿导出，立即返回工作项最新状态（含 `transcript_status`、`acp_agent_id`、`active_acp_session_id`） |
| `PUT /api/v1/workflow-lab/items/{item_id}/transcript` | `200` | 人工微调修订逐字稿（请求体为 `TranscriptResult` 字段），经 Pydantic 严格校验后落库并同步写入工作区 `transcript.json` |

### 4.5 新增 Bootstrap 配置项（`src/dtk/core/config.py`）

在 `BootstrapSettings` 中补充：
- `workflow_lab_media_dir: str = ""`（为空时依次回退 `os.environ.get("DTK_MEDIA_DIR")` 与 `capacity.MEDIA_PATH`，方便本地开发与单元测试指定媒体目录）
- `workflow_lab_audio_inline_max_bytes: int = Field(default=10 * 1024 * 1024, ge=1024)`（ACP 内联音频块体积上限，默认 10 MiB）
- `workflow_lab_transcript_timeout_seconds: int = Field(default=300, ge=10)`（阶段一 ACP 转写单回合超时，默认 300s）

---

## 5. 分步实施计划

| 步骤 | 改动文件 | 核心内容 | 依赖 |
| --- | --- | --- | --- |
| **Step 1：Bootstrap 配置扩展** | `src/dtk/core/config.py` | 新增 `workflow_lab_media_dir`、`workflow_lab_audio_inline_max_bytes`、`workflow_lab_transcript_timeout_seconds` | 无 |
| **Step 2：ORM 模型与 Alembic 迁移** | `src/dtk/db/models.py`<br>`src/dtk/db/migrations/versions/0018_workflow_lab_items.py`<br>`tests/unit/test_db_models.py` | 新增 `WorkflowLabItem`、`TABLE_NAMES` 与 `__all__` 注册；编写 `0018_workflow_lab_items.py`（`upgrade` + `downgrade`）；同步更新 `test_db_models.py` 断言 | Step 1 |
| **Step 3：视频探针与音频预处理模块** | `src/dtk/workflow_lab/media.py` | 实现路径防穿越校验、下载视频解析、隔离工作区准备（`video.mp4` 软链 + `post_meta.json`）、`ffprobe` 探针、`ffmpeg` 16kHz 单声道 MP3 抽取（含无音轨跳过） | Step 1 |
| **Step 4：阶段一 ACP 逐字稿导出服务** | `src/dtk/workflow_lab/transcript.py`<br>`src/dtk/workflow_lab/__init__.py` | 实现 `TranscriptSegment` / `TranscriptResult` Pydantic Schema、多模态 Prompt 组装（内联音频阈值 + 路径降级）、双通道结果提取（`transcript.json` 优先 + 文本 JSON 兜底）、后台任务调度/异常恢复与人工修订落盘 | Step 2, Step 3 |
| **Step 5：REST 路由、Lifespan 与双语 i18n** | `src/dtk/api/v1/workflow_lab.py`<br>`src/dtk/api/v1/__init__.py`<br>`src/dtk/api/routes/__init__.py`<br>`src/dtk/api/app.py`<br>`src/dtk/i18n/locales/en.json`<br>`src/dtk/i18n/locales/zh.json` | 挂载 `/api/v1/workflow-lab` 6 个端点；在 `create_app`/`lifespan` 注册与优雅关闭 `workflow_lab_transcripts` 服务；对称补齐中英文 OpenAPI 词条 | Step 4 |
| **Step 6：单元测试与全量门禁验证** | `tests/unit/workflow_lab/test_transcript_pipeline.py` | 使用 `ffmpeg` 合成极小有音轨/无音轨 MP4 样本 + Mock stdio ACP Agent 覆盖全链路（探针、抽音频、防穿越、内联/路径降级、Schema 校验、无口播视频、失败恢复、REST CRUD/URL 下载联动、人工修订与 OpenAPI/hygiene 守卫） | Step 5 |

---

## 6. 验证计划与验收标准

### 6.1 定向单元测试覆盖清单（`tests/unit/workflow_lab/test_transcript_pipeline.py`）

1. **合成媒体与探针/抽音频**：
   - 使用 `ffmpeg` 现场生成 1 秒合成 MP4（带正弦波音轨）与 1 秒纯画面无音轨 MP4；
   - 验证 `probe_video` 正确返回时长、分辨率、帧率及 `has_audio=True/False`；
   - 验证有音轨时 `extract_mono_audio` 生成有效单声道 16kHz `audio.mp3`，无音轨时返回 `None` 不报错；
   - 验证路径穿越（`../escape`）被拒绝。
2. **ACP 多模态逐字稿导出与降级**：
   - Mock ACP Agent 支持 `audio: true` 且音频体积在阈值内：验证 `session/prompt` 收到内联 `audio` 块，并正确读取工作区 `transcript.json` 回写；
   - Mock ACP Agent 声明 `audio: false`（或音频超阈值）：验证自动降级为工作区绝对路径文本引用，且从回复文本 JSON 兜底解析成功；
   - 无音轨纯音乐/纯画面视频：验证输出 `has_speech=False` 及 `bgm_and_sfx_notes`/`on_screen_caption`；
   - Schema 校验失败（如 `end_ms < start_ms`）与 ACP 子进程崩溃：验证状态正确转入 `failed` 并记录 `transcript_error`，支持重试恢复。
3. **REST API 与人工修订**：
   - 通过 `download_id` 与 `source_url`（Mock `download_requests.start`）创建工作项、列表分页过滤、详情查询与删除（验证清理隔离工作区但保留源媒体文件）；
   - `POST /items/{id}/transcribe` 异步触发并追踪完成；
   - `PUT /items/{id}/transcript` 人工修订保存成功且同步更新 `transcript.json`，非法时间戳被 400 拒绝；
   - 鉴权守卫与 `test_db_models.py`、`test_openapi_completeness.py`、`test_i18n.py`、`test_repo_hygiene.py` 全部通过。

### 6.2 验收命令

```bash
uv run ruff check src tests && uv run ruff format --check src tests && uv run mypy && git diff --check
uv run pytest tests/unit/workflow_lab/test_transcript_pipeline.py tests/unit/test_db_models.py -q
uv run pytest tests/unit tests/replay -q
```
