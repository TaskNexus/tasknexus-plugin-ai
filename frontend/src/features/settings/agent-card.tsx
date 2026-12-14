import { useTranslation } from 'react-i18next'
import { Alert, Badge, Button, IconButton, Panel, StatusDot, Switch, cn } from '@tasknexus/plugin-sdk'
import { agentIconClass } from '@/lib/provider-icons'
import type { AgentAuthStatusResult, AgentCheckResult, ProviderMeta } from '@/service/ai'
import {
  SECRET_MASK,
  dangerousFields,
  type ExecutionRunnerConfig,
  type GlobalAgentConfig,
} from './config'

export type AgentCardProps = {
  agent: GlobalAgentConfig
  saved: GlobalAgentConfig | undefined
  provider: ProviderMeta | undefined
  runners: Record<string, ExecutionRunnerConfig>
  authStatus?: AgentAuthStatusResult
  checkResult?: AgentCheckResult | null
  checking?: boolean
  onToggleEnabled: (enabled: boolean) => void
  onConfigure: () => void
  onOpenBrowserLogin: () => void
  onCheck: () => void
  onRemove: () => void
}

function hasConfiguredSecret(agent: GlobalAgentConfig, saved: GlobalAgentConfig | undefined) {
  const savedKeys = new Set(Object.keys(saved?.secret_env ?? {}))
  return Object.entries(agent.secret_env).some(([key, value]) => {
    if (!value) return false
    if (value === SECRET_MASK) return savedKeys.has(key)
    return value.trim().length > 0
  })
}

export function AgentCard({
  agent,
  saved,
  provider,
  runners,
  authStatus,
  checkResult,
  checking = false,
  onToggleEnabled,
  onConfigure,
  onOpenBrowserLogin,
  onCheck,
  onRemove,
}: AgentCardProps) {
  const { t } = useTranslation('aiSettings')
  const providerMissing = Boolean(agent.provider) && !provider
  const dangers = dangerousFields(agent, provider)
  const browserLoginSupported = Boolean(provider?.auth?.browser_login?.supported)
  const runnerConfig = agent.runner ? runners[agent.runner] : undefined
  const runnerLabel = runnerConfig ? runnerConfig.label || agent.runner : t('agent.runnerDirect')
  const isVpnRunner = Boolean(runnerConfig?.vpn)

  const apiKeyReady = authStatus?.api_key_configured ?? hasConfiguredSecret(agent, saved)
  const adcReady = authStatus?.adc_enabled ?? String(agent.credentials.AGY_ADC_AUTH || '').toLowerCase() === 'true'
  const cliLoggedIn = Boolean(authStatus?.cli_login?.logged_in)
  const cliAccount = authStatus?.cli_login?.account || ''

  let authBadgeTone: 'green' | 'blue' | 'orange' | 'gray' = 'gray'
  let authBadgeIcon = 'icon-[ri--key-2-line]'
  let authBadgeText = t('drawer.authPanel.statusNeedSetup')

  if (cliLoggedIn) {
    authBadgeTone = 'green'
    authBadgeIcon = 'icon-[ri--shield-check-line]'
    authBadgeText = cliAccount
      ? t('drawer.authPanel.statusLoggedInAccount', { account: cliAccount })
      : t('drawer.authPanel.statusLoggedIn')
  } else if (apiKeyReady) {
    authBadgeTone = 'green'
    authBadgeIcon = 'icon-[ri--key-2-line]'
    authBadgeText = t('drawer.authPanel.statusApiKeyActive')
  } else if (adcReady) {
    authBadgeTone = 'blue'
    authBadgeIcon = 'icon-[ri--cloud-line]'
    authBadgeText = t('drawer.authPanel.statusAdcActive')
  } else if (browserLoginSupported) {
    authBadgeTone = 'orange'
    authBadgeIcon = 'icon-[ri--global-line]'
    authBadgeText =
      authStatus && !authStatus.cli_login.logged_in
        ? t('drawer.authPanel.statusNotLoggedIn')
        : t('drawer.authPanel.statusNeedSetup')
  }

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
              <Badge
                tone={isVpnRunner ? 'blue' : 'gray'}
                icon={isVpnRunner ? 'icon-[ri--global-line]' : 'icon-[ri--server-line]'}
              >
                {runnerLabel}
              </Badge>
              <Badge tone={authBadgeTone} icon={authBadgeIcon}>
                {authBadgeText}
              </Badge>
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
          {browserLoginSupported && !providerMissing && (
            <Button
              size="small"
              variant={cliLoggedIn ? 'secondary' : 'secondary-accent'}
              onClick={onOpenBrowserLogin}
            >
              <span className="icon-[ri--login-box-line] size-3.5" />
              {cliLoggedIn ? t('drawer.authPanel.reLogin') : t('agent.browserLoginAction')}
            </Button>
          )}
          <Button size="small" loading={checking} onClick={onCheck}>
            <span className="icon-[ri--pulse-line] size-3.5" />
            {t('agent.check')}
          </Button>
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

      {checkResult && (
        <Alert
          tone={checkResult.ok ? 'success' : 'error'}
          title={checkResult.ok ? t('agent.checkOk') : t('agent.checkFailed')}
        >
          <div className="flex flex-col gap-1">
            <span className="whitespace-pre-wrap break-words system-xs-regular">
              {checkResult.ok ? checkResult.version || '-' : checkResult.error || '-'}
            </span>
            <div className="flex flex-wrap items-center gap-3 text-text-secondary system-xs-regular">
              {checkResult.runner && (
                <span>
                  {t('agent.checkRunner', {
                    runner: checkResult.runner.label || checkResult.runner.key || t('agent.runnerDirect'),
                  })}
                </span>
              )}
              {checkResult.vpn && (
                <span className="inline-flex items-center gap-1.5">
                  <StatusDot tone={checkResult.vpn.ready ? 'success' : 'error'} size="sm" />
                  {checkResult.vpn.ready
                    ? t('agent.checkVpnReady', {
                        node: checkResult.vpn.node || '-',
                        delay:
                          typeof checkResult.vpn.delay_ms === 'number'
                            ? `${checkResult.vpn.delay_ms} ms`
                            : '-',
                      })
                    : t('agent.checkVpnUnavailable', {
                        error: checkResult.vpn.error || '-',
                      })}
                </span>
              )}
            </div>
          </div>
        </Alert>
      )}
    </Panel>
  )
}
