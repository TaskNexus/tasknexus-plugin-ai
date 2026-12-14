import { useMutation } from '@tanstack/react-query'
import { useEffect, useMemo, useRef, useState } from 'react'
import { useTranslation } from 'react-i18next'
import {
  Alert,
  Badge,
  Button,
  Drawer,
  Field,
  Input,
  MultiSelect,
  SegmentedControl,
  Select,
  StatusDot,
  Switch,
  Tabs,
  Textarea,
  cn,
  confirm,
  errorMessage,
  toast,
} from '@tasknexus/plugin-sdk'
import { agentIconClass } from '@/lib/provider-icons'
import {
  aiApi,
  type AgentAuthStatusResult,
  type AgentCheckResult,
  type ProviderAuthMode,
  type ProviderCredentialField,
  type ProviderMeta,
} from '@/service/ai'
import {
  SECRET_MASK,
  agentIdProblem,
  dangerousFields,
  optionValue,
  providerCredentialFields,
  splitOptionFields,
  type ExecutionRunnerConfig,
  type GlobalAgentConfig,
} from './config'
import { CredentialFieldsEditor, EnvEditor, NumberInput, OptionField } from './form-controls'

export type AgentDrawerTab = 'basic' | 'auth' | 'options' | 'advanced'

export type AgentEditorDrawerProps = {
  open: boolean
  initialTab?: AgentDrawerTab
  agent: GlobalAgentConfig | null
  saved: GlobalAgentConfig | undefined
  providers: ProviderMeta[]
  runners: Record<string, ExecutionRunnerConfig>
  allIds: string[]
  unsaved: boolean
  saving?: boolean
  authStatus?: AgentAuthStatusResult
  checkResult?: AgentCheckResult | null
  checking?: boolean
  onOpenChange: (open: boolean) => void
  onChange: (next: GlobalAgentConfig) => void
  onSave: () => void
  onSaveAndLogin: () => void
  onCheck: () => void
  onAuthStatusUpdated: (agentId: string, status: AgentAuthStatusResult) => void
}

function inferDefaultAuthMode(
  agent: GlobalAgentConfig,
  saved: GlobalAgentConfig | undefined,
  provider: ProviderMeta | undefined,
): ProviderAuthMode {
  const modes = provider?.auth?.modes ?? ['api_key']
  if (modes.includes('adc') && String(agent.credentials.AGY_ADC_AUTH || '').toLowerCase() === 'true') {
    return 'adc'
  }
  const savedSecrets = new Set(Object.keys(saved?.secret_env ?? {}))
  const hasSecret = Object.entries(agent.secret_env).some(([key, value]) => {
    if (!value) return false
    if (value === SECRET_MASK) return savedSecrets.has(key)
    return value.trim().length > 0
  })
  if (hasSecret && modes.includes('api_key')) return 'api_key'
  return provider?.auth?.default_mode ?? modes[0] ?? 'api_key'
}

const ADC_CREDENTIAL_KEYS = new Set(['AGY_ADC_AUTH', 'GOOGLE_CLOUD_QUOTA_PROJECT', 'GOOGLE_CLOUD_LOCATION'])

function filterCredentialFieldsForMode(
  fields: ProviderCredentialField[],
  mode: ProviderAuthMode,
  supportedModes: ProviderAuthMode[],
) {
  if (!supportedModes.includes('adc')) return fields
  if (mode === 'adc') return fields.filter((field) => ADC_CREDENTIAL_KEYS.has(field.key))
  return fields.filter((field) => !ADC_CREDENTIAL_KEYS.has(field.key))
}

