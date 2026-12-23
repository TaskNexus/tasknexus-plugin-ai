import { useMutation } from '@tanstack/react-query'
import { useEffect, useMemo, useState } from 'react'
import { useTranslation } from 'react-i18next'
import {
  Alert,
  Badge,
  Button,
  Drawer,
  EmptyState,
  Field,
  Input,
  MultiSelect,
  Select,
  StatusDot,
  Switch,
  Tabs,
  Textarea,
  cn,
  errorMessage,
} from '@tasknexus/plugin-sdk'
import { agentIconClass } from '@/lib/provider-icons'
import { aiApi, type AiClientAgent, type ProviderMeta } from '@/service/ai'
import {
  agentIdProblem,
  dangerousFields,
  optionValue,
  splitOptionFields,
  type GlobalAgentConfig,
} from './config'
import { EnvEditor, NumberInput, OptionField } from './form-controls'

export type AgentDrawerTab = 'basic' | 'options' | 'advanced'

export type AgentEditorDrawerProps = {
  open: boolean
  initialTab?: AgentDrawerTab
  agent: GlobalAgentConfig | null
  saved: GlobalAgentConfig | undefined
  providers: ProviderMeta[]
  clientAgents: AiClientAgent[]
  allIds: string[]
  unsaved: boolean
  saving?: boolean
  onOpenChange: (open: boolean) => void
  onChange: (next: GlobalAgentConfig) => void
  onSave: () => void
}

