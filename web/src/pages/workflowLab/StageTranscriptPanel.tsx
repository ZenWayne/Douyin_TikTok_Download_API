import { useState, type RefObject } from 'react'
import { useTranslation } from 'react-i18next'

import {
  Button,
  Card,
  Checkbox,
  Input,
  StatusBadge,
  Textarea,
  useToast,
} from '@/components'
import { useApiMutation, useFormatters } from '@/hooks'
import { apiPost, apiPut } from '@/lib/api'
import { cn } from '@/lib/cn'
import { paths } from '@/lib/endpoints'
import {
  isStageActive,
  videoUrlOfItem,
  type TranscriptResult,
  type TranscriptSegment,
  type WorkflowLabItem,
} from '@/lib/workflowLabTypes'

import styles from '../WorkflowLab.module.css'
import { AcpStreamLog } from './AcpStreamLog'
import { formatMs, formatMsPrecise, parseTimeToMs } from './formatTime'
import type { StreamConnectionState, StreamLogEntry } from './useAcpSessionStream'

export interface StageTranscriptPanelProps {
  item: WorkflowLabItem
  selectedAgentId: string
  videoRef: RefObject<HTMLVideoElement | null>
  currentTimeMs: number
  onTimeUpdateMs: (ms: number) => void
  onSeekMs: (ms: number) => void
  onItemUpdated: (updated: WorkflowLabItem) => void
  streamSessionId: string | null
  streamState: StreamConnectionState
  streamEntries: StreamLogEntry[]
  onClearStream: () => void
}

interface EditableSegment {
  startText: string
  endText: string
  speaker: string
  text: string
  on_screen_caption: string
  audio_cue: string
}

interface EditableTranscript {
  has_speech: boolean
  language: string
  hook_opening_line: string
  bgm_and_sfx_notes: string
  segments: EditableSegment[]
}

function toEditable(transcript: TranscriptResult): EditableTranscript {
  return {
    has_speech: transcript.has_speech,
    language: transcript.language,
    hook_opening_line: transcript.hook_opening_line,
    bgm_and_sfx_notes: transcript.bgm_and_sfx_notes,
    segments: transcript.segments.map((seg) => ({
      startText: formatMsPrecise(seg.start_ms),
      endText: formatMsPrecise(seg.end_ms),
      speaker: seg.speaker,
      text: seg.text,
      on_screen_caption: seg.on_screen_caption,
      audio_cue: seg.audio_cue,
    })),
  }
}

