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
import { aiApi, aiKeys, providerMap, useProviders } from '@/service/ai'
import { chatKeys } from '@/service/chat'
import { AddAgentDialog } from './add-agent-dialog'
import { AgentCard } from './agent-card'
import { AgentEditorDrawer, type AgentDrawerTab } from './agent-editor-drawer'
import { AuthLoginDialog, type AuthLoginTarget } from './auth-login-dialog'
import {
  normalizeGlobalConfig,
  serializeGlobalConfig,
  validateGlobalConfig,
  type AiGlobalConfig,
  type ExecutionConfig,
  type GlobalAgentConfig,
} from './config'
import { ExecutionSettingsPanel } from './execution-settings-panel'
import { MachineAccountsSection } from './machine-accounts-section'

const PLUGIN_ID = 'ai'

type SettingsTab = 'agents' | 'accounts' | 'execution'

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
  const [loginTarget, setLoginTarget] = useState<AuthLoginTarget | null>(null)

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

  const loginProvider = loginTarget ? providersByKey.get(loginTarget.providerKey) : undefined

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
              value: 'accounts',
              label: t('tabs.accounts'),
              icon: 'icon-[ri--shield-keyhole-line]',
              badge: clientAgents.length > 0 ? <Badge tone="blue">{clientAgents.length}</Badge> : undefined,
            },
            {
              value: 'execution',
              label: t('tabs.execution'),
              icon: 'icon-[ri--server-line]',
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
                {t('overview.agentPoolSummary', { count: clientAgents.length })}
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

      {activeTab === 'accounts' && (
        <MachineAccountsSection
          providers={providers}
          clientAgents={clientAgents}
          onOpenLogin={setLoginTarget}
        />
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

      <AuthLoginDialog
        open={Boolean(loginTarget)}
        target={loginTarget}
        provider={loginProvider}
        onOpenChange={(open) => {
          if (!open) setLoginTarget(null)
        }}
        onCompleted={() => {
          void queryClient.invalidateQueries({ queryKey: aiKeys.machineAccounts() })
        }}
      />

      <SaveBar dirty={dirty} loading={saveMutation.isPending} label={t('save')} onSave={save} />
    </div>
  )
}
