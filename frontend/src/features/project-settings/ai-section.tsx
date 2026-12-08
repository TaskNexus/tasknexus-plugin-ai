import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { useEffect, useMemo, useState } from 'react'
import { useTranslation } from 'react-i18next'
import {
  Alert,
  Badge,
  Button,
  EmptyState,
  Field,
  FieldGroup,
  IconButton,
  Input,
  Loading,
  MultiSelect,
  Panel,
  SaveBar,
  Select,
  Switch,
  cn,
  errorMessage,
  pluginKeys,
  pluginsApi,
  toast,
  type PluginProjectSettingsSectionProps,
} from '@tasknexus/plugin-sdk'
import { agentIconClass } from '@/lib/provider-icons'
import { aiApi, aiKeys, providerMap, useProviders, type ProviderMeta } from '@/service/ai'
import { chatKeys, useChatProjects, type AgentInfo, type KnowledgeDatasetBrief } from '@/service/chat'
import {
  credentialFieldsProblem,
  emptyOverride,
  normalizeProjectConfig,
  projectConfigHints,
  providerCredentialFields,
  serializeProjectConfig,
  workingDirProblem,
  type AgentOverride,
  type AiProjectConfig,
} from '@/features/settings/config'
import { CredentialFieldsEditor, NumberInput } from '@/features/settings/form-controls'
import { PatExamples } from './pat-examples'

const PLUGIN_ID = 'ai'

function hasOverride(override: AgentOverride | undefined) {
  return Boolean(
    override &&
      (override.working_dir.trim() ||
        override.default_model.trim() ||
        override.timeout_seconds > 0 ||
        (override.knowledge_dataset_ids && override.knowledge_dataset_ids.length > 0) ||
        (override.knowledge_retrieval_mode && override.knowledge_retrieval_mode !== 'auto') ||
        Object.values(override.credentials).some((value) => value.trim().length > 0) ||
        Object.keys(override.secret_env).length > 0),
  )
}

