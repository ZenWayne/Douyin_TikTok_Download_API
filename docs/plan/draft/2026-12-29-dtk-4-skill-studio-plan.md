# DTK-4 需求规格与实施计划：只读对齐 video_maker 底座能力缺口并生成/校验标准导演 Skill 草稿包

- **关联需求**：Plane `DTK-4` — `feat(workflow-lab,skills): 只读对齐 video_maker 底座能力缺口并生成/校验标准导演 Skill 草稿包`
- **前置依赖**：
  - `DTK-1`（已完成：`src/dtk/workflow_lab/acp/`）
  - `DTK-2`（已完成：`workflow_lab_items`、`src/dtk/workflow_lab/media.py`、`src/dtk/workflow_lab/transcript.py`）
  - `DTK-3`（已完成：`src/dtk/workflow_lab/frames.py`、`src/dtk/workflow_lab/lab_mcp.py`、`src/dtk/workflow_lab/breakdown.py`）
- **日期**：2026-12-29
- **总路线图**：[2026-12-28-acp-video-workflow-lab-roadmap.md](./2026-12-28-acp-video-workflow-lab-roadmap.md)
- **开发规范**：[docs/dev-rules/README.md](../../dev-rules/README.md)
- **`needs_design` 判定**：`false`
  - **判定理由**：本单仅交付纯后端模块（`video_maker` 底座能力只读扫描器、Skill 静态校验与 ZIP 打包器、Stage 3 ACP 能力映射与导演 Skill 草稿编排服务、`/api/v1/workflow-lab` 4 个后端 REST 接口、配置与生命周期集成及单元测试），不涉及任何前端页面、UI 组件交互、视觉布局或原型设计（Web 控制台工作台 UI 明确归属下游 `DTK-5`）。Gate 1 审批通过后可直接进入 `04-Dev`。

---

## 1. 背景与目标

在 `DTK-2`（阶段一：ACP 多模态带时间戳逐字稿导出）与 `DTK-3`（阶段二：Agentic 动态拆帧与逐镜制作流程拆解）完成后，本单落地视频工作流实验室（Workflow Lab）的**阶段三后端闭环**：将逐镜拆解结果**单向对齐到 `video_maker` 现有底座能力**（严格只读扫描，绝不修改 `/home/wayne/tools/video_maker` 任何代码），自动产出两类可落地研发资产：

1. **底座复用与能力缺口清单（`capability_gap_json`）**：逐环节标注可直接复用的 `video_maker` Skill / MCP 工具路由与视频生成输入模式，并结构化提炼缺失能力、阻塞效果、最小演进建议以及可一键复制提单的 Plane 需求卡 Markdown；
2. **标准导演 Skill 草稿包（`skill_draft_json` + `.zip` 导出）**：将参考视频去具体案例化、参数化为标准导演 Skill 文件集（`SKILL.md` + `references/shot-blueprint.md` + `references/prompt-templates.md` + `references/audio-pacing.md`），内置与 `video_maker` `skill_validator.py` 规则完全一致的静态校验器，支持在线编辑实时校验与标准 `<slug>/...` `.zip` 导出，供研发人工评审后再按需合入 `video_maker`。

---

## 2. 范围边界与 Non-Goals

### 2.1 本单交付范围（In-Scope）

1. **`video_maker` 底座能力只读扫描器**（`src/dtk/workflow_lab/capability_scanner.py`）
2. **Skill 静态校验器与标准 ZIP 打包器**（`src/dtk/workflow_lab/skill_validator.py`）
3. **Stage 3 ACP 能力映射与导演 Skill 草稿编排服务**（`src/dtk/workflow_lab/skill_studio.py`）
4. **REST 接口、配置与生命周期集成**（`src/dtk/api/v1/workflow_lab.py`、`src/dtk/core/config.py`、`src/dtk/api/app.py`、`src/dtk/workflow_lab/__init__.py`、`pyproject.toml`、`src/dtk/i18n/locales/en.json`、`src/dtk/i18n/locales/zh.json`）
5. **单元测试**（`tests/unit/workflow_lab/test_skill_studio.py`）

### 2.2 明确 Non-Goals（下游与跨仓边界）

