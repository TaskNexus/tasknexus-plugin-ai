import { useQuery } from '@tanstack/react-query'
import { http } from '@tasknexus/plugin-sdk'
import type { AgentInfo } from './chat'

export type ProviderOptionChoice = { value: string; label: string }

export type ProviderCredentialFieldType = 'secret' | 'url' | 'text' | 'select'

export type ProviderCredentialField = {
  key: string
  label: string
  type: ProviderCredentialFieldType
  placeholder?: string
  description?: string
  choices?: ProviderOptionChoice[]
  default?: string
}

export type ProviderAuthMode = 'browser_oauth' | 'api_key' | 'adc'

export type ProviderAuthFlow = 'browser_code' | 'browser_poll' | 'device_code'

export type ProviderAuthLoginOption = {
  key: string
  label: string
  type: 'select' | 'text'
  placeholder?: string
  description?: string
  default?: string
  choices?: ProviderOptionChoice[]
}

export type ProviderBrowserLoginMeta = {
  supported: boolean
  flow: ProviderAuthFlow
  label: string
  description: string
  input_placeholder: string
  supports_status: boolean
  supports_logout: boolean
  options: ProviderAuthLoginOption[]
}

export type ProviderAuthMeta = {
  modes: ProviderAuthMode[]
  default_mode: ProviderAuthMode
  browser_login: ProviderBrowserLoginMeta
}

export type ProviderOptionScope = 'agent' | 'runtime'

export type ProviderSupportedPresets = {
  execution_mode?: string[]
  reasoning_effort?: string[]
}

export type ProviderOptionField = {
  key: string
  label: string
  type: 'bool' | 'select' | 'string'
  scope?: ProviderOptionScope
  choices?: ProviderOptionChoice[]
  default?: unknown
  dangerous?: boolean
  dangerous_values?: unknown[]
  description?: string
}

export type ProviderMeta = {
  provider: string
  display_name: string
  icon: string
  default_executable: string
  supports_native_session: boolean
  supports_model_override: boolean
  supports_dynamic_mcp?: boolean
  supports_dynamic_models?: boolean
  supported_presets?: ProviderSupportedPresets
  suggested_models: string[]
  credential_fields?: ProviderCredentialField[]
  secret_env_keys: string[]
  auth?: ProviderAuthMeta
  option_fields: ProviderOptionField[]
  enabled: boolean
}

export type AgentCheckVpnInfo = {
  enabled?: boolean
  healthy?: boolean
  node?: string
  delay_ms?: number | null
  error?: string
}

export type AgentCliLoginStatus = {
  supported: boolean
  logged_in: boolean
  auth_method: string
  account: string
  detail: string
  error: string
}

export type AgentAuthStatusResult = {
  client_agent_id?: number
  provider?: string
  home_dir?: string
  api_key_configured: boolean
  adc_enabled: boolean
  cli_login: AgentCliLoginStatus
  vpn?: AgentCheckVpnInfo
}

export type AgentModuleStateBrief = {
  id: string
  version: string
  state: string
  error?: string
  health?: Record<string, unknown>
}

export type AiClientAgent = {
  id: number
  name: string
  status: string
  os: string
  arch: string
  features: string[]
  modules_state: AgentModuleStateBrief[]
  account_count: number
}

export type AiMachineAccountEgress = 'direct' | 'vpn'

export type AiMachineAccountStatus = 'unknown' | 'ready' | 'error'

export type AiMachineAccount = {
  id: number
  client_agent_id: number
  agent_name: string
  agent_status: string
  agent_os: string
  agent_arch: string
  provider_key: string
  provider_display_name: string
  provider_enabled: boolean
  auth_mode: ProviderAuthMode
  credentials: Record<string, string>
  secret_env: Record<string, string>
  has_secret_env: boolean
  max_concurrency: number
  egress: AiMachineAccountEgress
  status: AiMachineAccountStatus
  cli_version: string
  checked_at: string | null
  error: string
  available_models: string[]
  module_state: AgentModuleStateBrief | null
  vpn_status: AgentCheckVpnInfo | null
  created_at: string | null
  updated_at: string | null
}

export type AiMachineAccountCreatePayload = {
  client_agent_id: number
  provider_key: string
  auth_mode: ProviderAuthMode
  credentials?: Record<string, string>
  secret_env?: Record<string, string>
  max_concurrency?: number
  egress?: AiMachineAccountEgress
}

export type AiMachineAccountUpdatePayload = {
  auth_mode?: ProviderAuthMode
  credentials?: Record<string, string>
  secret_env?: Record<string, string>
  max_concurrency?: number
  egress?: AiMachineAccountEgress
}

export type AgentCheckResult = {
  ok: boolean
  version: string
  error: string
  vpn?: AgentCheckVpnInfo
  auth_status?: AgentAuthStatusResult
  account?: AiMachineAccount
}

export type AgentAuthLogoutResult = {
  ok: boolean
  message: string
  error: string
}

export type AuthLoginSessionStatus = 'running' | 'succeeded' | 'failed' | 'cancelled' | 'timeout'

export type AuthLoginStartResponse = {
  session_id: string
  client_agent_id: number
  provider: string
  flow: ProviderAuthFlow
  status: AuthLoginSessionStatus
  home_dir: string
  vpn?: AgentCheckVpnInfo
}

