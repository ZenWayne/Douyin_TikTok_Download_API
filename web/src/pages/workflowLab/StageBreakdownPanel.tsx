import { useState } from 'react'
import { useTranslation } from 'react-i18next'

import { Button, Card, Disclosure, Modal, StatusBadge, useToast } from '@/components'
import { useApiMutation } from '@/hooks'
import { apiPost } from '@/lib/api'
import { cn } from '@/lib/cn'
import { paths } from '@/lib/endpoints'
import { isStageActive, type WorkflowLabItem } from '@/lib/workflowLabTypes'

import styles from '../WorkflowLab.module.css'
import { AcpStreamLog } from './AcpStreamLog'
import { formatMs, formatSec } from './formatTime'
import type { StreamConnectionState, StreamLogEntry } from './useAcpSessionStream'

export interface StageBreakdownPanelProps {
  item: WorkflowLabItem
  selectedAgentId: string
  onSeekMs: (ms: number) => void
  onItemUpdated: (updated: WorkflowLabItem) => void
  streamSessionId: string | null
  streamState: StreamConnectionState
  streamEntries: StreamLogEntry[]
  onClearStream: () => void
}

interface LightboxImage {
  src: string
  title: string
}

export function StageBreakdownPanel({
  item,
  selectedAgentId,
  onSeekMs,
  onItemUpdated,
  streamSessionId,
  streamState,
  streamEntries,
  onClearStream,
}: StageBreakdownPanelProps) {
  const { t } = useTranslation('console')
  const toast = useToast()
  const [lightbox, setLightbox] = useState<LightboxImage | null>(null)

  const stage2Active = isStageActive(item.breakdown_status)
  const otherStageActive =
    isStageActive(item.transcript_status) || isStageActive(item.skill_status)
  const stage1Ready = item.transcript_status === 'done' && item.transcript !== null
  const canStart = Boolean(selectedAgentId) && stage1Ready && !stage2Active && !otherStageActive

  const startBreakdown = useApiMutation<WorkflowLabItem, { force: boolean }>(
    ({ force }) =>
      apiPost<WorkflowLabItem>(
        paths.workflowLab.analyzeFrames(item.id),
        { agent_id: selectedAgentId, force },
        { awaitTask: false },
      ),
    {
      onSuccess: (updated) => {
        toast.info(t('workflowLab.stage2.started'))
        onItemUpdated(updated)
      },
      onError: (err) => {
        toast.error(err.message)
      },
    },
  )

  const breakdown = item.breakdown
  const result = breakdown?.result ?? null
  const overviewUrl =
    breakdown?.overview_grid_file
      ? paths.workflowLab.frame(item.id, breakdown.overview_grid_file)
      : null

  return (
    <Card className="u-stack">
      <div className="u-row-between u-row-wrap">
        <div className="u-row u-row-wrap">
          <h2 className={styles.stageTitle}>{t('workflowLab.stage2.title')}</h2>
          <StatusBadge kind="workflowLabStage" value={item.breakdown_status} />
          {breakdown && breakdown.frames_budget > 0 ? (
            <span className={styles.pill}>
              {t('workflowLab.stage2.frameBudget', {
                used: breakdown.frames_used,
                budget: breakdown.frames_budget,
              })}
            </span>
          ) : null}
        </div>
        <Button
          size="sm"
          variant="primary"
          disabled={!canStart}
          loading={startBreakdown.isPending}
          onClick={() => {
            startBreakdown.mutate({ force: item.breakdown_status !== 'idle' })
          }}
        >
          {item.breakdown_status === 'done'
            ? t('workflowLab.stage2.rerun')
            : t('workflowLab.stage2.run')}
        </Button>
      </div>

      {!stage1Ready ? (
        <p className="u-xs u-muted">{t('workflowLab.stage2.requiresStage1')}</p>
      ) : null}

      {item.breakdown_error ? (
        <div className={styles.errorBanner}>
          <strong>{t('workflowLab.common.stageError')}</strong>
          <p className="u-xs">{item.breakdown_error}</p>
        </div>
      ) : null}

      {stage2Active ? (
        <AcpStreamLog
          sessionId={streamSessionId}
          connectionState={streamState}
          entries={streamEntries}
          active={stage2Active}
          onClear={onClearStream}
        />
      ) : null}

      {overviewUrl ? (
        <div className={styles.subPanel}>
          <div className="u-row-between u-row-wrap" style={{ marginBottom: 'var(--space-2)' }}>
            <h3 className={styles.sectionSubTitle}>{t('workflowLab.stage2.overviewGrid')}</h3>
            <Button
              size="sm"
              variant="ghost"
              onClick={() => {
                setLightbox({
                  src: overviewUrl,
                  title: t('workflowLab.stage2.overviewGrid'),
                })
              }}
            >
              {t('workflowLab.stage2.enlarge')}
            </Button>
          </div>
          <button
            type="button"
            className={styles.overviewButton}
            onClick={() => {
              setLightbox({
                src: overviewUrl,
                title: t('workflowLab.stage2.overviewGrid'),
              })
            }}
          >
            <img
              src={overviewUrl}
              alt={t('workflowLab.stage2.overviewGrid')}
              className={styles.overviewImage}
              loading="lazy"
            />
          </button>
        </div>
      ) : null}

      {breakdown && breakdown.zoom_history.length > 0 ? (
        <div className="u-stack-sm">
          <h3 className={styles.sectionSubTitle}>
            {t('workflowLab.stage2.zoomHistoryTitle', { count: breakdown.zoom_history.length })}
          </h3>
          <div className={styles.zoomList}>
            {breakdown.zoom_history.map((entry) => (
              <div key={entry.call_index} className={styles.zoomCard}>
                <div className="u-row-between u-row-wrap">
                  <div className="u-row u-row-wrap">
                    <span className={cn(styles.pill, styles.pillAccent)}>#{entry.call_index}</span>
                    <span className="u-xs u-mono">{entry.tool}</span>
                    <button
                      type="button"
                      className={styles.timeButton}
                      onClick={() => {
                        onSeekMs(Math.round(entry.start_sec * 1000))
                      }}
                    >
                      {formatSec(entry.start_sec)} – {formatSec(entry.end_sec)}
                    </button>
                    {entry.fps !== null ? (
                      <span className={styles.pill}>
                        {t('workflowLab.common.fps', { fps: entry.fps })}
                      </span>
                    ) : null}
                  </div>
                  <span className="u-xs u-muted">
                    {t('workflowLab.stage2.zoomFramesCount', { count: entry.frames.length })}
                  </span>
                </div>
                {entry.reason ? <p className="u-xs">{entry.reason}</p> : null}
                {entry.frames.length > 0 ? (
                  <div className={styles.frameStrip}>
                    {entry.frames.map((frame) => {
                      const src = paths.workflowLab.frame(item.id, frame.filename)
                      return (
                        <button
                          key={frame.filename}
                          type="button"
                          className={styles.frameThumbButton}
                          onClick={() => {
                            onSeekMs(frame.timestamp_ms)
                            setLightbox({
                              src,
                              title: `${frame.filename} (${formatMs(frame.timestamp_ms)})`,
                            })
                          }}
                        >
                          <img
                            src={src}
                            alt={frame.filename}
                            className={styles.frameThumb}
                            loading="lazy"
                          />
                          <span className={styles.frameCaption}>{formatMs(frame.timestamp_ms)}</span>
                        </button>
                      )
                    })}
                  </div>
                ) : null}
              </div>
            ))}
          </div>
        </div>
      ) : null}

      {result ? (
        <div className="u-stack">
          <Disclosure title={t('workflowLab.stage2.macroTitle')} defaultOpen>
            <div className="u-stack">
              <div className={styles.metaGrid}>
                <div className={styles.metaCard}>
                  <span className="u-xs u-muted">{t('workflowLab.stage2.hookVisual')}</span>
                  <p className="u-xs">{result.hook_analysis.visual_hook}</p>
                  {result.hook_analysis.audio_or_speech_hook ? (
                    <p className="u-xs u-muted">{result.hook_analysis.audio_or_speech_hook}</p>
                  ) : null}
                  <p className="u-xs u-muted">{result.hook_analysis.retention_mechanism}</p>
                </div>
                <div className={styles.metaCard}>
                  <span className="u-xs u-muted">{t('workflowLab.stage2.narrative')}</span>
                  <p className="u-xs">{result.narrative_structure}</p>
                </div>
                <div className={styles.metaCard}>
                  <span className="u-xs u-muted">{t('workflowLab.stage2.pacing')}</span>
                  <p className="u-xs">{result.pacing_rhythm.rhythm_pattern}</p>
                  <div className="u-row u-row-wrap">
                    {result.pacing_rhythm.average_shot_duration_ms !== null ? (
                      <span className={styles.pill}>
                        {t('workflowLab.stage2.avgShotMs', {
                          ms: result.pacing_rhythm.average_shot_duration_ms,
                        })}
                      </span>
                    ) : null}
                    {result.pacing_rhythm.cuts_per_minute !== null ? (
                      <span className={styles.pill}>
                        {t('workflowLab.stage2.cutsPerMin', {
                          cpm: result.pacing_rhythm.cuts_per_minute.toFixed(1),
                        })}
                      </span>
                    ) : null}
                    {result.pacing_rhythm.climax_timestamps_ms.map((ms) => (
                      <button
                        key={ms}
                        type="button"
                        className={styles.timeButton}
                        onClick={() => {
                          onSeekMs(ms)
                        }}
                      >
                        ★ {formatMs(ms)}
                      </button>
                    ))}
                  </div>
                </div>
                <div className={styles.metaCard}>
                  <span className="u-xs u-muted">{t('workflowLab.stage2.visualStyle')}</span>
                  <p className="u-xs">{result.visual_style_recipe}</p>
                </div>
                <div className={styles.metaCard}>
                  <span className="u-xs u-muted">{t('workflowLab.stage2.audioRecipe')}</span>
                  <p className="u-xs">{result.audio_editing_recipe}</p>
                </div>
              </div>

              {result.parameterizable_variables.length > 0 ? (
                <div className="u-stack-sm">
                  <strong className="u-xs">{t('workflowLab.stage2.variablesTitle')}</strong>
                  <div className={styles.simpleTableWrap}>
                    <table className={styles.simpleTable}>
                      <thead>
                        <tr>
                          <th>{t('workflowLab.stage2.varName')}</th>
                          <th>{t('workflowLab.stage2.varCategory')}</th>
                          <th>{t('workflowLab.stage2.varObserved')}</th>
                          <th>{t('workflowLab.stage2.varSlot')}</th>
                        </tr>
                      </thead>
                      <tbody>
                        {result.parameterizable_variables.map((v, idx) => (
                          <tr key={`${v.name}-${idx}`}>
                            <td>
                              <span className="u-mono">{v.name}</span>{' '}
                              {v.is_fixed_skeleton ? (
                                <span className={styles.pill}>
                                  {t('workflowLab.stage2.fixedSkeleton')}
                                </span>
                              ) : null}
                            </td>
                            <td>{v.category}</td>
                            <td>{v.observed_value}</td>
                            <td>{v.reusable_slot_description}</td>
                          </tr>
                        ))}
                      </tbody>
                    </table>
                  </div>
                </div>
              ) : null}
            </div>
          </Disclosure>

          <div className="u-stack-sm">
            <h3 className={styles.sectionSubTitle}>
              {t('workflowLab.stage2.shotsTitle', { count: result.shots.length })}
            </h3>
            <div className={styles.shotGrid}>
              {result.shots.map((shot) => (
                <div key={shot.shot_index} className={styles.shotCard}>
                  <div className="u-row-between u-row-wrap">
                    <div className="u-row u-row-wrap">
                      <strong>
                        {t('workflowLab.stage2.shotLabel', { index: shot.shot_index })}
                      </strong>
                      <button
                        type="button"
                        className={styles.timeButton}
                        onClick={() => {
                          onSeekMs(shot.start_ms)
                        }}
                      >
                        {formatMs(shot.start_ms)} – {formatMs(shot.end_ms)}
                      </button>
                    </div>
                    <span className={cn(styles.pill, styles.pillAccent)}>
                      {t(`workflowLab.stage2.method.${shot.production_method}`, {
                        defaultValue: shot.production_method,
                      })}
                    </span>
                  </div>

                  {shot.keyframe_files.length > 0 ? (
                    <div className={styles.frameStrip}>
                      {shot.keyframe_files.map((filename) => {
                        const src = paths.workflowLab.frame(item.id, filename)
                        return (
                          <button
                            key={filename}
                            type="button"
                            className={styles.frameThumbButton}
                            onClick={() => {
                              onSeekMs(shot.start_ms)
                              setLightbox({
                                src,
                                title: `${t('workflowLab.stage2.shotLabel', { index: shot.shot_index })} · ${filename}`,
                              })
                            }}
                          >
                            <img
                              src={src}
                              alt={filename}
                              className={styles.frameThumb}
                              loading="lazy"
                            />
                          </button>
                        )
                      })}
                    </div>
                  ) : null}

                  <dl className={styles.shotDl}>
                    <div>
                      <dt>{t('workflowLab.stage2.shotScale')}</dt>
                      <dd>{shot.shot_scale}</dd>
                    </div>
                    <div>
                      <dt>{t('workflowLab.stage2.cameraMovement')}</dt>
                      <dd>{shot.camera_movement}</dd>
                    </div>
                    <div>
                      <dt>{t('workflowLab.stage2.lighting')}</dt>
                      <dd>{shot.lighting_and_composition}</dd>
                    </div>
                    <div>
                      <dt>{t('workflowLab.stage2.action')}</dt>
                      <dd>{shot.subject_action}</dd>
                    </div>
                    {shot.transcript_text ? (
                      <div>
                        <dt>{t('workflowLab.stage2.transcript')}</dt>
                        <dd>{shot.transcript_text}</dd>
                      </div>
                    ) : null}
                    {shot.caption_and_sfx ? (
                      <div>
                        <dt>{t('workflowLab.stage2.captionSfx')}</dt>
                        <dd>{shot.caption_and_sfx}</dd>
                      </div>
                    ) : null}
                    {shot.transition ? (
                      <div>
                        <dt>{t('workflowLab.stage2.transition')}</dt>
                        <dd>{shot.transition}</dd>
                      </div>
                    ) : null}
                  </dl>
                </div>
              ))}
            </div>
          </div>
        </div>
      ) : stage1Ready && !stage2Active ? (
        <p className="u-xs u-muted">{t('workflowLab.stage2.empty')}</p>
      ) : null}

      <Modal
        open={lightbox !== null}
        onClose={() => {
          setLightbox(null)
        }}
        size="xl"
        title={lightbox?.title ?? ''}
      >
        {lightbox ? (
          <img src={lightbox.src} alt={lightbox.title} className={styles.lightboxImage} />
        ) : null}
      </Modal>
    </Card>
  )
}
