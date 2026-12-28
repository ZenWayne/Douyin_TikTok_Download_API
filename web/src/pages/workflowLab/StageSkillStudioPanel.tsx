import { useMemo, useState } from 'react'
import { useTranslation } from 'react-i18next'

import { Button, Card, Input, StatusBadge, Textarea, useToast } from '@/components'
import { useApiMutation, useApiQuery, useFormatters } from '@/hooks'
import { apiGet, apiPost, apiPut } from '@/lib/api'
import { copyText } from '@/lib/clipboard'
import { cn } from '@/lib/cn'
import { paths } from '@/lib/endpoints'
import {
  isStageActive,
  type CapabilityCatalogSnapshot,
  type CapabilityMappingResult,
  type SkillDraftFile,
  type WorkflowLabItem,
} from '@/lib/workflowLabTypes'

import styles from '../WorkflowLab.module.css'
import { AcpStreamLog } from './AcpStreamLog'
import type { StreamConnectionState, StreamLogEntry } from './useAcpSessionStream'

export interface StageSkillStudioPanelProps {
  item: WorkflowLabItem
  selectedAgentId: string
  onSeekMs: (ms: number) => void
  onItemUpdated: (updated: WorkflowLabItem) => void
  streamSessionId: string | null
  streamState: StreamConnectionState
  streamEntries: StreamLogEntry[]
  onClearStream: () => void
}

const RECOMMENDED_FILES = [
  'SKILL.md',
  'references/shot-blueprint.md',
  'references/prompt-templates.md',
  'references/audio-pacing.md',
] as const

const BASE_URL = (import.meta.env.VITE_API_BASE_URL ?? '').replace(/\/$/, '')

function buildFullGapReportMarkdown(
  item: WorkflowLabItem,
  mapping: CapabilityMappingResult,
): string {
  const lines: string[] = [
    `# video_maker Capability Gap Report — ${item.title || item.content_id}`,
    '',
    `- Workflow Lab Item: \`${item.id}\``,
    `- Platform / Content ID: \`${item.platform}\` / \`${item.content_id}\``,
    `- Catalog Source: \`${mapping.catalog_source}\` (${mapping.catalog_scanned_at})`,
    '',
    '## Summary',
    mapping.summary,
    '',
  ]

  if (mapping.gaps.length === 0) {
    lines.push('No blocking capability gaps identified.')
  } else {
    lines.push(`## Capability Gaps (${mapping.gaps.length})`, '')
    for (const gap of mapping.gaps) {
      lines.push(`### [${gap.priority.toUpperCase()}] ${gap.capability_name} (\`${gap.gap_id}\`)`)
      lines.push('')
      lines.push(gap.plane_issue_markdown.trim())
      lines.push('')
    }
  }
  return lines.join('\n')
}

