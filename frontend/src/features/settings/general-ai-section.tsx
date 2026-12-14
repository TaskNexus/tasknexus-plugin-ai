import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { useEffect, useMemo, useState } from 'react'
import { useTranslation } from 'react-i18next'
import {
  Alert,
  Button,
  EmptyState,
  Field,
  FieldGroup,
  IconButton,
  Input,
  Loading,
  Panel,
  SaveBar,
  SecretField,
  Select,
  Switch,
  confirm,
  errorMessage,
  pluginKeys,
  pluginsApi,
  toast,
  type PluginGeneralSettingsSectionProps,
} from '@tasknexus/plugin-sdk'
import { aiKeys, providerMap, useProviders } from '@/service/ai'
import { chatKeys } from '@/service/chat'
import { AgentEditorCard } from './agent-editor-card'
import {
  createAgent,
  normalizeGlobalConfig,
  serializeGlobalConfig,
  validateGlobalConfig,
  type AiGlobalConfig,
  type ExecutionConfig,
  type ExecutionMode,
  type ExecutionRunnerConfig,
  type GlobalAgentConfig,
} from './config'
import { NumberInput } from './form-controls'

const PLUGIN_ID = 'ai'

let agentKeyCounter = 0
const nextAgentKey = () => `agent-${++agentKeyCounter}`

