/**
 * Resumable Server-Sent Events client for local ACP sessions.
 *
 * Every frame emitted by `GET /api/v1/workflow-lab/acp/sessions/{id}/events`
 * carries a named `event:` header (`agent_message_chunk`, `tool_call`,
 * `permission_requested`, etc.), so this subscribes explicitly to every known
 * event name rather than relying on `onmessage`.
 */

import { paths } from './endpoints'
import type { AcpSessionEvent } from './workflowLabTypes'

const BASE_URL = (import.meta.env.VITE_API_BASE_URL ?? '').replace(/\/$/, '')

export const ACP_SSE_EVENT_TYPES = [
  'agent_message_chunk',
  'agent_thought_chunk',
  'tool_call',
  'tool_call_update',
  'plan',
  'session_update',
  'permission_requested',
  'permission_resolved',
  'turn_completed',
  'session_cancelled',
] as const

export interface AcpEventStreamHandlers {
  onOpen?: () => void
  onEvent: (event: AcpSessionEvent) => void
  onEnd?: () => void
  onTimeout?: () => void
  onError?: () => void
}

export interface AcpEventStreamOptions {
  afterSeq?: number
}

function parseEvent(raw: string): AcpSessionEvent | null {
  try {
    const parsed: unknown = JSON.parse(raw)
    if (
      typeof parsed === 'object' &&
      parsed !== null &&
      typeof (parsed as { seq?: unknown }).seq === 'number' &&
      typeof (parsed as { event_type?: unknown }).event_type === 'string'
    ) {
      return parsed as AcpSessionEvent
    }
    return null
  } catch {
    return null
  }
}

export function openAcpSessionEvents(
  sessionId: string,
  handlers: AcpEventStreamHandlers,
  options: AcpEventStreamOptions = {},
): () => void {
  const query =
    options.afterSeq && options.afterSeq > 0 ? `?after_seq=${String(options.afterSeq)}` : ''
  const url = `${BASE_URL}${paths.workflowLab.acpSessionEvents(sessionId)}${query}`

  let source: EventSource
  try {
    source = new EventSource(url, { withCredentials: true })
  } catch {
    handlers.onError?.()
    return () => {}
  }

  let closed = false
  const close = (): void => {
    if (closed) return
    closed = true
    source.close()
  }

  source.onopen = () => {
    handlers.onOpen?.()
  }

  for (const name of ACP_SSE_EVENT_TYPES) {
    source.addEventListener(name, (event: MessageEvent<string>) => {
      const parsed = parseEvent(event.data)
      if (parsed) handlers.onEvent(parsed)
    })
  }

  source.addEventListener('end', () => {
    close()
    handlers.onEnd?.()
  })

  source.addEventListener('timeout', () => {
    close()
    handlers.onTimeout?.()
  })

  source.onerror = () => {
    if (closed || source.readyState === EventSource.CLOSED) return
    close()
    handlers.onError?.()
  }

  return close
}
