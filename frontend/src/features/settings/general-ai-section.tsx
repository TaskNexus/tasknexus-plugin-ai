import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { useEffect, useMemo, useState } from 'react'
import { useTranslation } from 'react-i18next'
import { useNavigate } from 'react-router'
import {
  Alert,
  Badge,
  Button,
  EmptyState,
  Panel,
  ResourceToolbar,
  SaveBar,
  Select,
  SettingsQueryGuard,
  Tabs,
  confirm,
  errorMessage,
  pluginKeys,
  pluginsApi,
  toast,
  type PluginGeneralSettingsSectionProps,
} from '@tasknexus/plugin-sdk'
import { aiApi, aiKeys, providerMap, useProviders } from '@/service/ai'
import { chatKeys } from '@/service/chat'
import { AddAgentDialog } from './add-agent-dialog'
import { AgentCard } from './agent-card'
import { AgentEditorDrawer, type AgentDrawerTab } from './agent-editor-drawer'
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
  const navigate = useNavigate()
  const queryClient = useQueryClient()
  const configQuery = useQuery({
    queryKey: pluginKeys.globalConfig(PLUGIN_ID),
    queryFn: () => pluginsApi.getGlobalConfig(PLUGIN_ID),
  })
  const providersQuery = useProviders()
  const clientAgentsQuery = useQuery({
    queryKey: aiKeys.machineAccountAgents(null),
    queryFn: () => aiApi.machineAccountAgents(null),
  })
  const providers = useMemo(
    () => (providersQuery.data ?? []).filter((item) => item.enabled !== false),
    [providersQuery.data],
  )
  const providersByKey = useMemo(() => providerMap(providersQuery.data), [providersQuery.data])
  const clientAgents = clientAgentsQuery.data ?? []

  const [activeTab, setActiveTab] = useState<SettingsTab>('agents')
  const [form, setForm] = useState<AiGlobalConfig>(() => normalizeGlobalConfig({}))
  const [baseline, setBaseline] = useState<AiGlobalConfig>(() => normalizeGlobalConfig({}))
  const [agentKeys, setAgentKeys] = useState<string[]>([])
  const [persisted, setPersisted] = useState<Record<string, string>>({})
  const [initialized, setInitialized] = useState(false)

  const [searchQuery, setSearchQuery] = useState('')
  const [providerFilter, setProviderFilter] = useState('')
  const [addDialogOpen, setAddDialogOpen] = useState(false)
  const [editingKey, setEditingKey] = useState<string | null>(null)
  const [drawerInitialTab, setDrawerInitialTab] = useState<AgentDrawerTab>('basic')

  const load = (raw: unknown, preserveKeyOrder?: { previousIds: string[]; previousKeys: string[] }) => {
    const next = normalizeGlobalConfig(raw)
    setForm(next)
    setBaseline(next)
    const keys = next.agents.map((agent) => {
      if (preserveKeyOrder) {
        const previousIndex = preserveKeyOrder.previousIds.indexOf(agent.id)
        if (previousIndex >= 0 && preserveKeyOrder.previousKeys[previousIndex]) {
          return preserveKeyOrder.previousKeys[previousIndex]
        }
      }
      return nextAgentKey()
    })
    setAgentKeys(keys)
    setPersisted(Object.fromEntries(keys.map((key, index) => [key, next.agents[index].id])))
  }

  useEffect(() => {
    if (!configQuery.data || initialized) return
    load(configQuery.data.config)
    setInitialized(true)
  }, [configQuery.data, initialized])

  const dirty = initialized && JSON.stringify(form) !== JSON.stringify(baseline)

  useEffect(() => {
    onDirtyChange(dirty)
    return () => onDirtyChange(false)
  }, [dirty, onDirtyChange])

  const saveMutation = useMutation({
    mutationFn: () =>
      pluginsApi.updateGlobalConfig(PLUGIN_ID, serializeGlobalConfig(form, providersByKey)),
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

  const validateAndReport = () => {
    const problem = validateGlobalConfig(form)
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
    setDrawerInitialTab(problem.code.startsWith('env') ? 'advanced' : 'basic')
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

  const reset = () => {
    const previousIds = form.agents.map((agent) => agent.id)
    const previousKeys = [...agentKeys]
    const nextKeys = baseline.agents.map((agent) => {
      const previousIndex = previousIds.indexOf(agent.id)
      if (previousIndex >= 0 && previousKeys[previousIndex]) {
        return previousKeys[previousIndex]
      }
      return nextAgentKey()
    })
    setForm(baseline)
    setAgentKeys(nextKeys)
    setPersisted(Object.fromEntries(nextKeys.map((key, index) => [key, baseline.agents[index].id])))
    if (editingKey && !nextKeys.includes(editingKey)) {
      setEditingKey(null)
    }
  }

  const execution = form.execution
  const updateExecution = (patch: Partial<ExecutionConfig>) =>
    setForm((current) => ({ ...current, execution: { ...current.execution, ...patch } }))

  const updateAgent = (index: number, next: GlobalAgentConfig) =>
    setForm((current) => ({
      ...current,
      agents: current.agents.map((item, position) => (position === index ? next : item)),
    }))

  const handleCreateAgent = (agent: GlobalAgentConfig) => {
    const key = nextAgentKey()
    setForm((current) => ({ ...current, agents: [...current.agents, agent] }))
    setAgentKeys((current) => [...current, key])
    setDrawerInitialTab('basic')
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
  const enabledCount = form.agents.filter((agent) => agent.enabled).length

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

  const providerFilterOptions = [
    { value: '', label: t('overview.filterProvider') },
    ...providers.map((item) => ({
      value: item.provider,
      label: item.display_name || item.provider,
    })),
  ]

  return (
    <SettingsQueryGuard
      isLoading={configQuery.isPending}
      isError={configQuery.isError}
      error={configQuery.error}
      errorTitle={t('loadFailed')}
      onRetry={() => void configQuery.refetch()}
    >
      <div className="flex flex-col gap-5">
        <Tabs<SettingsTab>
          value={activeTab}
          onChange={setActiveTab}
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
            },
          ]}
        />

        {activeTab === 'agents' && (
          <div className="flex flex-col gap-4">
            <ResourceToolbar
              search={form.agents.length > 0 ? searchQuery : undefined}
              onSearchChange={form.agents.length > 0 ? setSearchQuery : undefined}
              searchPlaceholder={t('overview.searchPlaceholder')}
              filters={
                form.agents.length > 0 ? (
                  <div className="w-40">
                    <Select
                      size="small"
                      value={providerFilter}
                      options={providerFilterOptions}
                      onChange={setProviderFilter}
                    />
                  </div>
                ) : undefined
              }
              summary={
                <span className="inline-flex flex-wrap items-center gap-2">
                  <span className="tabular-nums">
                    {t('overview.enabledSummary', { enabled: enabledCount, total: form.agents.length })}
                  </span>
                  <Badge tone="gray">
                    <span className="tabular-nums">
                      {t('overview.agentPoolSummary', { count: clientAgents.length })}
                    </span>
                  </Badge>
                </span>
              }
              actions={
                <>
                  <Button
                    size="small"
                    variant="secondary"
                    onClick={() => void navigate('/client-agents?tab=settings&section=plugin:ai:machine-accounts')}
                  >
                    <span className="icon-[ri--shield-keyhole-line] size-3.5" />
                    {t('accounts.manageInAgents')}
                  </Button>
                  <Button
                    variant="primary"
                    size="small"
                    disabled={providers.length === 0}
                    onClick={() => setAddDialogOpen(true)}
                  >
                    <span className="icon-[ri--add-line] size-4" />
                    {t('agents.add')}
                  </Button>
                </>
              }
            />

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
              <div className="grid grid-cols-1 gap-3.5 xl:grid-cols-2 2xl:grid-cols-3">
                {filteredAgents.map(({ agent, index, key }) => (
                  <AgentCard
                    key={key}
                    agent={agent}
                    provider={providersByKey.get(agent.provider)}
                    onToggleEnabled={(enabled) => updateAgent(index, { ...agent, enabled })}
                    onConfigure={() => {
                      setDrawerInitialTab('basic')
                      setEditingKey(key)
                    }}
                    onRemove={() => void removeAgent(index)}
                  />
                ))}
              </div>
            )}
          </div>
        )}

        {activeTab === 'execution' && (
          <ExecutionSettingsPanel
            execution={execution}
            onUpdateExecution={updateExecution}
          />
        )}

        <AddAgentDialog
          open={addDialogOpen}
          providers={providers}
          existingIds={allIds}
          onOpenChange={setAddDialogOpen}
          onCreate={handleCreateAgent}
        />

        <AgentEditorDrawer
          open={Boolean(editingAgent)}
          initialTab={drawerInitialTab}
          agent={editingAgent}
          saved={editingSaved}
          providers={providers}
          clientAgents={clientAgents}
          allIds={allIds}
          unsaved={dirty}
          saving={saveMutation.isPending}
          onOpenChange={(open) => {
            if (!open) setEditingKey(null)
          }}
          onChange={(next) => {
            if (editingIndex >= 0) updateAgent(editingIndex, next)
          }}
          onSave={save}
        />

        <SaveBar
          dirty={dirty}
          loading={saveMutation.isPending}
          label={t('save')}
          resetLabel={t('common.reset')}
          onSave={save}
          onReset={reset}
        />
      </div>
    </SettingsQueryGuard>
  )
}
