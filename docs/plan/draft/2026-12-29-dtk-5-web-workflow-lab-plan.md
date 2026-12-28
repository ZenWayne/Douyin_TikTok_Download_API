# DTK-5 FRD 与实施计划：Web 控制台「视频工作流实验室（Workflow Lab）」工作台与全链路交互

- **Issue**：`DTK-5` — `feat(web,workflow-lab): 在 DTK Web 控制台新增研发自用「视频工作流实验室」工作台页面与全链路交互`
- **日期**：2026-12-29
- **总路线图**：[2026-12-28-acp-video-workflow-lab-roadmap.md](2026-12-28-acp-video-workflow-lab-roadmap.md)
- **前置依赖**：`DTK-1`（ACP 引擎）、`DTK-2`（阶段一逐字稿服务）、`DTK-3`（阶段二动态拆帧与逐镜拆解）、`DTK-4`（`video_maker` 只读能力扫描与导演 Skill 静态校验/ZIP 导出）均已合入 `main`。
- **`needs_design` 判定**：`false`
  - **判定理由**：本单为内部研发自用工作台，任务描述已明确复用本仓库既有 React 19 Web Console（`web/`）的 Shell 布局、设计变量（`tokens.css` / `utilities.css`）与 `@/components` 基础组件库，且本仓库无 OpenPencil `.fig` 设计门禁，Gate 1 通过后可直接进入 `04-Dev` 实施。

---

## 1. 背景与目标

`DTK-1` ~ `DTK-4` 已在 `src/dtk/api/v1/workflow_lab.py` 与 `src/dtk/api/v1/workflow_lab_acp.py` 完成全部后端 REST/SSE 接口。本单在 `web/` 控制台新增「视频工作流实验室（Workflow Lab）」工作台页面及快捷送检入口，将后端四阶段能力串联为研发自用的一站式闭环：

1. **快捷采集与选片**：支持从「已下载（Downloads）」与「作品库（Library）」一键送入工作流实验室，也支持在实验室内直接粘贴抖音/TikTok 分享文案或链接自动触发下载并建项，同时提供历史实验项列表与删除管理。
2. **本机 ACP Agent 与会话控制**：可视化选择本机探测到的 ACP Agent（`agy` / `gemini` / `opencode` / `codex` / `claude-code` / 自定义），支持增删自定义 Agent、查看实时 SSE 思考与工具调用流、响应 `session/request_permission` 权限确认弹窗以及随时中止会话。
3. **阶段一（视频播放 + 逐字稿联动编辑）**：左侧无水印原视频播放器与媒体探针信息；右侧一键触发 ACP 逐字稿导出、实时日志流、点击 `[MM:SS]` 时间戳跳转播放及在线编辑修正逐字稿并保存。
4. **阶段二（Agentic 动态拆帧轨迹与逐镜拆解）**：展示 Agent 局部加密抽帧记录（`zoom_history`）、可放大预览的概览接触表（`overview_grid.jpg`）、宏观结构与可参数化变量摘要，以及可点击联动视频播放跳转的逐镜拆解卡片。
5. **阶段三（`video_maker` 能力缺口与导演 Skill 草稿编辑器）**：展示复用映射表与优先级能力缺口列表（支持单条与整份报告一键复制 Plane 需求卡 Markdown），以及多文件 Tab 编辑器 + 实时 `skill_validator` 校验反馈 + 保存与 `.zip` 导出。
6. **国际化门禁零缺陷**：完整补齐 `web/src/locales/en/` 与 `web/src/locales/zh/` 词条，确保 `npm --prefix web run verify` 零警告零错误通过。

---

## 2. 边界与非目标（Non-Goals）