export function StageTranscriptPanel({
  item,
  selectedAgentId,
  videoRef,
  currentTimeMs,
  onTimeUpdateMs,
  onSeekMs,
  onItemUpdated,
  streamSessionId,
  streamState,
  streamEntries,
  onClearStream,
}: StageTranscriptPanelProps) {
  const { t } = useTranslation(['console', 'common'])
  const toast = useToast()
  const formatters = useFormatters()

  const [editing, setEditing] = useState(false)
  const [draft, setDraft] = useState<EditableTranscript | null>(null)
  const [validationError, setValidationError] = useState<string | null>(null)

  const stage1Active = isStageActive(item.transcript_status)
  const otherStageActive =
    isStageActive(item.breakdown_status) || isStageActive(item.skill_status)
  const videoUrl = videoUrlOfItem(item, paths.downloads.file)

  const startTranscribe = useApiMutation<WorkflowLabItem, { force: boolean }>(
    ({ force }) =>
      apiPost<WorkflowLabItem>(
        paths.workflowLab.transcribe(item.id),
        { agent_id: selectedAgentId, force },
        { awaitTask: false },
      ),
    {
      onSuccess: (updated) => {
        toast.info(t('workflowLab.stage1.started'))
        setEditing(false)
        setDraft(null)
        onItemUpdated(updated)
      },
      onError: (err) => {
        toast.error(err.message)
      },
    },
  )

  const saveTranscript = useApiMutation<WorkflowLabItem, TranscriptResult>(
    (payload) => apiPut<WorkflowLabItem>(paths.workflowLab.transcript(item.id), payload),
    {
      onSuccess: (updated) => {
        toast.success(t('workflowLab.stage1.saved'))
        setEditing(false)
        setDraft(null)
        setValidationError(null)
        onItemUpdated(updated)
      },
      onError: (err) => {
        toast.error(err.message)
      },
    },
  )

  const beginEdit = (): void => {
    const base: TranscriptResult = item.transcript ?? {
      has_speech: true,
      language: 'zh',
      full_text: '',
      hook_opening_line: '',
      bgm_and_sfx_notes: '',
      segments: [],
    }
    setDraft(toEditable(base))
    setValidationError(null)
    setEditing(true)
  }

  const handleSaveEdit = (): void => {
    if (!draft) return
    const segments: TranscriptSegment[] = []
    for (let idx = 0; idx < draft.segments.length; idx += 1) {
      const seg = draft.segments[idx]
      if (!seg) continue
      const startMs = parseTimeToMs(seg.startText)
      const endMs = parseTimeToMs(seg.endText)
      if (startMs === null || endMs === null || endMs < startMs) {
        setValidationError(t('workflowLab.stage1.invalidSegmentTime', { index: idx + 1 }))
        return
      }
      segments.push({
        start_ms: startMs,
        end_ms: endMs,
        speaker: seg.speaker.trim(),
        text: seg.text.trim(),
        on_screen_caption: seg.on_screen_caption.trim(),
        audio_cue: seg.audio_cue.trim(),
      })
    }

    const fullText = segments
      .map((seg) => seg.text)
      .filter(Boolean)
      .join(' ')

    saveTranscript.mutate({
      has_speech: draft.has_speech,
      language: draft.language.trim() || 'und',
      full_text: fullText,
      hook_opening_line: draft.hook_opening_line.trim(),
      bgm_and_sfx_notes: draft.bgm_and_sfx_notes.trim(),
      segments,
    })
  }

  const canStart =
    Boolean(selectedAgentId) && item.media_ready && !stage1Active && !otherStageActive
  const probe = item.media_probe

  return (
    <Card className="u-stack">
      <div className="u-row-between u-row-wrap">
        <div className="u-row u-row-wrap">
          <h2 className={styles.stageTitle}>{t('workflowLab.stage1.title')}</h2>
          <StatusBadge kind="workflowLabStage" value={item.transcript_status} />
        </div>
        <div className="u-row u-row-wrap">
          {item.transcript && !editing ? (
            <Button
              size="sm"
              variant="secondary"
              disabled={stage1Active || otherStageActive}
              onClick={beginEdit}
            >
              {t('workflowLab.stage1.edit')}
            </Button>
          ) : null}
          <Button
            size="sm"
            variant="primary"
            disabled={!canStart}
            loading={startTranscribe.isPending}
            onClick={() => {
              startTranscribe.mutate({ force: item.transcript_status !== 'idle' })
            }}
          >
            {item.transcript_status === 'done'
              ? t('workflowLab.stage1.rerun')
              : t('workflowLab.stage1.run')}
          </Button>
        </div>
      </div>

      {!item.media_ready ? (
        <div className={styles.noticeBanner}>
          <p className="u-xs">{t('workflowLab.stage1.waitingDownload')}</p>
        </div>
      ) : null}

      {item.transcript_error ? (
        <div className={styles.errorBanner}>
          <strong>{t('workflowLab.common.stageError')}</strong>
          <p className="u-xs">{item.transcript_error}</p>
        </div>
      ) : null}

      <div className={styles.stage1Grid}>
        <div className={styles.videoColumn}>
          {videoUrl ? (
            <video
              ref={videoRef}
              className={styles.videoPlayer}
              src={videoUrl}
              controls
              preload="metadata"
              onTimeUpdate={(event) => {
                onTimeUpdateMs(Math.round(event.currentTarget.currentTime * 1000))
              }}
            />
          ) : (
            <div className={styles.videoPlaceholder}>
              <p className="u-xs u-muted">{t('workflowLab.stage1.videoPending')}</p>
            </div>
          )}

          {probe ? (
            <div className={styles.probeStrip}>
              {probe.duration_ms !== null ? (
                <span className={styles.pill}>{formatMs(probe.duration_ms)}</span>
              ) : null}
              {probe.width && probe.height ? (
                <span className={styles.pill}>
                  {probe.width}×{probe.height}
                </span>
              ) : null}
              {probe.fps !== null ? (
                <span className={styles.pill}>
                  {t('workflowLab.common.fps', { fps: probe.fps.toFixed(1) })}
                </span>
              ) : null}
              <span className={cn(styles.pill, probe.has_audio ? styles.pillSuccess : styles.pillMuted)}>
                {probe.has_audio
                  ? t('workflowLab.stage1.hasAudio')
                  : t('workflowLab.stage1.noAudio')}
              </span>
              {probe.file_size_bytes > 0 ? (
                <span className={styles.pill}>{formatters.bytes(probe.file_size_bytes)}</span>
              ) : null}
            </div>
          ) : null}
        </div>

        <div className={cn(styles.transcriptColumn, 'u-stack')}>
          {stage1Active ||
          (!otherStageActive &&
            streamEntries.length > 0 &&
            item.breakdown_status === 'idle' &&
            item.skill_status === 'idle') ? (
            <AcpStreamLog
              sessionId={streamSessionId}
              connectionState={streamState}
              entries={streamEntries}
              active={stage1Active}
              onClear={onClearStream}
            />
          ) : null}

          {editing && draft ? (
            <div className={cn(styles.subPanel, 'u-stack')}>
              <div className="u-row-between u-row-wrap">
                <h3 className={styles.sectionSubTitle}>{t('workflowLab.stage1.editTitle')}</h3>
                <div className="u-row">
                  <Button
                    size="sm"
                    variant="ghost"
                    onClick={() => {
                      setEditing(false)
                      setDraft(null)
                      setValidationError(null)
                    }}
                  >
                    {t('common:action.cancel')}
                  </Button>
                  <Button
                    size="sm"
                    variant="primary"
                    loading={saveTranscript.isPending}
                    onClick={handleSaveEdit}
                  >
                    {t('workflowLab.stage1.save')}
                  </Button>
                </div>
              </div>

              {validationError ? (
                <div className={styles.errorBanner}>
                  <p className="u-xs">{validationError}</p>
                </div>
              ) : null}

              <div className={styles.gridTwo}>
                <Input
                  label={t('workflowLab.stage1.language')}
                  value={draft.language}
                  onChange={(e) => {
                    setDraft({ ...draft, language: e.target.value })
                  }}
                />
                <div className="u-row" style={{ alignSelf: 'end', paddingBottom: '6px' }}>
                  <Checkbox
                    label={t('workflowLab.stage1.hasSpeech')}
                    checked={draft.has_speech}
                    onChange={(e) => {
                      setDraft({ ...draft, has_speech: e.target.checked })
                    }}
                  />
                </div>
              </div>

              <Input
                label={t('workflowLab.stage1.hookLine')}
                value={draft.hook_opening_line}
                onChange={(e) => {
                  setDraft({ ...draft, hook_opening_line: e.target.value })
                }}
              />
              <Textarea
                label={t('workflowLab.stage1.bgmNotes')}
                rows={2}
                value={draft.bgm_and_sfx_notes}
                onChange={(e) => {
                  setDraft({ ...draft, bgm_and_sfx_notes: e.target.value })
                }}
              />

              <div className="u-stack-sm">
                <div className="u-row-between">
                  <strong className="u-xs">{t('workflowLab.stage1.segments')}</strong>
                  <Button
                    size="sm"
                    variant="secondary"
                    onClick={() => {
                      setDraft({
                        ...draft,
                        segments: [
                          ...draft.segments,
                          {
                            startText: '00:00',
                            endText: '00:03',
                            speaker: '',
                            text: '',
                            on_screen_caption: '',
                            audio_cue: '',
                          },
                        ],
                      })
                    }}
                  >
                    {t('workflowLab.stage1.addSegment')}
                  </Button>
                </div>

                {draft.segments.map((seg, idx) => (
                  <div key={idx} className={styles.segmentEditCard}>
                    <div className={styles.segmentEditHeader}>
                      <Input
                        label={t('workflowLab.stage1.startTime')}
                        value={seg.startText}
                        onChange={(e) => {
                          const next = [...draft.segments]
                          next[idx] = { ...seg, startText: e.target.value }
                          setDraft({ ...draft, segments: next })
                        }}
                      />
                      <Input
                        label={t('workflowLab.stage1.endTime')}
                        value={seg.endText}
                        onChange={(e) => {
                          const next = [...draft.segments]
                          next[idx] = { ...seg, endText: e.target.value }
                          setDraft({ ...draft, segments: next })
                        }}
                      />
                      <Input
                        label={t('workflowLab.stage1.speaker')}
                        value={seg.speaker}
                        onChange={(e) => {
                          const next = [...draft.segments]
                          next[idx] = { ...seg, speaker: e.target.value }
                          setDraft({ ...draft, segments: next })
                        }}
                      />
                      <Button
                        size="sm"
                        variant="ghost"
                        onClick={() => {
                          setDraft({
                            ...draft,
                            segments: draft.segments.filter((_, i) => i !== idx),
                          })
                        }}
                      >
                        {t('common:action.delete')}
                      </Button>
                    </div>
                    <Textarea
                      label={t('workflowLab.stage1.spokenText')}
                      rows={2}
                      value={seg.text}
                      onChange={(e) => {
                        const next = [...draft.segments]
                        next[idx] = { ...seg, text: e.target.value }
                        setDraft({ ...draft, segments: next })
                      }}
                    />
                    <div className={styles.gridTwo}>
                      <Input
                        label={t('workflowLab.stage1.onScreenCaption')}
                        value={seg.on_screen_caption}
                        onChange={(e) => {
                          const next = [...draft.segments]
                          next[idx] = { ...seg, on_screen_caption: e.target.value }
                          setDraft({ ...draft, segments: next })
                        }}
                      />
                      <Input
                        label={t('workflowLab.stage1.audioCue')}
                        value={seg.audio_cue}
                        onChange={(e) => {
                          const next = [...draft.segments]
                          next[idx] = { ...seg, audio_cue: e.target.value }
                          setDraft({ ...draft, segments: next })
                        }}
                      />
                    </div>
                  </div>
                ))}
              </div>
            </div>
          ) : item.transcript ? (
            <div className="u-stack">
              <div className={styles.metaGrid}>
                <div className={styles.metaCard}>
                  <span className="u-xs u-muted">{t('workflowLab.stage1.language')}</span>
                  <strong>
                    {item.transcript.language} ·{' '}
                    {item.transcript.has_speech
                      ? t('workflowLab.stage1.speechDetected')
                      : t('workflowLab.stage1.musicOnly')}
                  </strong>
                </div>
                {item.transcript.hook_opening_line ? (
                  <div className={styles.metaCard}>
                    <span className="u-xs u-muted">{t('workflowLab.stage1.hookLine')}</span>
                    <strong>{item.transcript.hook_opening_line}</strong>
                  </div>
                ) : null}
                {item.transcript.bgm_and_sfx_notes ? (
                  <div className={styles.metaCard}>
                    <span className="u-xs u-muted">{t('workflowLab.stage1.bgmNotes')}</span>
                    <span className="u-xs">{item.transcript.bgm_and_sfx_notes}</span>
                  </div>
                ) : null}
              </div>

              {item.transcript.segments.length === 0 ? (
                <p className="u-xs u-muted">{t('workflowLab.stage1.noSegments')}</p>
              ) : (
                <div className={styles.segmentList}>
                  {item.transcript.segments.map((seg, idx) => {
                    const active =
                      currentTimeMs >= seg.start_ms &&
                      currentTimeMs <= Math.max(seg.end_ms, seg.start_ms + 300)
                    return (
                      <div
                        key={`${seg.start_ms}-${seg.end_ms}-${idx}`}
                        className={cn(styles.segmentRow, active && styles.segmentRowActive)}
                      >
                        <button
                          type="button"
                          className={styles.timeButton}
                          onClick={() => {
                            onSeekMs(seg.start_ms)
                          }}
                          title={t('workflowLab.stage1.seekHint')}
                        >
                          [{formatMs(seg.start_ms)}]
                        </button>
                        <div className="u-stack-sm" style={{ minWidth: 0, flex: 1 }}>
                          <div className="u-row u-row-wrap">
                            {seg.speaker ? (
                              <span className={styles.pill}>{seg.speaker}</span>
                            ) : null}
                            <span className="u-xs u-mono u-muted">
                              {formatMs(seg.start_ms)} – {formatMs(seg.end_ms)}
                            </span>
                          </div>
                          {seg.text ? <p className={styles.segmentText}>{seg.text}</p> : null}
                          {seg.on_screen_caption ? (
                            <p className="u-xs u-muted">
                              {t('workflowLab.stage1.captionPrefix')}: {seg.on_screen_caption}
                            </p>
                          ) : null}
                          {seg.audio_cue ? (
                            <p className="u-xs u-muted">
                              {t('workflowLab.stage1.audioCuePrefix')}: {seg.audio_cue}
                            </p>
                          ) : null}
                        </div>
                      </div>
                    )
                  })}
                </div>
              )}
            </div>
          ) : (
            <p className="u-xs u-muted">{t('workflowLab.stage1.empty')}</p>
          )}
        </div>
      </div>
    </Card>
  )
}
