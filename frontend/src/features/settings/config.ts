import type { ProviderCredentialField, ProviderMeta, ProviderOptionField } from '@/service/ai'

/** Serialized value of a stored secret. Submitting it back keeps the stored value. */
export const SECRET_MASK = '***'

export type ExecutionMode = 'remote_runner' | 'local'

export type ExecutionRunnerConfig = {
  label: string
  url: string
  vpn: boolean
}

export type ExecutionConfig = {
  mode: ExecutionMode
  runner_url: string
  runner_token: string
  runners: Record<string, ExecutionRunnerConfig>
  default_timeout_seconds: number
  max_timeout_seconds: number
  max_concurrency: number
  max_runs_per_user: number
  workspace_root: string
}

export type GlobalAgentConfig = {
  id: string
  name: string
  provider: string
  enabled: boolean
  runner: string
  executable: string
  default_model: string
  available_models: string[]
  working_dir: string
  home_dir: string
  timeout_seconds: number
  extra_args: string[]
  env: Record<string, string>
  credentials: Record<string, string>
  secret_env: Record<string, string>
  options: Record<string, unknown>
}

export type AiGlobalConfig = { execution: ExecutionConfig; agents: GlobalAgentConfig[] }

export type AgentOverride = {
  working_dir: string
  default_model: string
  timeout_seconds: number
  credentials: Record<string, string>
  secret_env: Record<string, string>
  knowledge_dataset_ids?: string[]
  knowledge_retrieval_mode?: 'auto' | 'mcp' | 'inject'
}

export type AiProjectConfig = {
  inherit_global_agents: boolean
  bound_agent_ids: string[]
  default_agent_id: string
  agent_overrides: Record<string, AgentOverride>
}

/** Read-only hints the backend may add to the project config response (not part of the payload). */
export type ProjectConfigHints = { workspace_root: string; max_timeout_seconds: number }

export const DEFAULT_WORKSPACE_ROOT = '/data/workspaces'
export const DEFAULT_MAX_TIMEOUT_SECONDS = 7200

export const defaultExecution: ExecutionConfig = {
  mode: 'remote_runner',
  runner_url: 'http://ai-agent-runner:8790',
  runner_token: '',
  runners: {},
  default_timeout_seconds: 1800,
  max_timeout_seconds: DEFAULT_MAX_TIMEOUT_SECONDS,
  max_concurrency: 4,
  max_runs_per_user: 2,
  workspace_root: DEFAULT_WORKSPACE_ROOT,
}

export const DEFAULT_AGENT_WORKING_DIR = '/data/workspaces/{project_id}'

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
const RUNNER_KEY_PATTERN = /^[a-z0-9][a-z0-9-]{0,24}$/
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
    runner: text(item.runner),
    executable: text(item.executable),
    default_model: text(item.default_model),
    available_models: stringList(item.available_models),
    working_dir: text(item.working_dir),
    home_dir: text(item.home_dir),
    timeout_seconds: toInt(item.timeout_seconds, 0),
    extra_args: stringList(item.extra_args),
    env: stringRecord(item.env),
    credentials: stringRecord(item.credentials),
    secret_env: stringRecord(item.secret_env),
    options: isRecord(item.options) ? { ...item.options } : {},
  }
}

