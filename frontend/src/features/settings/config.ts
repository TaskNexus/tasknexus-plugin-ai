import type { ProviderCredentialField, ProviderMeta, ProviderOptionField } from '@/service/ai'

export const SECRET_MASK = '***'

export type ExecutionConfig = {
  node_version: string
  default_timeout_seconds: number
  max_timeout_seconds: number
  max_concurrency: number
  max_runs_per_user: number
}

export type GlobalAgentConfig = {
  id: string
  name: string
  provider: string
  enabled: boolean
  executable: string
  default_model: string
  available_models: string[]
  timeout_seconds: number
  extra_args: string[]
  env: Record<string, string>
  options: Record<string, unknown>
}

export type AiGlobalConfig = { execution: ExecutionConfig; agents: GlobalAgentConfig[] }

export type AgentOverride = {
  default_model: string
  timeout_seconds: number
  default_options: Record<string, unknown>
}

export type AiProjectConfig = {
  inherit_global_agents: boolean
  bound_agent_ids: string[]
  default_agent_id: string
  execution_agent_ids: number[]
  agent_overrides: Record<string, AgentOverride>
  allow_workspace_dangerous_mode: boolean
}

export type ProjectConfigHints = { max_timeout_seconds: number }

export const DEFAULT_MAX_TIMEOUT_SECONDS = 7200

export const defaultExecution: ExecutionConfig = {
  node_version: '',
  default_timeout_seconds: 1800,
  max_timeout_seconds: DEFAULT_MAX_TIMEOUT_SECONDS,
  max_concurrency: 4,
  max_runs_per_user: 2,
}

export const FORBIDDEN_ENV_KEYS = new Set([
  'PATH',
  'HOME',
  'USER',
  'LOGNAME',
  'SHELL',
  'TMPDIR',
  'TMP',
  'TEMP',
  'NODE_OPTIONS',
  'NODE_PATH',
  'PYTHONPATH',
  'PYTHONHOME',
  'PYTHONSTARTUP',
  'BASH_ENV',
  'ENV',
  'PROMPT_COMMAND',
  'IFS',
  'GIT_SSH_COMMAND',
  '_TN_LANDLOCK_CONFIG',
])