export type AuthLoginPollResponse = {
  session_id: string
  client_agent_id: number
  provider: string
  flow: ProviderAuthFlow
  status: AuthLoginSessionStatus
  return_code: number | null
  error: string
  output_chunk: string
  next_offset: number
  auth_url: string
  user_code: string
  needs_input: boolean
  input_prompt: string
  hint: string
  auth_status?: AgentAuthStatusResult
}

export type AgentModelsSource = 'cli' | 'api' | 'unsupported' | 'none'

export type AgentModelsResult = {
  models: string[]
  source: AgentModelsSource
  error: string
}

export type AgentModelsRequest = {
  agent_id?: string
  project_id?: number | string
  provider?: string
  client_agent_id?: number
  executable?: string
}

export const aiKeys = {
  all: ['ai-plugin-ai'] as const,
  providers: () => [...aiKeys.all, 'providers'] as const,
  agents: (projectId: string | number | null) =>
    [...aiKeys.all, 'agents', projectId === null ? 'global' : String(projectId)] as const,
  models: (agentId: string, projectId?: string | number | null) =>
    [
      ...aiKeys.all,
      'models',
      agentId,
      projectId === undefined || projectId === null ? 'global' : String(projectId),
    ] as const,
  machineAccounts: () => [...aiKeys.all, 'machine-accounts'] as const,
  machineAccountAgents: (projectId?: string | number | null) =>
    [
      ...aiKeys.all,
      'machine-account-agents',
      projectId === undefined || projectId === null ? 'global' : String(projectId),
    ] as const,
}

export const aiApi = {
  providers: () =>
    http.get<ProviderMeta[]>('/api/ai/providers/').then((response) => response.data),
  agents: (projectId?: string | number | null) => {
    const isGlobal = projectId === undefined || projectId === null
    const config = (
      isGlobal ? { silent403: true } : { params: { project_id: projectId } }
    ) as Parameters<typeof http.get>[1]
    return http.get<AgentInfo[]>('/api/ai/agents/', config).then((response) => response.data)
  },
  checkAgent: (payload: { agent_id: string; project_id?: number; client_agent_id?: number }) =>
    http.post<AgentCheckResult>('/api/ai/agents/check/', payload).then((response) => response.data),
  listAgentModels: (payload: AgentModelsRequest) =>
    http.post<AgentModelsResult>('/api/ai/agents/models/', payload).then((response) => response.data),
  getAgentAuthStatus: (payload: { client_agent_id: number; provider?: string; agent_id?: string }) =>
    http.post<AgentAuthStatusResult>('/api/ai/agents/auth/status/', payload).then((response) => response.data),
  logoutAgent: (payload: { client_agent_id: number; provider?: string; agent_id?: string }) =>
    http.post<AgentAuthLogoutResult>('/api/ai/agents/auth/logout/', payload).then((response) => response.data),
  startAgentAuthLogin: (payload: {
    client_agent_id: number
    provider?: string
    agent_id?: string
    login_options?: Record<string, string>
  }) =>
    http.post<AuthLoginStartResponse>('/api/ai/agents/auth/login/start/', payload).then((response) => response.data),
  pollAgentAuthLogin: (sessionId: string, offset = 0) =>
    http
      .get<AuthLoginPollResponse>(`/api/ai/agents/auth/login/${encodeURIComponent(sessionId)}/`, {
        params: { offset },
      })
      .then((response) => response.data),
  sendAgentAuthLoginInput: (sessionId: string, data: string) =>
    http
      .post<{ ok: boolean }>(`/api/ai/agents/auth/login/${encodeURIComponent(sessionId)}/input/`, { data })
      .then((response) => response.data),
  cancelAgentAuthLogin: (sessionId: string) =>
    http
      .post<{ cancelled: boolean }>(`/api/ai/agents/auth/login/${encodeURIComponent(sessionId)}/cancel/`, {})
      .then((response) => response.data),
  machineAccountAgents: (projectId?: string | number | null) =>
    http
      .get<AiClientAgent[]>('/api/ai/machine-accounts/agents/', {
        params: projectId !== undefined && projectId !== null ? { project_id: projectId } : undefined,
      })
      .then((response) => response.data),
  machineAccounts: () =>
    http.get<AiMachineAccount[]>('/api/ai/machine-accounts/').then((response) => response.data),
  createMachineAccount: (payload: AiMachineAccountCreatePayload) =>
    http.post<AiMachineAccount>('/api/ai/machine-accounts/', payload).then((response) => response.data),
  updateMachineAccount: (accountId: number, payload: AiMachineAccountUpdatePayload) =>
    http.patch<AiMachineAccount>(`/api/ai/machine-accounts/${accountId}/`, payload).then((response) => response.data),
  deleteMachineAccount: (accountId: number) =>
    http.delete<void>(`/api/ai/machine-accounts/${accountId}/`).then(() => undefined),
  checkMachineAccount: (accountId: number) =>
    http.post<AgentCheckResult>(`/api/ai/machine-accounts/${accountId}/check/`, {}).then((response) => response.data),
  listMachineAccountModels: (accountId: number) =>
    http
      .post<AgentModelsResult>(`/api/ai/machine-accounts/${accountId}/models/`, {})
      .then((response) => response.data),
}

export function useProviders() {
  return useQuery({ queryKey: aiKeys.providers(), queryFn: aiApi.providers, staleTime: 60_000 })
}

export function providerMap(providers: ProviderMeta[] | undefined) {
  const map = new Map<string, ProviderMeta>()
  for (const provider of providers ?? []) {
    if (provider.enabled !== false) map.set(provider.provider, provider)
  }
  return map
}
