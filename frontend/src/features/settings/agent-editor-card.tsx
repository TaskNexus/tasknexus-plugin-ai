import { useMutation } from '@tanstack/react-query'
import { useEffect, useRef, useState } from 'react'
import { useTranslation } from 'react-i18next'
import {
  Alert,
  Badge,
  Button,
  Field,
  IconButton,
  Input,
  MultiSelect,
  Panel,
  Select,
  Switch,
  Textarea,
  cn,
  errorMessage,
  toast,
} from '@tasknexus/plugin-sdk'
import { agentIconClass } from '@/lib/provider-icons'
import { aiApi, type AgentCheckResult, type ProviderMeta, type ProviderOptionField } from '@/service/ai'
import {
  agentIdProblem,
  dangerousFields,
  isDangerousValue,
  optionValue,
  providerCredentialFields,
  type ExecutionRunnerConfig,
  type GlobalAgentConfig,
} from './config'
import { CredentialFieldsEditor, EnvEditor, NumberInput } from './form-controls'

function OptionField({
  field,
  value,
  onChange,
}: {
  field: ProviderOptionField
  value: unknown
  onChange: (value: unknown) => void
}) {
  const { t } = useTranslation('aiSettings')
  const dangerous = isDangerousValue(field, value)
  const label = (
    <span className={cn('inline-flex items-center gap-1', dangerous && 'text-text-destructive')}>
      {dangerous && <span className="icon-[ri--alarm-warning-line] size-3.5" />}
      {field.label || field.key}
    </span>
  )
  const error = dangerous ? t('agent.dangerousValue') : undefined
  if (field.type === 'bool') {
    return (
      <div
        className={cn(
          'flex items-start justify-between gap-4 rounded-lg border-[0.5px] px-3 py-2.5',
          dangerous
            ? 'border-state-destructive-border bg-state-destructive-hover'
            : 'border-divider-regular',
        )}
      >
        <div className="flex min-w-0 flex-col gap-0.5">
          <span className="system-sm-medium text-text-primary">{label}</span>
          {field.description && (
            <span className="text-text-tertiary system-xs-regular">{field.description}</span>
          )}
          {error && <span className="text-text-destructive system-xs-medium">{error}</span>}
        </div>
        <Switch checked={value === true || value === 'true'} onChange={onChange} />
      </div>
    )
  }
  if (field.type === 'select') {
    return (
      <Field label={label} hint={field.description} error={error}>
        <div
          className={cn(
            'rounded-lg',
            dangerous && 'ring-1 ring-components-input-border-destructive',
          )}
        >
          <Select
            value={String(value ?? '')}
            options={(field.choices ?? []).map((choice) => ({
              value: String(choice.value),
              label: choice.label || String(choice.value),
            }))}
            onChange={onChange}
          />
        </div>
      </Field>
    )
  }
  return (
    <Field label={label} hint={field.description} error={error}>
      <Input
        value={String(value ?? '')}
        invalid={dangerous}
        onChange={(event) => onChange(event.target.value)}
      />
    </Field>
  )
}

export type AgentEditorCardProps = {
  agent: GlobalAgentConfig
  /** Saved version of this agent (same id). Undefined for an agent that was never saved. */
  saved: GlobalAgentConfig | undefined
  /** Enabled providers. */
  providers: ProviderMeta[]
  runners: Record<string, ExecutionRunnerConfig>
  allIds: string[]
  /** The whole global config has unsaved changes. */
  unsaved: boolean
  expanded: boolean
  onToggle: () => void
  onChange: (next: GlobalAgentConfig) => void
  onRemove: () => void
}