- **严禁侵入 `video_maker`**：不修改 `/home/wayne/tools/video_maker` 任何文件，仅通过现有后端只读接口 `/api/v1/workflow-lab/capabilities` 展示能力目录。
- **不改后端数据模型与既有 API 契约**：本单聚焦 `web/` 前端实现，直接消费 `DTK-1` ~ `DTK-4` 已交付的 14 个 `/api/v1/workflow-lab/*` 接口及既有 `/api/v1/downloads/{download_id}/files/{name}` 视频流接口；不新增数据库迁移，不向 `api.public_endpoints` 暴露任何工作流接口。
- **不引入第三方前端重型依赖**：不引入 Monaco/CodeMirror、Tailwind、第三方图标库或付费 SDK；全部复用 `web/package.json` 既有依赖（React 19、TanStack Query v5、`wouter`、`i18next`）与 `@/components` + CSS Modules。
- **Demo 账号隔离**：导航项不标注 `demo: true`，公共 Demo 访客侧边栏不可见（后端亦已通过 `manage_pool` / `admin_only` 强制鉴权）。
- **PR 目标仓库约束**：PR 必须提向 `ZenWayne/Douyin_TikTok_Download_API` 的 `main` 分支，严禁提向上游仓库。

---

## 3. 后端 API 与数据契约实证对齐

### 3.1 `web/src/lib/endpoints.ts` 新增路径表

基于 `src/dtk/api/v1/workflow_lab.py` 与 `src/dtk/api/v1/workflow_lab_acp.py` 真实路由，在 `paths` 对象下新增 `workflowLab` 分组：

| 前端路径键 | HTTP 方法 | 真实后端路径 | 说明 |
| --- | --- | --- | --- |
| `paths.workflowLab.items` | `GET` / `POST` | `/api/v1/workflow-lab/items` | 列表查询（`limit`/`offset`/`platform`/`transcript_status`）与新建项（201） |
| `paths.workflowLab.item(id)` | `GET` / `DELETE` | `/api/v1/workflow-lab/items/{id}` | 获取详情（自动刷新下载完成的 `media_path`）与删除工作区 |
| `paths.workflowLab.transcribe(id)` | `POST` | `/api/v1/workflow-lab/items/{id}/transcribe` | 启动阶段一 ACP 逐字稿导出（202，返回 `WorkflowLabItem`） |
| `paths.workflowLab.transcript(id)` | `PUT` | `/api/v1/workflow-lab/items/{id}/transcript` | 保存人工编辑后的 `TranscriptResult` |
| `paths.workflowLab.analyzeFrames(id)` | `POST` | `/api/v1/workflow-lab/items/{id}/analyze-frames` | 启动阶段二 Agentic 拆帧分析（202，返回 `WorkflowLabItem`） |
| `paths.workflowLab.frame(id, filename)` | `GET` | `/api/v1/workflow-lab/items/{id}/frames/{filename}` | 读取 `overview_grid.jpg` 或关键帧图片（cookie 鉴权，直接用于 `<img src>`） |
| `paths.workflowLab.capabilities` | `GET` | `/api/v1/workflow-lab/capabilities` | 获取 `video_maker` 只读能力目录快照（支持 `?refresh=true`） |
| `paths.workflowLab.generateSkill(id)` | `POST` | `/api/v1/workflow-lab/items/{id}/generate-skill` | 启动阶段三能力对齐与 Skill 草稿生成（202，返回 `WorkflowLabItem`） |
| `paths.workflowLab.skillDraft(id)` | `PUT` | `/api/v1/workflow-lab/items/{id}/skill-draft` | 保存多文件编辑并实时返回 `skill_validator` 报告 |
| `paths.workflowLab.skillDraftZip(id)` | `GET` | `/api/v1/workflow-lab/items/{id}/skill-draft.zip` | 导出校验通过的 `<slug>.zip`（使用 `fetch` + Blob 下载以便错误拦截） |
| `paths.workflowLab.acpAgents` | `GET` / `POST` | `/api/v1/workflow-lab/acp/agents` | 列出本机 ACP Agent 及可用状态 / 注册自定义 Agent（`admin_only`） |
| `paths.workflowLab.acpAgent(agentId)` | `DELETE` | `/api/v1/workflow-lab/acp/agents/{agentId}` | 删除自定义 Agent（`admin_only`，内置预设不可删） |
| `paths.workflowLab.acpSessionEvents(sessionId)` | `GET` (SSE) | `/api/v1/workflow-lab/acp/sessions/{sessionId}/events` | 实时流式消费 ACP 事件（支持 `?after_seq=` 与 `Last-Event-ID`） |
| `paths.workflowLab.acpSessionCancel(sessionId)` | `POST` | `/api/v1/workflow-lab/acp/sessions/{sessionId}/cancel` | 中止运行中的 ACP 回合并清理待决权限 |
| `paths.workflowLab.acpPermission(sessionId, requestId)` | `POST` | `/api/v1/workflow-lab/acp/sessions/{sessionId}/permissions/{requestId}` | 批准/拒绝/取消 `session/request_permission` |

