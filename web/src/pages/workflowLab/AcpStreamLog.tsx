import { useEffect, useRef } from 'react'
import { useTranslation } from 'react-i18next'

import { Button, Disclosure } from '@/components'
import { cn } from '@/lib/cn'

import styles from '../WorkflowLab.module.css'
import type { StreamConnectionState, StreamLogEntry } from './useAcpSessionStream'

export interface AcpStreamLogProps {
  sessionId: string | null
  connectionState: StreamConnectionState
  entries: StreamLogEntry[]
  active: boolean
  onClear?: () => void
}

export function AcpStreamLog({
  sessionId,
  connectionState,
  entries,
  active,
  onClear,
}: AcpStreamLogProps) {
  const { t } = useTranslation('console')
  const listRef = useRef<HTMLDivElement | null>(null)
  const lastBodyLength = entries[entries.length - 1]?.body.length ?? 0

  useEffect(() => {
    const el = listRef.current
    if (!el) return
    el.scrollTop = el.scrollHeight
  }, [entries.length, lastBodyLength])

  if (!sessionId && entries.length === 0) return null

  return (
    <Disclosure
      title={t('workflowLab.stream.title')}
      meta={
        <span className="u-row u-row-wrap">
          <span className={cn(styles.pill, active && styles.pillAccent)}>
            {t(`workflowLab.stream.state.${connectionState}`)}
          </span>
          <span className="u-xs u-muted">
            {t('workflowLab.stream.count', { count: entries.length })}
          </span>
        </span>
      }
      defaultOpen={active}
    >
      <div className="u-stack-sm">
        <div className="u-row-between">
          {sessionId ? (
            <span className="u-xs u-mono u-muted">
              {t('workflowLab.stream.sessionId', { id: sessionId })}
            </span>
          ) : (
            <span />
          )}
          {entries.length > 0 && onClear ? (
            <Button size="sm" variant="ghost" onClick={onClear}>
              {t('workflowLab.stream.clear')}
            </Button>
          ) : null}
        </div>

        <div ref={listRef} className={styles.streamLog}>
          {entries.length === 0 ? (
            <p className="u-xs u-muted">{t('workflowLab.stream.waiting')}</p>
          ) : (
            entries.map((entry) => (
              <div
                key={entry.id}
                className={cn(styles.streamEntry, styles[`stream_${entry.kind}`])}
              >
                <div className={styles.streamMeta}>
                  <span className={styles.streamKind}>
                    {t(`workflowLab.stream.kind.${entry.kind}`)}
                  </span>
                  <span className="u-mono">{entry.title}</span>
                  {entry.status ? <span className={styles.pill}>{entry.status}</span> : null}
                </div>
                {entry.body ? <pre className={styles.streamBody}>{entry.body}</pre> : null}
              </div>
            ))
          )}
        </div>
      </div>
    </Disclosure>
  )
}