export function normalizeGlobalConfig(raw: unknown): AiGlobalConfig {
  const config = isRecord(raw) ? raw : {}
  const execution = isRecord(config.execution) ? config.execution : {}
  const runners: Record<string, ExecutionRunnerConfig> = {}
  if (isRecord(execution.runners)) {
    for (const [key, entry] of Object.entries(execution.runners)) {
      if (!isRecord(entry)) continue
      runners[key] = {
        label: text(entry.label) || key,
        url: text(entry.url),
        vpn: Boolean(entry.vpn),
      }
    }
  }
  return {
    execution: {
      mode: execution.mode === 'local' ? 'local' : 'remote_runner',
      runner_url: text(execution.runner_url ?? defaultExecution.runner_url),
      runner_token: text(execution.runner_token),
      runners,
      default_timeout_seconds: toInt(
        execution.default_timeout_seconds,
        defaultExecution.default_timeout_seconds,
      ),
      max_timeout_seconds: toInt(execution.max_timeout_seconds, defaultExecution.max_timeout_seconds),
      max_concurrency: toInt(execution.max_concurrency, defaultExecution.max_concurrency),
      max_runs_per_user: toInt(execution.max_runs_per_user, defaultExecution.max_runs_per_user),
      workspace_root: text(execution.workspace_root) || defaultExecution.workspace_root,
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

export function createAgent(
  provider: ProviderMeta | undefined,
  existingIds: string[],
  availableRunners?: Record<string, ExecutionRunnerConfig>,
) {
  const providerKey = provider?.provider ?? ''
  const preferredRunner =
    provider?.default_runner && availableRunners && provider.default_runner in availableRunners
      ? provider.default_runner
      : ''
  return normalizeAgent({
    id: suggestAgentId(providerKey, existingIds),
    name: provider?.display_name ?? '',
    provider: providerKey,
    enabled: true,
    runner: preferredRunner,
    working_dir: DEFAULT_AGENT_WORKING_DIR,
  })
}

// ---------- provider options ----------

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

/** `dangerous_values` lists dangerous values; `dangerous: true` means any non-default value. */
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

function coerceOption(field: ProviderOptionField, value: unknown) {
  if (field.type === 'bool') return value === true || value === 'true'
  return text(value)
}

// ---------- validation ----------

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

export function validateGlobalConfig(
  config: AiGlobalConfig,
  providers?: Map<string, ProviderMeta>,
): GlobalConfigProblem | null {
  const execution = config.execution
  if (execution.mode === 'remote_runner' && !execution.runner_url.trim()) {
    return { agentIndex: null, code: 'runnerUrlRequired' }
  }
  for (const [runnerKey, runnerEntry] of Object.entries(execution.runners)) {
    const cleanKey = runnerKey.trim()
    if (!RUNNER_KEY_PATTERN.test(cleanKey) || cleanKey === 'default') {
      return { agentIndex: null, code: 'extraRunnerKeyInvalid' }
    }
    if (!CREDENTIAL_URL_PATTERN.test(runnerEntry.url.trim())) {
      return { agentIndex: null, code: 'extraRunnerUrlInvalid' }
    }
  }
  if (!execution.workspace_root.startsWith('/')) {
    return { agentIndex: null, code: 'workspaceRootAbsolute' }
  }
  const ids = config.agents.map((agent) => agent.id)
  for (const [index, agent] of config.agents.entries()) {
    const idProblem = agentIdProblem(agent.id, ids)
    if (idProblem) return { agentIndex: index, code: `agentId.${idProblem}` }
    if (!agent.provider) return { agentIndex: index, code: 'providerRequired' }
    if (agent.runner && !(agent.runner in execution.runners)) {
      return { agentIndex: index, code: 'agentRunnerMissing' }
    }
    for (const key of Object.keys(agent.env)) {
      if (!key.trim()) continue
      const problem = envKeyProblem(key.trim())
      if (problem) return { agentIndex: index, code: `env.${problem}` }
    }
    const fields = providerCredentialFields(providers?.get(agent.provider))
    const credentialProblem = credentialFieldsProblem(fields, agent.credentials, agent.secret_env, [])
    if (credentialProblem) return { agentIndex: index, code: `credentials.${credentialProblem}` }
  }
  return null
}

/**
 * Lexical check mirroring the backend (PurePosixPath): absolute, no `..`,
 * and inside `<workspace_root>/<project_id>/`.
 */
export function workingDirProblem(
  path: string,
  workspaceRoot: string,
  projectId: string | number,
): 'absolute' | 'dotdot' | 'outside' | null {
  const value = path.trim()
  if (!value) return null
  if (!value.startsWith('/')) return 'absolute'
  const segments = value.split('/').filter((segment) => segment && segment !== '.')
  if (segments.includes('..')) return 'dotdot'
  const normalized = `/${segments.join('/')}`
  const rootSegments = workspaceRoot.split('/').filter((segment) => segment && segment !== '.')
  const base = `/${[...rootSegments, String(projectId)].join('/')}`
  return normalized === base || normalized.startsWith(`${base}/`) ? null : 'outside'
}

// ---------- serialization ----------

/**
 * Builds the secret_env payload: SECRET_MASK keeps a stored value, a new value replaces it,
 * and a stored key the user removed is sent as "" (delete) when the key is still allowed.
 */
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

export function serializeAgent(
  agent: GlobalAgentConfig,
  baseline: GlobalAgentConfig | undefined,
  provider: ProviderMeta | undefined,
) {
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
  const fields = providerCredentialFields(provider)
  const credentialKeys = provider
    ? fields.filter((field) => field.type !== 'secret').map((field) => field.key)
    : undefined
  const secretKeys = provider
    ? fields.filter((field) => field.type === 'secret').map((field) => field.key)
    : undefined
  const savedKeys = baseline ? Object.keys(baseline.secret_env) : []
  return {
    id: agent.id.trim(),
    name: agent.name.trim() || agent.id.trim(),
    provider: agent.provider,
    enabled: agent.enabled,
    runner: agent.runner.trim(),
    executable: agent.executable.trim(),
    default_model:
      provider && !provider.supports_model_override ? '' : agent.default_model.trim(),
    available_models:
      provider && !provider.supports_model_override ? [] : cleanList(agent.available_models),
    working_dir: agent.working_dir.trim(),
    home_dir: agent.home_dir.trim(),
    timeout_seconds: Math.max(0, agent.timeout_seconds),
    extra_args: agent.extra_args.map((arg) => arg.trim()).filter(Boolean),
    env,
    credentials: credentialsPayload(agent.credentials, credentialKeys),
    secret_env: secretEnvPayload(agent.secret_env, savedKeys, secretKeys),
    options,
  }
}

export function serializeGlobalConfig(
  config: AiGlobalConfig,
  baseline: AiGlobalConfig,
  providers: Map<string, ProviderMeta>,
  runnerTokenDraft: string,
) {
  const baselineAgents = new Map(baseline.agents.map((agent) => [agent.id, agent]))
  const runners: Record<string, ExecutionRunnerConfig> = {}
  for (const [runnerKey, entry] of Object.entries(config.execution.runners)) {
    const cleanKey = runnerKey.trim()
    if (!cleanKey) continue
    runners[cleanKey] = {
      label: entry.label.trim() || cleanKey,
      url: entry.url.trim(),
      vpn: Boolean(entry.vpn),
    }
  }
  return {
    execution: {
      ...config.execution,
      runner_url: config.execution.runner_url.trim(),
      runner_token: runnerTokenDraft.trim() || baseline.execution.runner_token || '',
      runners,
      workspace_root: config.execution.workspace_root.trim().replace(/\/+$/, '') || '/',
    },
    agents: config.agents.map((agent) =>
      serializeAgent(agent, baselineAgents.get(agent.id), providers.get(agent.provider)),
    ),
  }
}

function normalizeOverride(raw: unknown): AgentOverride {
  const item = isRecord(raw) ? raw : {}
  const rawMode = text(item.knowledge_retrieval_mode)
  const mode = rawMode === 'mcp' || rawMode === 'inject' ? rawMode : 'auto'
  return {
    working_dir: text(item.working_dir),
    default_model: text(item.default_model),
    timeout_seconds: toInt(item.timeout_seconds, 0),
    credentials: stringRecord(item.credentials),
    secret_env: stringRecord(item.secret_env),
    knowledge_dataset_ids: cleanList(stringList(item.knowledge_dataset_ids)),
    knowledge_retrieval_mode: mode,
  }
}

export function emptyOverride(): AgentOverride {
  return {
    working_dir: '',
    default_model: '',
    timeout_seconds: 0,
    credentials: {},
    secret_env: {},
    knowledge_dataset_ids: [],
    knowledge_retrieval_mode: 'auto',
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
    agent_overrides: overrides,
  }
}

export function projectConfigHints(raw: unknown): ProjectConfigHints {
  const config = isRecord(raw) ? raw : {}
  return {
    workspace_root: text(config.workspace_root) || DEFAULT_WORKSPACE_ROOT,
    max_timeout_seconds: toInt(config.max_timeout_seconds, DEFAULT_MAX_TIMEOUT_SECONDS),
  }
}

export function serializeProjectConfig(
  config: AiProjectConfig,
  baseline: AiProjectConfig,
  options: {
    knownAgentIds?: string[]
    secretKeysFor: (agentId: string) => string[] | undefined
    credentialKeysFor?: (agentId: string) => string[] | undefined
  },
) {
  const known = options.knownAgentIds ? new Set(options.knownAgentIds) : null
  const overrides: Record<string, Partial<AgentOverride>> = {}
  for (const [agentId, override] of Object.entries(config.agent_overrides)) {
    if (known && !known.has(agentId)) continue
    const savedKeys = Object.keys(baseline.agent_overrides[agentId]?.secret_env ?? {})
    const secretEnv = secretEnvPayload(override.secret_env, savedKeys, options.secretKeysFor(agentId))
    const credentials = credentialsPayload(override.credentials, options.credentialKeysFor?.(agentId))
    const entry: Partial<AgentOverride> = {}
    if (override.working_dir.trim()) entry.working_dir = override.working_dir.trim()
    if (override.default_model.trim()) entry.default_model = override.default_model.trim()
    if (override.timeout_seconds > 0) entry.timeout_seconds = override.timeout_seconds
    if (Object.keys(credentials).length > 0) entry.credentials = credentials
    if (Object.keys(secretEnv).length > 0) entry.secret_env = secretEnv
    const kbIds = cleanList(override.knowledge_dataset_ids ?? [])
    if (kbIds.length > 0) entry.knowledge_dataset_ids = kbIds
    if (override.knowledge_retrieval_mode && override.knowledge_retrieval_mode !== 'auto') {
      entry.knowledge_retrieval_mode = override.knowledge_retrieval_mode
    }
    if (Object.keys(entry).length > 0) overrides[agentId] = entry
  }
  return {
    inherit_global_agents: config.inherit_global_agents,
    bound_agent_ids: cleanList(config.bound_agent_ids),
    default_agent_id: config.default_agent_id,
    agent_overrides: overrides,
  }
}
