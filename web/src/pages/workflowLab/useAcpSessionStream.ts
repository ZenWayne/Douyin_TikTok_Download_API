import { useEffect, useRef, useState } from 'react'

import { openAcpSessionEvents } from '@/lib/workflowLabSse'
import type {
  AcpPermissionOption,
  AcpSessionEvent,
  PendingPermissionRequest,
} from '@/lib/workflowLabTypes'

export type StreamConnectionState = 'idle' | 'connecting' | 'connected' | 'closed' | 'error'

export interface StreamLogEntry {
  id: string
  seq: number
  kind: 'thought' | 'message' | 'tool' | 'permission' | 'lifecycle'
  title: string
  body: string
  status?: string
  timestamp: string
}

const MAX_LOG_ENTRIES = 200
const RECONNECT_BASE_DELAY_MS = 1_500
const RECONNECT_MAX_DELAY_MS = 12_000

function extractChunkText(payload: Record<string, unknown>): string {
  const content = payload.content
  if (typeof content === 'object' && content !== null) {
    const text = (content as { text?: unknown }).text
    if (typeof text === 'string') return text
  }
  if (typeof payload.text === 'string') return payload.text
  return ''
}

function summarizeToolCall(payload: Record<string, unknown>): {
  title: string
  body: string
  status?: string
} {
  const title =
    (typeof payload.title === 'string' && payload.title) ||
    (typeof payload.name === 'string' && payload.name) ||
    (typeof payload.toolCallId === 'string' && payload.toolCallId) ||
    'tool_call'
  const status = typeof payload.status === 'string' ? payload.status : undefined
  const rawInput = payload.rawInput ?? payload.input
  const rawOutput = payload.rawOutput ?? payload.output ?? payload.content
  let body = ''
  if (rawInput !== undefined) {
    try {
      body = JSON.stringify(rawInput)
    } catch {
      body = String(rawInput)
    }
  } else if (rawOutput !== undefined) {
    try {
      body = typeof rawOutput === 'string' ? rawOutput : JSON.stringify(rawOutput)
    } catch {
      body = String(rawOutput)
    }
  }
  if (body.length > 360) body = `${body.slice(0, 360)}...`
  return { title, body, status }
}

function appendEventToLog(entries: StreamLogEntry[], event: AcpSessionEvent): StreamLogEntry[] {
  const { event_type: type, payload, seq, timestamp } = event
  let next: StreamLogEntry[]

  if (type === 'agent_message_chunk' || type === 'agent_thought_chunk') {
    const kind = type === 'agent_thought_chunk' ? 'thought' : 'message'
    const text = extractChunkText(payload)
    if (!text) return entries
    const last = entries[entries.length - 1]
    if (last && last.kind === kind) {
      next = [
        ...entries.slice(0, -1),
        { ...last, seq, body: last.body + text, timestamp },
      ]
    } else {
      next = [
        ...entries,
        {
          id: `${type}-${seq}`,
          seq,
          kind,
          title: kind === 'thought' ? 'thought' : 'assistant',
          body: text,
          timestamp,
        },
      ]
    }
  } else if (type === 'tool_call' || type === 'tool_call_update') {
    const summary = summarizeToolCall(payload)
    next = [
      ...entries,
      {
        id: `${type}-${seq}`,
        seq,
        kind: 'tool',
        title: summary.title,
        body: summary.body,
        status: summary.status,
        timestamp,
      },
    ]
  } else if (type === 'permission_requested' || type === 'permission_resolved') {
    const decision = typeof payload.decision === 'string' ? payload.decision : undefined
    const auto = payload.auto === true ? 'auto' : undefined
    next = [
      ...entries,
      {
        id: `${type}-${seq}`,
        seq,
        kind: 'permission',
        title: type,
        body: [decision, auto].filter(Boolean).join(' · '),
        status: decision,
        timestamp,
      },
    ]
  } else if (type === 'process_exited') {
    const code =
      typeof payload.returncode === 'number' ? `exit ${String(payload.returncode)}` : 'exited'
    const stderrTail = typeof payload.stderr_tail === 'string' ? payload.stderr_tail.trim() : ''
    const detail = stderrTail ? `${code}\n${stderrTail.slice(-400)}` : code
    next = [
      ...entries,
      {
        id: `${type}-${seq}`,
        seq,
        kind: 'lifecycle',
        title: type,
        body: detail,
        timestamp,
      },
    ]
  } else {
    const detail =
      typeof payload.stop_reason === 'string'
        ? payload.stop_reason
        : typeof payload.delivery_mode === 'string'
          ? payload.delivery_mode
          : ''
    next = [
      ...entries,
      {
        id: `${type}-${seq}`,
        seq,
        kind: 'lifecycle',
        title: type,
        body: detail,
        timestamp,
      },
    ]
  }

  return next.length > MAX_LOG_ENTRIES ? next.slice(next.length - MAX_LOG_ENTRIES) : next
}

export interface UseAcpSessionStreamOptions {
  sessionId: string | null
  active: boolean
  onTerminalEvent?: () => void
}

export interface UseAcpSessionStreamResult {
  connectionState: StreamConnectionState
  entries: StreamLogEntry[]
  pendingPermissions: PendingPermissionRequest[]
  dismissPermission: (requestId: string) => void
  clearEntries: () => void
}

interface StreamStoreState {
  sessionId: string | null
  connectionState: StreamConnectionState
  entries: StreamLogEntry[]
  pendingPermissions: PendingPermissionRequest[]
}

