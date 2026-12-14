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

export type AgentCheckResult = {
  ok: boolean
  version: string
  error: string
  runner?: AgentCheckRunnerInfo
  vpn?: AgentCheckVpnInfo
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
