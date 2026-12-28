# 项目开发规范（研发自用 DTK + ACP 视频工作流实验室）

## 1. 项目定位与隔离边界（全局铁律）

- **内部研发自用工作台**：本仓库基于 `Douyin_TikTok_Download_API` v5（FastAPI `src/dtk/` + React 19 Web Console `web/` + Go `downloader`）构建研发自用的**「无水印参考视频下载 → ACP 逐字稿导出 → ACP Agentic 多模态拆帧分析 → `video_maker` 能力缺口对齐与导演 Skill 草稿导出」**一体化 Web 小工具。
- **严禁侵入 `video_maker` 用户面**：
  - 严禁修改 `/home/wayne/tools/video_maker` 仓库代码；
  - 对 `VIDEO_MAKER_REPO_PATH`（默认 `/home/wayne/tools/video_maker`，未挂载或路径不存在时优雅降级为内置快照/空列表）仅允许**只读扫描**（`deploy/skills/`、`backend/mcp_server/`、`backend/app/services/skill_validator.py` 等）用于底座能力对齐与 Skill 草稿静态校验。
- **PR 目标仓库铁律**：
  - 本仓库是 GitHub Fork（`ZenWayne/Douyin_TikTok_Download_API`），创建 PR 时必须显式指定 `--repo ZenWayne/Douyin_TikTok_Download_API --base main`，**严禁向上游 `Evil0ctal/Douyin_TikTok_Download_API` 发起 PR**。
- **仅本机/内网运行**：服务部署于本地开发环境或本地 K3s 集群 `dtk` 命名空间（`NodePort 30810`），不暴露公网。

## 2. ACP（Agent Client Protocol）多模态分析架构规范

- **统一走本机 ACP，不引入第三方付费 LLM SDK / API Key**：
  - 通过标准 **ACP JSON-RPC 2.0 over stdio** 协议连接本机已安装的多模态 Coding/AI Agent（自动探测 `agy acp`、`gemini --acp`、`opencode acp`、`codex-acp`、`claude-code-acp`，并支持自定义命令与参数）。
  - 遵循 ACP 标准握手与会话生命周期：`initialize`（读取 `agentCapabilities.promptCapabilities` 的 `image`、`audio` 支持声明）→ `session/new`（`cwd` 指向当前视频隔离分析工作目录，并在 `mcpServers` 注入本服务内置的视频拆帧与结构化回写 HTTP MCP 端点）→ `session/prompt` → 流式消费 `session/update`（`agent_message_chunk`、`tool_call`、`tool_call_update`）与 `session/request_permission` → `session/cancel`。
- **严格两阶段 Agentic 拆片流水线**：
  1. **阶段一（ACP 导出逐字稿）**：先用 `ffmpeg` 从已下载无水印视频提取轻量单声道音频（如 16kHz MP3/WAV）落入视频工作目录，连同作品元数据通过 ACP（支持 inline `audio` 块则直传，同时在工作目录提供音频与原视频文件路径供具备多模态文件读取能力的 ACP Agent 直接读取）导出结构化带时间戳逐字稿（`segments: [{start_ms, end_ms, speaker, text, on_screen_text, audio_cue}]` + BGM/音效描述）。
  2. **阶段二（ACP Agentic 拆帧理解分析）**：先生成基础场景切点（`ffmpeg` scene detection）与带时间戳烧录的概览接触表（contact sheet），再携带阶段一已确认的逐字稿进入 ACP Agentic 回合；为 ACP Agent 提供按任意时间区间/帧率动态加密抽帧的 MCP 工具（如针对前 3 秒黄金钩子、快切转场、高潮动作按 `2–4 fps` 局部放大抽帧并返回多模态图片块或工作区图片），最终产出逐镜拆解报告、`video_maker` 底座能力复用/缺口映射表（可一键复制 Plane 需求卡 Markdown）以及通过静态校验的标准导演 Skill 草稿包（`SKILL.md` + `references/*.md`，支持在线编辑与 ZIP 导出）。

## 3. 代码质量与验证门禁

- **Keep it simple, keep it dumb**：复用仓库既有架构（SQLAlchemy Async / FastAPI 路由与鉴权体系 / React 19 + TanStack Query + `wouter` + `i18next`），不引入冗余中间件。
- **前端 `i18n` 与类型门禁**：`web/` 下执行 `npm --prefix web run verify` 会同时运行 `tsc --noEmit`、`eslint --max-warnings 0`、`node scripts/check-i18n.mjs` 与 `vite build`，所有新增前端界面键必须同步补齐中英文词条确保 `verify` 一次绿灯。
- **后端门禁**：新增模块必须配套 `tests/unit/` 单元测试（使用 Mock stdio ACP 子进程与合成 `ffmpeg` 测试样本覆盖协议握手、逐字稿导出、动态拆帧 MCP 工具与 Skill 校验器），提交前确保 `uv run ruff check src tests` 与 `uv run pytest tests/unit tests/replay -q` 全部通过。