> **关键实现注意**：
> - `transcribe`、`analyze-frames`、`generate-skill` 返回 HTTP `202` 且 `data` 为 `WorkflowLabItem`（非 `/api/v1/tasks` 的 `TaskEnvelope`），调用 `apiPost` 时显式传入 `{ awaitTask: false }`，随后通过 TanStack Query 轮询（`POLL.live` = 2s）+ SSE 实时流刷新状态。
> - 无水印原视频播放 URL 复用既有文件流端点：当 `item.media_ready && item.download_id && item.media_path` 成立时，取 `filename = item.media_path.split('/').pop()`，使用 `paths.downloads.file(item.download_id, filename)`（后端 `FileResponse` 原生支持 HTTP Range 拖拽跳转与同源 Cookie 鉴权）。当 `media_ready === false` 时，页面以 `POLL.live` 轮询 `GET /items/{id}` 等待下载落盘。

### 3.2 ACP SSE 具名事件契约

依据 `src/dtk/api/v1/workflow_lab_acp.py` 与 `src/dtk/workflow_lab/acp/engine.py`，SSE 帧均为具名事件（`event: <name>`，`id: <seq>`），前端 `EventSource` 必须显式注册 `addEventListener`（不可仅依赖 `onmessage`）：

- **ACP 更新类**：`agent_message_chunk`、`agent_thought_chunk`、`tool_call`、`tool_call_update`、`plan`、`session_update`
- **权限交互类**：`permission_requested`（触发权限确认弹窗，含 `request_id`、`tool_call`、`options`、`timeout_seconds`）、`permission_resolved`（自动或人工解决后关闭对应弹窗并记入日志）
- **生命周期类**：`turn_completed`、`session_cancelled`、`end`、`timeout`（触发 `GET /items/{id}` 立即刷新持久化结果）

前端 SSE 客户端（`web/src/lib/workflowLabSse.ts`）需维护最新已消费的 `lastSeq`，在 `timeout`（后端 300s 自动断开）或网络短暂抖动且任务仍在 `pending`/`running` 时，自动携带 `?after_seq=${lastSeq}` 重连，避免丢日志或重复日志。

---

## 4. 页面信息架构与交互设计

### 4.1 导航与快捷送检入口

1. **主导航（`web/src/lib/nav.ts`、`web/src/components/Icons.tsx`、`web/src/components/Sidebar.tsx`）**：
   - 在 `content` 分组中（紧随 `transcriptions` 之后）新增导航项：`{ path: '/workflow-lab', labelKey: 'nav.workflowLab', group: 'content', icon: 'flask' }`（无 `demo: true`）。
   - 在 `web/src/components/Icons.tsx` 新增轻量 16x16 `FlaskIcon` 并注册至 `NAV_ICONS`。
2. **路由（`web/src/App.tsx`）**：
   - 新增懒加载页面 `WorkflowLab = lazy(() => import('@/pages/WorkflowLab'))`，注册 `/workflow-lab` 与 `/workflow-lab/:id` 两条路由。