export function AgentEditorDrawer({
  open,
  initialTab = 'basic',
  agent,
  saved,
  providers,
  runners,
  allIds,
  unsaved,
  saving = false,
  authStatus,
  checkResult,
  checking = false,
  onOpenChange,
  onChange,
  onSave,
  onSaveAndLogin,
  onCheck,
  onAuthStatusUpdated,
}: AgentEditorDrawerProps) {
  const { t } = useTranslation('aiSettings')
  const [activeTab, setActiveTab] = useState<AgentDrawerTab>(initialTab)
  const [authMode, setAuthMode] = useState<ProviderAuthMode>('api_key')
  const autoFetchedModelsRef = useRef<string | null>(null)
  const autoProbedAuthRef = useRef<string | null>(null)

  const provider = useMemo(
    () => (agent ? providers.find((item) => item.provider === agent.provider) : undefined),
    [agent, providers],
  )
  const providerMissing = Boolean(agent?.provider) && !provider
  const authModes = useMemo<ProviderAuthMode[]>(
    () => provider?.auth?.modes ?? ['api_key'],
    [provider],
  )
  const browserLoginMeta = provider?.auth?.browser_login

  useEffect(() => {
    if (!open || !agent) return
    setActiveTab(initialTab)
    setAuthMode(inferDefaultAuthMode(agent, saved, provider))
  }, [open, agent?.id, initialTab])

  const modelsMutation = useMutation({
    mutationFn: () => {
      if (!agent) return Promise.resolve({ models: [], source: 'none' as const, error: '' })
      return aiApi.listAgentModels({
        agent_id: saved ? agent.id : '',
        provider: agent.provider,
        runner: agent.runner,
        executable: agent.executable,
        home_dir: agent.home_dir,
        credentials: agent.credentials,
        secret_env: agent.secret_env,
        env: agent.env,
        options: agent.options,
      })
    },
  })

  const authStatusMutation = useMutation({
    mutationFn: (agentId: string) => aiApi.getAgentAuthStatus({ agent_id: agentId }),
    onSuccess: (result, agentId) => {
      onAuthStatusUpdated(agentId, result)
    },
    onError: (error) => toast.error(errorMessage(error)),
  })

  const logoutMutation = useMutation({
    mutationFn: (agentId: string) => aiApi.logoutAgent({ agent_id: agentId }),
    onSuccess: (result, agentId) => {
      if (result.ok) {
        toast.success(t('drawer.authPanel.logoutSuccess'))
        authStatusMutation.mutate(agentId)
      } else {
        toast.error(t('drawer.authPanel.logoutFailed'), result.error)
      }
    },
    onError: (error) => toast.error(errorMessage(error, t('drawer.authPanel.logoutFailed'))),
  })

  const autoModelsKey =
    open && activeTab === 'basic' && saved && agent && provider?.supports_model_override
      ? `${saved.id}:${agent.provider}`
      : null

  useEffect(() => {
    if (!autoModelsKey || autoFetchedModelsRef.current === autoModelsKey) return
    autoFetchedModelsRef.current = autoModelsKey
    modelsMutation.mutate()
  }, [autoModelsKey])

  const autoAuthKey =
    open && activeTab === 'auth' && saved && agent && browserLoginMeta?.supports_status && !authStatus
      ? `${saved.id}:${agent.provider}`
      : null

  useEffect(() => {
    if (!autoAuthKey || autoProbedAuthRef.current === autoAuthKey) return
    autoProbedAuthRef.current = autoAuthKey
    authStatusMutation.mutate(saved!.id)
  }, [autoAuthKey])

  if (!agent) {
    return <Drawer open={false} onOpenChange={onOpenChange}>{null}</Drawer>
  }

  const update = (patch: Partial<GlobalAgentConfig>) => onChange({ ...agent, ...patch })
  const idProblem = agentIdProblem(agent.id, allIds)
  const dangers = dangerousFields(agent, provider)
  const { agentFields, runtimeFields } = splitOptionFields(provider)
  const allCredentialFields = providerCredentialFields(provider)
  const visibleCredentialFields = filterCredentialFieldsForMode(allCredentialFields, authMode, authModes)

  const changeProvider = (next: string) => {
    const meta = providers.find((item) => item.provider === next)
    const nextFields = providerCredentialFields(meta)
    const allowedSecrets = new Set(
      nextFields.filter((field) => field.type === 'secret').map((field) => field.key),
    )
    const allowedCredentials = new Set(
      nextFields.filter((field) => field.type !== 'secret').map((field) => field.key),
    )
    const secretEnv: Record<string, string> = {}
    for (const [key, value] of Object.entries(agent.secret_env)) {
      if (allowedSecrets.has(key)) secretEnv[key] = value
    }
    const credentials: Record<string, string> = {}
    for (const [key, value] of Object.entries(agent.credentials)) {
      if (allowedCredentials.has(key)) credentials[key] = value
    }
    modelsMutation.reset()
    autoFetchedModelsRef.current = null
    autoProbedAuthRef.current = null
    const nextRunner =
      !saved && !agent.runner && meta?.default_runner && meta.default_runner in runners
        ? meta.default_runner
        : agent.runner
    const nextAgent: GlobalAgentConfig = {
      ...agent,
      provider: next,
      runner: nextRunner,
      default_model: '',
      available_models: [],
      options: {},
      credentials,
      secret_env: secretEnv,
      name: agent.name || meta?.display_name || '',
    }
    onChange(nextAgent)
    setAuthMode(inferDefaultAuthMode(nextAgent, saved, meta))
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
  const availableModelOptions = Array.from(new Set([...discoveredModels, ...agent.available_models]))
  const defaultModelCandidates = Array.from(
    new Set([
      ...(agent.available_models.length > 0 ? agent.available_models : discoveredModels),
      ...(agent.default_model ? [agent.default_model] : []),
    ]),
  )
  const modelsSourceLabel =
    discoveredModels.length > 0 &&
    (modelsResult?.source === 'cli' || modelsResult?.source === 'api')
      ? t(`agent.modelsSource.${modelsResult.source}`)
      : null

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

  const cliLogin = authStatus?.cli_login
  const handleLogout = async () => {
    if (!saved) return
    const confirmed = await confirm({
      title: t('drawer.authPanel.logoutConfirmTitle'),
      description: t('drawer.authPanel.logoutConfirmDescription', { name: agent.name || agent.id }),
      confirmText: t('drawer.authPanel.logout'),
      destructive: true,
    })
    if (!confirmed) return
    logoutMutation.mutate(saved.id)
  }

  const isAntigravity = agent.provider === 'antigravity'
  const antigravityGeminiDirect = isAntigravity && agent.options.model_provider === 'gemini'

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
        <div className="flex items-center gap-2">
          <Switch
            checked={agent.enabled}
            onChange={(enabled) => update({ enabled })}
            label={<span className="sr-only">{t('agent.enabled')}</span>}
          />
          <Button size="small" loading={checking} onClick={onCheck}>
            <span className="icon-[ri--pulse-line] size-3.5" />
            {t('agent.check')}
          </Button>
        </div>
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

        {checkResult && (
          <Alert
            tone={checkResult.ok ? 'success' : 'error'}
            title={checkResult.ok ? t('agent.checkOk') : t('agent.checkFailed')}
          >
            <div className="flex flex-col gap-1">
              <span className="whitespace-pre-wrap break-words system-xs-regular">
                {checkResult.ok ? checkResult.version || '-' : checkResult.error || '-'}
              </span>
              {checkResult.runner && (
                <span className="text-text-secondary system-xs-regular">
                  {t('agent.checkRunner', {
                    runner: checkResult.runner.label || checkResult.runner.key || t('agent.runnerDirect'),
                  })}
                </span>
              )}
              {checkResult.vpn && (
                <span className="text-text-secondary system-xs-regular">
                  {checkResult.vpn.ready
                    ? t('agent.checkVpnReady', {
                        node: checkResult.vpn.node || '-',
                        delay:
                          typeof checkResult.vpn.delay_ms === 'number'
                            ? `${checkResult.vpn.delay_ms} ms`
                            : '-',
                      })
                    : t('agent.checkVpnUnavailable', { error: checkResult.vpn.error || '-' })}
                </span>
              )}
            </div>
          </Alert>
        )}

        <Tabs<AgentDrawerTab>
          value={activeTab}
          onChange={setActiveTab}
          size="small"
          items={[
            { value: 'basic', label: t('drawer.tabs.basic'), icon: 'icon-[ri--robot-2-line]' },
            {
              value: 'auth',
              label: t('drawer.tabs.auth'),
              icon: 'icon-[ri--shield-keyhole-line]',
              badge: cliLogin?.logged_in ? (
                <StatusDot tone="success" size="sm" />
              ) : undefined,
            },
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
              <Field label={t('agent.runner')} hint={t('agent.runnerHint')}>
                <Select
                  value={agent.runner}
                  options={[
                    { value: '', label: t('agent.runnerDirect') },
                    ...Object.entries(runners).map(([runnerKey, runnerEntry]) => ({
                      value: runnerKey,
                      label: runnerEntry.label || runnerKey,
                    })),
                  ]}
                  onChange={(runner) => update({ runner })}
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
                  label={
                    <span className="inline-flex items-center gap-2">
                      <span>{t('agent.availableModels')}</span>
                      {modelsSourceLabel && <Badge tone="gray">{modelsSourceLabel}</Badge>}
                    </span>
                  }
                  hint={t('agent.availableModelsHint')}
                  error={modelsError || undefined}
                >
                  <div className="flex items-center gap-2">
                    <MultiSelect
                      className="min-w-0 grow"
                      value={agent.available_models}
                      placeholder={
                        availableModelOptions.length > 0
                          ? t('agent.availableModelsPlaceholder')
                          : t('agent.modelsEmpty')
                      }
                      options={availableModelOptions.map((model) => ({ value: model, label: model }))}
                      onChange={updateAvailableModels}
                    />
                    <Button
                      size="small"
                      loading={modelsMutation.isPending}
                      onClick={() => modelsMutation.mutate()}
                    >
                      <span className="icon-[ri--refresh-line] size-3.5" />
                      {t('agent.refreshModels')}
                    </Button>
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

        {activeTab === 'auth' && (
          <div className="flex flex-col gap-4">
            {authModes.length > 1 && (
              <SegmentedControl<ProviderAuthMode>
                value={authMode}
                onChange={setAuthMode}
                options={authModes.map((mode) => ({
                  value: mode,
                  label: t(`drawer.authModes.${mode}`),
                  icon:
                    mode === 'browser_oauth'
                      ? 'icon-[ri--global-line]'
                      : mode === 'adc'
                        ? 'icon-[ri--cloud-line]'
                        : 'icon-[ri--key-2-line]',
                }))}
              />
            )}

            {authMode === 'browser_oauth' && browserLoginMeta?.supported && (
              <div className="flex flex-col gap-4 rounded-xl border-[0.5px] border-divider-regular bg-background-section p-4">
                <div className="flex flex-wrap items-start justify-between gap-3">
                  <div className="flex flex-col gap-1">
                    <span className="text-text-primary system-sm-semibold">
                      {browserLoginMeta.label || t('drawer.authPanel.browserTitle')}
                    </span>
                    {browserLoginMeta.description && (
                      <span className="text-text-tertiary system-xs-regular">
                        {browserLoginMeta.description}
                      </span>
                    )}
                  </div>
                  <Badge
                    tone={
                      authStatusMutation.isPending
                        ? 'gray'
                        : cliLogin?.logged_in
                          ? 'green'
                          : authStatus
                            ? 'orange'
                            : 'gray'
                    }
                  >
                    {authStatusMutation.isPending
                      ? t('drawer.authPanel.statusChecking')
                      : cliLogin?.logged_in
                        ? cliLogin.account
                          ? t('drawer.authPanel.statusLoggedInAccount', { account: cliLogin.account })
                          : t('drawer.authPanel.statusLoggedIn')
                        : authStatus
                          ? t('drawer.authPanel.statusNotLoggedIn')
                          : t('drawer.authPanel.statusUnknown')}
                  </Badge>
                </div>

                <div className="flex flex-wrap items-center gap-x-4 gap-y-1 rounded-lg bg-components-panel-bg px-3 py-2 text-text-tertiary system-xs-regular">
                  <span>
                    {t('drawer.authPanel.browserHome')}:{' '}
                    <span className="text-text-secondary">
                      {agent.home_dir || `/data/home/${agent.id || '<agent_id>'}`}
                    </span>
                  </span>
                </div>

                {cliLogin?.error && (
                  <Alert tone="warning" title={t('drawer.authPanel.statusNotLoggedIn')}>
                    {cliLogin.error}
                  </Alert>
                )}

                <div className="flex flex-wrap items-center gap-2">
                  <Button
                    variant="primary"
                    loading={saving}
                    onClick={onSaveAndLogin}
                  >
                    <span className="icon-[ri--login-box-line] size-4" />
                    {!saved || unsaved
                      ? t('drawer.authPanel.saveAndLogin')
                      : cliLogin?.logged_in
                        ? t('drawer.authPanel.reLogin')
                        : t('drawer.authPanel.startLogin')}
                  </Button>
                  {browserLoginMeta.supports_status && (
                    <Button
                      size="small"
                      loading={authStatusMutation.isPending}
                      onClick={() => {
                        if (!saved) {
                          toast.warning(t('drawer.authPanel.saveFirstForStatus'))
                          return
                        }
                        authStatusMutation.mutate(saved.id)
                      }}
                    >
                      <span className="icon-[ri--refresh-line] size-3.5" />
                      {t('drawer.authPanel.checkStatus')}
                    </Button>
                  )}
                  {browserLoginMeta.supports_logout && cliLogin?.logged_in && saved && (
                    <Button
                      size="small"
                      variant="ghost"
                      loading={logoutMutation.isPending}
                      onClick={() => void handleLogout()}
                    >
                      <span className="icon-[ri--logout-box-r-line] size-3.5" />
                      {t('drawer.authPanel.logout')}
                    </Button>
                  )}
                </div>
              </div>
            )}

            {(authMode !== 'browser_oauth' || !browserLoginMeta?.supported) && (
              <div className="flex flex-col gap-3 rounded-xl bg-background-section p-4">
                <div className="flex flex-col gap-0.5">
                  <span className="text-text-secondary system-xs-semibold">{t('agent.credentials')}</span>
                  <span className="text-text-tertiary system-xs-regular">{t('agent.credentialsHint')}</span>
                </div>
                {isAntigravity && authMode === 'api_key' && (
                  <Alert
                    tone={antigravityGeminiDirect ? 'success' : 'info'}
                    title={
                      antigravityGeminiDirect
                        ? t('drawer.authPanel.geminiProviderEnabled')
                        : t('drawer.authPanel.geminiProviderTipTitle')
                    }
                  >
                    {!antigravityGeminiDirect && (
                      <div className="flex flex-wrap items-center justify-between gap-2">
                        <span>{t('drawer.authPanel.geminiProviderTip')}</span>
                        <Button
                          size="small"
                          variant="secondary-accent"
                          onClick={() => update({ options: { ...agent.options, model_provider: 'gemini' } })}
                        >
                          {t('drawer.authPanel.enableGeminiProvider')}
                        </Button>
                      </div>
                    )}
                  </Alert>
                )}
                <CredentialFieldsEditor
                  fields={visibleCredentialFields}
                  credentials={agent.credentials}
                  secretEnv={agent.secret_env}
                  savedSecretKeys={Object.keys(saved?.secret_env ?? {})}
                  disabled={!provider}
                  onChange={({ credentials, secret_env }) => update({ credentials, secret_env })}
                />
              </div>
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
              <div className="rounded-xl bg-background-section p-6 text-center text-text-tertiary system-xs-regular">
                -
              </div>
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
              <Field label={t('agent.homeDir')} hint={t('agent.homeDirHint')}>
                <Input
                  value={agent.home_dir}
                  placeholder={`/data/home/${agent.id || '<agent_id>'}`}
                  onChange={(event) => update({ home_dir: event.target.value })}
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