const EMPTY_STORE: StreamStoreState = {
  sessionId: null,
  connectionState: 'idle',
  entries: [],
  pendingPermissions: [],
}

export function useAcpSessionStream({
  sessionId,
  active,
  onTerminalEvent,
}: UseAcpSessionStreamOptions): UseAcpSessionStreamResult {
  const [store, setStore] = useState<StreamStoreState>(EMPTY_STORE)
  const lastSeqRef = useRef<number>(0)
  const activeRef = useRef<boolean>(active)
  const onTerminalRef = useRef(onTerminalEvent)

  useEffect(() => {
    activeRef.current = active
  }, [active])

  useEffect(() => {
    onTerminalRef.current = onTerminalEvent
  }, [onTerminalEvent])

  useEffect(() => {
    if (!sessionId || !active) return

    let disposed = false
    let closeCurrent: (() => void) | null = null
    let reconnectTimer: number | null = null
    let consecutiveErrors = 0
    lastSeqRef.current = 0

    const connect = (): void => {
      if (disposed) return
      setStore((prev) =>
        prev.sessionId === sessionId
          ? { ...prev, connectionState: 'connecting' }
          : {
              sessionId,
              connectionState: 'connecting',
              entries: [],
              pendingPermissions: [],
            },
      )

      closeCurrent = openAcpSessionEvents(
        sessionId,
        {
          onOpen: () => {
            if (disposed) return
            consecutiveErrors = 0
            setStore((prev) => ({ ...prev, sessionId, connectionState: 'connected' }))
          },
          onEvent: (event) => {
            if (disposed) return
            if (event.seq <= lastSeqRef.current) return
            lastSeqRef.current = event.seq

            setStore((prev) => {
              const base =
                prev.sessionId === sessionId
                  ? prev
                  : { ...EMPTY_STORE, sessionId, connectionState: 'connected' as const }

              let pending = base.pendingPermissions
              if (event.event_type === 'permission_requested') {
                const requestId = String(event.payload.request_id ?? '')
                if (requestId && !pending.some((item) => item.request_id === requestId)) {
                  const rawOptions = Array.isArray(event.payload.options)
                    ? (event.payload.options as AcpPermissionOption[])
                    : []
                  const toolCall =
                    typeof event.payload.tool_call === 'object' &&
                    event.payload.tool_call !== null
                      ? (event.payload.tool_call as Record<string, unknown>)
                      : null
                  const timeoutSec =
                    typeof event.payload.timeout_seconds === 'number'
                      ? event.payload.timeout_seconds
                      : 60
                  pending = [
                    ...pending,
                    {
                      request_id: requestId,
                      session_id: sessionId,
                      tool_call: toolCall,
                      options: rawOptions,
                      timeout_seconds: timeoutSec,
                      received_at: event.timestamp,
                    },
                  ]
                }
              } else if (event.event_type === 'permission_resolved') {
                const requestId = String(event.payload.request_id ?? '')
                if (requestId) {
                  pending = pending.filter((item) => item.request_id !== requestId)
                }
              } else if (
                event.event_type === 'session_cancelled' ||
                event.event_type === 'process_exited'
              ) {
                pending = []
              }

              return {
                ...base,
                entries: appendEventToLog(base.entries, event),
                pendingPermissions: pending,
              }
            })

            if (
              event.event_type === 'turn_completed' ||
              event.event_type === 'session_cancelled' ||
              event.event_type === 'process_exited'
            ) {
              onTerminalRef.current?.()
            }
          },
          onEnd: () => {
            if (disposed) return
            setStore((prev) => ({
              ...prev,
              connectionState: 'closed',
              pendingPermissions: [],
            }))
            onTerminalRef.current?.()
          },
          onTimeout: () => {
            if (disposed) return
            if (activeRef.current) {
              reconnectTimer = window.setTimeout(connect, 250)
            } else {
              setStore((prev) => ({ ...prev, connectionState: 'closed' }))
            }
          },
          onError: () => {
            if (disposed) return
            if (activeRef.current) {
              consecutiveErrors += 1
              const delay = Math.min(
                RECONNECT_BASE_DELAY_MS * 2 ** (consecutiveErrors - 1),
                RECONNECT_MAX_DELAY_MS,
              )
              setStore((prev) => ({ ...prev, connectionState: 'error' }))
              onTerminalRef.current?.()
              reconnectTimer = window.setTimeout(connect, delay)
            } else {
              setStore((prev) => ({ ...prev, connectionState: 'closed' }))
            }
          },
        },
        { afterSeq: lastSeqRef.current },
      )
    }

    connect()

    return () => {
      disposed = true
      if (reconnectTimer !== null) window.clearTimeout(reconnectTimer)
      closeCurrent?.()
    }
  }, [sessionId, active])

  const matchesSession = sessionId !== null && store.sessionId === sessionId

  return {
    connectionState: matchesSession ? (active ? store.connectionState : 'closed') : 'idle',
    entries: matchesSession ? store.entries : [],
    pendingPermissions: matchesSession && active ? store.pendingPermissions : [],
    dismissPermission: (requestId: string) => {
      setStore((prev) => ({
        ...prev,
        pendingPermissions: prev.pendingPermissions.filter((p) => p.request_id !== requestId),
      }))
    },
    clearEntries: () => {
      setStore((prev) => ({ ...prev, entries: [] }))
    },
  }
}
