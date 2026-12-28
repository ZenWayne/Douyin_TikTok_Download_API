import { useTranslation } from 'react-i18next'

import { Button, CodeBlock, Modal, useToast } from '@/components'
import { useApiMutation } from '@/hooks'
import { apiPost } from '@/lib/api'
import { paths } from '@/lib/endpoints'
import type { PendingPermissionRequest, PermissionDecision } from '@/lib/workflowLabTypes'

export interface AcpPermissionModalProps {
  request: PendingPermissionRequest | null
  onResolved: (requestId: string) => void
}

interface ResolveArgs {
  decision: PermissionDecision
  optionId?: string
}

export function AcpPermissionModal({ request, onResolved }: AcpPermissionModalProps) {
  const { t } = useTranslation('console')
  const toast = useToast()

  const resolve = useApiMutation<unknown, ResolveArgs>(
    (args) => {
      if (!request) return Promise.resolve(null)
      return apiPost(paths.workflowLab.acpPermission(request.session_id, request.request_id), {
        decision: args.decision,
        option_id: args.optionId ?? null,
      })
    },
    {
      onSuccess: () => {
        if (request) onResolved(request.request_id)
      },
      onError: (err) => {
        toast.error(err.message)
      },
    },
  )

  if (!request) return null

  const toolTitle =
    (typeof request.tool_call?.title === 'string' && request.tool_call.title) ||
    (typeof request.tool_call?.name === 'string' && request.tool_call.name) ||
    t('workflowLab.permission.unknownTool')

  const serializedTool = request.tool_call ? JSON.stringify(request.tool_call, null, 2) : ''

  return (
    <Modal
      open
      onClose={() => {
        resolve.mutate({ decision: 'cancel' })
      }}
      closeOnBackdrop={false}
      size="md"
      title={t('workflowLab.permission.title')}
      description={t('workflowLab.permission.description', {
        tool: toolTitle,
        seconds: Math.round(request.timeout_seconds),
      })}
      footer={
        <div className="u-row u-row-wrap">
          <Button
            variant="ghost"
            disabled={resolve.isPending}
            onClick={() => {
              resolve.mutate({ decision: 'cancel' })
            }}
          >
            {t('workflowLab.permission.cancel')}
          </Button>
          <Button
            variant="danger"
            disabled={resolve.isPending}
            onClick={() => {
              resolve.mutate({ decision: 'deny' })
            }}
          >
            {t('workflowLab.permission.deny')}
          </Button>
          {request.options.length > 0 ? (
            request.options.map((opt, idx) => {
              const optionId = typeof opt.optionId === 'string' ? opt.optionId : undefined
              const label =
                (typeof opt.name === 'string' && opt.name) ||
                optionId ||
                t('workflowLab.permission.allow')
              const decision: PermissionDecision =
                typeof opt.kind === 'string' && opt.kind.includes('reject') ? 'deny' : 'allow'
              return (
                <Button
                  key={optionId ?? idx}
                  variant={decision === 'allow' ? 'primary' : 'secondary'}
                  loading={resolve.isPending}
                  onClick={() => {
                    resolve.mutate({ decision, optionId })
                  }}
                >
                  {label}
                </Button>
              )
            })
          ) : (
            <Button
              variant="primary"
              loading={resolve.isPending}
              onClick={() => {
                resolve.mutate({ decision: 'allow' })
              }}
            >
              {t('workflowLab.permission.allow')}
            </Button>
          )}
        </div>
      }
    >
      <div className="u-stack-sm">
        <p className="u-xs u-muted">
          {t('workflowLab.permission.requestId', { id: request.request_id })}
        </p>
        {serializedTool ? <CodeBlock code={serializedTool} language="json" /> : null}
      </div>
    </Modal>
  )
}