function OverrideCard({
  agent,
  provider,
  override,
  savedSecretKeys,
  projectId,
  workspaceRoot,
  maxTimeout,
  knowledgeDatasets,
  onChange,
}: {
  agent: AgentInfo
  provider: ProviderMeta | undefined
  override: AgentOverride
  savedSecretKeys: string[]
  projectId: string
  workspaceRoot: string
  maxTimeout: number
  knowledgeDatasets: KnowledgeDatasetBrief[]
  onChange: (next: AgentOverride) => void
}) {
  const { t } = useTranslation('aiSettings')
  const [open, setOpen] = useState(false)
  const root = workspaceRoot.replace(/\/+$/, '')
  const dirProblem = workingDirProblem(override.working_dir, root, projectId)
  const timeoutTooLong = override.timeout_seconds > maxTimeout
  const supportsModelOverride = agent.supports_model_override !== false
  const configuredModels = agent.available_models ?? []
  const dynamicModelsQuery = useQuery({
    queryKey: aiKeys.models(agent.id, projectId),
    queryFn: () => aiApi.listAgentModels({ agent_id: agent.id, project_id: projectId }),
    enabled: open && supportsModelOverride && configuredModels.length === 0,
    staleTime: 5 * 60_000,
  })
  const discoveredModels = dynamicModelsQuery.data?.models ?? []
  const models = configuredModels.length > 0 ? configuredModels : discoveredModels
  const selectableModels = Array.from(
    new Set([...models, ...(override.default_model ? [override.default_model] : [])]),
  )
  const modelInvalid =
    configuredModels.length > 0 &&
    override.default_model !== '' &&
    !configuredModels.includes(override.default_model)
  const modelLoadError =
    configuredModels.length === 0
      ? dynamicModelsQuery.isError
        ? errorMessage(dynamicModelsQuery.error)
        : dynamicModelsQuery.data?.error || ''
      : ''
  const fields = providerCredentialFields(provider)
  const credentialsInvalid = Boolean(
    credentialFieldsProblem(fields, override.credentials, override.secret_env, savedSecretKeys, {
      requireSecretForUrl: true,
    }),
  )
  const update = (patch: Partial<AgentOverride>) => onChange({ ...override, ...patch })
  const overridden = hasOverride(override)
  const invalid = Boolean(dirProblem) || timeoutTooLong || modelInvalid || credentialsInvalid

  return (
    <div
      className={cn(
        'overflow-hidden rounded-xl border-[0.5px] bg-components-panel-bg',
        invalid ? 'border-state-destructive-border' : 'border-components-panel-border',
      )}
    >
      <button
        type="button"
        aria-expanded={open}
        onClick={() => setOpen(!open)}
        className="flex h-11 w-full items-center gap-2 px-3 text-left hover:bg-state-base-hover"
      >
        <span
          className={cn(
            'icon-[ri--arrow-right-s-line] size-4 shrink-0 text-text-quaternary transition-transform',
            open && 'rotate-90',
          )}
        />
        <span className={cn(agentIconClass(agent.icon), 'size-4 shrink-0')} />
        <span className="min-w-0 truncate text-text-primary system-sm-semibold">
          {agent.name || agent.id}
        </span>
        <span className="truncate text-text-tertiary system-xs-regular">{agent.id}</span>
        <span className="ml-auto flex shrink-0 items-center gap-1.5">
          {!agent.available && (
            <Badge tone="orange" icon="icon-[ri--error-warning-line]">
              {agent.unavailable_reason || t('project.unavailable')}
            </Badge>
          )}
          {overridden && <Badge tone="accent">{t('project.overridden')}</Badge>}
          {invalid && (
            <Badge tone="red" icon="icon-[ri--error-warning-line]">
              {t('project.invalid')}
            </Badge>
          )}
        </span>
      </button>
      {open && (
        <div className="flex flex-col gap-4 border-t-[0.5px] border-divider-regular p-4">
          <div className="grid grid-cols-1 gap-4 md:grid-cols-2">
            <Field
              label={t('project.workingDir')}
              hint={t('project.workingDirHint', { root, projectId })}
              error={dirProblem ? t(`project.workingDirProblem.${dirProblem}`, { root, projectId }) : undefined}
              className="md:col-span-2"
            >
              <Input
                value={override.working_dir}
                invalid={Boolean(dirProblem)}
                placeholder={`${root}/${projectId}/repo`}
                onChange={(event) => update({ working_dir: event.target.value })}
              />
            </Field>
            {supportsModelOverride && (
              <Field
                label={t('project.defaultModel')}
                hint={
                  agent.default_model
                    ? t('project.defaultModelInherit', { model: agent.default_model })
                    : t('project.defaultModelHint')
                }
                error={modelInvalid ? t('project.modelNotAllowed') : modelLoadError || undefined}
              >
                <div className="flex items-center gap-2">
                  <Select
                    className="min-w-0 grow"
                    value={override.default_model}
                    options={[
                      { value: '', label: t('project.inherit') },
                      ...selectableModels.map((model) => ({ value: model, label: model })),
                    ]}
                    onChange={(default_model) => update({ default_model })}
                  />
                  {configuredModels.length === 0 && (
                    <Button
                      size="small"
                      loading={dynamicModelsQuery.isFetching}
                      onClick={() => void dynamicModelsQuery.refetch()}
                    >
                      <span className="icon-[ri--refresh-line] size-3.5" />
                      {t('agent.refreshModels')}
                    </Button>
                  )}
                </div>
              </Field>
            )}
            <Field
              label={t('project.timeout')}
              hint={t('project.timeoutHint', { max: maxTimeout })}
              error={timeoutTooLong ? t('project.timeoutTooLong', { max: maxTimeout }) : undefined}
            >
              <NumberInput
                value={override.timeout_seconds}
                max={maxTimeout}
                invalid={timeoutTooLong}
                onChange={(timeout_seconds) => update({ timeout_seconds })}
              />
            </Field>
            {knowledgeDatasets.length > 0 && (
              <>
                <Field label="默认绑定知识库" hint="新发起对话或自动化调用时默认挂载的知识库列表。">
                  <MultiSelect
                    value={override.knowledge_dataset_ids ?? []}
                    placeholder="选择默认知识库"
                    options={knowledgeDatasets.map((dataset) => ({
                      value: dataset.id,
                      label: dataset.is_shared ? `${dataset.name}（跨项目共享）` : dataset.name,
                    }))}
                    onChange={(knowledge_dataset_ids) => update({ knowledge_dataset_ids })}
                  />
                </Field>
                <Field label="知识检索接入方式" hint="自动模式会在 Agent 支持动态 MCP 时挂载受限知识库 MCP，否则使用上下文预召回注入。">
                  <Select
                    value={override.knowledge_retrieval_mode ?? 'auto'}
                    options={[
                      { value: 'auto', label: '自动选择（推荐）' },
                      { value: 'mcp', label: '受限知识库 MCP 自主检索' },
                      { value: 'inject', label: 'RAG 上下文预召回注入（含引用卡片）' },
                    ]}
                    onChange={(value) =>
                      update({ knowledge_retrieval_mode: value as 'auto' | 'mcp' | 'inject' })
                    }
                  />
                </Field>
              </>
            )}
          </div>
          <div className="flex flex-col gap-3 rounded-lg bg-background-section p-3">
            <div className="flex flex-col gap-0.5">
              <span className="text-text-tertiary system-xs-medium-uppercase">
                {t('project.credentials')}
              </span>
              <span className="text-text-tertiary system-xs-regular">
                {t('project.credentialsHint')}
              </span>
            </div>
            {provider ? (
              <CredentialFieldsEditor
                fields={fields}
                credentials={override.credentials}
                secretEnv={override.secret_env}
                savedSecretKeys={savedSecretKeys}
                requireSecretForUrl
                onChange={({ credentials, secret_env }) => update({ credentials, secret_env })}
              />
            ) : (
              <span className="text-text-destructive system-xs-regular">
                {t('agent.providerDisabledDescription', { provider: agent.provider })}
              </span>
            )}
          </div>
          {overridden && (
            <IconButton
              icon="icon-[ri--arrow-go-back-line]"
              label={t('project.resetOverride')}
              className="self-end"
              onClick={() => onChange(emptyOverride())}
            />
          )}
        </div>
      )}
    </div>
  )
}

