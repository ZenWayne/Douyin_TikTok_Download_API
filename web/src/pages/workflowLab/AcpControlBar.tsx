import { useTranslation } from 'react-i18next'

import { Button, Card, Select, useToast } from '@/components'
import { useApiMutation } from '@/hooks'
import { apiPost } from '@/lib/api'
import { cn } from '@/lib/cn'
import { paths } from '@/lib/endpoints'
import type { AcpAgentStatus } from '@/lib/workflowLabTypes'

import styles from '../WorkflowLab.module.css'
import type { StreamConnectionState } from './useAcpSessionStream'

export interface AcpControlBarProps {
  agents: AcpAgentStatus[]
  selectedAgentId: string
  onSelectAgent: (agentId: string) => void
  onOpenManageAgents: () => void
  activeSessionId: string | null
  activeStageLabel: string | null
  connectionState: StreamConnectionState
  pendingPermissionCount: number
  onSessionCancelled: () => void
}

export function AcpControlBar({
  agents,
  selectedAgentId,
  onSelectAgent,
  onOpenManageAgents,
  activeSessionId,
  activeStageLabel,
  connectionState,
  pendingPermissionCount,
  onSessionCancelled,
}: AcpControlBarProps) {
  const { t } = useTranslation('console')
  const toast = useToast()

  const cancelSession = useApiMutation<{ session_id: string; cancelled: boolean }, string>(
    (sessionId) =>
      apiPost<{ session_id: string; cancelled: boolean }>(
        paths.workflowLab.acpSessionCancel(sessionId),
      ),
    {
      onSuccess: () => {
        toast.info(t('workflowLab.acp.cancelled'))
        onSessionCancelled()
      },
      onError: (err) => {
        toast.error(err.message)
      },
    },
  )

  const selectedAgent = agents.find((a) => a.id === selectedAgentId) ?? null
  const availableCount = agents.filter((a) => a.available).length

  return (
    <Card className={styles.controlBar}>
      <div className={styles.controlBarGrid}>
        <div className={styles.agentPickerWrap}>
          <Select
            label={t('workflowLab.acp.agentLabel')}
            value={selectedAgentId}
            onChange={(event) => {
              onSelectAgent(event.target.value)
            }}
            options={
              agents.length > 0
                ? agents.map((agent) => ({
                    value: agent.id,
                    label: `${agent.name} (${
                      agent.available
                        ? t('workflowLab.agents.available')
                        : t('workflowLab.agents.unavailable')
                    })`,
                  }))
                : [{ value: '', label: t('workflowLab.acp.noAgents') }]
            }
          />
          <div className="u-row u-row-wrap">
            {selectedAgent ? (
              <span
                className={cn(
                  styles.pill,
                  selectedAgent.available ? styles.pillSuccess : styles.pillWarning,
                )}
              >
                {selectedAgent.available
                  ? t('workflowLab.agents.available')
                  : t('workflowLab.agents.unavailable')}
              </span>
            ) : null}
            <span className="u-xs u-muted">
              {t('workflowLab.acp.detectedSummary', {
                available: availableCount,
                total: agents.length,
              })}
            </span>
          </div>
        </div>

        <div className={styles.controlBarActions}>
          {activeSessionId ? (
            <div className="u-row u-row-wrap">
              <span className={cn(styles.pill, styles.pillAccent)}>
                {activeStageLabel ?? t('workflowLab.acp.runningSession')}
              </span>
              <span className={styles.pill}>
                {t(`workflowLab.stream.state.${connectionState}`)}
              </span>
              {pendingPermissionCount > 0 ? (
                <span className={cn(styles.pill, styles.pillWarning)}>
                  {t('workflowLab.acp.pendingPermissions', { count: pendingPermissionCount })}
                </span>
              ) : null}
              <Button
                size="sm"
                variant="danger"
                loading={cancelSession.isPending}
                onClick={() => {
                  cancelSession.mutate(activeSessionId)
                }}
              >
                {t('workflowLab.acp.cancelSession')}
              </Button>
            </div>
          ) : null}

          <Button size="sm" variant="secondary" onClick={onOpenManageAgents}>
            {t('workflowLab.acp.manageAgents')}
          </Button>
        </div>
      </div>
    </Card>
  )
}
