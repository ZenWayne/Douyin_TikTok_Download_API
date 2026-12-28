import { useQueryClient } from '@tanstack/react-query'
import { useCallback, useMemo, useRef, useState, type FormEvent } from 'react'
import { useTranslation } from 'react-i18next'
import { useLocation, useRoute } from 'wouter'

import {
  Button,
  Card,
  ConfirmDialog,
  DataTable,
  EmptyState,
  ErrorState,
  Input,
  PageHeader,
  Select,
  Skeleton,
  StatusBadge,
  type Column,
  useToast,
} from '@/components'
import {
  useApiMutation,
  useApiQuery,
  useFormatters,
  useInvalidate,
  useLocalStorageState,
} from '@/hooks'
import { apiDelete, apiPost } from '@/lib/api'
import { workflowLabItemHref } from '@/lib/contentLinks'
import { paths } from '@/lib/endpoints'
import { POLL } from '@/lib/query'
import { type WorkflowLabStageState } from '@/lib/status'
import { DIGITS } from '@/lib/targets'
import { PLATFORMS, type Platform } from '@/lib/types'
import {
  WORKFLOW_LAB_PLATFORMS,
  WORKFLOW_LAB_STAGE_STATES,
  isItemActive,
  isStageActive,
  type AcpAgentStatus,
  type WorkflowLabItem,
  type WorkflowLabItemList,
  type WorkflowLabPlatform,
} from '@/lib/workflowLabTypes'

import styles from './WorkflowLab.module.css'
import { AcpAgentModal } from './workflowLab/AcpAgentModal'
import { AcpControlBar } from './workflowLab/AcpControlBar'
import { AcpPermissionModal } from './workflowLab/AcpPermissionModal'
import { StageBreakdownPanel } from './workflowLab/StageBreakdownPanel'
import { StageSkillStudioPanel } from './workflowLab/StageSkillStudioPanel'
import { StageTranscriptPanel } from './workflowLab/StageTranscriptPanel'
import { useAcpSessionStream } from './workflowLab/useAcpSessionStream'

const ITEMS_KEY = ['workflowLab', 'items'] as const
const AGENTS_KEY = ['workflowLab', 'agents'] as const

