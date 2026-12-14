import { useEffect, useState } from 'react'
import { useTranslation } from 'react-i18next'
import { Badge, Button, Dialog, Field, Input, cn } from '@tasknexus/plugin-sdk'
import { agentIconClass } from '@/lib/provider-icons'
import type { ProviderMeta } from '@/service/ai'
import {
  agentIdProblem,
  createAgent,
  suggestAgentId,
  type ExecutionRunnerConfig,
  type GlobalAgentConfig,
} from './config'

export type AddAgentDialogProps = {
  open: boolean
  providers: ProviderMeta[]
  existingIds: string[]
  runners: Record<string, ExecutionRunnerConfig>
  onOpenChange: (open: boolean) => void
  onCreate: (agent: GlobalAgentConfig, initialTab: 'basic' | 'auth') => void
}

export function AddAgentDialog({
  open,
  providers,
  existingIds,
  runners,
  onOpenChange,
  onCreate,
}: AddAgentDialogProps) {
  const { t } = useTranslation('aiSettings')
  const [selectedProviderKey, setSelectedProviderKey] = useState('')
  const [name, setName] = useState('')
  const [id, setId] = useState('')

  useEffect(() => {
    if (!open) return
    const first = providers[0]
    if (!first) return
    setSelectedProviderKey(first.provider)
    setName(first.display_name || first.provider)
    setId(suggestAgentId(first.provider, existingIds))
  }, [open, providers, existingIds])

  const selectedProvider = providers.find((item) => item.provider === selectedProviderKey)
  const idProblem = agentIdProblem(id, [...existingIds, id])
  const supportsBrowserLogin = Boolean(selectedProvider?.auth?.browser_login?.supported)

  const selectProvider = (provider: ProviderMeta) => {
    setSelectedProviderKey(provider.provider)
    setName(provider.display_name || provider.provider)
    setId(suggestAgentId(provider.provider, existingIds))
  }

  const submit = (initialTab: 'basic' | 'auth') => {
    if (!selectedProvider || idProblem) return
    const base = createAgent(selectedProvider, existingIds, runners)
    onCreate(
      {
        ...base,
        id: id.trim(),
        name: name.trim() || selectedProvider.display_name || id.trim(),
      },
      initialTab,
    )
    onOpenChange(false)
  }

  return (
    <Dialog
      open={open}
      onOpenChange={onOpenChange}
      width={640}
      title={t('addDialog.title')}
      description={t('addDialog.description')}
      footer={
        <>
          <Button onClick={() => onOpenChange(false)}>{t('common.cancel')}</Button>
          {supportsBrowserLogin && (
            <Button
              variant="secondary-accent"
              disabled={!selectedProvider || Boolean(idProblem)}
              onClick={() => submit('auth')}
            >
              <span className="icon-[ri--login-box-line] size-4" />
              {t('addDialog.createAndLogin')}
            </Button>
          )}
          <Button
            variant="primary"
            disabled={!selectedProvider || Boolean(idProblem)}
            onClick={() => submit('basic')}
          >
            {t('addDialog.createAndConfigure')}
          </Button>
        </>
      }
    >
      <div className="flex flex-col gap-5">
        <div className="flex flex-col gap-2">
          <span className="text-text-secondary system-xs-medium">{t('addDialog.selectProvider')}</span>
          <div className="grid grid-cols-1 gap-2.5 sm:grid-cols-2">
            {providers.map((provider) => {
              const selected = provider.provider === selectedProviderKey
              const hasBrowser = Boolean(provider.auth?.browser_login?.supported)
              const hasApiKey =
                (provider.credential_fields?.length ?? 0) > 0 || (provider.secret_env_keys?.length ?? 0) > 0
              const prefersVpn = provider.default_runner === 'vpn'
              return (
                <button
                  key={provider.provider}
                  type="button"
                  onClick={() => selectProvider(provider)}
                  className={cn(
                    'flex flex-col gap-2 rounded-xl border p-3 text-left transition-all outline-none',
                    selected
                      ? 'border-components-button-primary-bg bg-state-accent-hover-alt shadow-xs'
                      : 'border-divider-regular bg-components-panel-bg hover:border-divider-deep hover:bg-state-base-hover',
                  )}
                >
                  <div className="flex items-center gap-2.5">
                    <div className="flex size-8 shrink-0 items-center justify-center rounded-lg bg-background-section">
                      <span className={cn(agentIconClass(provider.icon), 'size-4.5 text-text-secondary')} />
                    </div>
                    <div className="min-w-0 grow">
                      <div className="truncate text-text-primary system-sm-semibold">
                        {provider.display_name || provider.provider}
                      </div>
                      <div className="truncate text-text-tertiary system-2xs-regular">
                        {provider.default_executable}
                      </div>
                    </div>
                    {selected && (
                      <span className="icon-[ri--checkbox-circle-fill] size-4 shrink-0 text-text-accent" />
                    )}
                  </div>
                  <div className="flex flex-wrap items-center gap-1.5">
                    {hasBrowser && (
                      <Badge tone="accent" icon="icon-[ri--global-line]">
                        {t('addDialog.browserAuthBadge')}
                      </Badge>
                    )}
                    {hasApiKey && <Badge tone="gray">{t('addDialog.apiKeyBadge')}</Badge>}
                    {prefersVpn && (
                      <Badge tone="blue" icon="icon-[ri--shield-check-line]">
                        {t('addDialog.vpnRecommended')}
                      </Badge>
                    )}
                  </div>
                </button>
              )
            })}
          </div>
        </div>

        <div className="grid grid-cols-1 gap-4 sm:grid-cols-2">
          <Field label={t('addDialog.nameLabel')}>
            <Input
              value={name}
              placeholder={t('agent.namePlaceholder')}
              onChange={(event) => setName(event.target.value)}
            />
          </Field>
          <Field
            label={t('addDialog.idLabel')}
            required
            hint={t('agent.idHint')}
            error={idProblem ? t(`agent.idProblem.${idProblem}`) : undefined}
          >
            <Input
              value={id}
              invalid={Boolean(idProblem)}
              onChange={(event) => setId(event.target.value.trim())}
            />
          </Field>
        </div>
      </div>
    </Dialog>
  )
}