export function AgentEditorCard({
  agent,
  saved,
  providers,
  runners,
  allIds,
  unsaved,
  expanded,
  onToggle,
  onChange,
  onRemove,
}: AgentEditorCardProps) {
  const { t } = useTranslation('aiSettings')
  const [checkResult, setCheckResult] = useState<AgentCheckResult | null>(null)
  const autoFetchedRef = useRef<string | null>(null)
  const provider = providers.find((item) => item.provider === agent.provider)
  const providerMissing = Boolean(agent.provider) && !provider
  const idProblem = agentIdProblem(agent.id, allIds)
  const dangers = dangerousFields(agent, provider)
  const update = (patch: Partial<GlobalAgentConfig>) => onChange({ ...agent, ...patch })

  const checkMutation = useMutation({
    mutationFn: () => aiApi.checkAgent({ agent_id: agent.id }),
    onMutate: () => setCheckResult(null),
    onSuccess: setCheckResult,
    onError: (error) => setCheckResult({ ok: false, version: '', error: errorMessage(error) }),
  })

  const modelsMutation = useMutation({
    mutationFn: () =>
      aiApi.listAgentModels({
        agent_id: saved ? agent.id : '',
        provider: agent.provider,
        runner: agent.runner,
        executable: agent.executable,
        home_dir: agent.home_dir,
        credentials: agent.credentials,
        secret_env: agent.secret_env,
        env: agent.env,
        options: agent.options,
      }),
  })
  const triggerFetchModels = modelsMutation.mutate
  const autoFetchKey =
    expanded && saved && provider?.supports_model_override ? `${saved.id}:${agent.provider}` : null

  useEffect(() => {
    if (!autoFetchKey || autoFetchedRef.current === autoFetchKey) return
    autoFetchedRef.current = autoFetchKey
    triggerFetchModels()
  }, [autoFetchKey, triggerFetchModels])

  const check = () => {
    if (!saved || unsaved) {
      toast.warning(t('agent.checkSaveFirst'))
      return
    }
    checkMutation.mutate()
  }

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
    autoFetchedRef.current = null
    const nextRunner =
      !saved && !agent.runner && meta?.default_runner && meta.default_runner in runners
        ? meta.default_runner
        : agent.runner
    update({
      provider: next,
      runner: nextRunner,
      default_model: '',
      available_models: [],
      options: {},
      credentials,
      secret_env: secretEnv,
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
    new Set([...discoveredModels, ...agent.available_models]),
  )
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

  return (
    <Panel
      className={cn(
        'flex flex-col gap-4 p-4',
        dangers.length > 0 && 'border-state-destructive-border',
      )}
    >
      <div className="flex items-center gap-3">
        <Switch
          checked={agent.enabled}
          onChange={(enabled) => update({ enabled })}
          label={<span className="sr-only">{t('agent.enabled')}</span>}
        />
        <span
          className={cn(
            agentIconClass(provider?.icon),
            'size-5 shrink-0 text-text-secondary',
          )}
        />
        <Input
          className="min-w-0 grow system-md-semibold"
          value={agent.name}
          placeholder={t('agent.namePlaceholder')}
          onChange={(event) => update({ name: event.target.value })}
        />
        {providerMissing ? (
          <Badge tone="red" icon="icon-[ri--plug-line]">
            {t('agent.providerDisabled')}
          </Badge>
        ) : (
          provider && <Badge tone="gray">{provider.display_name || provider.provider}</Badge>
        )}
        {dangers.length > 0 && (
          <Badge tone="red" icon="icon-[ri--alarm-warning-line]">
            {t('agent.dangerBadge')}
          </Badge>
        )}
        <Button size="small" loading={checkMutation.isPending} onClick={check}>
          <span className="icon-[ri--pulse-line] size-3.5" />
          {t('agent.check')}
        </Button>
        <IconButton
          icon={expanded ? 'icon-[ri--arrow-up-s-line]' : 'icon-[ri--arrow-down-s-line]'}
          label={expanded ? t('agent.collapse') : t('agent.expand')}
          onClick={onToggle}
        />
        <IconButton
          variant="destructive"
          icon="icon-[ri--delete-bin-line]"
          label={t('agent.remove')}
          onClick={onRemove}
        />
      </div>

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
                  : t('agent.checkVpnUnavailable', {
                      error: checkResult.vpn.error || '-',
                    })}
              </span>
            )}
          </div>
        </Alert>
      )}

      {expanded && (
        <>
          <div className="grid grid-cols-1 gap-4 md:grid-cols-2">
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
            <Field label={t('agent.executable')} hint={t('agent.executableHint')}>
              <Input
                value={agent.executable}
                placeholder={provider?.default_executable || ''}
                onChange={(event) => update({ executable: event.target.value })}
              />
            </Field>
            {provider?.supports_model_override ? (
              <>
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
                  className="md:col-span-2"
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
              </>
            ) : (
              provider && (
                <Field label={t('agent.defaultModel')} className="md:col-span-2">
                  <div className="flex items-center gap-2 rounded-lg border-[0.5px] border-divider-regular bg-background-section px-3 py-2 text-text-tertiary system-xs-regular">
                    <span className="icon-[ri--information-line] size-4 shrink-0" />
                    <span>{t('agent.modelUnsupported')}</span>
                  </div>
                </Field>
              )
            )}
            <Field
              label={t('agent.workingDir')}
              hint={t('agent.workingDirHint', { placeholder: '{project_id}' })}
            >
              <Input
                value={agent.working_dir}
                placeholder="/data/workspaces/{project_id}"
                onChange={(event) => update({ working_dir: event.target.value })}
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

          <div className="flex flex-col gap-3 rounded-lg bg-background-section p-3">
            <div className="flex flex-col gap-0.5">
              <span className="text-text-tertiary system-xs-medium-uppercase">
                {t('agent.credentials')}
              </span>
              <span className="text-text-tertiary system-xs-regular">
                {t('agent.credentialsHint')}
              </span>
            </div>
            <CredentialFieldsEditor
              fields={providerCredentialFields(provider)}
              credentials={agent.credentials}
              secretEnv={agent.secret_env}
              savedSecretKeys={Object.keys(saved?.secret_env ?? {})}
              disabled={!provider}
              onChange={({ credentials, secret_env }) => update({ credentials, secret_env })}
            />
          </div>

          {provider && provider.option_fields.length > 0 && (
            <div className="flex flex-col gap-3 rounded-lg bg-background-section p-3">
              <span className="text-text-tertiary system-xs-medium-uppercase">
                {t('agent.options')}
              </span>
              {dangers.length > 0 && (
                <Alert tone="error" title={t('agent.dangerTitle')}>
                  {t('agent.dangerDescription', {
                    fields: dangers.map((field) => field.label || field.key).join('、'),
                  })}
                </Alert>
              )}
              <div className="grid grid-cols-1 gap-3 md:grid-cols-2">
                {provider.option_fields.map((field) => (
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
        </>
      )}
    </Panel>
  )
}
