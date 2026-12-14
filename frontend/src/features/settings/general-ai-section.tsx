import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { useEffect, useMemo, useState } from 'react'
import { useTranslation } from 'react-i18next'
import {
  Alert,
  Badge,
  Button,
  EmptyState,
  Loading,
  Panel,
  SaveBar,
  SearchInput,
  Select,
  Tabs,
  confirm,
  errorMessage,
  pluginKeys,
  pluginsApi,
  toast,
  type PluginGeneralSettingsSectionProps,
} from '@tasknexus/plugin-sdk'
import {
  aiApi,
  aiKeys,
  providerMap,
  useProviders,
  type AgentAuthStatusResult,
  type AgentCheckResult,
} from '@/service/ai'
import { chatKeys } from '@/service/chat'
import { AddAgentDialog } from './add-agent-dialog'
import { AgentCard } from './agent-card'
import { AgentEditorDrawer, type AgentDrawerTab } from './agent-editor-drawer'
import { AuthLoginDialog } from './auth-login-dialog'
import {
  normalizeGlobalConfig,
  serializeGlobalConfig,
  validateGlobalConfig,
  type AiGlobalConfig,
  type ExecutionConfig,
  type GlobalAgentConfig,
} from './config'
import { ExecutionSettingsPanel } from './execution-settings-panel'

const PLUGIN_ID = 'ai'

