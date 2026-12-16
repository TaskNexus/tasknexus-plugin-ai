import { useTranslation } from 'react-i18next'
import { Field, FieldGroup, Input, Panel } from '@tasknexus/plugin-sdk'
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

  return (
    <div className="flex flex-col gap-5">
      <Panel className="p-5">
        <FieldGroup title={t('execution.runtimeTitle')} description={t('execution.runtimeDescription')}>
          <div className="grid grid-cols-1 gap-4 md:grid-cols-2">
            <Field label={t('execution.nodeVersion')} hint={t('execution.nodeVersionHint')}>
              <Input
                value={execution.node_version}
                placeholder="24.11.0"
                onChange={(event) => onUpdateExecution({ node_version: event.target.value })}
              />
            </Field>
          </div>
        </FieldGroup>
      </Panel>

      <Panel className="p-5">
        <FieldGroup title={t('execution.quotasTitle')} description={t('execution.quotasDescription')}>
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
        </FieldGroup>
      </Panel>
    </div>
  )
}
