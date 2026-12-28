import { useTranslation } from 'react-i18next'
import { useLocation } from 'wouter'

import { useApiMutation, useSession } from '@/hooks'
import { apiPost } from '@/lib/api'
import { workflowLabItemHref } from '@/lib/contentLinks'
import { paths } from '@/lib/endpoints'
import { atLeast } from '@/lib/roles'
import type { WorkflowLabItem } from '@/lib/workflowLabTypes'

import { Button } from './Button'
import { FlaskIcon } from './Icons'
import { useToast } from './Toast'

export interface SendToWorkflowLabButtonProps {
  /** Stored MediaDownload UUID, or null when no video download exists yet. */
  downloadId: string | null
  /** Human-readable reason when disabled; null when ready to send. */
  unavailable?: string | null
}

/**
 * One-click entry from Downloads or Library drawers into Workflow Lab.
 *
 * Hidden below operator (matches backend `manage_pool` gate so demo/viewer
 * users never see a button that can only 403).
 */
export function SendToWorkflowLabButton({
  downloadId,
  unavailable = null,
}: SendToWorkflowLabButtonProps) {
  const { t } = useTranslation('console')
  const toast = useToast()
  const [, navigate] = useLocation()
  const session = useSession()

  const createItem = useApiMutation<WorkflowLabItem, string>(
    (id) => apiPost<WorkflowLabItem>(paths.workflowLab.items, { download_id: id }),
    {
      onSuccess: (created) => {
        toast.success(t('workflowLab.sendToLab.created'))
        navigate(workflowLabItemHref(created.id))
      },
      onError: (err) => {
        toast.error(err.message)
      },
    },
  )

  if (!atLeast(session.data?.role, 'operator')) return null

  const disabled = !downloadId || Boolean(unavailable)

  return (
    <div className="u-stack-sm">
      <div className="u-row">
        <Button
          size="sm"
          variant="secondary"
          disabled={disabled}
          loading={createItem.isPending}
          icon={<FlaskIcon />}
          onClick={() => {
            if (downloadId) createItem.mutate(downloadId)
          }}
        >
          {t('workflowLab.sendToLab.action')}
        </Button>
      </div>
      {unavailable ? <p className="u-xs u-muted">{unavailable}</p> : null}
    </div>
  )
}
