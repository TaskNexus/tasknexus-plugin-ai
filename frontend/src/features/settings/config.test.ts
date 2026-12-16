import type { ProviderMeta, ProviderOptionField } from '@/service/ai'
import {
  SECRET_MASK,
  agentIdProblem,
  credentialUrlProblem,
  dangerousFields,
  envKeyProblem,
  isDangerousValue,
  normalizeGlobalConfig,
  normalizeProjectConfig,
  secretEnvPayload,
  serializeGlobalConfig,
  serializeProjectConfig,
  splitOptionFields,
  validateGlobalConfig,
} from './config'

const permissionMode: ProviderOptionField = {
  key: 'permission_mode',
  label: '权限模式',
  type: 'select',
  choices: [
    { value: 'default', label: '默认' },
    { value: 'bypassPermissions', label: '跳过所有确认' },
  ],
  default: 'default',
  dangerous_values: ['bypassPermissions'],
}
const fullAuto: ProviderOptionField = { key: 'full_auto', label: 'Full auto', type: 'bool', default: false, dangerous: true }

const claude: ProviderMeta = {
  provider: 'claude',
  display_name: 'Claude Code',
  icon: 'icon-[ri--claude-line]',
  default_executable: 'claude',
  supports_native_session: true,
  supports_model_override: true,
  suggested_models: ['sonnet', 'opus'],
  credential_fields: [
    { key: 'ANTHROPIC_API_KEY', label: 'API Key', type: 'secret' },
    { key: 'ANTHROPIC_BASE_URL', label: 'API Base URL', type: 'url' },
  ],
  secret_env_keys: ['ANTHROPIC_API_KEY'],
  option_fields: [permissionMode, fullAuto],
  enabled: true,
}

describe('dangerous options', () => {
  it('flags dangerous_values and non-default values of dangerous fields', () => {
    expect(isDangerousValue(permissionMode, 'default')).toBe(false)
    expect(isDangerousValue(permissionMode, 'bypassPermissions')).toBe(true)
    expect(isDangerousValue(permissionMode, undefined)).toBe(false)
    expect(isDangerousValue(fullAuto, false)).toBe(false)
    expect(isDangerousValue(fullAuto, true)).toBe(true)
  })

  it('lists the dangerous fields of an agent', () => {
    const agent = normalizeGlobalConfig({
      agents: [{ id: 'c', provider: 'claude', options: { permission_mode: 'bypassPermissions' } }],
    }).agents[0]
    expect(dangerousFields(agent, claude).map((field) => field.key)).toEqual(['permission_mode'])
    expect(dangerousFields(agent, undefined)).toEqual([])
  })
})

describe('validation', () => {
  it('checks env keys against forbidden rules', () => {
    expect(envKeyProblem('FOO_BAR1')).toBeNull()
    expect(envKeyProblem('foo')).toBe('invalid')
    expect(envKeyProblem('1ABC')).toBe('invalid')
    expect(envKeyProblem('PATH')).toBe('forbidden')
    expect(envKeyProblem('LD_PRELOAD')).toBe('forbidden')
    expect(envKeyProblem('DYLD_INSERT_LIBRARIES')).toBe('forbidden')
  })

  it('checks agent ids and node_version', () => {
    expect(agentIdProblem('claude-main', ['claude-main'])).toBeNull()
    expect(agentIdProblem('', [])).toBe('required')
    expect(agentIdProblem('../x', [])).toBe('invalid')
    expect(agentIdProblem('a', ['a', 'a'])).toBe('duplicate')
    expect(validateGlobalConfig(normalizeGlobalConfig({ execution: { node_version: '24.11.0' } }))).toBeNull()
    expect(validateGlobalConfig(normalizeGlobalConfig({ execution: { node_version: 'bad version!' } }))).toEqual({
      agentIndex: null,
      code: 'nodeVersionInvalid',
    })
  })

  it('reports the first invalid agent of the global config', () => {
    const config = normalizeGlobalConfig({
      agents: [
        { id: 'ok', provider: 'claude' },
        { id: 'bad', provider: 'claude', env: { NODE_OPTIONS: '--x' } },
      ],
    })
    expect(validateGlobalConfig(config)).toEqual({ agentIndex: 1, code: 'env.forbidden' })
  })

  it('splits agent-scoped and runtime-scoped option fields', () => {
    const provider: ProviderMeta = {
      ...claude,
      option_fields: [
        { ...permissionMode, scope: 'runtime' },
        { key: 'model_provider', label: '模型提供方', type: 'select', scope: 'agent', default: 'default' },
        fullAuto,
      ],
    }
    const { agentFields, runtimeFields } = splitOptionFields(provider)
    expect(agentFields.map((field) => field.key)).toEqual(['model_provider'])
    expect(runtimeFields.map((field) => field.key)).toEqual(['permission_mode', 'full_auto'])
  })

  it('validates credential URLs', () => {
    expect(credentialUrlProblem('')).toBeNull()
    expect(credentialUrlProblem('https://api.anthropic.com')).toBeNull()
    expect(credentialUrlProblem('ftp://bad.example.com')).toBe('invalidUrl')
  })
})