type SettingsTab = 'agents' | 'execution'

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

  const [activeTab, setActiveTab] = useState<SettingsTab>('agents')
  const [form, setForm] = useState<AiGlobalConfig>(() => normalizeGlobalConfig({}))
  const [baseline, setBaseline] = useState<AiGlobalConfig>(() => normalizeGlobalConfig({}))
  const [agentKeys, setAgentKeys] = useState<string[]>([])
  const [persisted, setPersisted] = useState<Record<string, string>>({})
  const [runnerToken, setRunnerToken] = useState('')
  const [initialized, setInitialized] = useState(false)

  const [searchQuery, setSearchQuery] = useState('')
  const [providerFilter, setProviderFilter] = useState('')
  const [addDialogOpen, setAddDialogOpen] = useState(false)
  const [editingKey, setEditingKey] = useState<string | null>(null)
  const [drawerInitialTab, setDrawerInitialTab] = useState<AgentDrawerTab>('basic')
  const [loginAgentId, setLoginAgentId] = useState<string | null>(null)

  const [authStatusByAgentId, setAuthStatusByAgentId] = useState<Record<string, AgentAuthStatusResult>>({})
  const [checkResultByAgentId, setCheckResultByAgentId] = useState<Record<string, AgentCheckResult>>({})
  const [checkingAgentId, setCheckingAgentId] = useState<string | null>(null)

  const load = (raw: unknown, preserveKeyOrder?: { previousIds: string[]; previousKeys: string[] }) => {
    const next = normalizeGlobalConfig(raw)
    setForm(next)
    setBaseline(next)
    const keys = next.agents.map((agent) => {
      if (preserveKeyOrder) {
        const prevIndex = preserveKeyOrder.previousIds.indexOf(agent.id)
        if (prevIndex >= 0 && preserveKeyOrder.previousKeys[prevIndex]) {
          return preserveKeyOrder.previousKeys[prevIndex]
        }
      }
      return nextAgentKey()
    })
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
      const previousIds = form.agents.map((agent) => agent.id)
      const previousKeys = [...agentKeys]
      queryClient.setQueryData(pluginKeys.globalConfig(PLUGIN_ID), response)
      void queryClient.invalidateQueries({ queryKey: aiKeys.all })
      void queryClient.invalidateQueries({ queryKey: chatKeys.projects() })
      load(response.config, { previousIds, previousKeys })
      toast.success(t('saved'))
    },
    onError: (error) => toast.error(errorMessage(error, t('saveFailed'))),
  })

  const checkMutation = useMutation({
    mutationFn: (agentId: string) => aiApi.checkAgent({ agent_id: agentId }),
    onMutate: (agentId) => setCheckingAgentId(agentId),
    onSuccess: (result, agentId) => {
      setCheckResultByAgentId((previous) => ({ ...previous, [agentId]: result }))
      if (result.auth_status) {
        setAuthStatusByAgentId((previous) => ({ ...previous, [agentId]: result.auth_status! }))
      }
    },
    onError: (error, agentId) => {
      setCheckResultByAgentId((previous) => ({
        ...previous,
        [agentId]: { ok: false, version: '', error: errorMessage(error) },
      }))
    },
    onSettled: () => setCheckingAgentId(null),
  })

  const validateAndReport = () => {
    const problem = validateGlobalConfig(form, providersByKey)
    if (!problem) return true
    if (problem.agentIndex === null) {
      setActiveTab('execution')
      toast.error(t('validation.title'), t(`validation.${problem.code}`))
      return false
    }
    const agent = form.agents[problem.agentIndex]
    const key = agentKeys[problem.agentIndex]
    setActiveTab('agents')
    setEditingKey(key)
    setDrawerInitialTab(
      problem.code.startsWith('credentials')
        ? 'auth'
        : problem.code.startsWith('env')
          ? 'advanced'
          : 'basic',
    )
    toast.error(
      t('validation.agentPrefix', { name: agent.name || agent.id || '#' + (problem.agentIndex + 1) }),
      t(`validation.${problem.code}`),
    )
    return false
  }

  const save = () => {
    if (!validateAndReport()) return
    saveMutation.mutate()
  }

  const saveThenOpenBrowserLogin = async (agent: GlobalAgentConfig, isSaved: boolean) => {
    if (!isSaved || dirty) {
      if (!validateAndReport()) return
      try {
        await saveMutation.mutateAsync()
      } catch {
        return
      }
    }
    setLoginAgentId(agent.id)
  }

  const checkAgent = (agent: GlobalAgentConfig, isSaved: boolean) => {
    if (!isSaved || dirty) {
      toast.warning(t('agent.checkSaveFirst'))
      return
    }
    checkMutation.mutate(agent.id)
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

  const handleCreateAgent = (agent: GlobalAgentConfig, initialTab: 'basic' | 'auth') => {
    const key = nextAgentKey()
    setForm((current) => ({ ...current, agents: [...current.agents, agent] }))
    setAgentKeys((current) => [...current, key])
    setDrawerInitialTab(initialTab)
    setEditingKey(key)
  }

  const removeAgent = async (index: number) => {
    const agent = form.agents[index]
    const key = agentKeys[index]
    const confirmed = await confirm({
      title: t('agent.removeConfirmTitle'),
      description: t('agent.removeConfirmDescription', { name: agent.name || agent.id }),
      confirmText: t('agent.remove'),
      destructive: true,
    })
    if (!confirmed) return
    if (editingKey === key) setEditingKey(null)
    setForm((current) => ({
      ...current,
      agents: current.agents.filter((_, position) => position !== index),
    }))
    setAgentKeys((current) => current.filter((_, position) => position !== index))
  }

  const savedAgents = new Map(baseline.agents.map((agent) => [agent.id, agent]))
  const allIds = form.agents.map((agent) => agent.id)
  const savedToken = baseline.execution.runner_token
  const enabledCount = form.agents.filter((agent) => agent.enabled).length
  const extraRunnerCount = Object.keys(execution.runners).length

  const normalizedQuery = searchQuery.trim().toLowerCase()
  const filteredAgents = form.agents
    .map((agent, index) => ({ agent, index, key: agentKeys[index] }))
    .filter(({ agent }) => {
      if (providerFilter && agent.provider !== providerFilter) return false
      if (!normalizedQuery) return true
      const providerName = providersByKey.get(agent.provider)?.display_name?.toLowerCase() ?? ''
      return (
        agent.name.toLowerCase().includes(normalizedQuery) ||
        agent.id.toLowerCase().includes(normalizedQuery) ||
        agent.provider.toLowerCase().includes(normalizedQuery) ||
        providerName.includes(normalizedQuery)
      )
    })

  const editingIndex = editingKey ? agentKeys.indexOf(editingKey) : -1
  const editingAgent = editingIndex >= 0 ? form.agents[editingIndex] : null
  const editingSaved =
    editingKey && persisted[editingKey] ? savedAgents.get(persisted[editingKey]) : undefined

  const loginAgent = loginAgentId ? form.agents.find((item) => item.id === loginAgentId) ?? null : null
  const loginProvider = loginAgent ? providersByKey.get(loginAgent.provider) : undefined

  const providerFilterOptions = [
    { value: '', label: t('overview.filterProvider') },
    ...providers.map((item) => ({
      value: item.provider,
      label: item.display_name || item.provider,
    })),
  ]

  return (
    <div className="flex flex-col gap-5">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <Tabs<SettingsTab>
          value={activeTab}
          onChange={setActiveTab}
          className="grow"
          items={[
            {
              value: 'agents',
              label: t('tabs.agents'),
              icon: 'icon-[ri--robot-2-line]',
              badge: <Badge tone="gray">{form.agents.length}</Badge>,
            },
            {
              value: 'execution',
              label: t('tabs.execution'),
              icon: 'icon-[ri--server-line]',
              badge:
                extraRunnerCount > 0 ? (
                  <Badge tone="blue">{extraRunnerCount + 1}</Badge>
                ) : undefined,
            },
          ]}
        />
      </div>

      {activeTab === 'agents' && (
        <div className="flex flex-col gap-4">
          <Panel className="flex flex-wrap items-center justify-between gap-3 p-4">
            <div className="flex flex-wrap items-center gap-3">
              <div className="flex items-center gap-2 text-text-primary system-sm-semibold">
                <span className="icon-[ri--sparkling-2-line] size-4 text-text-accent" />
                <span className="tabular-nums">
                  {t('overview.enabledSummary', { enabled: enabledCount, total: form.agents.length })}
                </span>
              </div>
              <Badge tone="gray">
                {t('overview.runnerSummary', {
                  mode:
                    execution.mode === 'remote_runner'
                      ? t('execution.modeRemote')
                      : t('execution.modeLocal'),
                  extraCount: extraRunnerCount,
                })}
              </Badge>
            </div>
            <div className="flex flex-wrap items-center gap-2">
              {form.agents.length > 0 && (
                <>
                  <SearchInput
                    size="small"
                    className="w-52"
                    value={searchQuery}
                    placeholder={t('overview.searchPlaceholder')}
                    onChange={setSearchQuery}
                  />
                  <div className="w-40">
                    <Select
                      size="small"
                      value={providerFilter}
                      options={providerFilterOptions}
                      onChange={setProviderFilter}
                    />
                  </div>
                </>
              )}
              <Button
                variant="primary"
                size="small"
                disabled={providers.length === 0}
                onClick={() => setAddDialogOpen(true)}
              >
                <span className="icon-[ri--add-line] size-4" />
                {t('agents.add')}
              </Button>
            </div>
          </Panel>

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
            <Panel className="py-6">
              <EmptyState
                icon="icon-[ri--robot-2-line]"
                title={t('agents.empty')}
                description={t('agents.emptyHint')}
                action={
                  providers.length > 0 ? (
                    <Button variant="primary" onClick={() => setAddDialogOpen(true)}>
                      <span className="icon-[ri--add-line] size-4" />
                      {t('overview.addFirst')}
                    </Button>
                  ) : undefined
                }
              />
            </Panel>
          ) : filteredAgents.length === 0 ? (
            <Panel className="py-6">
              <EmptyState
                icon="icon-[ri--search-line]"
                title={t('overview.noMatches')}
                description={t('overview.noMatchesHint')}
                action={
                  <Button
                    size="small"
                    onClick={() => {
                      setSearchQuery('')
                      setProviderFilter('')
                    }}
                  >
                    {t('overview.clearFilter')}
                  </Button>
                }
              />
            </Panel>
          ) : (
            <div className="flex flex-col gap-3">
              {filteredAgents.map(({ agent, index, key }) => {
                const saved = persisted[key] ? savedAgents.get(persisted[key]) : undefined
                return (
                  <AgentCard
                    key={key}
                    agent={agent}
                    saved={saved}
                    provider={providersByKey.get(agent.provider)}
                    runners={execution.runners}
                    authStatus={authStatusByAgentId[agent.id]}
                    checkResult={checkResultByAgentId[agent.id]}
                    checking={checkingAgentId === agent.id}
                    onToggleEnabled={(enabled) => updateAgent(index, { ...agent, enabled })}
                    onConfigure={() => {
                      setDrawerInitialTab('basic')
                      setEditingKey(key)
                    }}
                    onOpenBrowserLogin={() => void saveThenOpenBrowserLogin(agent, Boolean(saved))}
                    onCheck={() => checkAgent(agent, Boolean(saved))}
                    onRemove={() => void removeAgent(index)}
                  />
                )
              })}
            </div>
          )}
        </div>
      )}

      {activeTab === 'execution' && (
        <ExecutionSettingsPanel
          execution={execution}
          savedToken={savedToken}
          runnerToken={runnerToken}
          agents={form.agents}
          unsaved={dirty}
          onRunnerTokenChange={setRunnerToken}
          onUpdateExecution={updateExecution}
        />
      )}

      <AddAgentDialog
        open={addDialogOpen}
        providers={providers}
        existingIds={allIds}
        runners={execution.runners}
        onOpenChange={setAddDialogOpen}
        onCreate={handleCreateAgent}
      />

      <AgentEditorDrawer
        open={Boolean(editingAgent)}
        initialTab={drawerInitialTab}
        agent={editingAgent}
        saved={editingSaved}
        providers={providers}
        runners={execution.runners}
        allIds={allIds}
        unsaved={dirty}
        saving={saveMutation.isPending}
        authStatus={editingAgent ? authStatusByAgentId[editingAgent.id] : undefined}
        checkResult={editingAgent ? checkResultByAgentId[editingAgent.id] : undefined}
        checking={Boolean(editingAgent && checkingAgentId === editingAgent.id)}
        onOpenChange={(open) => {
          if (!open) setEditingKey(null)
        }}
        onChange={(next) => {
          if (editingIndex >= 0) updateAgent(editingIndex, next)
        }}
        onSave={save}
        onSaveAndLogin={() => {
          if (editingAgent) void saveThenOpenBrowserLogin(editingAgent, Boolean(editingSaved))
        }}
        onCheck={() => {
          if (editingAgent) checkAgent(editingAgent, Boolean(editingSaved))
        }}
        onAuthStatusUpdated={(agentId, result) =>
          setAuthStatusByAgentId((previous) => ({ ...previous, [agentId]: result }))
        }
      />

      <AuthLoginDialog
        open={Boolean(loginAgent)}
        agent={loginAgent}
        provider={loginProvider}
        onOpenChange={(open) => {
          if (!open) setLoginAgentId(null)
        }}
        onCompleted={(agentId, authStatus) => {
          if (authStatus) {
            setAuthStatusByAgentId((previous) => ({ ...previous, [agentId]: authStatus }))
          }
          void queryClient.invalidateQueries({ queryKey: aiKeys.models(agentId, null) })
          void queryClient.invalidateQueries({ queryKey: aiKeys.authStatus(agentId) })
        }}
      />

      <SaveBar dirty={dirty} loading={saveMutation.isPending} label={t('save')} onSave={save} />
    </div>
  )
}
