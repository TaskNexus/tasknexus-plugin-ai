import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { useEffect, useMemo, useState } from 'react'
import { useTranslation } from 'react-i18next'
import {
  Alert,
  Badge,
  Button,
  Dialog,
  DropdownMenu,
  EmptyState,
  Field,
  IconButton,
  ResourceToolbar,
  Select,
  SettingsQueryGuard,
  StatusDot,
  confirm,
  errorMessage,
  toast,
  type MenuEntry,
  type PluginClientAgentSummary,
} from '@tasknexus/plugin-sdk'
import {
  aiApi,
  aiKeys,
  providerMap,
  useProviders,
  type AiClientAgent,
  type AiMachineAccount,
  type AiMachineAccountEgress,
  type ProviderAuthMode,
  type ProviderMeta,
} from '@/service/ai'
import { AuthLoginDialog, type AuthLoginTarget } from './auth-login-dialog'
import {
  SECRET_MASK,
  credentialFieldsProblem,
  credentialsPayload,
  providerCredentialFields,
  secretEnvPayload,
} from './config'
import { CredentialFieldsEditor, NumberInput } from './form-controls'

type AccountDraft = {
  id: number | null
  client_agent_id: string
  provider_key: string
  auth_mode: ProviderAuthMode
  egress: AiMachineAccountEgress
  max_concurrency: number
  credentials: Record<string, string>
  secret_env: Record<string, string>
  saved_secret_keys: string[]
}

export type MachineAccountsSectionProps = {
  providers: ProviderMeta[]
  clientAgents: AiClientAgent[]
  agentId?: number
  agentName?: string
  onOpenLogin: (target: AuthLoginTarget) => void
}

function defaultAuthMode(provider: ProviderMeta | undefined): ProviderAuthMode {
  return provider?.auth?.default_mode ?? provider?.auth?.modes?.[0] ?? 'api_key'
}

