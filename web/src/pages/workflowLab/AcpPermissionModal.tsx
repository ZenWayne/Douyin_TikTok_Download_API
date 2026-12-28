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
  sessionId: string
  requestId: string
  decision: PermissionDecision
  optionId?: string
}

export function AcpPermissionModal({ request, onResolved }: AcpPermissionModalProps) {
  const { t } = useTranslation('console')
  const toast = useToast()

  const resolve = useApiMutation<unknown, ResolveArgs>(
    (args) =>
      apiPost(paths.workflowLab.acpPermission(args.sessionId, args.requestId), {
        decision: args.decision,
        option_id: args.optionId ?? null,
      }),
    {
      onSuccess: (_, args) => {
        onResolved(args.requestId)
      },
      onError: (err, args) => {
        toast.error(err.message)
        if (err.code === 'NOT_FOUND') onResolved(args.requestId)
      },
    },
  )

  if (!request) return null

  const toolTitle =
    (typeof request.tool_call?.title === 'string' && request.tool_call.title) ||
    (typeof request.tool_call?.name === 'string' && request.tool_call.name) ||
    t('workflowLab.permission.unknownTool')

  const serializedTool = request.tool_call ? JSON.stringify(request.tool_call, null, 2) : ''

  const submit = (decision: PermissionDecision, optionId?: string): void => {
    if (resolve.isPending) return
    resolve.mutate({
      sessionId: request.session_id,
      requestId: request.request_id,
      decision,
      optionId,
    })
  }

  return (
    <Modal
      open
      onClose={() => {
        submit('cancel')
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
              submit('cancel')
            }}
          >
            {t('workflowLab.permission.cancel')}
          </Button>
          <Button
            variant="danger"
            disabled={resolve.isPending}
            onClick={() => {
              submit('deny')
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
                    submit(decision, optionId)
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
                submit('allow')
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