3. **跨页快捷送检（`web/src/pages/Downloads.tsx`、`web/src/pages/Library.tsx`、`web/src/lib/contentLinks.ts`）**：
   - 在 `contentLinks.ts` 新增 `workflowLabItemHref(itemId: string): string`（返回 `/workflow-lab/${encodeURIComponent(itemId)}`）。
   - 在 `Downloads.tsx` 的 `Detail` 抽屉（紧邻 `TranscribeButton`）和 `Library.tsx` 的 `Detail` 抽屉（`row.kind === 'video'`，紧邻 `TranscribeButton`）新增「送入工作流实验室」按钮（`SendToWorkflowLabButton` 公共小组件）：
     - 若文件未落盘或无视频文件则禁用并展示原因提示；
     - 点击后调用 `POST /api/v1/workflow-lab/items`（`{ download_id }`），成功后立即 `navigate(workflowLabItemHref(created.id))` 并弹出 Toast。

### 4.2 工作流实验室 4 区工作台（`web/src/pages/WorkflowLab.tsx`）

- **入口态（`/workflow-lab`）与详情态（`/workflow-lab/:id`）统一**：
  - 顶部为 `PageHeader` + **新建实验项快捷栏**（粘贴抖音/TikTok 分享文案/链接或裸作品 ID + 平台选择，点击「采集并建项」直接调用 `POST /api/v1/workflow-lab/items` 并跳转 `/workflow-lab/:id`）。
  - 当未选中具体 `:id` 时，展示实验项历史列表（支持按平台与阶段一状态筛选，点击行进入 `/workflow-lab/:id`，每行提供删除按钮与 `ConfirmDialog`）；进入 `/workflow-lab/:id` 后，顶部提供「返回列表」与快速切换信息条，主区展开 4 区工作台。

- **区域 0：顶部控制与 ACP Agent 配置栏（`AcpControlBar` + `AcpAgentModal` + `AcpPermissionModal`）**
  - 本机 ACP Agent 下拉选择器（`Select`），每项显示名称与可用状态（可用 / 未安装），选中项持久化至 `useLocalStorageState('workflowLab.agentId', '')`，首次加载自动选中第一个 `available === true` 的 Agent。
  - 「管理 Agent」按钮打开 `AcpAgentModal`：展示内置预设与自定义 Agent 列表（含命令、参数、`resolved_path`、环境变量键名）；对 `admin` 角色开放新增自定义 Agent 表单（`id`、`name`、`command`、按空格/换行拆分的 `args`、`KEY=VALUE` 多行 `env`）与删除自定义 Agent；非 `admin` 角色展示只读提示。
  - 活跃会话状态条：当存在运行中阶段或 `active_acp_session_id` 时，显示当前运行阶段徽标、SSE 连接状态与「中止 ACP 会话」按钮；收到 `permission_requested` 时自动弹出 `AcpPermissionModal`，展示 `tool_call` 摘要、剩余超时时间及后端提供的 `options`（或兜底 Allow / Deny / Cancel 按钮），提交后调用 `POST .../permissions/{request_id}`。

- **区域 1（阶段一）：无水印视频播放器 + ACP 逐字稿面板（`StageTranscriptPanel`）**
  - 左右双栏布局（桌面端左侧视频固定粘性定位 `position: sticky`，窄屏自动上下堆叠）：
    - **左栏**：HTML5 `<video ref={videoRef} controls preload="metadata" />`，下方展示 `media_probe` 技术参数徽标（时长、分辨率、FPS、音轨状态、文件大小）；若 `!item.media_ready` 则显示「等待无水印视频下载完成…」进度提示并自动轮询。
    - **右栏**：
      - 操作栏：阶段状态 `StatusBadge`、「一键 ACP 导出逐字稿」（已完成时显示「重新导出」并传 `force: true`）、以及可折叠的 `AcpStreamLog`（实时滚动展示思考流、助手文本片段与工具调用记录）。
      - 结构化逐字稿区：展示语言、是否有语音、`hook_opening_line`、`bgm_and_sfx_notes` 与 `segments[]` 列表。
      - **时间戳联动**：每段左侧 `[MM:SS]` 按钮点击后调用统一的 `seekToMs(segment.start_ms)`（设置 `videoRef.current.currentTime = ms / 1000` 并触发播放），并随 `<video onTimeUpdate>` 自动高亮当前播放区间对应的逐字稿片段。
      - **在线编辑与保存**：提供「编辑逐字稿」切换态，支持修改 `hook_opening_line`、`bgm_and_sfx_notes` 与各分段起止时间（毫秒或 `MM:SS` 解析）、说话人、口播台词、画面字幕、音效备注，以及增删分段；点击「保存修改」调用 `PUT /items/{id}/transcript`（阶段二/三运行中时禁用编辑按钮并提示）。

