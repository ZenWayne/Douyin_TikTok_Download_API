import { useState, type FormEvent } from 'react'
import { useTranslation } from 'react-i18next'

import { Button, ConfirmDialog, Input, Modal, Textarea, useToast } from '@/components'
import { useApiMutation, useSession } from '@/hooks'
import { apiDelete, apiPost } from '@/lib/api'
import { cn } from '@/lib/cn'
import { paths } from '@/lib/endpoints'
import { atLeast } from '@/lib/roles'
import type { AcpAgentCreatePayload, AcpAgentStatus } from '@/lib/workflowLabTypes'

import styles from '../WorkflowLab.module.css'

export interface AcpAgentModalProps {
  open: boolean
  onClose: () => void
  agents: AcpAgentStatus[]
  onChanged: () => void
}

function parseEnvLines(raw: string): Record<string, string> {
  const result: Record<string, string> = {}
  for (const line of raw.split('\n')) {
    const trimmed = line.trim()
    if (!trimmed || trimmed.startsWith('#')) continue
    const eq = trimmed.indexOf('=')
    if (eq <= 0) continue
    const key = trimmed.slice(0, eq).trim()
    const value = trimmed.slice(eq + 1)
    if (key) result[key] = value
  }
  return result
}

function parseArgs(raw: string): string[] {
  return raw
    .split(/\s+/)
    .map((token) => token.trim())
    .filter(Boolean)
}

export function AcpAgentModal({ open, onClose, agents, onChanged }: AcpAgentModalProps) {
  const { t } = useTranslation(['console', 'common'])
  const toast = useToast()
  const session = useSession()
  const isAdmin = atLeast(session.data?.role, 'admin')

  const [agentId, setAgentId] = useState('')
  const [name, setName] = useState('')
  const [command, setCommand] = useState('')
  const [argsText, setArgsText] = useState('')
  const [envText, setEnvText] = useState('')
  const [deleting, setDeleting] = useState<AcpAgentStatus | null>(null)

  const createAgent = useApiMutation<AcpAgentStatus, AcpAgentCreatePayload>(
    (payload) => apiPost<AcpAgentStatus>(paths.workflowLab.acpAgents, payload),
    {
      onSuccess: (created) => {
        toast.success(t('workflowLab.agents.created', { name: created.name }))
        setAgentId('')
        setName('')
        setCommand('')
        setArgsText('')
        setEnvText('')
        onChanged()
      },
      onError: (err) => {
        toast.error(err.message)
      },
    },
  )

  const deleteAgent = useApiMutation<{ id: string; deleted: boolean }, string>(
    (id) => apiDelete<{ id: string; deleted: boolean }>(paths.workflowLab.acpAgent(id)),
    {
      onSuccess: () => {
        toast.success(t('workflowLab.agents.deleted'))
        setDeleting(null)
        onChanged()
      },
      onError: (err) => {
        toast.error(err.message)
      },
    },
  )

  const handleSubmit = (event: FormEvent): void => {
    event.preventDefault()
    if (!agentId.trim() || !name.trim() || !command.trim()) return
    createAgent.mutate({
      id: agentId.trim(),
      name: name.trim(),
      command: command.trim(),
      args: parseArgs(argsText),
      env: parseEnvLines(envText),
    })
  }

  return (
    <>
      <Modal
        open={open}
        onClose={onClose}
        size="lg"
        title={t('workflowLab.agents.modalTitle')}
        description={t('workflowLab.agents.modalDescription')}
        footer={
          <Button variant="secondary" onClick={onClose}>
            {t('common:action.close')}
          </Button>
        }
      >
        <div className="u-stack">
          <div className={styles.agentList}>
            {agents.map((agent) => (
              <div key={agent.id} className={styles.agentRow}>
                <div className="u-stack-sm" style={{ minWidth: 0 }}>
                  <div className="u-row u-row-wrap">
                    <strong>{agent.name}</strong>
                    <span className="u-xs u-mono u-muted">{agent.id}</span>
                    <span
                      className={cn(
                        styles.pill,
                        agent.available ? styles.pillSuccess : styles.pillMuted,
                      )}
                    >
                      {agent.available
                        ? t('workflowLab.agents.available')
                        : t('workflowLab.agents.unavailable')}
                    </span>
                    <span className={styles.pill}>
                      {agent.builtin
                        ? t('workflowLab.agents.builtin')
                        : t('workflowLab.agents.custom')}
                    </span>
                  </div>
                  <div className="u-xs u-mono u-muted">
                    {[agent.command, ...agent.args].join(' ')}
                    {agent.resolved_path ? ` → ${agent.resolved_path}` : ''}
                  </div>
                  {agent.env_keys.length > 0 ? (
                    <div className="u-xs u-muted">
                      {t('workflowLab.agents.envKeys', { keys: agent.env_keys.join(', ') })}
                    </div>
                  ) : null}
                </div>

                {!agent.builtin && isAdmin ? (
                  <Button
                    size="sm"
                    variant="danger"
                    onClick={() => {
                      setDeleting(agent)
                    }}
                  >
                    {t('common:action.delete')}
                  </Button>
                ) : null}
              </div>
            ))}
          </div>

          {isAdmin ? (
            <form className={cn(styles.subPanel, 'u-stack')} onSubmit={handleSubmit}>
              <h3 className={styles.sectionSubTitle}>{t('workflowLab.agents.addTitle')}</h3>
              <div className={styles.gridTwo}>
                <Input
                  label={t('workflowLab.agents.field.id')}
                  placeholder="my-acp-agent"
                  value={agentId}
                  onChange={(e) => {
                    setAgentId(e.target.value)
                  }}
                  required
                />
                <Input
                  label={t('workflowLab.agents.field.name')}
                  placeholder={t('workflowLab.agents.field.namePlaceholder')}
                  value={name}
                  onChange={(e) => {
                    setName(e.target.value)
                  }}
                  required
                />
              </div>
              <div className={styles.gridTwo}>
                <Input
                  label={t('workflowLab.agents.field.command')}
                  placeholder="/usr/local/bin/my-agent"
                  value={command}
                  onChange={(e) => {
                    setCommand(e.target.value)
                  }}
                  required
                />
                <Input
                  label={t('workflowLab.agents.field.args')}
                  placeholder={t('workflowLab.agents.field.argsPlaceholder')}
                  value={argsText}
                  onChange={(e) => {
                    setArgsText(e.target.value)
                  }}
                />
              </div>
              <Textarea
                label={t('workflowLab.agents.field.env')}
                description={t('workflowLab.agents.field.envHint')}
                rows={3}
                placeholder="MY_ENV_VAR=value"
                value={envText}
                onChange={(e) => {
                  setEnvText(e.target.value)
                }}
              />
              <div className="u-row">
                <Button type="submit" variant="primary" loading={createAgent.isPending}>
                  {t('workflowLab.agents.addAction')}
                </Button>
              </div>
            </form>
          ) : (
            <p className="u-xs u-muted">{t('workflowLab.agents.adminOnlyHint')}</p>
          )}
        </div>
      </Modal>

      <ConfirmDialog
        open={deleting !== null}
        onCancel={() => {
          setDeleting(null)
        }}
        onConfirm={() => {
          if (deleting) deleteAgent.mutate(deleting.id)
        }}
        title={t('workflowLab.agents.deleteConfirmTitle')}
        description={
          deleting ? t('workflowLab.agents.deleteConfirmBody', { name: deleting.name }) : ''
        }
        confirmLabel={t('common:action.delete')}
        danger
        loading={deleteAgent.isPending}
      />
    </>
  )
}
