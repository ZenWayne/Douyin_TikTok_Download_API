/**
 * TypeScript domain contracts for the internal R&D ACP Video Workflow Lab.
 *
 * Mirrors the Pydantic schemas in:
 * - src/dtk/api/v1/workflow_lab.py
 * - src/dtk/api/v1/workflow_lab_acp.py
 * - src/dtk/workflow_lab/{transcript,breakdown,frames,lab_mcp,capability_scanner,skill_studio,skill_validator}.py
 */

import type { WorkflowLabStageState } from './status'

export const WORKFLOW_LAB_PLATFORMS = ['douyin', 'tiktok', 'local'] as const
export type WorkflowLabPlatform = (typeof WORKFLOW_LAB_PLATFORMS)[number]

export const WORKFLOW_LAB_STAGE_STATES = [
  'idle',
  'pending',
  'running',
  'done',
  'failed',
  'cancelled',
] as const

export const PRODUCTION_METHODS = [
  'live_action',
  't2i_i2v',
  'first_last_frame',
  'cg_3d_previs',
  'motion_graphics',
] as const
export type ProductionMethod = (typeof PRODUCTION_METHODS)[number]

export type GapPriority = 'high' | 'medium' | 'low'
export type CatalogSource = 'repo_scan' | 'builtin_snapshot'
export type PermissionDecision = 'allow' | 'deny' | 'cancel'

/* -------------------------------------------------------------------------- */
/* ACP Agents & Streaming Events                                               */
/* -------------------------------------------------------------------------- */

export interface AcpAgentStatus {
  id: string
  name: string
  command: string
  args: string[]
  env_keys: string[]
  builtin: boolean
  available: boolean
  resolved_path: string | null
}

export interface AcpAgentCreatePayload {
  id: string
  name: string
  command: string
  args: string[]
  env: Record<string, string>
}

export interface AcpPermissionOption {
  optionId?: string
  name?: string
  kind?: string
  description?: string
  [key: string]: unknown
}

export interface AcpSessionEvent {
  seq: number
  session_id: string
  event_type: string
  timestamp: string
  payload: Record<string, unknown>
}

export interface PendingPermissionRequest {
  request_id: string
  session_id: string
  tool_call: Record<string, unknown> | null
  options: AcpPermissionOption[]
  timeout_seconds: number
  received_at: string
}

/* -------------------------------------------------------------------------- */
/* Media Probe & Stage 1 Transcript                                            */
/* -------------------------------------------------------------------------- */

export interface MediaProbeResult {
  duration_ms: number | null
  width: number | null
  height: number | null
  fps: number | null
  has_audio: boolean
  video_codec: string | null
  audio_codec: string | null
  file_size_bytes: number
}

export interface TranscriptSegment {
  start_ms: number
  end_ms: number
  speaker: string
  text: string
  on_screen_caption: string
  audio_cue: string
}

export interface TranscriptResult {
  has_speech: boolean
  language: string
  full_text: string
  hook_opening_line: string
  bgm_and_sfx_notes: string
  segments: TranscriptSegment[]
}

/* -------------------------------------------------------------------------- */
/* Stage 2 Agentic Dynamic Frame Breakdown                                     */
/* -------------------------------------------------------------------------- */

export interface ExtractedFrame {
  filename: string
  timestamp_ms: number
  width?: number | null
  height?: number | null
  reason?: string
}

export interface ZoomHistoryEntry {
  call_index: number
  tool: 'extract_frames_range' | 'extract_frame_at'
  reason: string
  start_sec: number
  end_sec: number
  fps: number | null
  frames: ExtractedFrame[]
  called_at: string
}

export interface HookAnalysis {
  duration_ms: number
  visual_hook: string
  audio_or_speech_hook: string
  retention_mechanism: string
}

export interface PacingRhythm {
  average_shot_duration_ms: number | null
  cuts_per_minute: number | null
  rhythm_pattern: string
  climax_timestamps_ms: number[]
}

export interface ParameterizableVariable {
  name: string
  category: string
  observed_value: string
  reusable_slot_description: string
  is_fixed_skeleton: boolean
}

export interface ShotBreakdownItem {
  shot_index: number
  start_ms: number
  end_ms: number
  keyframe_files: string[]
  shot_scale: string
  camera_movement: string
  lighting_and_composition: string
  subject_action: string
  transcript_text: string
  caption_and_sfx: string
  transition: string
  production_method: ProductionMethod
}

export interface ShotBreakdownResult {
  hook_analysis: HookAnalysis
  narrative_structure: string
  pacing_rhythm: PacingRhythm
  visual_style_recipe: string
  audio_editing_recipe: string
  parameterizable_variables: ParameterizableVariable[]
  shots: ShotBreakdownItem[]
}