- **区域 2（阶段二）：Agentic 动态拆帧轨迹与逐镜制作流程视图（`StageBreakdownPanel`）**
  - 前置条件校验：阶段一未完成时禁用「启动 Agentic 拆帧理解分析」按钮并提示先完成逐字稿。
  - 操作栏：阶段二状态徽标、「启动/重新运行 Agentic 拆帧理解分析」按钮、动态抽帧预算进度（`frames_used / frames_budget`）及共享的阶段二实时 `AcpStreamLog`。
  - **动态加密抽帧轨迹（`zoom_history`）**：按 `call_index` 列出 Agent 每次调用 `extract_frames_range` / `extract_frame_at` 的时间区间（可点击跳转视频）、采样 `fps`、放大原因 `reason` 以及该次抽出的关键帧缩略图条。
  - **概览接触表（`overview_grid.jpg`）**：通过 `paths.workflowLab.frame(item.id, overview_grid_file)` 渲染缩略图，点击打开高清预览 `Modal`。
  - **宏观制作配方摘要**：以可折叠卡片展示 `hook_analysis`、`narrative_structure`、`pacing_rhythm`（含可点击跳转的 `climax_timestamps_ms`）、`visual_style_recipe`、`audio_editing_recipe` 与 `parameterizable_variables` 表格（标注 `is_fixed_skeleton`）。
  - **逐镜拆解卡片列表（`shots[]`）**：每张卡片展示镜号、`[MM:SS - MM:SS]` 跳转按钮（点击联动播放器）、`production_method` 工艺分类标签（`live_action` / `t2i_i2v` / `first_last_frame` / `cg_3d_previs` / `motion_graphics`）、关联关键帧缩略图（点击可大图预览）、景别/运镜/光影构图/主体动作/对应台词/字幕与音效/转场方式。

- **区域 3（阶段三）：`video_maker` 能力缺口表 & 导演 Skill 草稿编辑器（`StageSkillStudioPanel`）**
  - 前置条件校验：需阶段一与阶段二均为 `done`。
  - 操作栏：可选 `target_slug` 输入框、「生成能力缺口与导演 Skill 草稿」按钮、以及 `video_maker` 能力目录来源状态条（`repo_scan` vs `builtin_snapshot`、技能/MCP 工具计数与「刷新扫描」按钮调用 `GET /capabilities?refresh=true`）。
  - **能力复用映射表（`capability_gap.reusable_capabilities`）**：展示制作阶段/镜头、需求效果、匹配的 `video_maker` 能力、`matched_skills`、`matched_mcp_tools`、`recommended_input_mode` 与备注。
  - **底座能力缺口列表（`capability_gap.gaps`）**：展示摘要、每条缺口的优先级徽标（`high`/`medium`/`low`）、缺失能力名、阻塞效果、受影响镜头编号（点击可跳转对应镜头时间戳）、最小演进建议，以及每条缺口的「复制 Plane 需求卡 Markdown」按钮与顶部「复制完整缺口报告 Markdown」按钮（复用 `useCopy`）。
  - **多文件导演 Skill 草稿编辑器（`skill_draft`）**：
    - 文件 Tab 栏：默认展示 `SKILL.md`、`references/shot-blueprint.md`、`references/prompt-templates.md`、`references/audio-pacing.md` 及草稿中的其余文件，支持新增/删除受白名单约束的 `references/*.md` 辅助文件。
    - 校验状态栏：实时渲染 `skill_draft.validation`（通过显示绿色校验徽标与总字节数/文件数；失败时逐条列出 `code`、`field`、`path`、`line`、`message`）。
    - 编辑区与导出：等宽字体 `<textarea>` 编辑器 + 未保存变更提示、「保存修改并校验」（`PUT /items/{id}/skill-draft`）与「下载 Skill `.zip` 包」（通过 `fetch` 请求 `GET /items/{id}/skill-draft.zip` 触发浏览器下载，校验未通过或存在未保存修改时禁用并提示）。

