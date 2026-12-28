# 研发自用 ACP 视频工作流实验室（Workflow Lab）总路线图

- 日期：2026-12-28
- 仓库：`ZenWayne/Douyin_TikTok_Download_API`（本地路径 `/home/wayne/tools/Douyin_TikTok_Download_API`，Plane 项目 `DTK`）
- 定位：**纯内部研发自用 Web 小工具**，与 `Douyin_TikTok_Download_API` v5 控制台深度集成，**绝不向 `/home/wayne/tools/video_maker` 终端用户暴露任何接口或 UI**；仅通过只读扫描 `video_maker` 能力清单生成底座缺口报告与可人工审核导出的标准导演 Skill 草稿（`.zip`）。

---

## 一、核心技术路线（ACP 多模态两阶段 Agentic 架构）

```text
[抖音 / TikTok 链接或已下载无水印 MP4]
        │
        ▼  ffprobe 探针 + ffmpeg 提取轻量单声道音频 (audio.mp3)
[阶段一：ACP 多模态逐字稿导出 (DTK-2)]
  - 通过标准 ACP (JSON-RPC 2.0 over stdio, DTK-1) 驱动本机多模态 Agent
    (agy acp / gemini --acp / opencode acp / codex-acp / 自定义)
  - 输出带时间戳结构化逐字稿 (segments + 开场钩子台词 + BGM/音效点位)，支持人工微调确认
        │
        ▼  初始场景切点检测 + 时间戳接触表 (overview_grid.jpg) + 实验室内置拆帧 MCP
[阶段二：ACP Agentic 动态拆帧与制作流程拆解 (DTK-3)]
  - Agent 结合阶段一逐字稿与概览接触表识别宏观结构
  - Agent 自主调用 extract_frames_range(start_sec, end_sec, fps) 对前 3 秒钩子、
    快切转场、特效/高潮段落按 1–6 fps 局部加密抽帧并进行多模态视觉精读
  - 产出逐镜拆解表 (时间戳、关键帧、景别、运镜、光影构图、台词、转场、制作工艺分类)
        │
        ▼  只读扫描 video_maker 仓库能力目录 (deploy/skills/ + MCP 工具合同)
[阶段三：底座能力缺口对齐与导演 Skill 草稿固化 (DTK-4 & DTK-5)]
  - 输出「可直接复用映射表」+「平台能力缺口清单（一键复制 Plane 需求卡 Markdown）」
  - 生成并通过静态校验的导演 Skill 草稿包 (SKILL.md + references/*.md)，支持 Web 在线编辑与 ZIP 导出
```

---

## 二、Plane 拆单与依赖拓扑（`DTK-1` ~ `DTK-5`）

```text
[DTK-1] ACP JSON-RPC 2.0 stdio 多模态引擎、本机 CLI 自动探测与会话事件流底座
   │
   ▼ (blocked_by DTK-1)
[DTK-2] 阶段一：基于 ACP 多模态的带时间戳逐字稿（Transcript）导出服务与数据模型
   │
   ▼ (blocked_by DTK-2)
[DTK-3] 阶段二：Agentic 动态拆帧 MCP 工具集与多模态镜头制作流程拆解管线
   │
   ▼ (blocked_by DTK-3)
[DTK-4] video_maker 底座能力只读扫描、能力缺口卡片生成与标准导演 Skill 草稿校验/ZIP 导出
   │
   ▼ (blocked_by DTK-4)
[DTK-5] Web 控制台「视频工作流实验室（Workflow Lab）」工作台 UI 与全链路联调
```
