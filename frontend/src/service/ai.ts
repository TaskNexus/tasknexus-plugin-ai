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
  default_runner?: string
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

export type AgentCheckRunnerInfo = {
  key: string
  label: string
  vpn: boolean
}

export type AgentCheckVpnInfo = {
  ready: boolean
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
  agent_id?: string
  home_dir?: string
  api_key_configured: boolean
  adc_enabled: boolean
  cli_login: AgentCliLoginStatus
  runner?: AgentCheckRunnerInfo
  vpn?: AgentCheckVpnInfo
}

export type AgentCheckResult = {
  ok: boolean
  version: string
  error: string
  runner?: AgentCheckRunnerInfo
  vpn?: AgentCheckVpnInfo
  auth_status?: AgentAuthStatusResult
}

export type RunnerHealthResult = {
  ok: boolean
  runner: AgentCheckRunnerInfo
  status: string
  version: string
  active_runs: number
  max_concurrency: number
  latency_ms: number | null
  vpn?: AgentCheckVpnInfo
  error: string
}

export type AgentAuthLogoutResult = {
  ok: boolean
  message: string
  error: string
}

export type AuthLoginSessionStatus = 'running' | 'succeeded' | 'failed' | 'cancelled' | 'timeout'

export type AuthLoginStartResponse = {
  session_id: string
  agent_id: string
  provider: string
  flow: ProviderAuthFlow
  status: AuthLoginSessionStatus
  home_dir: string
  runner: AgentCheckRunnerInfo
  vpn?: AgentCheckVpnInfo
}

export type AuthLoginPollResponse = {
  session_id: string
  agent_id: string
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
  runner?: string
  executable?: string
  home_dir?: string
  credentials?: Record<string, string>
  secret_env?: Record<string, string>
  env?: Record<string, string>
  options?: Record<string, unknown>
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
  authStatus: (agentId: string) => [...aiKeys.all, 'auth-status', agentId] as const,
}

export const aiApi = {
  providers: () =>
    http.get<ProviderMeta[]>('/api/ai/providers/').then((response) => response.data),
  agents: (projectId?: string | number | null) => {
    const global = projectId === undefined || projectId === null
    const config = (
      global ? { silent403: true } : { params: { project_id: projectId } }
    ) as Parameters<typeof http.get>[1]
    return http.get<AgentInfo[]>('/api/ai/agents/', config).then((response) => response.data)
  },
  checkAgent: (payload: { agent_id: string; project_id?: number }) =>
    http.post<AgentCheckResult>('/api/ai/agents/check/', payload).then((response) => response.data),
  listAgentModels: (payload: AgentModelsRequest) =>
    http.post<AgentModelsResult>('/api/ai/agents/models/', payload).then((response) => response.data),
  checkRunnerHealth: (payload: { runner?: string }) =>
    http.post<RunnerHealthResult>('/api/ai/runners/health/', payload).then((response) => response.data),
  getAgentAuthStatus: (payload: { agent_id: string }) =>
    http.post<AgentAuthStatusResult>('/api/ai/agents/auth/status/', payload).then((response) => response.data),
  logoutAgent: (payload: { agent_id: string }) =>
    http.post<AgentAuthLogoutResult>('/api/ai/agents/auth/logout/', payload).then((response) => response.data),
  startAgentAuthLogin: (payload: { agent_id: string; login_options?: Record<string, string> }) =>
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
}

export function useProviders() {
  return useQuery({ queryKey: aiKeys.providers(), queryFn: aiApi.providers, staleTime: 60_000 })
}

/** Enabled providers keyed by provider key; a disabled vendor plugin is absent from the map. */
export function providerMap(providers: ProviderMeta[] | undefined) {
  const map = new Map<string, ProviderMeta>()
  for (const provider of providers ?? []) {
    if (provider.enabled !== false) map.set(provider.provider, provider)
  }
  return map
}