export function StageSkillStudioPanel({
  item,
  selectedAgentId,
  onSeekMs,
  onItemUpdated,
  streamSessionId,
  streamState,
  streamEntries,
  onClearStream,
}: StageSkillStudioPanelProps) {
  const { t } = useTranslation(['console', 'common'])
  const toast = useToast()
  const formatters = useFormatters()

  const [targetSlug, setTargetSlug] = useState('')
  const [newFilePath, setNewFilePath] = useState('')
  const [downloadingZip, setDownloadingZip] = useState(false)

  // Key local editor state by server revision so fresh generations reset cleanly
  // without synchronous setState inside useEffect.
  const serverRevision = item.skill_draft?.updated_at ?? item.skill_draft?.generated_at ?? 'none'
  const [editorState, setEditorState] = useState<{
    revision: string
    files: SkillDraftFile[]
    activePath: string
    dirty: boolean
  } | null>(null)

  const serverFiles = useMemo(() => item.skill_draft?.files ?? [], [item.skill_draft?.files])

  const effectiveFiles =
    editorState && editorState.revision === serverRevision ? editorState.files : serverFiles
  const effectiveDirty = editorState?.revision === serverRevision ? editorState.dirty : false
  const effectiveActivePath = useMemo(() => {
    const candidate =
      editorState && editorState.revision === serverRevision ? editorState.activePath : ''
    if (candidate && effectiveFiles.some((f) => f.path === candidate)) return candidate
    return effectiveFiles[0]?.path ?? RECOMMENDED_FILES[0]
  }, [editorState, serverRevision, effectiveFiles])

  const capabilities = useApiQuery<CapabilityCatalogSnapshot>({
    key: ['workflowLab', 'capabilities'],
    path: paths.workflowLab.capabilities,
  })

  const refreshCapabilities = useApiMutation<CapabilityCatalogSnapshot, void>(
    () => apiGet<CapabilityCatalogSnapshot>(paths.workflowLab.capabilities, { params: { refresh: true } }),
    {
      onSuccess: () => {
        toast.success(t('workflowLab.stage3.catalogRefreshed'))
        void capabilities.refetch()
      },
      onError: (err) => {
        toast.error(err.message)
      },
    },
  )

  const stage3Active = isStageActive(item.skill_status)
  const otherStageActive =
    isStageActive(item.transcript_status) || isStageActive(item.breakdown_status)
  const prereqsReady =
    item.transcript_status === 'done' &&
    item.breakdown_status === 'done' &&
    Boolean(item.breakdown?.result)
  const canStart = Boolean(selectedAgentId) && prereqsReady && !stage3Active && !otherStageActive

  const startGenerate = useApiMutation<WorkflowLabItem, { force: boolean }>(
    ({ force }) =>
      apiPost<WorkflowLabItem>(
        paths.workflowLab.generateSkill(item.id),
        {
          agent_id: selectedAgentId,
          force,
          target_slug: targetSlug.trim() || null,
        },
        { awaitTask: false },
      ),
    {
      onSuccess: (updated) => {
        toast.info(t('workflowLab.stage3.started'))
        setEditorState(null)
        onItemUpdated(updated)
      },
      onError: (err) => {
        toast.error(err.message)
      },
    },
  )

  const saveDraft = useApiMutation<WorkflowLabItem, SkillDraftFile[]>(
    (files) =>
      apiPut<WorkflowLabItem>(paths.workflowLab.skillDraft(item.id), {
        slug: null,
        files,
      }),
    {
      onSuccess: (updated) => {
        toast.success(t('workflowLab.stage3.saved'))
        setEditorState(null)
        onItemUpdated(updated)
      },
      onError: (err) => {
        toast.error(err.message)
      },
    },
  )

  const updateFiles = (updater: (prev: SkillDraftFile[]) => SkillDraftFile[], nextPath?: string) => {
    const nextFiles = updater(effectiveFiles)
    setEditorState({
      revision: serverRevision,
      files: nextFiles,
      activePath: nextPath ?? effectiveActivePath,
      dirty: true,
    })
  }

  const activeFile = effectiveFiles.find((f) => f.path === effectiveActivePath) ?? null
  const validation = item.skill_draft?.validation ?? null
  const canDownloadZip =
    Boolean(item.skill_draft && validation?.valid && !effectiveDirty && !stage3Active)

  const handleDownloadZip = async (): Promise<void> => {
    setDownloadingZip(true)
    try {
      const response = await fetch(`${BASE_URL}${paths.workflowLab.skillDraftZip(item.id)}`, {
        credentials: 'same-origin',
      })
      if (!response.ok) {
        let message = `HTTP ${response.status}`
        try {
          const parsed = (await response.json()) as { error?: { message?: string } }
          if (parsed.error?.message) message = parsed.error.message
        } catch {
          // ignore non-JSON error body
        }
        toast.error(message)
        return
      }
      const blob = await response.blob()
      const disposition = response.headers.get('Content-Disposition') ?? ''
      const match = disposition.match(/filename="([^"]+)"/)
      const filename = match?.[1] ?? `${item.skill_draft?.slug ?? 'director-skill'}.zip`
      const href = URL.createObjectURL(blob)
      const anchor = document.createElement('a')
      anchor.href = href
      anchor.download = filename
      document.body.appendChild(anchor)
      anchor.click()
      anchor.remove()
      window.setTimeout(() => {
        URL.revokeObjectURL(href)
      }, 1_000)
    } catch {
      toast.error(t('workflowLab.stage3.zipDownloadFailed'))
    } finally {
      setDownloadingZip(false)
    }
  }

  const jumpToShot = (shotIndex: number): void => {
    const shot = item.breakdown?.result?.shots.find((s) => s.shot_index === shotIndex)
    if (shot) onSeekMs(shot.start_ms)
  }

  const mapping = item.capability_gap

  return (
    <Card className="u-stack">
      <div className="u-row-between u-row-wrap">
        <div className="u-row u-row-wrap">
          <h2 className={styles.stageTitle}>{t('workflowLab.stage3.title')}</h2>
          <StatusBadge kind="workflowLabStage" value={item.skill_status} />
        </div>

        <div className="u-row u-row-wrap">
          <Input
            placeholder={t('workflowLab.stage3.slugPlaceholder')}
            value={targetSlug}
            onChange={(e) => {
              setTargetSlug(e.target.value)
            }}
            aria-label={t('workflowLab.stage3.slugLabel')}
          />
          <Button
            size="sm"
            variant="primary"
            disabled={!canStart}
            loading={startGenerate.isPending}
            onClick={() => {
              startGenerate.mutate({ force: item.skill_status !== 'idle' })
            }}
          >
            {item.skill_status === 'done'
              ? t('workflowLab.stage3.rerun')
              : t('workflowLab.stage3.run')}
          </Button>
        </div>
      </div>

      {capabilities.data ? (
        <div className={styles.catalogBar}>
          <div className="u-row u-row-wrap">
            <span className={styles.pill}>
              {capabilities.data.source === 'repo_scan'
                ? t('workflowLab.stage3.sourceRepo')
                : t('workflowLab.stage3.sourceBuiltin')}
            </span>
            <span className="u-xs u-muted">
              {t('workflowLab.stage3.catalogStats', {
                skills: capabilities.data.skills.length,
                tools: capabilities.data.mcp_tools.length,
                modes: (capabilities.data.video_generation_modes ?? []).filter((m) => m.available)
                  .length,
              })}
            </span>
          </div>
          <Button
            size="sm"
            variant="ghost"
            loading={refreshCapabilities.isPending}
            onClick={() => {
              refreshCapabilities.mutate()
            }}
          >
            {t('workflowLab.stage3.refreshCatalog')}
          </Button>
        </div>
      ) : null}

      {!prereqsReady ? (
        <p className="u-xs u-muted">{t('workflowLab.stage3.requiresStage2')}</p>
      ) : null}

      {item.skill_error ? (
        <div className={styles.errorBanner}>
          <strong>{t('workflowLab.common.stageError')}</strong>
          <p className="u-xs">{item.skill_error}</p>
        </div>
      ) : null}

      {stage3Active ? (
        <AcpStreamLog
          sessionId={streamSessionId}
          connectionState={streamState}
          entries={streamEntries}
          active={stage3Active}
          onClear={onClearStream}
        />
      ) : null}

      {mapping ? (
        <div className="u-stack">
          <div className={styles.subPanel}>
            <div className="u-row-between u-row-wrap">
              <h3 className={styles.sectionSubTitle}>{t('workflowLab.stage3.reuseTitle')}</h3>
              <span className="u-xs u-muted">
                {t('workflowLab.stage3.reuseCount', {
                  count: mapping.reusable_capabilities.length,
                })}
              </span>
            </div>
            <p className="u-xs" style={{ marginTop: 'var(--space-2)' }}>
              {mapping.summary}
            </p>

            {mapping.reusable_capabilities.length > 0 ? (
              <div className={styles.simpleTableWrap} style={{ marginTop: 'var(--space-3)' }}>
                <table className={styles.simpleTable}>
                  <thead>
                    <tr>
                      <th>{t('workflowLab.stage3.colStage')}</th>
                      <th>{t('workflowLab.stage3.colRequirement')}</th>
                      <th>{t('workflowLab.stage3.colCapability')}</th>
                      <th>{t('workflowLab.stage3.colMode')}</th>
                    </tr>
                  </thead>
                  <tbody>
                    {mapping.reusable_capabilities.map((row, idx) => (
                      <tr key={`${row.stage_or_shot}-${idx}`}>
                        <td>{row.stage_or_shot}</td>
                        <td>{row.production_requirement}</td>
                        <td>
                          <div>{row.video_maker_capability}</div>
                          <div className="u-row u-row-wrap" style={{ marginTop: '4px' }}>
                            {row.matched_skills.map((s) => (
                              <span key={s} className={styles.pill}>
                                {t('workflowLab.stage3.skillTag', { slug: s })}
                              </span>
                            ))}
                            {row.matched_mcp_tools.map((tool) => (
                              <span key={tool} className={styles.pill}>
                                {t('workflowLab.stage3.mcpTag', { name: tool })}
                              </span>
                            ))}
                          </div>
                        </td>
                        <td>
                          {row.recommended_input_mode ? (
                            <span className={styles.pill}>{row.recommended_input_mode}</span>
                          ) : (
                            '—'
                          )}
                        </td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            ) : null}
          </div>

          <div className="u-stack-sm">
            <div className="u-row-between u-row-wrap">
              <h3 className={styles.sectionSubTitle}>
                {t('workflowLab.stage3.gapsTitle', { count: mapping.gaps.length })}
              </h3>
              <Button
                size="sm"
                variant="secondary"
                onClick={() => {
                  void copyText(buildFullGapReportMarkdown(item, mapping)).then((ok) => {
                    if (ok) toast.success(t('common:action.copied'))
                    else toast.error(t('common:action.copyFailed'))
                  })
                }}
              >
                {t('workflowLab.stage3.copyAllGaps')}
              </Button>
            </div>

            {mapping.gaps.length === 0 ? (
              <p className="u-xs u-muted">{t('workflowLab.stage3.noGaps')}</p>
            ) : (
              <div className={styles.gapList}>
                {mapping.gaps.map((gap) => (
                  <div key={gap.gap_id} className={styles.gapCard}>
                    <div className="u-row-between u-row-wrap">
                      <div className="u-row u-row-wrap">
                        <span
                          className={cn(
                            styles.pill,
                            gap.priority === 'high'
                              ? styles.pillDanger
                              : gap.priority === 'medium'
                                ? styles.pillWarning
                                : styles.pillMuted,
                          )}
                        >
                          {t(`workflowLab.stage3.priority.${gap.priority}`)}
                        </span>
                        <strong>{gap.capability_name}</strong>
                        <span className="u-xs u-mono u-muted">{gap.gap_id}</span>
                      </div>
                      <Button
                        size="sm"
                        variant="secondary"
                        onClick={() => {
                          void copyText(gap.plane_issue_markdown).then((ok) => {
                            if (ok) toast.success(t('common:action.copied'))
                            else toast.error(t('common:action.copyFailed'))
                          })
                        }}
                      >
                        {t('workflowLab.stage3.copyPlaneCard')}
                      </Button>
                    </div>

                    <p className="u-xs">
                      <strong>{t('workflowLab.stage3.blockedEffect')}:</strong> {gap.blocked_effect}
                    </p>
                    <p className="u-xs">
                      <strong>{t('workflowLab.stage3.evolutionProposal')}:</strong>{' '}
                      {gap.minimal_evolution_proposal}
                    </p>

                    {gap.affected_shots.length > 0 ? (
                      <div className="u-row u-row-wrap">
                        <span className="u-xs u-muted">{t('workflowLab.stage3.affectedShots')}:</span>
                        {gap.affected_shots.map((shotIdx) => (
                          <button
                            key={shotIdx}
                            type="button"
                            className={styles.timeButton}
                            onClick={() => {
                              jumpToShot(shotIdx)
                            }}
                          >
                            #{shotIdx}
                          </button>
                        ))}
                      </div>
                    ) : null}
                  </div>
                ))}
              </div>
            )}
          </div>
        </div>
      ) : null}

      {effectiveFiles.length > 0 ? (
        <div className={cn(styles.subPanel, 'u-stack')}>
          <div className="u-row-between u-row-wrap">
            <div className="u-row u-row-wrap">
              <h3 className={styles.sectionSubTitle}>{t('workflowLab.stage3.editorTitle')}</h3>
              {item.skill_draft?.slug ? (
                <span className="u-xs u-mono u-muted">{item.skill_draft.slug}</span>
              ) : null}
              {effectiveDirty ? (
                <span className={cn(styles.pill, styles.pillWarning)}>
                  {t('workflowLab.stage3.unsavedChanges')}
                </span>
              ) : null}
            </div>
            <div className="u-row u-row-wrap">
              <Button
                size="sm"
                variant="secondary"
                disabled={stage3Active}
                loading={saveDraft.isPending}
                onClick={() => {
                  saveDraft.mutate(effectiveFiles)
                }}
              >
                {t('workflowLab.stage3.saveDraft')}
              </Button>
              <Button
                size="sm"
                variant="primary"
                disabled={!canDownloadZip}
                loading={downloadingZip}
                onClick={() => {
                  void handleDownloadZip()
                }}
              >
                {t('workflowLab.stage3.downloadZip')}
              </Button>
            </div>
          </div>

          {validation ? (
            <div className={validation.valid ? styles.validBanner : styles.errorBanner}>
              <div className="u-row-between u-row-wrap">
                <strong>
                  {validation.valid
                    ? t('workflowLab.stage3.validationPassed')
                    : t('workflowLab.stage3.validationFailed', {
                        count: validation.issues.length,
                      })}
                </strong>
                {validation.total_bytes !== undefined ? (
                  <span className="u-xs u-muted">
                    {t('workflowLab.stage3.bundleMeta', {
                      files: validation.file_count ?? effectiveFiles.length,
                      size: formatters.bytes(validation.total_bytes),
                    })}
                  </span>
                ) : null}
              </div>
              {!validation.valid && validation.issues.length > 0 ? (
                <ul className={styles.issueList}>
                  {validation.issues.map((issue, idx) => (
                    <li key={`${issue.code}-${idx}`} className="u-xs">
                      <span className="u-mono">[{issue.code}]</span>{' '}
                      {issue.path ? <span className="u-mono">{issue.path}</span> : null}
                      {issue.line !== null ? `:${issue.line}` : ''} — {issue.message}
                    </li>
                  ))}
                </ul>
              ) : null}
            </div>
          ) : null}

          <div className="u-row-between u-row-wrap">
            <div className={styles.tabBar} role="tablist">
              {effectiveFiles.map((file) => (
                <button
                  key={file.path}
                  type="button"
                  role="tab"
                  aria-selected={file.path === effectiveActivePath}
                  className={cn(
                    styles.tabButton,
                    file.path === effectiveActivePath && styles.tabButtonActive,
                  )}
                  onClick={() => {
                    setEditorState({
                      revision: serverRevision,
                      files: effectiveFiles,
                      activePath: file.path,
                      dirty: effectiveDirty,
                    })
                  }}
                >
                  {file.path}
                </button>
              ))}
            </div>

            <div className="u-row">
              <Input
                placeholder={t('workflowLab.stage3.newFilePlaceholder')}
                value={newFilePath}
                onChange={(e) => {
                  setNewFilePath(e.target.value)
                }}
                aria-label={t('workflowLab.stage3.newFileLabel')}
              />
              <Button
                size="sm"
                variant="ghost"
                onClick={() => {
                  const clean = newFilePath.trim().replace(/^\/+/, '')
                  if (!clean) return
                  if (effectiveFiles.some((f) => f.path === clean)) {
                    toast.info(t('workflowLab.stage3.fileExists'))
                    return
                  }
                  updateFiles((prev) => [...prev, { path: clean, content: '' }], clean)
                  setNewFilePath('')
                }}
              >
                {t('workflowLab.stage3.addFile')}
              </Button>
            </div>
          </div>

          {activeFile ? (
            <div className="u-stack-sm">
              <div className="u-row-between">
                <span className="u-xs u-mono u-muted">{activeFile.path}</span>
                {activeFile.path !== 'SKILL.md' ? (
                  <Button
                    size="sm"
                    variant="ghost"
                    onClick={() => {
                      const remaining = effectiveFiles.filter((f) => f.path !== activeFile.path)
                      updateFiles(() => remaining, remaining[0]?.path ?? 'SKILL.md')
                    }}
                  >
                    {t('workflowLab.stage3.removeFile')}
                  </Button>
                ) : null}
              </div>
              <Textarea
                className={styles.codeEditor}
                rows={18}
                value={activeFile.content}
                onChange={(e) => {
                  const value = e.target.value
                  updateFiles((prev) =>
                    prev.map((f) => (f.path === activeFile.path ? { ...f, content: value } : f)),
                  )
                }}
                spellCheck={false}
              />
            </div>
          ) : null}
        </div>
      ) : prereqsReady && !stage3Active ? (
        <p className="u-xs u-muted">{t('workflowLab.stage3.empty')}</p>
      ) : null}
    </Card>
  )
}