- **严禁侵入 `video_maker` 仓库**：严禁修改、创建或删除 `/home/wayne/tools/video_maker` 下的任何文件，也严禁在运行时 `import` 或执行 `video_maker` 的 Python 代码；所有扫描必须通过只读文件读取 + `yaml.safe_load` + `ast.parse` 静态分析完成。
- **不做数据库表结构变更与新 Alembic 迁移**：`src/dtk/db/models.py` 中的 `WorkflowLabItem` 已预留 `skill_status`（`CHECK IN ('idle','pending','running','done','failed','cancelled')`）、`capability_gap_json`（`JSONB`）与 `skill_draft_json`（`JSONB`）列；Stage 3 失败原因落入 `skill_draft_json["error"]`，并在 `_serialize_item()` 中投影为 `skill_error` 便捷字段（与 `breakdown_error` 保持一致）。
- **不做任何 `web/` 前端页面、组件或前端 i18n 改动**（归属下游 `DTK-5`）。
- **不新增 `RUNTIME_SETTINGS` 键**：避免触发 `tests/unit/test_repo_hygiene.py` 对 `web/pages/Settings.tsx` 分组同步门禁；新增配置统一置于 `BootstrapSettings`（`DTK_VIDEO_MAKER_REPO_PATH`、`DTK_WORKFLOW_LAB_SKILL_TIMEOUT_SECONDS`）。
- **不引入第三方付费 LLM SDK / API Key**，不引入未锁定的新第三方包：`pyyaml==6.0.3` 已存在于 `uv.lock`（原作为 `uvicorn[standard]` 的传递依赖），本单仅在 `pyproject.toml` `dependencies` 中显式补列 `"pyyaml>=6.0"` 以消除隐式依赖风险。
- **PR 边界**：仅向 `ZenWayne/Douyin_TikTok_Download_API` 的 `main` 分支发起 PR，严禁提向上游 `Evil0ctal/Douyin_TikTok_Download_API`。

---

## 3. 代码实证调研与仓库门禁约束

基于当前仓库与 `/home/wayne/tools/video_maker`（只读实测）的真实代码，本单设计严格对齐以下事实：