export interface BreakdownArtifactPayload {
  overview_grid_file: string | null
  scene_cut_timestamps_ms: number[]
  initial_keyframes: ExtractedFrame[]
  zoom_history: ZoomHistoryEntry[]
  frames_used: number
  frames_budget: number
  result: ShotBreakdownResult | null
  error: string | null
}

/* -------------------------------------------------------------------------- */
/* Stage 3 video_maker Capabilities, Gaps & Director Skill Studio              */
/* -------------------------------------------------------------------------- */

export interface VideoMakerSkillSummary {
  slug: string
  title: string
  description: string
  category: string
  files: string[]
}

export interface VideoMakerMcpToolSummary {
  name: string
  module: string
  cost_tier: 'readonly' | 'write' | 'billable' | 'destructive'
  display_label: string
}

export interface VideoGenerationModeSummary {
  mode: string
  available: boolean
  description?: string
  evidence?: string[]
}

export interface CapabilityCatalogSnapshot {
  source: CatalogSource
  repo_path?: string | null
  repo_available?: boolean
  scanned_at: string
  skills: VideoMakerSkillSummary[]
  mcp_tools: VideoMakerMcpToolSummary[]
  video_generation_modes: VideoGenerationModeSummary[]
  summary?: Record<string, number>
}

export interface CapabilityReuseItem {
  stage_or_shot: string
  production_requirement: string
  video_maker_capability: string
  matched_skills: string[]
  matched_mcp_tools: string[]
  recommended_input_mode: string
  notes: string
}

export interface CapabilityGapItem {
  gap_id: string
  capability_name: string
  blocked_effect: string
  affected_shots: number[]
  priority: GapPriority
  minimal_evolution_proposal: string
  plane_issue_markdown: string
}

export interface CapabilityMappingResult {
  summary: string
  reusable_capabilities: CapabilityReuseItem[]
  gaps: CapabilityGapItem[]
  catalog_source: CatalogSource
  catalog_scanned_at: string
}

export interface SkillDraftFile {
  path: string
  content: string
}

export interface SkillValidationIssue {
  code: string
  field: string
  message: string
  line: number | null
  path: string | null
}

export interface SkillValidationReport {
  valid: boolean
  slug: string | null
  title: string | null
  description: string | null
  category?: string | null
  file_count?: number
  total_bytes?: number
  issues: SkillValidationIssue[]
}

export interface SkillDraftArtifactPayload {
  slug: string | null
  title: string | null
  description: string | null
  category: string | null
  files: SkillDraftFile[]
  validation: SkillValidationReport | null
  generated_at: string | null
  updated_at: string | null
  error: string | null
}

/* -------------------------------------------------------------------------- */
/* Workflow Lab Item                                                           */
/* -------------------------------------------------------------------------- */

export interface WorkflowLabItem {
  id: string
  download_id: string | null
  platform: WorkflowLabPlatform
  content_id: string
  source_url: string | null
  title: string
  author: string | null
  post_metadata: Record<string, unknown> | null
  media_path: string | null
  media_ready: boolean
  workspace_dir: string
  media_probe: MediaProbeResult | null
  acp_agent_id: string | null
  active_acp_session_id: string | null
  transcript_status: WorkflowLabStageState
  breakdown_status: WorkflowLabStageState
  skill_status: WorkflowLabStageState
  transcript_error: string | null
  breakdown_error: string | null
  skill_error: string | null
  transcript: TranscriptResult | null
  breakdown: BreakdownArtifactPayload | null
  capability_gap: CapabilityMappingResult | null
  skill_draft: SkillDraftArtifactPayload | null
  created_by: string | null
  created_at: string | null
  updated_at: string | null
}

export interface WorkflowLabItemList {
  items: WorkflowLabItem[]
  total: number
  limit: number
  offset: number
}

export function isStageActive(status: WorkflowLabStageState | null | undefined): boolean {
  return status === 'pending' || status === 'running'
}

export function isItemActive(item: WorkflowLabItem | null | undefined): boolean {
  if (!item) return false
  return (
    isStageActive(item.transcript_status) ||
    isStageActive(item.breakdown_status) ||
    isStageActive(item.skill_status)
  )
}

/** Resolve the playable watermark-free video URL for a Workflow Lab item. */
export function videoUrlOfItem(
  item: WorkflowLabItem | null | undefined,
  fileUrlBuilder: (downloadId: string, name: string) => string,
): string | null {
  if (!item || !item.media_ready || !item.download_id || !item.media_path) return null
  const parts = item.media_path.split('/').filter(Boolean)
  const filename = parts[parts.length - 1]
  if (!filename) return null
  return fileUrlBuilder(item.download_id, filename)
}