---

## 5. 分步实施计划

按依赖顺序拆分为 7 个步骤，所有改动均位于 `web/` 目录内：

### Step 1：API 路径、领域类型、状态映射与 SSE 客户端
- **改动文件**：
  - `web/src/lib/endpoints.ts`：新增 `paths.workflowLab` 全部 14 个端点工厂。
  - `web/src/lib/workflowLabTypes.ts`（新建）：定义与后端 Pydantic 模型逐字段一致的 TypeScript 接口（`WorkflowLabStageStatus`、`WorkflowLabItem`、`WorkflowLabItemList`、`AcpAgentStatus`、`AcpSessionEvent`、`PendingPermissionEvent`、`TranscriptSegment`、`TranscriptResult`、`ZoomHistoryEntry`、`ShotBreakdownItem`、`ShotBreakdownResult`、`BreakdownArtifactPayload`、`CapabilityCatalogSnapshot`、`CapabilityMappingResult`、`SkillDraftFile`、`SkillValidationReport`、`SkillDraftArtifactPayload` 等）。
  - `web/src/lib/workflowLabSse.ts`（新建）：实现 `openAcpSessionEvents(sessionId, handlers, { afterSeq })`，订阅全部具名 SSE 事件并支持 `after_seq` 自动续连与安全关闭。
  - `web/src/lib/status.ts`：新增 `WORKFLOW_LAB_STAGE_STATUS`（映射 `idle` / `pending` / `running` / `done` / `failed` / `cancelled`）。
  - `web/src/lib/contentLinks.ts`：新增 `workflowLabItemHref(itemId)`。
- **验证**：`npm --prefix web run typecheck`

### Step 2：图标、导航与路由注册
- **改动文件**：
  - `web/src/components/Icons.tsx`：新增 `FlaskIcon`（及按需 `SparklesIcon` / `FilmIcon`）。
  - `web/src/lib/nav.ts`：`NavIconName` 增加 `'flask'`，`NAV_ITEMS` 的 `content` 组新增 `/workflow-lab`。
  - `web/src/components/Sidebar.tsx`：`NAV_ICONS` 注册 `flask: FlaskIcon`。
  - `web/src/App.tsx`：懒加载 `WorkflowLab`，注册 `/workflow-lab` 与 `/workflow-lab/:id`。
- **验证**：`npm --prefix web run typecheck`

### Step 3：ACP 控制栏、自定义 Agent 弹窗、实时日志流与权限弹窗
- **新建文件**：
  - `web/src/pages/workflowLab/AcpControlBar.tsx`：Agent 下拉选择器、可用状态徽标、活跃会话状态与「中止会话」按钮。
  - `web/src/pages/workflowLab/AcpAgentModal.tsx`：内置/自定义 Agent 列表、新增自定义 Agent 表单与删除确认。
  - `web/src/pages/workflowLab/AcpStreamLog.tsx`：实时渲染 `agent_thought_chunk`、`agent_message_chunk`、`tool_call`、`tool_call_update` 与权限事件日志（自动合并连续文本块避免刷屏，限制最大保留条数防止长会话内存膨胀）。
  - `web/src/pages/workflowLab/AcpPermissionModal.tsx`：展示 `permission_requested` 详情与 `options` 决策按钮并调用 `POST .../permissions/{request_id}`。
  - `web/src/pages/workflowLab/useAcpSessionStream.ts`：封装 `EventSource` 订阅、事件聚合、待决权限队列与终止态刷新回调。
