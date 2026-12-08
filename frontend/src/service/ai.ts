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

export type ProviderOptionField = {
  key: string
  label: string
  type: 'bool' | 'select' | 'string'
  choices?: ProviderOptionChoice[]
  default?: unknown
  /** Any non-default value is dangerous. */
  dangerous?: boolean
  /** These values are dangerous. */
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
  suggested_models: string[]
  credential_fields?: ProviderCredentialField[]
  secret_env_keys: string[]
  option_fields: ProviderOptionField[]
  enabled: boolean
}

export type AgentCheckResult = { ok: boolean; version: string; error: string }

export const aiKeys = {
  all: ['ai-plugin-ai'] as const,
  providers: () => [...aiKeys.all, 'providers'] as const,
  agents: (projectId: string | number | null) =>
    [...aiKeys.all, 'agents', projectId === null ? 'global' : String(projectId)] as const,
}

export const aiApi = {
  providers: () =>
    http.get<ProviderMeta[]>('/api/ai/providers/').then((response) => response.data),
  /**
   * Without a project: every global agent (used to bind agents to a project).
   * The global list is requested with `silent403` so a caller can fall back to the project list.
   */
  agents: (projectId?: string | number | null) => {
    const global = projectId === undefined || projectId === null
    const config = (
      global ? { silent403: true } : { params: { project_id: projectId } }
    ) as Parameters<typeof http.get>[1]
    return http.get<AgentInfo[]>('/api/ai/agents/', config).then((response) => response.data)
  },
  checkAgent: (payload: { agent_id: string; project_id?: number }) =>
    http.post<AgentCheckResult>('/api/ai/agents/check/', payload).then((response) => response.data),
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
