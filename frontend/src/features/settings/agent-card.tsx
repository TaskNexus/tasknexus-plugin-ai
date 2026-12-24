import { useTranslation } from 'react-i18next'
import { Alert, Badge, Button, Panel, StatusDot, Switch, cn } from '@tasknexus/plugin-sdk'
import { agentIconClass } from '@/lib/provider-icons'
import type { ProviderMeta } from '@/service/ai'
import { dangerousFields, type GlobalAgentConfig } from './config'

export type AgentCardProps = {
  agent: GlobalAgentConfig
  provider: ProviderMeta | undefined
  onToggleEnabled: (enabled: boolean) => void
  onConfigure: () => void
  onRemove: () => void
}

export function AgentCard({
  agent,
  provider,
  onToggleEnabled,
  onConfigure,
  onRemove,
}: AgentCardProps) {
  const { t } = useTranslation('aiSettings')
  const providerMissing = Boolean(agent.provider) && !provider
  const dangers = dangerousFields(agent, provider)
  const statusTone = providerMissing ? 'error' : agent.enabled ? 'success' : 'disabled'

  return (
    <Panel
      className={cn(
        'flex h-full flex-col justify-between gap-3 p-4 transition-colors',
        !agent.enabled && 'opacity-75',
      )}
    >
      <div className="flex items-start justify-between gap-3">
        <div className="flex min-w-0 items-start gap-3">
          <div className="flex size-9 shrink-0 items-center justify-center rounded-xl border-[0.5px] border-divider-subtle bg-background-section">
            <span className={cn(agentIconClass(provider?.icon), 'size-5 text-text-secondary')} />
          </div>
          <div className="flex min-w-0 flex-col gap-1">
            <div className="flex flex-wrap items-center gap-2">
              <StatusDot tone={statusTone} size="sm" />
              <button
                type="button"
                onClick={onConfigure}
                className="truncate text-left text-text-primary system-md-semibold hover:text-text-accent"
              >
                {agent.name || agent.id}
              </button>
              {providerMissing ? (
                <Badge tone="red" icon="icon-[ri--plug-line]">
                  {t('agent.providerDisabled')}
                </Badge>
              ) : (
                provider && <Badge tone="gray">{provider.display_name || provider.provider}</Badge>
              )}
              {dangers.length > 0 && (
                <Badge tone="orange" icon="icon-[ri--shield-flash-line]">
                  {t('agent.dangerBadge')}
                </Badge>
              )}
            </div>
            <div className="flex flex-wrap items-center gap-x-2.5 gap-y-1 text-text-tertiary system-xs-regular">
              <span className="rounded bg-background-section px-1.5 py-0.5 text-text-tertiary system-2xs-medium">
                {agent.id}
              </span>
              {provider?.supports_model_override && (
                <span className="inline-flex items-center gap-1">
                  <span className="icon-[ri--cpu-line] size-3.5" />
                  <span>{agent.default_model || t('agent.defaultModelPlaceholder')}</span>
                </span>
              )}
            </div>
          </div>
        </div>

        <Switch
          checked={agent.enabled}
          onChange={onToggleEnabled}
          label={<span className="sr-only">{t('agent.enabled')}</span>}
        />
      </div>

      {providerMissing && (
        <Alert tone="error" title={t('agent.providerDisabled')}>
          {t('agent.providerDisabledDescription', { provider: agent.provider })}
        </Alert>
      )}

      <div className="flex items-center justify-end gap-2 border-t-[0.5px] border-divider-subtle pt-3">
        <Button size="small" variant="secondary" onClick={onConfigure}>
          <span className="icon-[ri--settings-3-line] size-3.5" />
          {t('drawer.configure')}
        </Button>
        <Button size="small" variant="ghost" tone="destructive" onClick={onRemove}>
          <span className="icon-[ri--delete-bin-line] size-3.5" />
          {t('agent.remove')}
        </Button>
      </div>
    </Panel>
  )
}