export default function WorkflowLab() {
  const { t } = useTranslation(['console', 'common'])
  const toast = useToast()
  const formatters = useFormatters()
  const invalidate = useInvalidate()
  const queryClient = useQueryClient()
  const [, navigate] = useLocation()
  const [matchedDetail, params] = useRoute('/workflow-lab/:id')
  const itemId = matchedDetail ? params.id : null

  const [sourceInput, setSourceInput] = useState('')
  const [barePlatform, setBarePlatform] = useState<Platform>('douyin')
  const [platformFilter, setPlatformFilter] = useState<WorkflowLabPlatform | ''>('')
  const [statusFilter, setStatusFilter] = useState<WorkflowLabStageState | ''>('')
  const [storedAgentId, setStoredAgentId] = useLocalStorageState<string>('workflowLab.agentId', '')
  const [agentsModalOpen, setAgentsModalOpen] = useState(false)
  const [deletingItem, setDeletingItem] = useState<WorkflowLabItem | null>(null)
  const [playback, setPlayback] = useState<{ itemId: string | null; ms: number }>({
    itemId: null,
    ms: 0,
  })
  const currentTimeMs = playback.itemId === itemId ? playback.ms : 0

  const videoRef = useRef<HTMLVideoElement | null>(null)

  const agentsQuery = useApiQuery<AcpAgentStatus[]>({
    key: AGENTS_KEY,
    path: paths.workflowLab.acpAgents,
  })

  const agents = useMemo(() => agentsQuery.data ?? [], [agentsQuery.data])

  const selectedAgentId = useMemo(() => {
    if (storedAgentId && agents.some((a) => a.id === storedAgentId)) return storedAgentId
    const firstAvailable = agents.find((a) => a.available)
    return firstAvailable?.id ?? agents[0]?.id ?? ''
  }, [agents, storedAgentId])

  const listQuery = useApiQuery<WorkflowLabItemList>({
    key: [...ITEMS_KEY, platformFilter, statusFilter],
    path: paths.workflowLab.items,
    params: {
      limit: 50,
      offset: 0,
      platform: platformFilter || undefined,
      transcript_status: statusFilter || undefined,
    },
    enabled: !itemId,
    refetchInterval: (query) => {
      const rows = query.state.data?.items ?? []
      return rows.some((row) => !row.media_ready || isItemActive(row)) ? POLL.live : false
    },
  })

  const itemQuery = useApiQuery<WorkflowLabItem>({
    key: [...ITEMS_KEY, 'detail', itemId],
    path: itemId ? paths.workflowLab.item(itemId) : paths.workflowLab.items,
    enabled: Boolean(itemId),
    refetchInterval: (query) => {
      const current = query.state.data
      if (!current) return false
      return !current.media_ready || isItemActive(current) ? POLL.live : false
    },
  })

  const item = itemQuery.data ?? null
  const active = isItemActive(item)

  const activeStageLabel = useMemo(() => {
    if (!item) return null
    if (isStageActive(item.transcript_status)) return t('workflowLab.stage1.title')
    if (isStageActive(item.breakdown_status)) return t('workflowLab.stage2.title')
    if (isStageActive(item.skill_status)) return t('workflowLab.stage3.title')
    return null
  }, [item, t])

  const handleRefreshItem = useCallback(() => {
    if (!itemId) return
    void invalidate([...ITEMS_KEY, 'detail', itemId])
    void invalidate(ITEMS_KEY)
  }, [invalidate, itemId])

  const handleItemUpdated = useCallback(
    (updated: WorkflowLabItem) => {
      queryClient.setQueryData([...ITEMS_KEY, 'detail', updated.id], updated)
      void invalidate(ITEMS_KEY)
    },
    [invalidate, queryClient],
  )

  const stream = useAcpSessionStream({
    sessionId: item?.active_acp_session_id ?? null,
    active,
    onTerminalEvent: handleRefreshItem,
  })

  const createItem = useApiMutation<WorkflowLabItem, Record<string, unknown>>(
    (body) => apiPost<WorkflowLabItem>(paths.workflowLab.items, body),
    {
      onSuccess: (created) => {
        toast.success(t('workflowLab.create.created'))
        setSourceInput('')
        void invalidate(ITEMS_KEY)
        navigate(workflowLabItemHref(created.id))
      },
      onError: (err) => {
        toast.error(err.message)
      },
    },
  )

  const deleteItem = useApiMutation<{ id: string; deleted: boolean }, string>(
    (id) => apiDelete<{ id: string; deleted: boolean }>(paths.workflowLab.item(id)),
    {
      onSuccess: (_, deletedId) => {
        toast.success(t('workflowLab.delete.deleted'))
        setDeletingItem(null)
        void invalidate(ITEMS_KEY)
        if (itemId === deletedId) navigate('/workflow-lab')
      },
      onError: (err) => {
        toast.error(err.message)
      },
    },
  )

  const handleQuickCreate = (event: FormEvent): void => {
    event.preventDefault()
    const trimmed = sourceInput.trim()
    if (!trimmed) return
    if (DIGITS.test(trimmed)) {
      createItem.mutate({ platform: barePlatform, content_id: trimmed })
    } else {
      createItem.mutate({ source_url: trimmed })
    }
  }

  const handleTimeUpdateMs = useCallback(
    (ms: number) => {
      setPlayback({ itemId, ms })
    },
    [itemId],
  )

  const handleSeekMs = useCallback(
    (ms: number) => {
      const video = videoRef.current
      const targetSec = Math.max(0, ms / 1000)
      setPlayback({ itemId, ms: Math.max(0, Math.round(ms)) })
      if (!video) return
      video.currentTime = targetSec
      void video.play().catch(() => {
        // Autoplay policies may block programmatic play; seeking still succeeds.
      })
      video.scrollIntoView({ behavior: 'smooth', block: 'nearest' })
    },
    [itemId],
  )

  const isBareDigits = DIGITS.test(sourceInput.trim())

  const columns: Column<WorkflowLabItem>[] = useMemo(
    () => [
      {
        id: 'title',
        header: t('workflowLab.list.colTitle'),
        cell: (row) => (
          <div className="u-stack-sm">
            <strong>{row.title || row.content_id}</strong>
            <span className="u-xs u-mono u-muted">
              {row.platform} · {row.content_id}
              {row.author ? ` · ${row.author}` : ''}
            </span>
          </div>
        ),
      },
      {
        id: 'media',
        header: t('workflowLab.list.colMedia'),
        cell: (row) => (
          <span className={row.media_ready ? styles.pillSuccess : styles.pillWarning}>
            {row.media_ready
              ? t('workflowLab.list.mediaReady')
              : t('workflowLab.list.mediaPending')}
          </span>
        ),
      },
      {
        id: 'stage1',
        header: t('workflowLab.list.colStage1'),
        cell: (row) => <StatusBadge kind="workflowLabStage" value={row.transcript_status} />,
      },
      {
        id: 'stage2',
        header: t('workflowLab.list.colStage2'),
        cell: (row) => <StatusBadge kind="workflowLabStage" value={row.breakdown_status} />,
      },
      {
        id: 'stage3',
        header: t('workflowLab.list.colStage3'),
        cell: (row) => <StatusBadge kind="workflowLabStage" value={row.skill_status} />,
      },
      {
        id: 'updated',
        header: t('workflowLab.list.colUpdated'),
        cell: (row) => (
          <span className="u-xs u-muted">
            {row.updated_at ? formatters.relative(row.updated_at) : '—'}
          </span>
        ),
      },
      {
        id: 'actions',
        header: '',
        align: 'right',
        cell: (row) => (
          <div
            className="u-row"
            onClick={(e) => {
              e.stopPropagation()
            }}
          >
            <Button
              size="sm"
              variant="secondary"
              onClick={() => {
                navigate(workflowLabItemHref(row.id))
              }}
            >
              {t('workflowLab.list.open')}
            </Button>
            <Button
              size="sm"
              variant="ghost"
              onClick={() => {
                setDeletingItem(row)
              }}
            >
              {t('common:action.delete')}
            </Button>
          </div>
        ),
      },
    ],
    [formatters, navigate, t],
  )

  return (
    <div className="u-page">
      <PageHeader
        title={t('page.workflowLab.title')}
        description={t('page.workflowLab.description')}
        actions={
          itemId ? (
            <div className="u-row">
              <Button
                size="sm"
                variant="secondary"
                onClick={() => {
                  navigate('/workflow-lab')
                }}
              >
                {t('workflowLab.nav.backToList')}
              </Button>
              {item ? (
                <Button
                  size="sm"
                  variant="danger"
                  onClick={() => {
                    setDeletingItem(item)
                  }}
                >
                  {t('common:action.delete')}
                </Button>
              ) : null}
            </div>
          ) : null
        }
      />

      <AcpControlBar
        agents={agents}
        selectedAgentId={selectedAgentId}
        onSelectAgent={setStoredAgentId}
        onOpenManageAgents={() => {
          setAgentsModalOpen(true)
        }}
        activeSessionId={active ? (item?.active_acp_session_id ?? null) : null}
        activeStageLabel={activeStageLabel}
        connectionState={stream.connectionState}
        pendingPermissionCount={stream.pendingPermissions.length}
        onSessionCancelled={handleRefreshItem}
      />

      <Card>
        <form className={styles.quickCreateForm} onSubmit={handleQuickCreate}>
          <Input
            label={t('workflowLab.create.inputLabel')}
            placeholder={t('workflowLab.create.inputPlaceholder')}
            value={sourceInput}
            onChange={(e) => {
              setSourceInput(e.target.value)
            }}
          />
          <Select
            label={t('workflowLab.create.platformLabel')}
            value={barePlatform}
            disabled={!isBareDigits}
            onChange={(e) => {
              setBarePlatform(e.target.value as Platform)
            }}
            options={PLATFORMS.map((p) => ({ value: p, label: p }))}
          />
          <Button
            type="submit"
            variant="primary"
            disabled={!sourceInput.trim()}
            loading={createItem.isPending}
          >
            {t('workflowLab.create.submit')}
          </Button>
        </form>
      </Card>

      {itemId ? (
        itemQuery.isLoading ? (
          <div className="u-stack">
            <Skeleton height={48} />
            <Skeleton height={320} />
          </div>
        ) : itemQuery.isError ? (
          <ErrorState
            error={itemQuery.error}
            onRetry={() => {
              void itemQuery.refetch()
            }}
          />
        ) : item ? (
          <div key={item.id} className="u-stack">
            <Card>
              <div className={styles.itemMetaHeader}>
                <div className="u-stack-sm">
                  <strong>{item.title || item.content_id}</strong>
                  <span className="u-xs u-mono u-muted">
                    {item.platform} · {item.content_id}
                    {item.author ? ` · ${item.author}` : ''}
                    {item.source_url ? ` · ${item.source_url}` : ''}
                  </span>
                </div>
                <div className="u-row u-row-wrap">
                  <StatusBadge kind="workflowLabStage" value={item.transcript_status} />
                  <StatusBadge kind="workflowLabStage" value={item.breakdown_status} />
                  <StatusBadge kind="workflowLabStage" value={item.skill_status} />
                </div>
              </div>
            </Card>

            <StageTranscriptPanel
              item={item}
              selectedAgentId={selectedAgentId}
              videoRef={videoRef}
              currentTimeMs={currentTimeMs}
              onTimeUpdateMs={handleTimeUpdateMs}
              onSeekMs={handleSeekMs}
              onItemUpdated={handleItemUpdated}
              streamSessionId={item.active_acp_session_id}
              streamState={stream.connectionState}
              streamEntries={stream.entries}
              onClearStream={stream.clearEntries}
            />

            <StageBreakdownPanel
              item={item}
              selectedAgentId={selectedAgentId}
              onSeekMs={handleSeekMs}
              onItemUpdated={handleItemUpdated}
              streamSessionId={item.active_acp_session_id}
              streamState={stream.connectionState}
              streamEntries={stream.entries}
              onClearStream={stream.clearEntries}
            />

            <StageSkillStudioPanel
              item={item}
              selectedAgentId={selectedAgentId}
              onSeekMs={handleSeekMs}
              onItemUpdated={handleItemUpdated}
              streamSessionId={item.active_acp_session_id}
              streamState={stream.connectionState}
              streamEntries={stream.entries}
              onClearStream={stream.clearEntries}
            />
          </div>
        ) : null
      ) : (
        <Card className="u-stack">
          <div className="u-row-between u-row-wrap">
            <h2 className={styles.stageTitle}>{t('workflowLab.list.title')}</h2>
            <div className="u-row u-row-wrap">
              <Select
                aria-label={t('workflowLab.list.filterPlatform')}
                value={platformFilter}
                onChange={(e) => {
                  setPlatformFilter(e.target.value as WorkflowLabPlatform | '')
                }}
                options={[
                  { value: '', label: t('workflowLab.list.allPlatforms') },
                  ...WORKFLOW_LAB_PLATFORMS.map((p) => ({ value: p, label: p })),
                ]}
              />
              <Select
                aria-label={t('workflowLab.list.filterStatus')}
                value={statusFilter}
                onChange={(e) => {
                  setStatusFilter(e.target.value as WorkflowLabStageState | '')
                }}
                options={[
                  { value: '', label: t('workflowLab.list.allStatuses') },
                  ...WORKFLOW_LAB_STAGE_STATES.map((s) => ({
                    value: s,
                    label: t(`common:state.workflowLabStage.${s}`),
                  })),
                ]}
              />
            </div>
          </div>

          {listQuery.isError ? (
            <ErrorState
              error={listQuery.error}
              onRetry={() => {
                void listQuery.refetch()
              }}
            />
          ) : (listQuery.data?.items.length ?? 0) === 0 && !listQuery.isLoading ? (
            <EmptyState
              title={t('workflowLab.list.emptyTitle')}
              description={t('workflowLab.list.emptyDescription')}
            />
          ) : (
            <DataTable
              rows={listQuery.data?.items ?? []}
              columns={columns}
              getRowId={(row) => row.id}
              loading={listQuery.isLoading}
              onRowClick={(row) => {
                navigate(workflowLabItemHref(row.id))
              }}
            />
          )}
        </Card>
      )}

      <AcpAgentModal
        open={agentsModalOpen}
        onClose={() => {
          setAgentsModalOpen(false)
        }}
        agents={agents}
        onChanged={() => {
          void invalidate(AGENTS_KEY)
        }}
      />

      <AcpPermissionModal
        request={stream.pendingPermissions[0] ?? null}
        onResolved={stream.dismissPermission}
      />

      <ConfirmDialog
        open={deletingItem !== null}
        onCancel={() => {
          setDeletingItem(null)
        }}
        onConfirm={() => {
          if (deletingItem) deleteItem.mutate(deletingItem.id)
        }}
        title={t('workflowLab.delete.confirmTitle')}
        description={
          deletingItem
            ? t('workflowLab.delete.confirmBody', {
                title: deletingItem.title || deletingItem.content_id,
              })
            : ''
        }
        confirmLabel={t('common:action.delete')}
        danger
        loading={deleteItem.isPending}
      />
    </div>
  )
}