export function MachineAccountsSection({
  providers,
  clientAgents,
  agentId,
  agentName,
  onOpenLogin,
}: MachineAccountsSectionProps) {
  const { t } = useTranslation('aiSettings')
  const queryClient = useQueryClient()
  const [filterAgentId, setFilterAgentId] = useState('')
  const [filterProvider, setFilterProvider] = useState('')
  const [draft, setDraft] = useState<AccountDraft | null>(null)
  const [checkingId, setCheckingId] = useState<number | null>(null)
  const [loggingOutId, setLoggingOutId] = useState<number | null>(null)

  const accountsQuery = useQuery({
    queryKey: aiKeys.machineAccounts(),
    queryFn: aiApi.machineAccounts,
  })
  const providerByKey = useMemo(
    () => new Map(providers.map((item) => [item.provider, item])),
    [providers],
  )

  const invalidate = () => {
    void queryClient.invalidateQueries({ queryKey: aiKeys.machineAccounts() })
    void queryClient.invalidateQueries({ queryKey: aiKeys.machineAccountAgents(null) })
  }

  const saveMutation = useMutation({
    mutationFn: async (current: AccountDraft) => {
      const provider = providerByKey.get(current.provider_key)
      const fields = providerCredentialFields(provider)
      const credentialKeys = fields.filter((field) => field.type !== 'secret').map((field) => field.key)
      const secretKeys = fields.filter((field) => field.type === 'secret').map((field) => field.key)
      const credentials = credentialsPayload(current.credentials, credentialKeys)
      const secret_env = secretEnvPayload(current.secret_env, current.saved_secret_keys, secretKeys)
      if (current.id === null) {
        return aiApi.createMachineAccount({
          client_agent_id: Number(current.client_agent_id),
          provider_key: current.provider_key,
          auth_mode: current.auth_mode,
          egress: current.egress,
          max_concurrency: Math.max(1, Math.min(64, current.max_concurrency)),
          credentials,
          secret_env,
        })
      }
      return aiApi.updateMachineAccount(current.id, {
        auth_mode: current.auth_mode,
        egress: current.egress,
        max_concurrency: Math.max(1, Math.min(64, current.max_concurrency)),
        credentials,
        secret_env,
      })
    },
    onSuccess: () => {
      invalidate()
      setDraft(null)
      toast.success(t('saved'))
    },
    onError: (error) => toast.error(errorMessage(error, t('saveFailed'))),
  })

  const deleteMutation = useMutation({
    mutationFn: (accountId: number) => aiApi.deleteMachineAccount(accountId),
    onSuccess: () => {
      invalidate()
      toast.success(t('accounts.deleted'))
    },
    onError: (error) => toast.error(errorMessage(error)),
  })

  const checkMutation = useMutation({
    mutationFn: (accountId: number) => aiApi.checkMachineAccount(accountId),
    onMutate: (accountId) => setCheckingId(accountId),
    onSuccess: (result) => {
      invalidate()
      if (result.ok) {
        toast.success(t('agent.checkOk'), result.version || undefined)
      } else {
        toast.error(t('agent.checkFailed'), result.error || undefined)
      }
    },
    onError: (error) => toast.error(errorMessage(error, t('agent.checkFailed'))),
    onSettled: () => setCheckingId(null),
  })

  const logoutMutation = useMutation({
    mutationFn: (account: AiMachineAccount) =>
      aiApi.logoutAgent({
        client_agent_id: account.client_agent_id,
        provider: account.provider_key,
      }),
    onMutate: (account) => setLoggingOutId(account.id),
    onSuccess: (result) => {
      invalidate()
      if (result.ok) {
        toast.success(t('drawer.authPanel.logoutSuccess'))
      } else {
        toast.error(t('drawer.authPanel.logoutFailed'), result.error || undefined)
      }
    },
    onError: (error) => toast.error(errorMessage(error, t('drawer.authPanel.logoutFailed'))),
    onSettled: () => setLoggingOutId(null),
  })

  const openCreate = () => {
    const firstAgent = clientAgents[0]
    const firstProvider = providers[0]
    setDraft({
      id: null,
      client_agent_id: agentId !== undefined ? String(agentId) : firstAgent ? String(firstAgent.id) : '',
      provider_key: firstProvider ? firstProvider.provider : '',
      auth_mode: defaultAuthMode(firstProvider),
      egress: 'direct',
      max_concurrency: 2,
      credentials: {},
      secret_env: {},
      saved_secret_keys: [],
    })
  }

  const openEdit = (account: AiMachineAccount) => {
    const savedKeys = Object.keys(account.secret_env ?? {})
    const maskedSecrets: Record<string, string> = {}
    for (const key of savedKeys) maskedSecrets[key] = SECRET_MASK
    setDraft({
      id: account.id,
      client_agent_id: String(account.client_agent_id),
      provider_key: account.provider_key,
      auth_mode: account.auth_mode,
      egress: account.egress,
      max_concurrency: account.max_concurrency,
      credentials: { ...(account.credentials ?? {}) },
      secret_env: maskedSecrets,
      saved_secret_keys: savedKeys,
    })
  }

  const handleDelete = async (account: AiMachineAccount) => {
    const confirmed = await confirm({
      title: t('accounts.deleteConfirmTitle'),
      description: t('accounts.deleteConfirmDescription', {
        agent: account.agent_name,
        provider: account.provider_display_name,
      }),
      confirmText: t('common.remove'),
      destructive: true,
    })
    if (!confirmed) return
    deleteMutation.mutate(account.id)
  }

  const isSingleAgent = agentId !== undefined
  const agentSelectOptions = useMemo(() => {
    const options = clientAgents.map((item) => ({
      value: String(item.id),
      label: `${item.name} (${item.status})`,
    }))
    if (isSingleAgent && !options.some((item) => item.value === String(agentId))) {
      options.unshift({
        value: String(agentId),
        label: agentName || `Agent #${agentId}`,
      })
    }
    return options
  }, [agentId, agentName, clientAgents, isSingleAgent])

  const accounts = accountsQuery.data ?? []
  const filtered = accounts.filter((account) => {
    if (isSingleAgent && account.client_agent_id !== agentId) return false
    if (!isSingleAgent && filterAgentId && String(account.client_agent_id) !== filterAgentId) return false
    if (filterProvider && account.provider_key !== filterProvider) return false
    return true
  })

  const draftProvider = draft ? providerByKey.get(draft.provider_key) : undefined
  const draftAuthModes = draftProvider?.auth?.modes ?? ['api_key', 'browser_oauth']
  const draftFields = providerCredentialFields(draftProvider)
  const draftCredentialProblem =
    draft && draft.auth_mode !== 'browser_oauth'
      ? credentialFieldsProblem(
          draftFields,
          draft.credentials,
          draft.secret_env,
          draft.saved_secret_keys,
        )
      : null

  return (
    <SettingsQueryGuard
      isLoading={accountsQuery.isPending}
      isError={accountsQuery.isError}
      error={accountsQuery.error}
      errorTitle={t('loadFailed')}
      onRetry={() => void accountsQuery.refetch()}
    >
      <div className="flex flex-col gap-4">
        <ResourceToolbar
          filters={
            <>
              {!isSingleAgent && (
                <div className="w-44">
                  <Select
                    size="small"
                    value={filterAgentId}
                    options={[
                      { value: '', label: t('accounts.allAgents') },
                      ...clientAgents.map((item) => ({ value: String(item.id), label: item.name })),
                    ]}
                    onChange={setFilterAgentId}
                  />
                </div>
              )}
              <div className="w-40">
                <Select
                  size="small"
                  value={filterProvider}
                  options={[
                    { value: '', label: t('overview.filterProvider') },
                    ...providers.map((item) => ({
                      value: item.provider,
                      label: item.display_name || item.provider,
                    })),
                  ]}
                  onChange={setFilterProvider}
                />
              </div>
            </>
          }
          summary={
            filtered.length > 0 ? t('accounts.countSummary', { count: filtered.length }) : undefined
          }
          actions={
            <Button
              variant="primary"
              size="small"
              disabled={(!isSingleAgent && clientAgents.length === 0) || providers.length === 0}
              onClick={openCreate}
            >
              <span className="icon-[ri--add-line] size-4" />
              {t('accounts.add')}
            </Button>
          }
        />

        {!isSingleAgent && clientAgents.length === 0 && (
          <Alert tone="warning" title={t('accounts.noAgentsTitle')}>
            {t('accounts.noAgentsHint')}
          </Alert>
        )}

        {filtered.length === 0 ? (
          <div className="rounded-xl border-[0.5px] border-divider-subtle bg-background-section py-6">
            <EmptyState
              icon="icon-[ri--shield-keyhole-line]"
              title={t('accounts.empty')}
              description={t('accounts.emptyHint')}
            />
          </div>
        ) : (
          <div className="flex flex-col gap-3">
            {filtered.map((account) => {
              const provider = providerByKey.get(account.provider_key)
              const supportsBrowserLogin = Boolean(provider?.auth?.browser_login?.supported)
              const supportsLogout = Boolean(provider?.auth?.browser_login?.supports_logout)
              const statusTone =
                account.status === 'ready' ? 'green' : account.status === 'error' ? 'red' : 'gray'
              const moduleLabel = account.module_state
                ? `${account.module_state.version || '-'} · ${account.module_state.state}`
                : t('accounts.moduleMissing')
              const moduleHealthy =
                account.module_state?.state === 'installed' || account.module_state?.state === 'running'
              const moduleFailed = account.module_state?.state === 'failed'

              const menuItems: MenuEntry[] = []
              if (account.auth_mode === 'browser_oauth' && supportsLogout) {
                menuItems.push({
                  label: t('drawer.authPanel.logout'),
                  icon: 'icon-[ri--logout-box-r-line]',
                  disabled: loggingOutId === account.id,
                  onSelect: () => logoutMutation.mutate(account),
                })
                menuItems.push({ type: 'separator' })
              }
              menuItems.push({
                label: t('common.remove'),
                icon: 'icon-[ri--delete-bin-line]',
                destructive: true,
                onSelect: () => void handleDelete(account),
              })

              return (
                <div
                  key={account.id}
                  className="flex flex-col gap-2.5 rounded-xl border-[0.5px] border-components-panel-border bg-background-section/50 p-4"
                >
                  <div className="flex flex-wrap items-center justify-between gap-3">
                    <div className="flex min-w-0 flex-col gap-1">
                      <div className="flex flex-wrap items-center gap-2">
                        <StatusDot
                          tone={account.agent_status === 'ONLINE' ? 'success' : 'error'}
                          size="sm"
                        />
                        <span className="text-text-primary system-sm-semibold">
                          {account.agent_name}
                        </span>
                        <span className="text-text-quaternary">·</span>
                        <span className="text-text-secondary system-sm-medium">
                          {account.provider_display_name}
                        </span>
                        <Badge tone={statusTone}>{t(`accounts.status.${account.status}`)}</Badge>
                      </div>
                      <div className="flex flex-wrap items-center gap-x-3 gap-y-1 text-text-tertiary system-xs-regular tabular-nums">
                        <span>
                          {account.agent_os && account.agent_arch
                            ? `${account.agent_os}-${account.agent_arch}`
                            : `#${account.client_agent_id}`}
                        </span>
                        <span>{t(`drawer.authModes.${account.auth_mode}`)}</span>
                        <span className={account.egress === 'vpn' ? 'text-text-accent' : undefined}>
                          {account.egress === 'vpn'
                            ? t('accounts.egressVpn')
                            : t('accounts.egressDirect')}
                        </span>
                        <span>{t('accounts.concurrency', { count: account.max_concurrency })}</span>
                        <span
                          className={
                            moduleFailed
                              ? 'text-text-destructive'
                              : moduleHealthy
                                ? 'text-text-secondary'
                                : undefined
                          }
                        >
                          {moduleLabel}
                        </span>
                        {account.cli_version && <span>CLI: {account.cli_version}</span>}
                      </div>
                    </div>
                    <div className="flex shrink-0 flex-wrap items-center gap-2">
                      <Button
                        size="small"
                        variant="secondary"
                        loading={checkingId === account.id}
                        onClick={() => checkMutation.mutate(account.id)}
                      >
                        <span className="icon-[ri--pulse-line] size-3.5" />
                        {t('agent.check')}
                      </Button>
                      {supportsBrowserLogin && (
                        <Button
                          size="small"
                          variant="secondary-accent"
                          onClick={() =>
                            onOpenLogin({
                              clientAgentId: account.client_agent_id,
                              clientAgentName: account.agent_name,
                              providerKey: account.provider_key,
                              label: `${account.agent_name} · ${account.provider_display_name}`,
                            })
                          }
                        >
                          <span className="icon-[ri--login-box-line] size-3.5" />
                          {t('agent.browserLoginAction')}
                        </Button>
                      )}
                      <Button size="small" variant="secondary" onClick={() => openEdit(account)}>
                        <span className="icon-[ri--settings-3-line] size-3.5" />
                        {t('drawer.configure')}
                      </Button>
                      <DropdownMenu
                        align="end"
                        trigger={
                          <IconButton
                            size="sm"
                            icon="icon-[ri--more-2-fill]"
                            label={t('common.moreActions')}
                          />
                        }
                        items={menuItems}
                      />
                    </div>
                  </div>
                  {account.error && (
                    <Alert tone="error" title={t('agent.checkFailed')}>
                      <span className="whitespace-pre-wrap break-words system-xs-regular">
                        {account.error}
                      </span>
                    </Alert>
                  )}
                </div>
              )
            })}
          </div>
        )}

        <Dialog
          open={Boolean(draft)}
          onOpenChange={(open) => {
            if (!open) setDraft(null)
          }}
          width={620}
          title={draft?.id === null ? t('accounts.addTitle') : t('accounts.editTitle')}
          footer={
            <>
              <Button onClick={() => setDraft(null)}>{t('common.cancel')}</Button>
              <Button
                variant="primary"
                loading={saveMutation.isPending}
                disabled={
                  !draft?.client_agent_id || !draft?.provider_key || Boolean(draftCredentialProblem)
                }
                onClick={() => draft && !draftCredentialProblem && saveMutation.mutate(draft)}
              >
                {t('save')}
              </Button>
            </>
          }
        >
          {draft && (
            <div className="flex flex-col gap-4">
              <div className="grid grid-cols-1 gap-4 md:grid-cols-2">
                <Field label={t('accounts.agentLabel')} required>
                  <Select
                    value={draft.client_agent_id}
                    disabled={draft.id !== null || isSingleAgent}
                    options={agentSelectOptions}
                    onChange={(client_agent_id) => setDraft({ ...draft, client_agent_id })}
                  />
                </Field>
                <Field label={t('agent.provider')} required>
                  <Select
                    value={draft.provider_key}
                    disabled={draft.id !== null}
                    options={providers.map((item) => ({
                      value: item.provider,
                      label: item.display_name || item.provider,
                    }))}
                    onChange={(provider_key) => {
                      const nextProvider = providerByKey.get(provider_key)
                      setDraft({
                        ...draft,
                        provider_key,
                        auth_mode: defaultAuthMode(nextProvider),
                        credentials: {},
                        secret_env: {},
                        saved_secret_keys: [],
                      })
                    }}
                  />
                </Field>
                <Field label={t('accounts.authModeLabel')}>
                  <Select<ProviderAuthMode>
                    value={draft.auth_mode}
                    options={draftAuthModes.map((mode) => ({
                      value: mode,
                      label: t(`drawer.authModes.${mode}`),
                    }))}
                    onChange={(auth_mode) => setDraft({ ...draft, auth_mode })}
                  />
                </Field>
                <Field label={t('accounts.egressLabel')}>
                  <Select<AiMachineAccountEgress>
                    value={draft.egress}
                    options={[
                      { value: 'direct', label: t('accounts.egressDirect') },
                      { value: 'vpn', label: t('accounts.egressVpn') },
                    ]}
                    onChange={(egress) => setDraft({ ...draft, egress })}
                  />
                </Field>
                <Field label={t('accounts.maxConcurrencyLabel')}>
                  <NumberInput
                    value={draft.max_concurrency}
                    min={1}
                    max={64}
                    onChange={(max_concurrency) => setDraft({ ...draft, max_concurrency })}
                  />
                </Field>
              </div>
              {draft.auth_mode === 'browser_oauth' ? (
                <Alert tone="info" title={t('drawer.authModes.browser_oauth')}>
                  {t('accounts.oauthHint')}
                </Alert>
              ) : (
                <CredentialFieldsEditor
                  fields={draftFields}
                  credentials={draft.credentials}
                  secretEnv={draft.secret_env}
                  savedSecretKeys={draft.saved_secret_keys}
                  disabled={!draftProvider}
                  onChange={({ credentials, secret_env }) =>
                    setDraft({ ...draft, credentials, secret_env })
                  }
                />
              )}
            </div>
          )}
        </Dialog>
      </div>
    </SettingsQueryGuard>
  )
}

export function MachineAccountsSettingsPanel({
  agent,
  onDirtyChange,
}: {
  agent?: PluginClientAgentSummary
  onDirtyChange: (dirty: boolean) => void
}) {
  const queryClient = useQueryClient()
  const providersQuery = useProviders()
  const clientAgentsQuery = useQuery({
    queryKey: aiKeys.machineAccountAgents(null),
    queryFn: () => aiApi.machineAccountAgents(null),
  })
  const [loginTarget, setLoginTarget] = useState<AuthLoginTarget | null>(null)

  useEffect(() => {
    onDirtyChange(false)
  }, [onDirtyChange])

  const providers = useMemo(
    () => (providersQuery.data ?? []).filter((item) => item.enabled !== false),
    [providersQuery.data],
  )
  const providersByKey = useMemo(() => providerMap(providersQuery.data), [providersQuery.data])
  const loginProvider = loginTarget ? providersByKey.get(loginTarget.providerKey) : undefined

  return (
    <>
      <MachineAccountsSection
        providers={providers}
        clientAgents={clientAgentsQuery.data ?? []}
        agentId={agent?.id}
        agentName={agent?.name}
        onOpenLogin={setLoginTarget}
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
    </>
  )
}