export function GeneralAiSection({ onDirtyChange }: PluginGeneralSettingsSectionProps) {
  const { t } = useTranslation('aiSettings')
  const queryClient = useQueryClient()
  const configQuery = useQuery({
    queryKey: pluginKeys.globalConfig(PLUGIN_ID),
    queryFn: () => pluginsApi.getGlobalConfig(PLUGIN_ID),
  })
  const providersQuery = useProviders()
  const providers = useMemo(
    () => (providersQuery.data ?? []).filter((item) => item.enabled !== false),
    [providersQuery.data],
  )
  const providersByKey = useMemo(() => providerMap(providersQuery.data), [providersQuery.data])

  const [form, setForm] = useState<AiGlobalConfig>(() => normalizeGlobalConfig({}))
  const [baseline, setBaseline] = useState<AiGlobalConfig>(() => normalizeGlobalConfig({}))
  const [agentKeys, setAgentKeys] = useState<string[]>([])
  // Row key -> id of an agent that exists in the saved config (its id can no longer change).
  const [persisted, setPersisted] = useState<Record<string, string>>({})
  const [expanded, setExpanded] = useState<Set<string>>(new Set())
  const [runnerToken, setRunnerToken] = useState('')
  const [newRunnerKey, setNewRunnerKey] = useState('')
  const [initialized, setInitialized] = useState(false)

  const load = (raw: unknown) => {
    const next = normalizeGlobalConfig(raw)
    setForm(next)
    setBaseline(next)
    const keys = next.agents.map(() => nextAgentKey())
    setAgentKeys(keys)
    setPersisted(Object.fromEntries(keys.map((key, index) => [key, next.agents[index].id])))
    setRunnerToken('')
  }

  useEffect(() => {
    if (!configQuery.data || initialized) return
    load(configQuery.data.config)
    setInitialized(true)
  }, [configQuery.data, initialized])

  const dirty =
    initialized &&
    (JSON.stringify(form) !== JSON.stringify(baseline) || runnerToken.trim().length > 0)

  useEffect(() => {
    onDirtyChange(dirty)
    return () => onDirtyChange(false)
  }, [dirty, onDirtyChange])

  const saveMutation = useMutation({
    mutationFn: () =>
      pluginsApi.updateGlobalConfig(
        PLUGIN_ID,
        serializeGlobalConfig(form, baseline, providersByKey, runnerToken),
      ),
    onSuccess: (response) => {
      queryClient.setQueryData(pluginKeys.globalConfig(PLUGIN_ID), response)
      void queryClient.invalidateQueries({ queryKey: aiKeys.all })
      void queryClient.invalidateQueries({ queryKey: chatKeys.projects() })
      load(response.config)
      toast.success(t('saved'))
    },
    onError: (error) => toast.error(errorMessage(error, t('saveFailed'))),
  })

  const save = () => {
    const problem = validateGlobalConfig(form, providersByKey)
    if (problem) {
      const agent = problem.agentIndex === null ? undefined : form.agents[problem.agentIndex]
      if (problem.agentIndex !== null) {
        const key = agentKeys[problem.agentIndex]
        setExpanded((current) => new Set(current).add(key))
      }
      toast.error(
        agent
          ? t('validation.agentPrefix', { name: agent.name || agent.id || '#' + (problem.agentIndex! + 1) })
          : t('validation.title'),
        t(`validation.${problem.code}`),
      )
      return
    }
    saveMutation.mutate()
  }

  if (configQuery.isPending) return <Loading className="py-12" />
  if (configQuery.isError) {
    return (
      <Alert tone="error" title={t('loadFailed')}>
        {errorMessage(configQuery.error)}
      </Alert>
    )
  }

  const execution = form.execution
  const updateExecution = (patch: Partial<ExecutionConfig>) =>
    setForm((current) => ({ ...current, execution: { ...current.execution, ...patch } }))

  const updateAgent = (index: number, next: GlobalAgentConfig) =>
    setForm((current) => ({
      ...current,
      agents: current.agents.map((item, position) => (position === index ? next : item)),
    }))

  const addAgent = () => {
    const agent = createAgent(
      providers[0],
      form.agents.map((item) => item.id),
      form.execution.runners,
    )
    const key = nextAgentKey()
    setForm((current) => ({ ...current, agents: [...current.agents, agent] }))
    setAgentKeys((current) => [...current, key])
    setExpanded((current) => new Set(current).add(key))
  }

  const addExtraRunner = () => {
    const cleanKey = newRunnerKey.trim().toLowerCase()
    if (!cleanKey) return
    if (cleanKey in execution.runners || cleanKey === 'default') {
      toast.error(t('validation.title'), t('validation.extraRunnerKeyInvalid'))
      return
    }
    updateExecution({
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
    updateExecution({
      runners: {
        ...execution.runners,
        [runnerKey]: { ...current, ...patch },
      },
    })
  }

  const removeExtraRunner = (runnerKey: string) => {
    const usedBy = form.agents.filter((agent) => agent.runner === runnerKey)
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
    updateExecution({ runners: nextRunners })
  }

  const removeAgent = async (index: number) => {
    const agent = form.agents[index]
    const confirmed = await confirm({
      title: t('agent.removeConfirmTitle'),
      description: t('agent.removeConfirmDescription', { name: agent.name || agent.id }),
      confirmText: t('agent.remove'),
      destructive: true,
    })
    if (!confirmed) return
    setForm((current) => ({
      ...current,
      agents: current.agents.filter((_, position) => position !== index),
    }))
    setAgentKeys((current) => current.filter((_, position) => position !== index))
  }

  const savedAgents = new Map(baseline.agents.map((agent) => [agent.id, agent]))
  const allIds = form.agents.map((agent) => agent.id)
  const savedToken = baseline.execution.runner_token

  return (
    <div className="flex flex-col gap-6">
      <Panel className="p-5">
        <FieldGroup title={t('execution.title')} description={t('execution.description')}>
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
              onChange={(mode) => updateExecution({ mode })}
            />
          </Field>
          {execution.mode === 'local' && (
            <Alert tone="warning" title={t('execution.localWarningTitle')}>
              {t('execution.localWarning')}
            </Alert>
          )}
          {execution.mode === 'remote_runner' && (
            <>
              <div className="grid grid-cols-1 gap-4 md:grid-cols-2">
                <Field label={t('execution.runnerUrl')} required hint={t('execution.runnerUrlHint')}>
                  <Input
                    value={execution.runner_url}
                    placeholder="http://ai-agent-runner:8790"
                    onChange={(event) => updateExecution({ runner_url: event.target.value })}
                  />
                </Field>
                <SecretField
                  label={t('execution.runnerToken')}
                  value={runnerToken}
                  masked={savedToken || undefined}
                  onChange={setRunnerToken}
                />
              </div>
              <div className="flex flex-col gap-3 rounded-lg bg-background-section p-3">
                <div className="flex flex-wrap items-center justify-between gap-2">
                  <div className="flex flex-col gap-0.5">
                    <span className="text-text-secondary system-xs-medium">
                      {t('execution.extraRunners')}
                    </span>
                    <span className="text-text-tertiary system-xs-regular">
                      {t('execution.extraRunnersHint')}
                    </span>
                  </div>
                  <div className="flex items-center gap-2">
                    <Input
                      className="w-36"
                      value={newRunnerKey}
                      placeholder="vpn"
                      onChange={(event) => setNewRunnerKey(event.target.value)}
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
                {Object.entries(execution.runners).map(([runnerKey, runnerEntry]) => (
                  <div
                    key={runnerKey}
                    className="grid grid-cols-1 items-end gap-3 rounded-lg border-[0.5px] border-divider-regular bg-components-panel-bg p-3 md:grid-cols-[120px_1fr_2fr_auto_auto]"
                  >
                    <Field label={t('execution.extraRunnerKey')}>
                      <Input value={runnerKey} readOnly />
                    </Field>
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
                    <IconButton
                      variant="destructive"
                      icon="icon-[ri--delete-bin-line]"
                      label={t('common.remove')}
                      onClick={() => removeExtraRunner(runnerKey)}
                    />
                  </div>
                ))}
              </div>
            </>
          )}
          <div className="grid grid-cols-1 gap-4 md:grid-cols-2">
            <Field label={t('execution.defaultTimeout')} hint={t('execution.secondsHint')}>
              <NumberInput
                value={execution.default_timeout_seconds}
                min={1}
                onChange={(default_timeout_seconds) => updateExecution({ default_timeout_seconds })}
              />
            </Field>
            <Field label={t('execution.maxTimeout')} hint={t('execution.maxTimeoutHint')}>
              <NumberInput
                value={execution.max_timeout_seconds}
                min={1}
                onChange={(max_timeout_seconds) => updateExecution({ max_timeout_seconds })}
              />
            </Field>
            <Field label={t('execution.maxConcurrency')} hint={t('execution.maxConcurrencyHint')}>
              <NumberInput
                value={execution.max_concurrency}
                min={1}
                onChange={(max_concurrency) => updateExecution({ max_concurrency })}
              />
            </Field>
            <Field label={t('execution.maxRunsPerUser')} hint={t('execution.maxRunsPerUserHint')}>
              <NumberInput
                value={execution.max_runs_per_user}
                min={1}
                onChange={(max_runs_per_user) => updateExecution({ max_runs_per_user })}
              />
            </Field>
          </div>
          <Field label={t('execution.workspaceRoot')} hint={t('execution.workspaceRootHint')}>
            <Input
              value={execution.workspace_root}
              placeholder="/data/workspaces"
              onChange={(event) => updateExecution({ workspace_root: event.target.value })}
            />
          </Field>
        </FieldGroup>
      </Panel>

      <div className="flex flex-col gap-3">
        <div className="flex items-center justify-between gap-4">
          <div className="flex min-w-0 flex-col gap-0.5">
            <span className="text-text-primary system-md-semibold">{t('agents.title')}</span>
            <span className="text-text-tertiary system-xs-regular">{t('agents.description')}</span>
          </div>
          <Button
            variant="secondary-accent"
            disabled={providers.length === 0}
            onClick={addAgent}
          >
            <span className="icon-[ri--add-line] size-4" />
            {t('agents.add')}
          </Button>
        </div>
        {providersQuery.isError && (
          <Alert tone="error" title={t('agents.providersFailed')}>
            {errorMessage(providersQuery.error)}
          </Alert>
        )}
        {providersQuery.isSuccess && providers.length === 0 && (
          <Alert tone="warning" title={t('agents.noProvidersTitle')}>
            {t('agents.noProviders')}
          </Alert>
        )}
        {form.agents.length === 0 ? (
          <Panel>
            <EmptyState
              icon="icon-[ri--robot-2-line]"
              title={t('agents.empty')}
              description={t('agents.emptyHint')}
            />
          </Panel>
        ) : (
          form.agents.map((agent, index) => {
            const key = agentKeys[index]
            return (
              <AgentEditorCard
                key={key}
                agent={agent}
                saved={persisted[key] ? savedAgents.get(persisted[key]) : undefined}
                providers={providers}
                runners={execution.runners}
                allIds={allIds}
                unsaved={dirty}
                expanded={expanded.has(key)}
                onToggle={() =>
                  setExpanded((current) => {
                    const next = new Set(current)
                    if (next.has(key)) next.delete(key)
                    else next.add(key)
                    return next
                  })
                }
                onChange={(next) => updateAgent(index, next)}
                onRemove={() => void removeAgent(index)}
              />
            )
          })
        )}
      </div>

      <SaveBar dirty={dirty} loading={saveMutation.isPending} label={t('save')} onSave={save} />
    </div>
  )
}
