import { useTranslation } from 'react-i18next'
import { Alert, Badge, Button, IconButton, Panel, Switch, cn } from '@tasknexus/plugin-sdk'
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

  return (
    <Panel
      className={cn(
        'flex flex-col gap-3 p-4 transition-colors',
        !agent.enabled && 'opacity-75',
      )}
    >
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div className="flex min-w-0 items-center gap-3">
          <Switch
            checked={agent.enabled}
            onChange={onToggleEnabled}
            label={<span className="sr-only">{t('agent.enabled')}</span>}
          />
          <div className="flex size-9 shrink-0 items-center justify-center rounded-xl border-[0.5px] border-divider-subtle bg-background-section">
            <span className={cn(agentIconClass(provider?.icon), 'size-5 text-text-secondary')} />
          </div>
          <div className="flex min-w-0 flex-col gap-0.5">
            <div className="flex flex-wrap items-center gap-2">
              <button
                type="button"
                onClick={onConfigure}
                className="truncate text-left text-text-primary system-md-semibold hover:text-text-accent"
              >
                {agent.name || agent.id}
              </button>
              <span className="rounded bg-background-section px-1.5 py-0.5 text-text-tertiary system-2xs-medium">
                {agent.id}
              </span>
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
            <div className="flex flex-wrap items-center gap-2 text-text-tertiary system-xs-regular">
              {provider?.supports_model_override && (
                <span className="inline-flex items-center gap-1 text-text-tertiary system-xs-regular">
                  <span className="icon-[ri--cpu-line] size-3.5" />
                  <span>{agent.default_model || t('agent.defaultModelPlaceholder')}</span>
                </span>
              )}
            </div>
          </div>
        </div>

        <div className="flex shrink-0 flex-wrap items-center gap-2">
          <Button size="small" onClick={onConfigure}>
            <span className="icon-[ri--settings-3-line] size-3.5" />
            {t('drawer.configure')}
          </Button>
          <IconButton
            variant="destructive"
            icon="icon-[ri--delete-bin-line]"
            label={t('agent.remove')}
            onClick={onRemove}
          />
        </div>
      </div>

      {providerMissing && (
        <Alert tone="error" title={t('agent.providerDisabled')}>
          {t('agent.providerDisabledDescription', { provider: agent.provider })}
        </Alert>
      )}
    </Panel>
  )
}