describe('secrets', () => {
  it('keeps masked values, replaces typed values and deletes removed keys', () => {
    expect(
      secretEnvPayload({ A: SECRET_MASK, B: 'new-b', C: '' }, ['A', 'D', 'E'], ['A', 'B', 'C', 'D']),
    ).toEqual({ A: SECRET_MASK, B: 'new-b', D: '' })
  })

  it('drops keys the provider does not declare', () => {
    expect(secretEnvPayload({ OTHER: 'x' }, [], ['ANTHROPIC_API_KEY'])).toEqual({})
  })
})

describe('serialization', () => {
  it('serializes global config without unknown options or legacy runner/secret fields', () => {
    const form = normalizeGlobalConfig({
      execution: { node_version: ' 24.11.0 ' },
      agents: [
        {
          id: 'claude-main',
          provider: 'claude',
          extra_args: ['--verbose', ' ', ''],
          env: { FOO: 'bar' },
          options: { permission_mode: 'bypassPermissions', removed_option: 1, full_auto: 'true' },
          available_models: ['sonnet', 'sonnet', ' opus '],
        },
      ],
    })
    const payload = serializeGlobalConfig(form, new Map([['claude', claude]]))
    expect(payload.execution.node_version).toBe('24.11.0')
    expect(payload.agents[0]).toMatchObject({
      id: 'claude-main',
      name: 'claude-main',
      extra_args: ['--verbose'],
      env: { FOO: 'bar' },
      options: { permission_mode: 'bypassPermissions', full_auto: true },
      available_models: ['sonnet', 'opus'],
    })
    expect('secret_env' in payload.agents[0]).toBe(false)
    expect('credentials' in payload.agents[0]).toBe(false)
  })

  it('clears models when the provider does not support model override', () => {
    const fixedProvider: ProviderMeta = {
      ...claude,
      provider: 'deepseek',
      supports_model_override: false,
      suggested_models: [],
    }
    const payload = serializeGlobalConfig(
      normalizeGlobalConfig({
        agents: [
          {
            id: 'dsh',
            provider: 'deepseek',
            default_model: 'stale-model',
            available_models: ['stale-model'],
          },
        ],
      }),
      new Map([['deepseek', fixedProvider]]),
    )
    expect(payload.agents[0].default_model).toBe('')
    expect(payload.agents[0].available_models).toEqual([])
  })

  it('serializes restricted project fields including execution_agent_ids', () => {
    const form = normalizeProjectConfig({
      inherit_global_agents: false,
      bound_agent_ids: ['claude-main'],
      default_agent_id: 'claude-main',
      execution_agent_ids: [3, 7, 3],
      agent_overrides: {
        'claude-main': {
          default_model: 'opus',
          timeout_seconds: 600,
          default_options: { permission_mode: 'acceptEdits', model_provider: 'gemini' },
        },
        codex: { default_model: '', timeout_seconds: 0, default_options: {} },
        gone: { default_model: 'opus', timeout_seconds: 0, default_options: {} },
      },
    })
    const payload = serializeProjectConfig(form, {
      knownAgentIds: ['claude-main', 'codex'],
      runtimeOptionFieldsFor: (agentId) => (agentId === 'claude-main' ? [permissionMode] : []),
    })
    expect(payload).toEqual({
      inherit_global_agents: false,
      bound_agent_ids: ['claude-main'],
      default_agent_id: 'claude-main',
      execution_agent_ids: [3, 7],
      allow_workspace_dangerous_mode: false,
      agent_overrides: {
        'claude-main': {
          default_model: 'opus',
          timeout_seconds: 600,
          default_options: { permission_mode: 'acceptEdits' },
        },
      },
    })
  })
})
