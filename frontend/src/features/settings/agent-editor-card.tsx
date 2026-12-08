import { useMutation } from '@tanstack/react-query'
import { useId, useState } from 'react'
import { useTranslation } from 'react-i18next'
import {
  Alert,
  Badge,
  Button,
  Field,
  IconButton,
  Input,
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
  type GlobalAgentConfig,
} from './config'
import { CredentialFieldsEditor, EnvEditor, ListEditor, NumberInput } from './form-controls'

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
  allIds,
  unsaved,
  expanded,
  onToggle,
  onChange,
  onRemove,
}: AgentEditorCardProps) {
  const { t } = useTranslation('aiSettings')
  const modelListId = useId()
  const [checkResult, setCheckResult] = useState<AgentCheckResult | null>(null)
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
    update({
      provider: next,
      options: {},
      credentials,
      secret_env: secretEnv,
      name: agent.name || meta?.display_name || '',
    })
  }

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
          <span className="whitespace-pre-wrap break-words code-xs-regular">
            {checkResult.ok ? checkResult.version || '-' : checkResult.error || '-'}
          </span>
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
                className="font-mono"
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
            <Field label={t('agent.executable')} hint={t('agent.executableHint')}>
              <Input
                value={agent.executable}
                className="font-mono"
                placeholder={provider?.default_executable || ''}
                onChange={(event) => update({ executable: event.target.value })}
              />
            </Field>
            <Field label={t('agent.defaultModel')} hint={t('agent.defaultModelHint')}>
              <Input
                value={agent.default_model}
                list={modelListId}
                placeholder={t('agent.defaultModelPlaceholder')}
                onChange={(event) => update({ default_model: event.target.value })}
              />
              <datalist id={modelListId}>
                {Array.from(
                  new Set([...agent.available_models, ...(provider?.suggested_models ?? [])]),
                ).map((model) => (
                  <option key={model} value={model} />
                ))}
              </datalist>
            </Field>
            <Field
              label={t('agent.availableModels')}
              hint={t('agent.availableModelsHint')}
              className="md:col-span-2"
            >
              <ListEditor
                values={agent.available_models}
                suggestions={provider?.suggested_models ?? []}
                placeholder={t('agent.availableModelsPlaceholder')}
                onChange={(available_models) => update({ available_models })}
              />
            </Field>
            <Field
              label={t('agent.workingDir')}
              hint={t('agent.workingDirHint', { placeholder: '{project_id}' })}
            >
              <Input
                value={agent.working_dir}
                className="font-mono"
                placeholder="/data/workspaces/{project_id}"
                onChange={(event) => update({ working_dir: event.target.value })}
              />
            </Field>
            <Field label={t('agent.homeDir')} hint={t('agent.homeDirHint')}>
              <Input
                value={agent.home_dir}
                className="font-mono"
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
              mono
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