export function AgentEditorDrawer({
  open,
  initialTab = 'basic',
  agent,
  saved,
  providers,
  clientAgents,
  allIds,
  unsaved,
  saving = false,
  onOpenChange,
  onChange,
  onSave,
}: AgentEditorDrawerProps) {
  const { t } = useTranslation('aiSettings')
  const [activeTab, setActiveTab] = useState<AgentDrawerTab>(initialTab)
  const [probeAgentId, setProbeAgentId] = useState('')

  const provider = useMemo(
    () => (agent ? providers.find((item) => item.provider === agent.provider) : undefined),
    [agent, providers],
  )
  const providerMissing = Boolean(agent?.provider) && !provider

  useEffect(() => {
    if (!open || !agent) return
    setActiveTab(initialTab)
  }, [open, agent?.id, initialTab])

  const modelsMutation = useMutation({
    mutationFn: () => {
      if (!agent || !probeAgentId) return Promise.resolve({ models: [], source: 'none' as const, error: '' })
      return aiApi.listAgentModels({
        agent_id: saved ? agent.id : '',
        provider: agent.provider,
        executable: agent.executable,
        client_agent_id: Number(probeAgentId),
      })
    },
  })

  if (!agent) {
    return <Drawer open={false} onOpenChange={onOpenChange}>{null}</Drawer>
  }

  const update = (patch: Partial<GlobalAgentConfig>) => onChange({ ...agent, ...patch })
  const idProblem = agentIdProblem(agent.id, allIds)
  const dangers = dangerousFields(agent, provider)
  const { agentFields, runtimeFields } = splitOptionFields(provider)

  const changeProvider = (next: string) => {
    const meta = providers.find((item) => item.provider === next)
    modelsMutation.reset()
    onChange({
      ...agent,
      provider: next,
      default_model: '',
      available_models: [],
      options: {},
      name: agent.name || meta?.display_name || '',
    })
  }

  const updateAvailableModels = (available_models: string[]) => {
    const nextDefault =
      available_models.length > 0 && agent.default_model && !available_models.includes(agent.default_model)
        ? ''
        : agent.default_model
    update({ available_models, default_model: nextDefault })
  }

  const modelsResult = modelsMutation.data
  const discoveredModels = modelsResult?.models ?? []
  const modelsError = modelsMutation.isError
    ? errorMessage(modelsMutation.error)
    : modelsResult?.error || ''
  const availableModelOptions = Array.from(
    new Set([...(provider?.suggested_models ?? []), ...discoveredModels, ...agent.available_models]),
  )
  const defaultModelCandidates = Array.from(
    new Set([
      ...(agent.available_models.length > 0 ? agent.available_models : availableModelOptions),
      ...(agent.default_model ? [agent.default_model] : []),
    ]),
  )

  const providerOptions = [
    ...providers.map((item) => ({
      value: item.provider,
      label: item.display_name || item.provider,
      icon: agentIconClass(item.icon),
    })),
    ...(providerMissing
      ? [
          {
            value: agent.provider,
            label: t('agent.providerDisabledOption', { provider: agent.provider }),
            icon: 'icon-[ri--error-warning-line]',
            disabled: true,
          },
        ]
      : []),
  ]

  return (
    <Drawer
      open={open}
      onOpenChange={onOpenChange}
      width={720}
      title={
        <div className="flex items-center gap-2.5">
          <span className={cn(agentIconClass(provider?.icon), 'size-5 shrink-0 text-text-secondary')} />
          <span className="truncate">{agent.name || agent.id}</span>
          {provider && <Badge tone="gray">{provider.display_name || provider.provider}</Badge>}
          {dangers.length > 0 && (
            <Badge tone="orange" icon="icon-[ri--shield-flash-line]">
              {t('agent.dangerBadge')}
            </Badge>
          )}
        </div>
      }
      description={agent.id}
      actions={
        <Switch
          checked={agent.enabled}
          onChange={(enabled) => update({ enabled })}
          label={<span className="sr-only">{t('agent.enabled')}</span>}
        />
      }
      footer={
        <div className="flex w-full items-center justify-between gap-3">
          <div className="flex items-center gap-2">
            {unsaved && (
              <>
                <StatusDot tone="warning" size="sm" />
                <span className="text-text-tertiary system-xs-regular">{t('drawer.unsavedNotice')}</span>
              </>
            )}
          </div>
          <div className="flex items-center gap-2">
            {unsaved && (
              <Button variant="primary" loading={saving} onClick={onSave}>
                {t('drawer.saveNow')}
              </Button>
            )}
            <Button onClick={() => onOpenChange(false)}>{t('common.done')}</Button>
          </div>
        </div>
      }
    >
      <div className="flex flex-col gap-5">
        {providerMissing && (
          <Alert tone="error" title={t('agent.providerDisabled')}>
            {t('agent.providerDisabledDescription', { provider: agent.provider })}
          </Alert>
        )}

        <Tabs<AgentDrawerTab>
          value={activeTab}
          onChange={setActiveTab}
          size="small"
          items={[
            { value: 'basic', label: t('drawer.tabs.basic'), icon: 'icon-[ri--robot-2-line]' },
            {
              value: 'options',
              label: t('drawer.tabs.options'),
              icon: 'icon-[ri--equalizer-line]',
              badge:
                dangers.length > 0 ? <Badge tone="orange">{dangers.length}</Badge> : undefined,
            },
            { value: 'advanced', label: t('drawer.tabs.advanced'), icon: 'icon-[ri--terminal-line]' },
          ]}
        />

        {activeTab === 'basic' && (
          <div className="flex flex-col gap-4">
            <div className="grid grid-cols-1 gap-4 md:grid-cols-2">
              <Field label={t('addDialog.nameLabel')} required>
                <Input
                  value={agent.name}
                  placeholder={t('agent.namePlaceholder')}
                  onChange={(event) => update({ name: event.target.value })}
                />
              </Field>
              <Field
                label={t('agent.id')}
                required
                hint={saved ? t('agent.idLocked') : t('agent.idHint')}
                error={idProblem ? t(`agent.idProblem.${idProblem}`) : undefined}
              >
                <Input
                  value={agent.id}
                  readOnly={Boolean(saved)}
                  invalid={Boolean(idProblem)}
                  onChange={(event) => update({ id: event.target.value.trim() })}
                />
              </Field>
              <Field label={t('agent.provider')} required>
                <Select
                  value={agent.provider || null}
                  placeholder={t('agent.providerPlaceholder')}
                  options={providerOptions}
                  onChange={changeProvider}
                />
              </Field>
            </div>

            {provider?.supports_model_override ? (
              <div className="flex flex-col gap-4 rounded-xl bg-background-section p-4">
                <Field label={t('agent.defaultModel')} hint={t('agent.defaultModelHint')}>
                  <Select
                    value={agent.default_model}
                    options={[
                      { value: '', label: t('agent.defaultModelPlaceholder') },
                      ...defaultModelCandidates.map((model) => ({ value: model, label: model })),
                    ]}
                    onChange={(default_model) => update({ default_model })}
                  />
                </Field>
                <Field
                  label={t('agent.availableModels')}
                  hint={t('agent.availableModelsHint')}
                  error={modelsError || undefined}
                >
                  <div className="flex flex-col gap-2">
                    <MultiSelect
                      className="min-w-0 grow"
                      value={agent.available_models}
                      placeholder={t('agent.availableModelsPlaceholder')}
                      options={availableModelOptions.map((model) => ({ value: model, label: model }))}
                      onChange={updateAvailableModels}
                    />
                    <div className="flex flex-wrap items-center gap-2">
                      <div className="min-w-48 grow">
                        <Select
                          size="small"
                          value={probeAgentId}
                          placeholder={t('agent.probeAgentPlaceholder')}
                          options={clientAgents.map((item) => ({
                            value: String(item.id),
                            label: `${item.name} (${item.status})`,
                          }))}
                          onChange={setProbeAgentId}
                        />
                      </div>
                      <Button
                        size="small"
                        disabled={!probeAgentId}
                        loading={modelsMutation.isPending}
                        onClick={() => modelsMutation.mutate()}
                      >
                        <span className="icon-[ri--refresh-line] size-3.5" />
                        {t('agent.refreshModels')}
                      </Button>
                    </div>
                  </div>
                </Field>
              </div>
            ) : (
              provider && (
                <div className="flex items-center gap-2 rounded-lg border-[0.5px] border-divider-regular bg-background-section px-3 py-2.5 text-text-tertiary system-xs-regular">
                  <span className="icon-[ri--information-line] size-4 shrink-0" />
                  <span>{t('agent.modelUnsupported')}</span>
                </div>
              )
            )}
          </div>
        )}

        {activeTab === 'options' && (
          <div className="flex flex-col gap-4">
            {provider && agentFields.length > 0 && (
              <div className="flex flex-col gap-3 rounded-xl bg-background-section p-4">
                <div className="flex flex-col gap-0.5">
                  <span className="text-text-secondary system-xs-semibold">{t('agent.agentOptions')}</span>
                  <span className="text-text-tertiary system-xs-regular">{t('agent.agentOptionsHint')}</span>
                </div>
                <div className="grid grid-cols-1 gap-3 md:grid-cols-2">
                  {agentFields.map((field) => (
                    <OptionField
                      key={field.key}
                      field={field}
                      value={optionValue(field, agent.options)}
                      onChange={(value) => update({ options: { ...agent.options, [field.key]: value } })}
                    />
                  ))}
                </div>
              </div>
            )}

            {provider && runtimeFields.length > 0 && (
              <div className="flex flex-col gap-3 rounded-xl bg-background-section p-4">
                <div className="flex flex-col gap-0.5">
                  <span className="text-text-secondary system-xs-semibold">{t('agent.options')}</span>
                  <span className="text-text-tertiary system-xs-regular">{t('agent.runtimeOptionsHint')}</span>
                </div>
                <div className="grid grid-cols-1 gap-3 md:grid-cols-2">
                  {runtimeFields.map((field) => (
                    <OptionField
                      key={field.key}
                      field={field}
                      value={optionValue(field, agent.options)}
                      onChange={(value) => update({ options: { ...agent.options, [field.key]: value } })}
                    />
                  ))}
                </div>
              </div>
            )}

            {provider && agentFields.length === 0 && runtimeFields.length === 0 && (
              <EmptyState
                icon="icon-[ri--equalizer-line]"
                title={t('agent.noOptionsTitle')}
                description={t('agent.noOptionsDescription')}
              />
            )}
          </div>
        )}

        {activeTab === 'advanced' && (
          <div className="flex flex-col gap-4">
            <div className="grid grid-cols-1 gap-4 md:grid-cols-2">
              <Field label={t('agent.executable')} hint={t('agent.executableHint')}>
                <Input
                  value={agent.executable}
                  placeholder={provider?.default_executable || ''}
                  onChange={(event) => update({ executable: event.target.value })}
                />
              </Field>
              <Field label={t('agent.timeout')} hint={t('agent.timeoutHint')}>
                <NumberInput
                  value={agent.timeout_seconds}
                  onChange={(timeout_seconds) => update({ timeout_seconds })}
                />
              </Field>
            </div>

            <Field label={t('agent.extraArgs')} hint={t('agent.extraArgsHint')}>
              <Textarea
                rows={3}
                value={agent.extra_args.join('\n')}
                placeholder={'--max-turns\n20'}
                onChange={(event) => update({ extra_args: event.target.value.split('\n') })}
              />
            </Field>

            <Field label={t('agent.env')} hint={t('agent.envHint')}>
              <EnvEditor value={agent.env} onChange={(env) => update({ env })} />
            </Field>
          </div>
        )}
      </div>
    </Drawer>
  )
}