1. **`video_maker` Skill 静态校验基准（实测 `/home/wayne/tools/video_maker/backend/app/services/skill_validator.py` 与 `backend/app/config.py`）**：
   - `SLUG_RE = r"^[a-z0-9]+(-[a-z0-9]+)*$"`，`SLUG_MAX_LEN = 64`，`RESERVED_SLUGS = {"public", "system", "import", "validate"}`；
   - `TITLE_MAX_LEN = 120`、`DESCRIPTION_MAX_LEN = 1024`、`CATEGORY_MAX_LEN = 40`、`MAX_PATH_DEPTH = 3`；
   - `ALLOWED_SUBDIRS = {"references", "scripts", "templates"}`、`ALLOWED_ROOT_EXTENSIONS = {".md"}`、`ALLOWED_EXTENSIONS = {".md", ".txt", ".json", ".yaml", ".yml", ".py", ".mjs", ".js", ".ts", ".sh", ".csv"}`；
   - 体积与数量上限（来自 `video_maker/backend/app/config.py:1059-1061`）：`skills_max_files_per_skill = 30`、`skills_max_file_bytes = 256 * 1024`（256 KiB）、`skills_max_bundle_bytes = 2 * 1024 * 1024`（2 MiB）；
   - `SKILL.md` 必须位于根目录且以 `---\n` YAML frontmatter 开头、`\n---` 结束，由 `yaml.safe_load` 解析为 mapping，包含非空合法 `name` 与非空 `description`；
   - 路径禁止 `\x00`、反斜杠 `\`、前导 `/`、Windows 盘符 `^[a-zA-Z]:`、空段、`.`/`..`、隐藏文件/目录（`.` 开头）、未规范化路径、长度 `> 256` 及重复路径；内容禁止 `\x00` 且必须为合法 UTF-8。
2. **`video_maker` 仓库目录与能力结构（只读实测）**：
   - `deploy/skills/*/SKILL.md` 当前包含 15 个系统 Skill（如 `tvc-director`、`creative-director`、`one-shot-director`、`blender-3d-studio`、`studio-editing`、`shot-breakdown`、`continuity-review`、`dialogue-authoring`、`seedance-prompting`、`veo-prompting`、`model-switching`、`script-development`、`world-scene-builder`、`cloud-sandbox`、`generic-prompt`），均为标准 YAML frontmatter (`name` + `description`)；
   - `backend/mcp_server/*.py`（`server.py`、`video.py`、`blender.py`、`timeline.py`、`skills.py`、`worlds.py`、`sandbox.py` 等）统一使用 `@mcp_tool(mcp, cost_tier="readonly"|"write"|"billable"|"destructive")` 装饰器注册工具，且 docstring 首行为单行 `display_label`；`tool_meta.py` 中维护 `BUILTIN_AGENT_TOOL_META`；
   - `backend/app/models/schemas.py` 中视频生成 `input_mode` 枚举为 `Literal['text', 'first_frame', 'first_last', 'tail_frame', 'reference']`。
3. **本仓库既有 Stage 1 / Stage 2 架构复用**：
   - `WorkflowLabItem`（`src/dtk/db/models.py:974-1060`）已具备 `skill_status`、`capability_gap_json`、`skill_draft_json` 字段；
   - `src/dtk/api/v1/workflow_lab.py` 已在 `_serialize_item()` 中返回 `skill_status`、`capability_gap`、`skill_draft`，本单仅需补齐 `skill_error` 投影与 4 个新端点，并在删除/Stage 1/Stage 2 启动前与 Stage 3 服务做好取消与互斥联动；
   - `src/dtk/workflow_lab/transcript.py` 的 `_extract_json_candidates` 与 `ERROR_TEXT_MAX_LEN`、`src/dtk/workflow_lab/media.py` 的 `resolve_workspace_dir` 与 `atomic_write_json` 可直接复用。
4. **代码语言与 OpenAPI / i18n 门禁（实测 `tests/unit/test_repo_hygiene.py`、`test_openapi_completeness.py`、`test_i18n.py`）**：
   - `src/dtk/**/*.py` 与 `tests/**/*.py` 中**严禁出现任何 CJK 字符**（包括注释、docstring、校验错误消息、提示词模板、内置能力快照与测试断言）；
   - `/api/v1/workflow-lab` 已在 `PROTECTED_PREFIXES` 中，所有新增端点必须 `Depends(manage_pool)`，并补齐英文 `summary`、完整 docstring、`openapi_extra={I18N_KEY: ...}`、所有 Path/Query/Body 字段 `description=`，以及 `en.json` / `zh.json` 对称词条。

---

## 4. 详细技术设计

### 4.1 `video_maker` 底座能力只读扫描器（`src/dtk/workflow_lab/capability_scanner.py`）

#### 核心数据模型（Pydantic v2）
1. **`VideoMakerSkillSummary`**：
   - `slug: str`、`title: str`、`description: str`、`category: str = "system"`、`files: list[str]`（该 Skill 目录下的相对文件列表，如 `["SKILL.md", "references/..."]`）。
2. **`VideoMakerMcpToolSummary`**：
   - `name: str`、`module: str`（如 `"server"`、`"video"`、`"blender"`、`"timeline"`、`"builtin"`）、`cost_tier: Literal["readonly", "write", "billable", "destructive"]`、`display_label: str`。
3. **`VideoGenerationModeSummary`**：
   - `mode: str`（`text`、`first_frame`、`first_last`、`tail_frame`、`reference`、`blender_3d`、`studio_multitrack`）
   - `available: bool`
   - `description: str`
   - `evidence: list[str]`（命中的 Skill slug、MCP 工具或 schema 线索）。
4. **`CapabilityCatalogSnapshot`**：
   - `source: Literal["repo_scan", "builtin_snapshot"]`
   - `repo_path: str`
   - `repo_available: bool`
   - `scanned_at: str`（ISO-8601 UTC）
   - `skills: list[VideoMakerSkillSummary]`
   - `mcp_tools: list[VideoMakerMcpToolSummary]`
   - `video_generation_modes: list[VideoGenerationModeSummary]`
   - `summary: dict[str, int]`（`skill_count`、`mcp_tool_count`、`available_mode_count`）
   - 方法 `to_prompt_context() -> str`：输出结构紧凑的纯英文能力目录摘要（含 Skill 列表、按模块分组的 MCP 工具名列表、支持的视频生成与 3D/Studio 模式），供 Stage 3 ACP Prompt 注入。

#### 只读扫描与回退策略
- **入口函数**：`scan_video_maker_capabilities(repo_path: str | Path | None = None) -> CapabilityCatalogSnapshot`（另提供轻量进程内缓存包装类 `VideoMakerCapabilityScanner(repo_path)`，支持 `get_snapshot(refresh: bool = False)`）。
- **只读与安全约束**：
  - 仅调用 `Path.is_dir()`、`iterdir()`、`read_text(encoding="utf-8", errors="replace")`；绝不执行任何写操作或子进程调用；
  - 扫描 `deploy/skills/` 时跳过隐藏目录与指向仓库外的符号链接（`resolve().relative_to(root_resolved)` 检查）；
  - 扫描 `backend/mcp_server/*.py` 时通过 `ast.parse()` 静态遍历 `FunctionDef` / `AsyncFunctionDef` 装饰器：识别 `@mcp_tool(..., cost_tier=...)`，提取工具名（优先 `name=` 关键字参数，否则函数名）、`cost_tier` 与 `ast.get_docstring(node)` 首行；单文件解析失败仅记 debug 日志并跳过，不中断整体扫描；
  - 扫描 `backend/app/models/schemas.py` 时静态检测 `input_mode` 字面量（`text`、`first_frame`、`first_last`、`tail_frame`、`reference`），并结合是否发现 `blender-3d-studio`/`blender.py` 与 `studio-editing`/`timeline.py` 汇总 `video_generation_modes`；
  - **优雅回退**：当 `repo_path` 为空、目录不存在、无读取权限、或既未发现 `deploy/skills` 也未发现 `backend/mcp_server` 时，返回内置基线快照 `build_builtin_capability_snapshot(repo_path=...)`（`source="builtin_snapshot"`, `repo_available=False`），覆盖 `video_maker` 已知核心 Skill、MCP 工具与全部 7 项视频生成/3D/Studio 能力模式，保证容器与 CI 环境零报错运行。

---

### 4.2 Skill 静态校验器与标准 ZIP 打包器（`src/dtk/workflow_lab/skill_validator.py`）

#### 常量（100% 对齐 `video_maker`）
- `SLUG_RE = re.compile(r"^[a-z0-9]+(-[a-z0-9]+)*$")`
- `RESERVED_SLUGS: Final[frozenset[str]] = frozenset({"public", "system", "import", "validate"})`
- `SLUG_MAX_LEN = 64`、`TITLE_MAX_LEN = 120`、`DESCRIPTION_MAX_LEN = 1024`、`CATEGORY_MAX_LEN = 40`、`MAX_PATH_DEPTH = 3`、`MAX_PATH_LEN = 256`
- `MAX_FILES_PER_SKILL = 30`、`MAX_FILE_BYTES = 256 * 1024`、`MAX_BUNDLE_BYTES = 2 * 1024 * 1024`
- `ALLOWED_SUBDIRS: Final[frozenset[str]] = frozenset({"references", "scripts", "templates"})`
- `ALLOWED_ROOT_EXTENSIONS: Final[frozenset[str]] = frozenset({".md"})`
- `ALLOWED_EXTENSIONS: Final[frozenset[str]] = frozenset({".md", ".txt", ".json", ".yaml", ".yml", ".py", ".mjs", ".js", ".ts", ".sh", ".csv"})`

#### 数据模型与核心 API
1. **`SkillValidationIssue(BaseModel)`**：`code: str`、`field: str`、`message: str`（纯英文）、`line: int | None = None`、`path: str | None = None`。
2. **`SkillFileInput(BaseModel)`**：`path: str`、`content: str`。
3. **`ValidatedSkillFile(BaseModel)`**：`relative_path: str`、`content_text: str`、`size_bytes: int`、`sha256: str`。
4. **`SkillValidationReport(BaseModel)`**：
   - `valid: bool`
   - `slug: str | None = None`、`title: str | None = None`、`description: str | None = None`、`category: str | None = None`
   - `file_count: int`、`total_bytes: int`、`content_sha256: str | None = None`
   - `issues: list[SkillValidationIssue] = Field(default_factory=list)`
5. **`ValidatedSkillBundle(BaseModel)`**：通过全部校验的不可变结果包（含 `slug`、`title`、`description`、`category`、`files: list[ValidatedSkillFile]`、`total_bytes`、`content_sha256`）。
6. **`SkillValidationError(ValueError)`**：携带 `code: str`、`message: str`、`issues: list[SkillValidationIssue]`。
7. **核心函数**：
   - `validate_slug(slug: str) -> str`
   - `validate_relative_path(raw_path: str) -> str`
   - `parse_and_validate_skill_md(content: str, *, expected_slug: str | None = None, fallback_title: str | None = None, fallback_category: str | None = None) -> ParsedSkillFrontmatter`
   - `validate_skill_files(files: Sequence[SkillFileInput], *, expected_slug: str | None = None, max_files=MAX_FILES_PER_SKILL, max_file_bytes=MAX_FILE_BYTES, max_bundle_bytes=MAX_BUNDLE_BYTES) -> ValidatedSkillBundle`（失败时抛 `SkillValidationError`）
   - `evaluate_skill_files(...) -> tuple[SkillValidationReport, ValidatedSkillBundle | None]`：收集完整校验问题而不中断（用于在线编辑实时返回全部 `issues`，同时在 `valid=True` 时一并返回 `ValidatedSkillBundle`）。
   - `build_skill_zip_bytes(files: Sequence[SkillFileInput], *, expected_slug: str | None = None) -> tuple[ValidatedSkillBundle, bytes]`：
     - 先调用 `validate_skill_files` 强制门禁，任何不合法草稿拒绝打包；
     - 使用标准库 `zipfile.ZipFile(..., compression=zipfile.ZIP_DEFLATED)` 将每个文件按字典序写入 `<bundle.slug>/<file.relative_path>`（例如 `my-director/SKILL.md`、`my-director/references/shot-blueprint.md`），统一 UTF-8 编码与确定性权限位（`0o644`），保证解压即符合 `video_maker` 导入契约。

---

### 4.3 Stage 3 ACP 能力映射与导演 Skill 草稿服务（`src/dtk/workflow_lab/skill_studio.py`）

#### 常量与工作区文件
- `DEFAULT_SKILL_TIMEOUT_SECONDS: Final[float] = 300.0`
- `CAPABILITY_CATALOG_FILENAME: Final[str] = "capability_catalog.json"`
- `CAPABILITY_GAP_FILENAME: Final[str] = "capability_gap.json"`
- `SKILL_DRAFT_FILENAME: Final[str] = "skill_draft.json"`
- `SKILL_STUDIO_OUTPUT_FILENAME: Final[str] = "skill_studio_output.json"`
- 推荐生成的 4 个标准导演 Skill 文件路径：
  - `SKILL.md`
  - `references/shot-blueprint.md`
  - `references/prompt-templates.md`
  - `references/audio-pacing.md`

#### 核心数据结构（Pydantic v2）
1. **`CapabilityReuseItem`**：
   - `stage_or_shot: str`（对应阶段或镜头范围，如 `"Shot 1-2 (Opening Hook)"`）
   - `production_requirement: str`（需要的制作效果/工艺）
   - `video_maker_capability: str`（匹配的底座能力说明）
   - `matched_skills: list[str]`（可复用的 `video_maker` Skill slug）
   - `matched_mcp_tools: list[str]`（可复用的 MCP 工具名）
   - `recommended_input_mode: str`（如 `first_frame` / `first_last` / `reference` / `blender_3d` / `studio_multitrack`）
   - `notes: str = ""`
2. **`CapabilityGapItem`**：
   - `gap_id: str`（短标识，如 `"gap-beat-sync-auto-cut"`）
   - `capability_name: str`（缺失能力名称）
   - `blocked_effect: str`（阻塞的具体制作效果）
   - `affected_shots: list[int] = Field(default_factory=list)`
   - `priority: Literal["high", "medium", "low"] = "medium"`
   - `minimal_evolution_proposal: str`（最小演进方案建议）
   - `plane_issue_markdown: str`（可直接一键复制创建 Plane 需求卡的完整 Markdown，包含背景、阻塞效果、最小改动范围与验收标准）
3. **`CapabilityMappingResult`**：
   - `summary: str`
   - `reusable_capabilities: list[CapabilityReuseItem]`
   - `gaps: list[CapabilityGapItem]`
   - `catalog_source: Literal["repo_scan", "builtin_snapshot"]`
   - `catalog_scanned_at: str`
4. **`SkillDraftFile`**：
   - `path: str`（相对路径，如 `"SKILL.md"`、`"references/shot-blueprint.md"`）
   - `content: str`
5. **`SkillDraftArtifactPayload`**（持久化至 `WorkflowLabItem.skill_draft_json`）：
   - `slug: str | None = None`
   - `title: str | None = None`
   - `description: str | None = None`
   - `category: str | None = None`
   - `files: list[SkillDraftFile] = Field(default_factory=list)`
   - `validation: SkillValidationReport | None = None`
   - `generated_at: str | None = None`
   - `updated_at: str | None = None`
   - `error: str | None = None`

#### `SkillStudioService` 编排与状态机
- 构造依赖：`acp_manager: AcpSessionManager`、`capability_scanner: VideoMakerCapabilityScanner`、`data_dir: str | Path`、`skill_timeout_seconds: float = DEFAULT_SKILL_TIMEOUT_SECONDS`、`session_factory: SessionFactory | None = None`。
- **异步生成 `start_generation(db, item, *, agent_id, force=False, target_slug=None, stage1_running=False, stage2_running=False)`**：
  1. 校验 `agent_id` 存在（`await self.acp_manager.agent_store.get_agent(agent_id)`）；
  2. 若提供 `target_slug`，先调用 `validate_slug(target_slug)`（不合法直接抛 `InvalidParam`）；
  3. 互斥与前置校验：
     - Stage 1 或 Stage 2 正在运行（`stage1_running` / `stage2_running` / `transcript_status in ("pending","running")` / `breakdown_status in ("pending","running")`）→ 抛 `InvalidParam`；
     - `transcript_status != "done"` 或 `transcript_json` 为空 → 抛 `InvalidParam`；
     - `breakdown_status != "done"` 或 `breakdown_json` 为空 → 抛 `InvalidParam`；
     - 当前 item 已在运行 Stage 3（`self.is_running(item.id)`）或 `not force and item.skill_status in ("pending", "running")` → 抛 `InvalidParam`；
  4. 状态迁移：关闭旧 `active_acp_session_id`，置 `item.acp_agent_id = agent_id`、`item.active_acp_session_id = None`、`item.skill_status = "pending"`，清理旧 `skill_draft_json["error"]`，提交 DB 后启动后台 `asyncio.Task` `_run_generation_task(item.id, agent_id, target_slug)`。
- **后台任务 `_run_generation_task`**：
  1. 读取 `item.transcript_json`、`item.breakdown_json`、`item.post_metadata` 并执行 `self.capability_scanner.get_snapshot()`；
  2. 将只读能力快照原子写入工作区 `capability_catalog.json`；
  3. 创建 ACP 会话（`cwd=workspace_dir`，`permission_policy=PermissionPolicy(auto_approve_workspace=True)`），记录 `item.active_acp_session_id = session.session_id` 并更新 `item.skill_status = "running"`；
  4. 构建纯英文系统 Prompt（内含：去具体案例化/参数化导演 Skill 撰写要求、`video_maker` 静态校验规范要求、推荐 4 文件结构、`capability_mapping` 与 `plane_issue_markdown` 格式要求、阶段一逐字稿与阶段二逐镜拆解 JSON 摘要、`catalog.to_prompt_context()`、以及允许写入 `skill_studio_output.json` 或直接返回 JSON 对象）；
  5. 发送 `session/prompt`（带 `skill_timeout_seconds` 超时控制），解析输出（优先读取工作区 `skill_studio_output.json`，否则从 ACP 回复文本通过 `_extract_json_candidates` 提取并校验 `capability_mapping` 与 `skill_draft`）；
  6. 若调用方提供了 `target_slug` 且未与模型输出冲突，作为 `expected_slug` 传入 `evaluate_skill_files`；生成 `SkillValidationReport`；
  7. 原子落盘 `capability_gap.json` 与 `skill_draft.json`，更新 DB：`item.capability_gap_json`、`item.skill_draft_json`、`item.skill_status = "done"`、`item.active_acp_session_id = None`；
  8. 异常/取消处理：`CancelledError` → 标记 `cancelled`；超时/协议/解析失败 → 截断至 `ERROR_TEXT_MAX_LEN` 写入 `skill_draft_json["error"]` 并标记 `failed`；`finally` 中确保关闭 ACP 会话。
- **在线编辑 `save_skill_draft(db, item, *, files, slug=None)`**：
  - 若当前 item 正在执行 Stage 3（`self.is_running(item.id)` 或 `item.skill_status in ("pending", "running")`），抛 `InvalidParam`；
  - 执行 `evaluate_skill_files(files, expected_slug=slug)`，生成实时 `SkillValidationReport`（即使 `valid=False` 也允许保存草稿以便研发在 Web 端逐步修正，同时清晰返回所有 `validation.issues`）；
  - 持久化 `SkillDraftArtifactPayload` 至 `item.skill_draft_json` 与工作区 `skill_draft.json`；若 `item.skill_status == "idle"` 则更新为 `"done"`；提交 DB 并返回更新后的 `item`。
- **ZIP 导出 `export_skill_zip(item) -> tuple[str, bytes]`**：
  - 若 `item.skill_draft_json` 缺失或 `files` 为空 → 抛 `InvalidParam("skill draft has not been generated yet")`；
  - 调用 `build_skill_zip_bytes(files, expected_slug=draft.slug)`；若静态校验失败，将 `SkillValidationError` 转为 `InvalidParam`（`details={"code": exc.code, "issues": [...]}`，HTTP 400）；
  - 返回 `(f"{bundle.slug}.zip", zip_bytes)`。

---

### 4.4 REST 接口与配置/生命周期集成

#### 新增配置（`src/dtk/core/config.py` `BootstrapSettings`）
- `video_maker_repo_path: str = "/home/wayne/tools/video_maker"`（环境变量 `DTK_VIDEO_MAKER_REPO_PATH`）
- `workflow_lab_skill_timeout_seconds: int = Field(default=300, ge=10)`（环境变量 `DTK_WORKFLOW_LAB_SKILL_TIMEOUT_SECONDS`）

#### 应用生命周期（`src/dtk/api/app.py`）
- 在 `create_app()` 初始化：
  - `app.state.workflow_lab_capability_scanner = VideoMakerCapabilityScanner(settings.video_maker_repo_path)`
  - `app.state.workflow_lab_skill_studio = SkillStudioService(app.state.acp_manager, app.state.workflow_lab_capability_scanner, data_dir=settings.workflow_lab_data_dir, skill_timeout_seconds=float(settings.workflow_lab_skill_timeout_seconds))`
- 在 lifespan `finally` 块中按顺序先关闭 `await app.state.workflow_lab_skill_studio.shutdown()`，再关闭 breakdown、transcripts 与 acp_manager。

#### 新增 REST 路由（`src/dtk/api/v1/workflow_lab.py`，全部 `Depends(manage_pool)`）
| 方法与路径 | 状态码 | `I18N_KEY` | 请求/响应契约 |
| --- | --- | --- | --- |
| `GET /api/v1/workflow-lab/capabilities` | `200` | `workflow_lab_capabilities_get` | Query `refresh: bool = False`；返回 `CapabilityCatalogSnapshot` |
| `POST /api/v1/workflow-lab/items/{item_id}/generate-skill` | `202` | `workflow_lab_items_generate_skill` | Body `WorkflowLabGenerateSkillRequest(agent_id, force=False, target_slug=None)`；异步启动 Stage 3，返回更新后的 item |
| `PUT /api/v1/workflow-lab/items/{item_id}/skill-draft` | `200` | `workflow_lab_items_skill_draft_update` | Body `WorkflowLabSkillDraftUpdateRequest(slug=None, files: list[SkillDraftFile])`；保存草稿并实时返回更新后的 item（含 `skill_draft.validation`） |
| `GET /api/v1/workflow-lab/items/{item_id}/skill-draft.zip` | `200` | `workflow_lab_items_skill_draft_zip` | 通过静态校验后返回 `application/zip` 二进制流（`Content-Disposition: attachment; filename="<slug>.zip"`）；未通过校验返回 `400` |

#### 既有路由联动更新（`src/dtk/api/v1/workflow_lab.py`）
- `_serialize_item(item)` 增加 `skill_error` 便捷字段（从 `item.skill_draft_json["error"]` 投影，与 `breakdown_error` 对齐）；
- `delete_workflow_lab_item` 增加 `await _skill_studio_service(request).cancel_item(item.id, session_id=item.active_acp_session_id)`；
- `start_workflow_lab_transcription`、`update_workflow_lab_transcript`、`start_workflow_lab_frame_analysis` 增加 Stage 3 运行态互斥检查（Stage 3 `pending`/`running` 时返回 400）。

---

## 5. 分步实施计划与验证命令

### Step 1：显式依赖与配置扩展
- **改动文件**：
  - `pyproject.toml`（`dependencies` 中补充 `"pyyaml>=6.0"`，已存在于 `uv.lock`）
  - `src/dtk/core/config.py`（`BootstrapSettings` 新增 `video_maker_repo_path` 与 `workflow_lab_skill_timeout_seconds`）

### Step 2：实现只读能力扫描器与 Skill 静态校验/ZIP 打包器
- **新增文件**：
  - `src/dtk/workflow_lab/capability_scanner.py`
  - `src/dtk/workflow_lab/skill_validator.py`
- **关键校验**：确保 100% 纯英文源码、严格只读访问、与 `video_maker` 校验常量和规则完全一致。

### Step 3：实现 Stage 3 ACP 能力映射与导演 Skill 草稿服务
- **新增文件**：
  - `src/dtk/workflow_lab/skill_studio.py`
- **改动文件**：
  - `src/dtk/workflow_lab/__init__.py`（导出新增公共符号）

### Step 4：接入 REST API、应用生命周期与双语 OpenAPI i18n
- **改动文件**：
  - `src/dtk/api/v1/workflow_lab.py`
  - `src/dtk/api/app.py`
  - `src/dtk/i18n/locales/en.json`
  - `src/dtk/i18n/locales/zh.json`

### Step 5：编写完整单元测试并执行全量门禁验证
- **新增文件**：
  - `tests/unit/workflow_lab/test_skill_studio.py`
- **覆盖矩阵**：
  1. `capability_scanner`：临时假仓库只读扫描（断言提取 `skills`、`mcp_tools`、`video_generation_modes` 且不产生任何文件写入）+ 不存在目录优雅回退 `builtin_snapshot`；
  2. `skill_validator`：合法多文件包、非法 slug/超长/保留字、缺 `SKILL.md`、缺 frontmatter/YAML 语法错、缺 `name`/`description`、`name` 与 `expected_slug` 不一致、路径穿越 `../`、前导 `/`、反斜杠 `\`、隐藏文件、超深度、非法子目录/扩展名、NUL 字节、单文件超 256 KiB、总包超 2 MiB、文件数超 30；
  3. `skill_studio` + REST 接口：Mock stdio ACP 子进程生成 `capability_mapping`（含 `gaps[].plane_issue_markdown`）与 4 文件导演 Skill 草稿、`GET /capabilities`、`POST /generate-skill`（含前置 Stage 2 未完成拦截与互斥拦截）、`PUT /skill-draft`（合法与非法实时校验回显）、`GET /skill-draft.zip`（合法包解压断言 `<slug>/SKILL.md` + `<slug>/references/...` 结构与内容一致；非法草稿导出返回 400）。
- **验证命令**：
  ```bash
  uv run pytest tests/unit/workflow_lab/test_skill_studio.py -q
  uv run ruff check src tests && uv run ruff format --check src tests && uv run mypy && git diff --check
  uv run pytest tests/unit tests/replay -q
  ```

---

## 6. 验收标准

1. `DTK_VIDEO_MAKER_REPO_PATH` 指向真实仓库或测试假仓库时仅执行只读扫描，绝不修改 `/home/wayne/tools/video_maker`；未挂载或路径不存在时优雅回退内置能力快照。
2. Skill 静态校验器覆盖 `slug` 正则/长度/保留字、`SKILL.md` frontmatter 必填字段、POSIX 相对路径安全、允许子目录与扩展名、纯 UTF-8 无 NUL 字节及单文件/总包/文件数上限，且 ZIP 导出产物解压结构严格为 `<slug>/SKILL.md` + `<slug>/references/...`。
3. `uv run ruff check src tests && uv run ruff format --check src tests && uv run mypy && git diff --check` 全部通过。
4. `uv run pytest tests/unit tests/replay -q` 全部通过（含 `test_repo_hygiene.py`、`test_openapi_completeness.py`、`test_i18n.py`、`test_public_endpoints.py`）。
5. PR 仅提向 `ZenWayne/Douyin_TikTok_Download_API` 的 `main` 分支。