export function ProjectAiSection({ projectId, onDirtyChange }: PluginProjectSettingsSectionProps) {
  const { t } = useTranslation('aiSettings')
  const queryClient = useQueryClient()
  const configQuery = useQuery({
    queryKey: pluginKeys.projectConfig(projectId, PLUGIN_ID),
    queryFn: () => pluginsApi.getProjectConfig(projectId, PLUGIN_ID),
    enabled: Boolean(projectId),
  })
  // All global agents (candidates for binding). Falls back to the project's effective agents.
  const agentsQuery = useQuery({
    queryKey: [...aiKeys.agents(null), 'for-project', projectId],
    queryFn: async () => {
      try {
        return await aiApi.agents(null)
      } catch {
        return aiApi.agents(projectId)
      }
    },
    enabled: Boolean(projectId),
  })
  const providersQuery = useProviders()
  const chatProjectsQuery = useChatProjects()
  const projectKnowledgeDatasets = useMemo(() => {
    const matched = (chatProjectsQuery.data ?? []).find((item) => String(item.id) === String(projectId))
    return matched?.knowledge_datasets ?? []
  }, [chatProjectsQuery.data, projectId])
  const providersByKey = useMemo(() => providerMap(providersQuery.data), [providersQuery.data])

  const [form, setForm] = useState<AiProjectConfig>(() => normalizeProjectConfig({}))
  const [baseline, setBaseline] = useState<AiProjectConfig>(() => normalizeProjectConfig({}))
  const [initialized, setInitialized] = useState(false)

  useEffect(() => {
    if (!configQuery.data || initialized) return
    const next = normalizeProjectConfig(configQuery.data.config)
    setForm(next)
    setBaseline(next)
    setInitialized(true)
  }, [configQuery.data, initialized])

  const dirty = initialized && JSON.stringify(form) !== JSON.stringify(baseline)

  useEffect(() => {
    onDirtyChange(dirty)
    return () => onDirtyChange(false)
  }, [dirty, onDirtyChange])

  const allAgents = useMemo(() => agentsQuery.data ?? [], [agentsQuery.data])
  const hints = projectConfigHints(configQuery.data?.config)
  const effectiveAgents = form.inherit_global_agents
    ? allAgents
    : allAgents.filter((agent) => form.bound_agent_ids.includes(agent.id))
  const secretKeysFor = (agentId: string) => {
    const agent = allAgents.find((item) => item.id === agentId)
    const provider = agent ? providersByKey.get(agent.provider) : undefined
    if (!provider) return undefined
    return providerCredentialFields(provider)
      .filter((field) => field.type === 'secret')
      .map((field) => field.key)
  }
  const credentialKeysFor = (agentId: string) => {
    const agent = allAgents.find((item) => item.id === agentId)
    const provider = agent ? providersByKey.get(agent.provider) : undefined
    if (!provider) return undefined
    return providerCredentialFields(provider)
      .filter((field) => field.type !== 'secret')
      .map((field) => field.key)
  }

  const saveMutation = useMutation({
    mutationFn: () =>
      pluginsApi.updateProjectConfig(
        projectId,
        PLUGIN_ID,
        serializeProjectConfig(form, baseline, {
          knownAgentIds: agentsQuery.isSuccess ? allAgents.map((agent) => agent.id) : undefined,
          secretKeysFor,
          credentialKeysFor,
        }),
      ),
    onSuccess: (response) => {
      queryClient.setQueryData(pluginKeys.projectConfig(projectId, PLUGIN_ID), response)
      void queryClient.invalidateQueries({ queryKey: chatKeys.projects() })
      void queryClient.invalidateQueries({ queryKey: aiKeys.all })
      const next = normalizeProjectConfig(response.config)
      setForm(next)
      setBaseline(next)
      toast.success(t('saved'))
    },
    onError: (error) => toast.error(errorMessage(error, t('saveFailed'))),
  })

  if (configQuery.isPending || agentsQuery.isPending) return <Loading className="py-12" />
  if (configQuery.isError) {
    return (
      <Alert tone="error" title={t('loadFailed')}>
        {errorMessage(configQuery.error)}
      </Alert>
    )
  }

  const root = hints.workspace_root.replace(/\/+$/, '')
  const save = () => {
    for (const agent of effectiveAgents) {
      const override = form.agent_overrides[agent.id]
      if (!override) continue
      const models = agent.available_models ?? []
      const fields = providerCredentialFields(providersByKey.get(agent.provider))
      const savedSecretKeys = Object.keys(baseline.agent_overrides[agent.id]?.secret_env ?? {})
      const credentialProblem = credentialFieldsProblem(
        fields,
        override.credentials,
        override.secret_env,
        savedSecretKeys,
        { requireSecretForUrl: true },
      )
      if (
        workingDirProblem(override.working_dir, root, projectId) ||
        override.timeout_seconds > hints.max_timeout_seconds ||
        (models.length > 0 && override.default_model && !models.includes(override.default_model)) ||
        credentialProblem
      ) {
        toast.error(
          t('validation.title'),
          credentialProblem
            ? t(`validation.credentials.${credentialProblem}`)
            : t('project.fixOverride', { name: agent.name || agent.id }),
        )
        return
      }
    }
    saveMutation.mutate()
  }

  const defaultMissing =
    form.default_agent_id !== '' &&
    !effectiveAgents.some((agent) => agent.id === form.default_agent_id)
  const updateOverride = (agentId: string, next: AgentOverride) =>
    setForm((current) => ({
      ...current,
      agent_overrides: { ...current.agent_overrides, [agentId]: next },
    }))

  return (
    <div className="flex flex-col gap-6">
      {agentsQuery.isError && (
        <Alert tone="error" title={t('project.agentsFailed')}>
          {errorMessage(agentsQuery.error)}
        </Alert>
      )}
      <Panel className="p-5">
        <FieldGroup title={t('project.bindingTitle')} description={t('project.bindingDescription')}>
          <div className="flex items-center justify-between gap-4">
            <div className="flex min-w-0 flex-col gap-0.5">
              <span className="text-text-primary system-sm-medium">
                {t('project.inheritGlobal')}
              </span>
              <span className="text-text-tertiary system-xs-regular">
                {t('project.inheritHint')}
              </span>
            </div>
            <Switch
              checked={form.inherit_global_agents}
              onChange={(inherit_global_agents) =>
                setForm((current) => ({ ...current, inherit_global_agents }))
              }
            />
          </div>
          {!form.inherit_global_agents && (
            <Field label={t('project.boundAgents')} hint={t('project.boundAgentsHint')}>
              <MultiSelect
                value={form.bound_agent_ids}
                placeholder={t('project.boundAgentsPlaceholder')}
                options={allAgents.map((agent) => ({
                  value: agent.id,
                  label: agent.name || agent.id,
                  icon: agentIconClass(agent.icon),
                  description: agent.provider_display_name || agent.provider,
                }))}
                onChange={(bound_agent_ids) =>
                  setForm((current) => ({ ...current, bound_agent_ids }))
                }
              />
            </Field>
          )}
          <Field
            label={t('project.defaultAgent')}
            hint={t('project.defaultAgentHint')}
            error={defaultMissing ? t('project.defaultAgentMissing') : undefined}
          >
            <Select
              value={form.default_agent_id}
              options={[
                { value: '', label: t('project.defaultAgentAuto') },
                ...effectiveAgents.map((agent) => ({
                  value: agent.id,
                  label: agent.name || agent.id,
                  icon: agentIconClass(agent.icon),
                })),
                ...(defaultMissing
                  ? [{ value: form.default_agent_id, label: form.default_agent_id, disabled: true }]
                  : []),
              ]}
              onChange={(default_agent_id) =>
                setForm((current) => ({ ...current, default_agent_id }))
              }
            />
          </Field>
        </FieldGroup>
      </Panel>

      <Panel className="p-5">
        <FieldGroup
          title={t('project.overridesTitle')}
          description={t('project.overridesDescription')}
        >
          {effectiveAgents.length === 0 ? (
            <EmptyState
              icon="icon-[ri--robot-2-line]"
              title={t('project.noAgents')}
              description={
                allAgents.length === 0 ? t('project.noGlobalAgents') : t('project.noBoundAgents')
              }
            />
          ) : (
            <div className="flex flex-col gap-2">
              {effectiveAgents.map((agent) => (
                <OverrideCard
                  key={agent.id}
                  agent={agent}
                  provider={providersByKey.get(agent.provider)}
                  override={form.agent_overrides[agent.id] ?? emptyOverride()}
                  savedSecretKeys={Object.keys(baseline.agent_overrides[agent.id]?.secret_env ?? {})}
                  projectId={projectId}
                  workspaceRoot={root}
                  maxTimeout={hints.max_timeout_seconds}
                  knowledgeDatasets={projectKnowledgeDatasets}
                  onChange={(next) => updateOverride(agent.id, next)}
                />
              ))}
            </div>
          )}
        </FieldGroup>
      </Panel>

      <PatExamples
        projectId={projectId}
        agentId={form.default_agent_id || effectiveAgents[0]?.id || '<agent_id>'}
      />

      <SaveBar dirty={dirty} loading={saveMutation.isPending} label={t('save')} onSave={save} />
    </div>
  )
}
