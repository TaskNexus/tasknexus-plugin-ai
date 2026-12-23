import { useTranslation } from 'react-i18next'
import { useNavigate } from 'react-router'
import { Badge, Button, Field, SettingsSection } from '@tasknexus/plugin-sdk'
import type { ExecutionConfig } from './config'
import { NumberInput } from './form-controls'

export type ExecutionSettingsPanelProps = {
  execution: ExecutionConfig
  onUpdateExecution: (patch: Partial<ExecutionConfig>) => void
}

export function ExecutionSettingsPanel({
  execution,
  onUpdateExecution,
}: ExecutionSettingsPanelProps) {
  const { t } = useTranslation('aiSettings')
  const navigate = useNavigate()
  const nodeVersion = execution.node_version.trim()

  return (
    <div className="flex flex-col gap-5">
      <SettingsSection
        icon="icon-[ri--terminal-box-line]"
        iconTone="accent"
        title={t('execution.runtimeTitle')}
        description={t('execution.runtimeDescription')}
        actions={
          <Button
            size="small"
            variant="secondary"
            onClick={() => void navigate('/client-agents?tab=modules')}
          >
            <span className="icon-[ri--external-link-line] size-3.5" />
            {t('execution.manageInAgents')}
          </Button>
        }
      >
        <div className="flex flex-wrap items-center gap-2 text-text-secondary system-sm-regular">
          <span>{t('execution.nodeVersion')}：</span>
          <Badge tone={nodeVersion ? 'blue' : 'gray'}>
            <span className="tabular-nums">{nodeVersion || t('execution.nodeVersionUnset')}</span>
          </Badge>
        </div>
        <p className="text-text-tertiary system-xs-regular">{t('execution.nodeVersionHint')}</p>
      </SettingsSection>

      <SettingsSection
        icon="icon-[ri--speed-up-line]"
        iconTone="neutral"
        title={t('execution.quotasTitle')}
        description={t('execution.quotasDescription')}
      >
        <div className="grid grid-cols-1 gap-4 md:grid-cols-2">
          <Field label={t('execution.defaultTimeout')} hint={t('execution.secondsHint')}>
            <NumberInput
              value={execution.default_timeout_seconds}
              min={30}
              onChange={(default_timeout_seconds) => onUpdateExecution({ default_timeout_seconds })}
            />
          </Field>
          <Field label={t('execution.maxTimeout')} hint={t('execution.maxTimeoutHint')}>
            <NumberInput
              value={execution.max_timeout_seconds}
              min={60}
              onChange={(max_timeout_seconds) => onUpdateExecution({ max_timeout_seconds })}
            />
          </Field>
          <Field label={t('execution.maxConcurrency')} hint={t('execution.maxConcurrencyHint')}>
            <NumberInput
              value={execution.max_concurrency}
              min={1}
              onChange={(max_concurrency) => onUpdateExecution({ max_concurrency })}
            />
          </Field>
          <Field label={t('execution.maxRunsPerUser')} hint={t('execution.maxRunsPerUserHint')}>
            <NumberInput
              value={execution.max_runs_per_user}
              min={1}
              onChange={(max_runs_per_user) => onUpdateExecution({ max_runs_per_user })}
            />
          </Field>
        </div>
      </SettingsSection>
    </div>
  )
}