const ENV_KEY_PATTERN = /^[A-Z_][A-Z0-9_]*$/
const AGENT_ID_PATTERN = /^[a-z0-9][a-z0-9_-]{0,63}$/
const VERSION_PATTERN = /^[A-Za-z0-9][A-Za-z0-9._+-]{0,63}$/
const CREDENTIAL_URL_PATTERN = /^https?:\/\/[^\s'"`]+$/

function isRecord(value: unknown): value is Record<string, unknown> {
  return Boolean(value) && typeof value === 'object' && !Array.isArray(value)
}

function text(value: unknown) {
  return typeof value === 'string' ? value : value === null || value === undefined ? '' : String(value)
}

export function toInt(value: unknown, fallback: number) {
  const parsed = typeof value === 'number' ? value : Number.parseInt(text(value), 10)
  return Number.isFinite(parsed) ? Math.trunc(parsed) : fallback
}

function stringList(value: unknown) {
  return Array.isArray(value) ? value.map(text) : []
}

function positiveIntList(value: unknown) {
  if (!Array.isArray(value)) return []
  const result: number[] = []
  for (const item of value) {
    const parsed = toInt(item, 0)
    if (parsed > 0 && !result.includes(parsed)) result.push(parsed)
  }
  return result
}

function stringRecord(value: unknown) {
  const result: Record<string, string> = {}
  if (!isRecord(value)) return result
  for (const [key, item] of Object.entries(value)) result[key] = text(item)
  return result
}

export function normalizeAgent(raw: unknown): GlobalAgentConfig {
  const item = isRecord(raw) ? raw : {}
  return {
    id: text(item.id),
    name: text(item.name),
    provider: text(item.provider),
    enabled: item.enabled !== false,
    executable: text(item.executable),
    default_model: text(item.default_model),
    available_models: stringList(item.available_models),
    timeout_seconds: toInt(item.timeout_seconds, 0),
    extra_args: stringList(item.extra_args),
    env: stringRecord(item.env),
    options: isRecord(item.options) ? { ...item.options } : {},
  }
}

export function normalizeGlobalConfig(raw: unknown): AiGlobalConfig {
  const config = isRecord(raw) ? raw : {}
  const execution = isRecord(config.execution) ? config.execution : {}
  return {
    execution: {
      node_version: text(execution.node_version),
      default_timeout_seconds: toInt(
        execution.default_timeout_seconds,
        defaultExecution.default_timeout_seconds,
      ),
      max_timeout_seconds: toInt(execution.max_timeout_seconds, defaultExecution.max_timeout_seconds),
      max_concurrency: toInt(execution.max_concurrency, defaultExecution.max_concurrency),
      max_runs_per_user: toInt(execution.max_runs_per_user, defaultExecution.max_runs_per_user),
    },
    agents: Array.isArray(config.agents) ? config.agents.map(normalizeAgent) : [],
  }
}

export function suggestAgentId(provider: string, existingIds: string[]) {
  const base = (provider || 'agent').toLowerCase().replace(/[^a-z0-9_-]/g, '-') || 'agent'
  const taken = new Set(existingIds)
  if (!taken.has(base)) return base
  for (let index = 2; ; index += 1) {
    const candidate = `${base}-${index}`
    if (!taken.has(candidate)) return candidate
  }
}

export function createAgent(provider: ProviderMeta | undefined, existingIds: string[]) {
  const providerKey = provider?.provider ?? ''
  return normalizeAgent({
    id: suggestAgentId(providerKey, existingIds),
    name: provider?.display_name ?? '',
    provider: providerKey,
    enabled: true,
  })
}

function sameValue(left: unknown, right: unknown) {
  return text(left) === text(right)
}

export function fieldDefault(field: ProviderOptionField) {
  if (field.default !== undefined) return field.default
  if (field.type === 'bool') return false
  if (field.type === 'select') return field.choices?.[0]?.value ?? ''
  return ''
}

export function optionValue(field: ProviderOptionField, options: Record<string, unknown>) {
  return field.key in options ? options[field.key] : fieldDefault(field)
}

export function isDangerousValue(field: ProviderOptionField, value: unknown) {
  const current = value === undefined ? fieldDefault(field) : value
  if (field.dangerous_values?.some((item) => sameValue(item, current))) return true
  if (field.dangerous) return !sameValue(current, fieldDefault(field))
  return false
}

export function dangerousFields(agent: GlobalAgentConfig, provider: ProviderMeta | undefined) {
  return (provider?.option_fields ?? []).filter((field) =>
    isDangerousValue(field, optionValue(field, agent.options)),
  )
}

export function splitOptionFields(provider: ProviderMeta | undefined): {
  agentFields: ProviderOptionField[]
  runtimeFields: ProviderOptionField[]
} {
  const agentFields: ProviderOptionField[] = []
  const runtimeFields: ProviderOptionField[] = []
  for (const field of provider?.option_fields ?? []) {
    if (field.scope === 'agent') agentFields.push(field)
    else runtimeFields.push(field)
  }
  return { agentFields, runtimeFields }
}

function coerceOption(field: ProviderOptionField, value: unknown) {
  if (field.type === 'bool') return value === true || value === 'true'
  return text(value)
}

export function envKeyProblem(key: string): 'invalid' | 'forbidden' | null {
  if (!ENV_KEY_PATTERN.test(key)) return 'invalid'
  if (FORBIDDEN_ENV_KEYS.has(key) || key.startsWith('LD_') || key.startsWith('DYLD_')) {
    return 'forbidden'
  }
  return null
}

export function agentIdProblem(id: string, allIds: string[]): 'required' | 'invalid' | 'duplicate' | null {
  if (!id.trim()) return 'required'
  if (!AGENT_ID_PATTERN.test(id)) return 'invalid'
  if (allIds.filter((item) => item === id).length > 1) return 'duplicate'
  return null
}

export function providerCredentialFields(provider: ProviderMeta | undefined): ProviderCredentialField[] {
  if (!provider) return []
  if (Array.isArray(provider.credential_fields) && provider.credential_fields.length > 0) {
    return provider.credential_fields
  }
  return (provider.secret_env_keys ?? []).map((key) => ({
    key,
    label: key,
    type: 'secret',
  }))
}

export function credentialUrlProblem(value: string): 'invalidUrl' | null {
  const trimmed = value.trim()
  if (!trimmed) return null
  return CREDENTIAL_URL_PATTERN.test(trimmed) ? null : 'invalidUrl'
}

export function credentialFieldsProblem(
  fields: ProviderCredentialField[],
  credentials: Record<string, string>,
  secretEnv: Record<string, string>,
  savedSecretKeys: string[],
  options?: { requireSecretForUrl?: boolean },
): 'invalidUrl' | 'urlRequiresSecret' | null {
  let hasCustomUrl = false
  for (const field of fields) {
    if (field.type !== 'url') continue
    const value = (credentials[field.key] ?? '').trim()
    if (!value) continue
    if (credentialUrlProblem(value)) return 'invalidUrl'
    hasCustomUrl = true
  }
  if (options?.requireSecretForUrl && hasCustomUrl) {
    const saved = new Set(savedSecretKeys)
    const hasSecret = fields.some((field) => {
      if (field.type !== 'secret') return false
      const value = secretEnv[field.key]
      if (!value) return false
      if (value === SECRET_MASK) return saved.has(field.key)
      return value.trim().length > 0
    })
    if (!hasSecret) return 'urlRequiresSecret'
  }
  return null
}

export type GlobalConfigProblem = { agentIndex: number | null; code: string }

export function validateGlobalConfig(config: AiGlobalConfig): GlobalConfigProblem | null {
  const nodeVersion = config.execution.node_version.trim()
  if (nodeVersion && !VERSION_PATTERN.test(nodeVersion)) {
    return { agentIndex: null, code: 'nodeVersionInvalid' }
  }
  const ids = config.agents.map((agent) => agent.id)
  for (const [index, agent] of config.agents.entries()) {
    const idProblem = agentIdProblem(agent.id, ids)
    if (idProblem) return { agentIndex: index, code: `agentId.${idProblem}` }
    if (!agent.provider) return { agentIndex: index, code: 'providerRequired' }
    for (const key of Object.keys(agent.env)) {
      if (!key.trim()) continue
      const problem = envKeyProblem(key.trim())
      if (problem) return { agentIndex: index, code: `env.${problem}` }
    }
  }
  return null
}

export function secretEnvPayload(
  draft: Record<string, string>,
  savedKeys: string[],
  allowedKeys?: string[],
) {
  const allowed = allowedKeys ? new Set(allowedKeys) : null
  const payload: Record<string, string> = {}
  const saved = new Set(savedKeys)
  for (const [rawKey, value] of Object.entries(draft)) {
    const key = rawKey.trim()
    if (!key || (allowed && !allowed.has(key))) continue
    if (value === SECRET_MASK) {
      if (saved.has(key)) payload[key] = SECRET_MASK
      continue
    }
    if (value.trim()) payload[key] = value.trim()
    else if (saved.has(key)) payload[key] = SECRET_MASK
  }
  for (const key of saved) {
    if (key in payload || (allowed && !allowed.has(key))) continue
    payload[key] = ''
  }
  return payload
}

export function credentialsPayload(draft: Record<string, string>, allowedKeys?: string[]) {
  const allowed = allowedKeys ? new Set(allowedKeys) : null
  const payload: Record<string, string> = {}
  for (const [rawKey, value] of Object.entries(draft)) {
    const key = rawKey.trim()
    const trimmed = value.trim()
    if (!key || !trimmed || (allowed && !allowed.has(key))) continue
    payload[key] = trimmed
  }
  return payload
}

function cleanList(values: string[]) {
  return Array.from(new Set(values.map((value) => value.trim()).filter(Boolean)))
}

export function serializeAgent(agent: GlobalAgentConfig, provider: ProviderMeta | undefined) {
  const env: Record<string, string> = {}
  for (const [key, value] of Object.entries(agent.env)) {
    if (key.trim()) env[key.trim()] = value
  }
  let options: Record<string, unknown> = { ...agent.options }
  if (provider) {
    options = {}
    for (const field of provider.option_fields ?? []) {
      if (field.key in agent.options) options[field.key] = coerceOption(field, agent.options[field.key])
    }
  }
  return {
    id: agent.id.trim(),
    name: agent.name.trim() || agent.id.trim(),
    provider: agent.provider,
    enabled: agent.enabled,
    executable: agent.executable.trim(),
    default_model:
      provider && !provider.supports_model_override ? '' : agent.default_model.trim(),
    available_models:
      provider && !provider.supports_model_override ? [] : cleanList(agent.available_models),
    timeout_seconds: Math.max(0, agent.timeout_seconds),
    extra_args: agent.extra_args.map((arg) => arg.trim()).filter(Boolean),
    env,
    options,
  }
}

export function serializeGlobalConfig(
  config: AiGlobalConfig,
  providers: Map<string, ProviderMeta>,
) {
  return {
    execution: {
      ...config.execution,
      node_version: config.execution.node_version.trim(),
    },
    agents: config.agents.map((agent) => serializeAgent(agent, providers.get(agent.provider))),
  }
}

function normalizeOverride(raw: unknown): AgentOverride {
  const item = isRecord(raw) ? raw : {}
  return {
    default_model: text(item.default_model),
    timeout_seconds: toInt(item.timeout_seconds, 0),
    default_options: isRecord(item.default_options) ? { ...item.default_options } : {},
  }
}

export function emptyOverride(): AgentOverride {
  return {
    default_model: '',
    timeout_seconds: 0,
    default_options: {},
  }
}

export function normalizeProjectConfig(raw: unknown): AiProjectConfig {
  const config = isRecord(raw) ? raw : {}
  const overrides: Record<string, AgentOverride> = {}
  if (isRecord(config.agent_overrides)) {
    for (const [agentId, value] of Object.entries(config.agent_overrides)) {
      overrides[agentId] = normalizeOverride(value)
    }
  }
  return {
    inherit_global_agents: config.inherit_global_agents !== false,
    bound_agent_ids: cleanList(stringList(config.bound_agent_ids)),
    default_agent_id: text(config.default_agent_id),
    execution_agent_ids: positiveIntList(config.execution_agent_ids),
    agent_overrides: overrides,
    allow_workspace_dangerous_mode: config.allow_workspace_dangerous_mode === true,
  }
}

export function projectConfigHints(raw: unknown): ProjectConfigHints {
  const config = isRecord(raw) ? raw : {}
  return {
    max_timeout_seconds: toInt(config.max_timeout_seconds, DEFAULT_MAX_TIMEOUT_SECONDS),
  }
}

export function serializeProjectConfig(
  config: AiProjectConfig,
  options: {
    knownAgentIds?: string[]
    runtimeOptionFieldsFor?: (agentId: string) => ProviderOptionField[] | undefined
  } = {},
) {
  const known = options.knownAgentIds ? new Set(options.knownAgentIds) : null
  const overrides: Record<string, Partial<AgentOverride>> = {}
  for (const [agentId, override] of Object.entries(config.agent_overrides)) {
    if (known && !known.has(agentId)) continue
    const entry: Partial<AgentOverride> = {}
    if (override.default_model.trim()) entry.default_model = override.default_model.trim()
    if (override.timeout_seconds > 0) entry.timeout_seconds = override.timeout_seconds
    const runtimeFields = options.runtimeOptionFieldsFor?.(agentId)
    const defaultOptions: Record<string, unknown> = {}
    if (runtimeFields) {
      for (const field of runtimeFields) {
        if (field.key in override.default_options && override.default_options[field.key] !== undefined) {
          defaultOptions[field.key] = coerceOption(field, override.default_options[field.key])
        }
      }
    } else {
      Object.assign(defaultOptions, override.default_options)
    }
    if (Object.keys(defaultOptions).length > 0) entry.default_options = defaultOptions
    if (Object.keys(entry).length > 0) overrides[agentId] = entry
  }
  return {
    inherit_global_agents: config.inherit_global_agents,
    bound_agent_ids: cleanList(config.bound_agent_ids),
    default_agent_id: config.default_agent_id,
    execution_agent_ids: positiveIntList(config.execution_agent_ids),
    agent_overrides: overrides,
    allow_workspace_dangerous_mode: Boolean(config.allow_workspace_dangerous_mode),
  }
}