- **验证**：`npm --prefix web run typecheck`

### Step 4：阶段一视频播放器与交互式逐字稿面板
- **新建文件**：
  - `web/src/pages/workflowLab/StageTranscriptPanel.tsx`：无水印视频播放器（复用 `paths.downloads.file`）、媒体探针条、下载等待轮询提示、ACP 逐字稿导出触发器、点击 `[MM:SS]` 跳转与当前播放高亮、在线编辑与 `PUT .../transcript` 保存。
  - `web/src/pages/workflowLab/formatTime.ts`：统一的毫秒 ↔ `MM:SS` / `HH:MM:SS` 格式化与解析工具。
- **验证**：`npm --prefix web run typecheck`

### Step 5：阶段二 Agentic 拆帧轨迹与逐镜制作流程视图
- **新建文件**：
  - `web/src/pages/workflowLab/StageBreakdownPanel.tsx`：触发按钮、帧预算条、`zoom_history` 轨迹卡片、`overview_grid.jpg` 预览与放大灯箱 `Modal`、宏观制作配方折叠区、逐镜拆解卡片（含工艺标签、关键帧预览与点击联动视频跳转）。
- **验证**：`npm --prefix web run typecheck`

### Step 6：阶段三 `video_maker` 能力缺口表与导演 Skill 草稿编辑器
- **新建文件**：
  - `web/src/pages/workflowLab/StageSkillStudioPanel.tsx`：`video_maker` 目录状态与刷新、触发生成（含 `target_slug`）、能力复用表、能力缺口卡片 + 单条/全量 Plane Markdown 复制、多文件 Tab 编辑器、实时 `skill_validator` 报告区、保存与 `.zip` Blob 下载。
- **验证**：`npm --prefix web run typecheck`

### Step 7：主工作台组装、Downloads/Library 快捷送检、样式与中英 i18n 全量补齐
- **改动/新建文件**：
  - `web/src/pages/WorkflowLab.tsx` 与 `web/src/pages/WorkflowLab.module.css`：组装快捷建项栏、历史项列表、详情 4 区工作台、统一视频 `videoRef` 与 `seekToMs` 联动回调、运行态 `POLL.live` 自动轮询与删除确认。
  - `web/src/components/SendToWorkflowLabButton.tsx` 并在 `web/src/components/index.ts` 导出。
  - `web/src/pages/Downloads.tsx` 与 `web/src/pages/Library.tsx`：在详情抽屉中接入 `SendToWorkflowLabButton`。
  - `web/src/locales/en/common.json`、`web/src/locales/zh/common.json`：补齐 `state.workflowLabStage.*` 词条。
  - `web/src/locales/en/console.json`、`web/src/locales/zh/console.json`：补齐 `nav.workflowLab`、`page.workflowLab.*` 与 `workflowLab.*` 全部中英文词条（严格遵循 ICU 语法与 100% 键对等）。
- **验证**：运行全套前后端门禁命令。

---

## 6. 验收与门禁命令

1. **前端全量校验（类型 + ESLint 零警告 + i18n 完整性 + 生产构建）**：
   ```bash
   npm --prefix web run verify
   ```
2. **后端静态检查与测试回归（确保零回归）**：
   ```bash
   uv run ruff check src tests && uv run ruff format --check src tests && uv run mypy && uv run pytest tests/unit tests/replay -q
   ```
3. **格式与边界核查**：
   ```bash
   git diff --check
   git -C /home/wayne/tools/video_maker status --short
   ```
4. **PR 约束**：提向 `ZenWayne/Douyin_TikTok_Download_API` 的 `main` 分支（`--repo ZenWayne/Douyin_TikTok_Download_API --base main`）。
