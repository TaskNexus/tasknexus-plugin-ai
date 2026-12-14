import { useMutation } from '@tanstack/react-query'
import { useState } from 'react'
import { useTranslation } from 'react-i18next'
import {
  Alert,
  Badge,
  Button,
  Field,
  FieldGroup,
  IconButton,
  Input,
  Panel,
  SecretField,
  Select,
  StatusDot,
  Switch,
  errorMessage,
  toast,
} from '@tasknexus/plugin-sdk'
import { aiApi, type RunnerHealthResult } from '@/service/ai'
import type { ExecutionConfig, ExecutionMode, ExecutionRunnerConfig, GlobalAgentConfig } from './config'
import { NumberInput } from './form-controls'

export type ExecutionSettingsPanelProps = {
  execution: ExecutionConfig
  savedToken: string
  runnerToken: string
  agents: GlobalAgentConfig[]
  unsaved: boolean
  onRunnerTokenChange: (token: string) => void
  onUpdateExecution: (patch: Partial<ExecutionConfig>) => void
}

export function ExecutionSettingsPanel({
  execution,
  savedToken,
  runnerToken,
  agents,
  unsaved,
  onRunnerTokenChange,
  onUpdateExecution,
}: ExecutionSettingsPanelProps) {
  const { t } = useTranslation('aiSettings')
  const [newRunnerKey, setNewRunnerKey] = useState('')
  const [healthByKey, setHealthByKey] = useState<Record<string, RunnerHealthResult>>({})
  const [checkingKey, setCheckingKey] = useState<string | null>(null)

  const healthMutation = useMutation({
    mutationFn: (runnerKey: string) => aiApi.checkRunnerHealth({ runner: runnerKey }),
    onMutate: (runnerKey) => setCheckingKey(runnerKey),
    onSuccess: (result, runnerKey) => {
      setHealthByKey((previous) => ({ ...previous, [runnerKey]: result }))
    },
    onError: (error, runnerKey) => {
      setHealthByKey((previous) => ({
        ...previous,
        [runnerKey]: {
          ok: false,
          runner: { key: runnerKey, label: runnerKey || t('agent.runnerDirect'), vpn: false },
          status: 'error',
          version: '',
          active_runs: 0,
          max_concurrency: 0,
          latency_ms: null,
          error: errorMessage(error),
        },
      }))
    },
    onSettled: () => setCheckingKey(null),
  })

  const runHealthCheck = (runnerKey: string) => {
    if (unsaved) {
      toast.warning(t('execution.healthSaveFirst'))
      return
    }
    healthMutation.mutate(runnerKey)
  }

  const addExtraRunner = () => {
    const cleanKey = newRunnerKey.trim().toLowerCase()
    if (!cleanKey) return
    if (cleanKey in execution.runners || cleanKey === 'default') {
      toast.error(t('validation.title'), t('validation.extraRunnerKeyInvalid'))
      return
    }
    onUpdateExecution({
      runners: {
        ...execution.runners,
        [cleanKey]: {
          label: cleanKey === 'vpn' ? 'VPN 出口' : cleanKey,
          url: cleanKey === 'vpn' ? 'http://ai-agent-runner-vpn:8790' : '',
          vpn: cleanKey === 'vpn',
        },
      },
    })
    setNewRunnerKey('')
  }

  const updateExtraRunner = (runnerKey: string, patch: Partial<ExecutionRunnerConfig>) => {
    const current = execution.runners[runnerKey]
    if (!current) return
    onUpdateExecution({
      runners: {
        ...execution.runners,
        [runnerKey]: { ...current, ...patch },
      },
    })
  }

  const removeExtraRunner = (runnerKey: string) => {
    const usedBy = agents.filter((agent) => agent.runner === runnerKey)
    if (usedBy.length > 0) {
      toast.error(
        t('execution.extraRunnerInUseTitle'),
        t('execution.extraRunnerInUse', {
          key: runnerKey,
          agents: usedBy.map((agent) => agent.name || agent.id).join('、'),
        }),
      )
      return
    }
    const nextRunners = { ...execution.runners }
    delete nextRunners[runnerKey]
    onUpdateExecution({ runners: nextRunners })
  }

  const renderHealthInline = (runnerKey: string) => {
    const result = healthByKey[runnerKey]
    if (!result) return null
    return (
      <div className="flex flex-wrap items-center gap-2 rounded-lg border-[0.5px] border-divider-regular bg-background-section px-3 py-2">
        <StatusDot tone={result.ok ? 'success' : 'error'} />
        <span className="tabular-nums text-text-secondary system-xs-regular">
          {result.ok
            ? t('execution.healthOk', {
                version: result.version || '-',
                active: result.active_runs,
                max: result.max_concurrency,
                latency: result.latency_ms ?? '-',
              })
            : t('execution.healthFailed', { error: result.error || '-' })}
        </span>
        {result.vpn && (
          <Badge tone={result.vpn.ready ? 'green' : 'red'}>
            {result.vpn.ready
              ? t('agent.checkVpnReady', {
                  node: result.vpn.node || '-',
                  delay: typeof result.vpn.delay_ms === 'number' ? `${result.vpn.delay_ms} ms` : '-',
                })
              : t('agent.checkVpnUnavailable', { error: result.vpn.error || '-' })}
          </Badge>
        )}
      </div>
    )
  }

  const extraRunnerEntries = Object.entries(execution.runners)

  return (
    <div className="flex flex-col gap-5">
      <Panel className="flex flex-col gap-4 p-5">
        <div className="flex flex-wrap items-start justify-between gap-3">
          <div className="flex flex-col gap-0.5">
            <span className="text-text-primary system-md-semibold">{t('execution.title')}</span>
            <span className="text-text-tertiary system-xs-regular">{t('execution.description')}</span>
          </div>
          <Button
            size="small"
            loading={checkingKey === ''}
            onClick={() => runHealthCheck('')}
          >
            <span className="icon-[ri--pulse-line] size-3.5" />
            {t('execution.testHealth')}
          </Button>
        </div>

        <Field label={t('execution.mode')}>
          <Select<ExecutionMode>
            value={execution.mode}
            options={[
              {
                value: 'remote_runner',
                label: t('execution.modeRemote'),
                description: t('execution.modeRemoteHint'),
              },
              {
                value: 'local',
                label: t('execution.modeLocal'),
                description: t('execution.modeLocalHint'),
              },
            ]}
            onChange={(mode) => onUpdateExecution({ mode })}
          />
        </Field>

        {execution.mode === 'local' && (
          <Alert tone="warning" title={t('execution.localWarningTitle')}>
            {t('execution.localWarning')}
          </Alert>
        )}

        {execution.mode === 'remote_runner' && (
          <div className="grid grid-cols-1 gap-4 md:grid-cols-2">
            <Field label={t('execution.runnerUrl')} required hint={t('execution.runnerUrlHint')}>
              <Input
                value={execution.runner_url}
                placeholder="http://ai-agent-runner:8790"
                onChange={(event) => onUpdateExecution({ runner_url: event.target.value })}
              />
            </Field>
            <SecretField
              label={t('execution.runnerToken')}
              value={runnerToken}
              masked={savedToken || undefined}
              onChange={onRunnerTokenChange}
            />
          </div>
        )}

        {renderHealthInline('')}
      </Panel>

      {execution.mode === 'remote_runner' && (
        <Panel className="flex flex-col gap-4 p-5">
          <div className="flex flex-wrap items-center justify-between gap-3">
            <div className="flex flex-col gap-0.5">
              <span className="text-text-primary system-md-semibold">{t('execution.extraRunners')}</span>
              <span className="text-text-tertiary system-xs-regular">{t('execution.extraRunnersHint')}</span>
            </div>
            <div className="flex items-center gap-2">
              <Input
                size="small"
                className="w-36"
                value={newRunnerKey}
                placeholder="vpn"
                onChange={(event) => setNewRunnerKey(event.target.value)}
                onKeyDown={(event) => {
                  if (event.key === 'Enter') {
                    event.preventDefault()
                    addExtraRunner()
                  }
                }}
              />
              <Button
                size="small"
                variant="secondary-accent"
                disabled={!newRunnerKey.trim()}
                onClick={addExtraRunner}
              >
                <span className="icon-[ri--add-line] size-3.5" />
                {t('execution.addExtraRunner')}
              </Button>
            </div>
          </div>

          {extraRunnerEntries.length === 0 ? (
            <div className="rounded-lg border-[0.5px] border-dashed border-divider-regular bg-background-section px-4 py-5 text-center text-text-tertiary system-xs-regular">
              {t('execution.extraRunnerEmpty')}
            </div>
          ) : (
            <div className="flex flex-col gap-3">
              {extraRunnerEntries.map(([runnerKey, runnerEntry]) => {
                const boundCount = agents.filter((agent) => agent.runner === runnerKey).length
                return (
                  <div
                    key={runnerKey}
                    className="flex flex-col gap-3 rounded-xl border-[0.5px] border-divider-regular bg-background-section p-4"
                  >
                    <div className="flex flex-wrap items-center justify-between gap-2">
                      <div className="flex items-center gap-2">
                        <Badge tone={runnerEntry.vpn ? 'blue' : 'gray'} icon={runnerEntry.vpn ? 'icon-[ri--global-line]' : 'icon-[ri--server-line]'}>
                          {runnerKey}
                        </Badge>
                        <span className="text-text-primary system-sm-semibold">
                          {runnerEntry.label || runnerKey}
                        </span>
                        <Badge tone="gray">{t('execution.extraRunnerBoundCount', { count: boundCount })}</Badge>
                      </div>
                      <div className="flex items-center gap-2">
                        <Button
                          size="small"
                          loading={checkingKey === runnerKey}
                          onClick={() => runHealthCheck(runnerKey)}
                        >
                          <span className="icon-[ri--pulse-line] size-3.5" />
                          {t('execution.testHealth')}
                        </Button>
                        <IconButton
                          variant="destructive"
                          icon="icon-[ri--delete-bin-line]"
                          label={t('common.remove')}
                          onClick={() => removeExtraRunner(runnerKey)}
                        />
                      </div>
                    </div>

                    <div className="grid grid-cols-1 items-end gap-3 md:grid-cols-[1fr_2fr_auto]">
                      <Field label={t('execution.extraRunnerLabel')}>
                        <Input
                          value={runnerEntry.label}
                          placeholder="VPN 出口"
                          onChange={(event) =>
                            updateExtraRunner(runnerKey, { label: event.target.value })
                          }
                        />
                      </Field>
                      <Field label={t('execution.extraRunnerUrl')}>
                        <Input
                          value={runnerEntry.url}
                          placeholder="http://ai-agent-runner-vpn:8790"
                          onChange={(event) =>
                            updateExtraRunner(runnerKey, { url: event.target.value })
                          }
                        />
                      </Field>
                      <div className="pb-1.5">
                        <Switch
                          checked={runnerEntry.vpn}
                          label={t('execution.extraRunnerVpn')}
                          onChange={(vpn) => updateExtraRunner(runnerKey, { vpn })}
                        />
                      </div>
                    </div>

                    {renderHealthInline(runnerKey)}
                  </div>
                )
              })}
            </div>
          )}
        </Panel>
      )}

      <Panel className="p-5">
        <FieldGroup title={t('execution.quotasTitle')} description={t('execution.quotasDescription')}>
          <div className="grid grid-cols-1 gap-4 md:grid-cols-2">
            <Field label={t('execution.defaultTimeout')} hint={t('execution.secondsHint')}>
              <NumberInput
                value={execution.default_timeout_seconds}
                min={1}
                onChange={(default_timeout_seconds) => onUpdateExecution({ default_timeout_seconds })}
              />
            </Field>
            <Field label={t('execution.maxTimeout')} hint={t('execution.maxTimeoutHint')}>
              <NumberInput
                value={execution.max_timeout_seconds}
                min={1}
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
