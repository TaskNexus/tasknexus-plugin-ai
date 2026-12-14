import type { ProviderMeta, ProviderOptionField } from '@/service/ai'
import {
  SECRET_MASK,
  agentIdProblem,
  credentialFieldsProblem,
  credentialUrlProblem,
  dangerousFields,
  envKeyProblem,
  isDangerousValue,
  normalizeGlobalConfig,
  normalizeProjectConfig,
  providerCredentialFields,
  secretEnvPayload,
  serializeGlobalConfig,
  serializeProjectConfig,
  validateGlobalConfig,
  workingDirProblem,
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
  it('checks env keys against the runner rules', () => {
    expect(envKeyProblem('FOO_BAR1')).toBeNull()
    expect(envKeyProblem('foo')).toBe('invalid')
    expect(envKeyProblem('1ABC')).toBe('invalid')
    expect(envKeyProblem('PATH')).toBe('forbidden')
    expect(envKeyProblem('LD_PRELOAD')).toBe('forbidden')
    expect(envKeyProblem('DYLD_INSERT_LIBRARIES')).toBe('forbidden')
  })

  it('checks agent ids', () => {
    expect(agentIdProblem('claude-main', ['claude-main'])).toBeNull()
    expect(agentIdProblem('', [])).toBe('required')
    expect(agentIdProblem('../x', [])).toBe('invalid')
    expect(agentIdProblem('a', ['a', 'a'])).toBe('duplicate')
  })

  it('reports the first invalid agent of the global config', () => {
    const config = normalizeGlobalConfig({
      agents: [
        { id: 'ok', provider: 'claude' },
        { id: 'bad', provider: 'claude', env: { NODE_OPTIONS: '--x' } },
      ],
    })
    expect(validateGlobalConfig(config)).toEqual({ agentIndex: 1, code: 'env.forbidden' })
    expect(
      validateGlobalConfig(normalizeGlobalConfig({ execution: { mode: 'remote_runner', runner_url: '' } })),
    ).toEqual({ agentIndex: null, code: 'runnerUrlRequired' })
  })

  it('validates project working directories lexically', () => {
    expect(workingDirProblem('', '/data/workspaces', 3)).toBeNull()
    expect(workingDirProblem('/data/workspaces/3', '/data/workspaces', 3)).toBeNull()
    expect(workingDirProblem('/data/workspaces/3/repo/', '/data/workspaces/', '3')).toBeNull()
    expect(workingDirProblem('/data/workspaces/./3//repo', '/data/workspaces', 3)).toBeNull()
    expect(workingDirProblem('data/workspaces/3', '/data/workspaces', 3)).toBe('absolute')
    expect(workingDirProblem('/data/workspaces/3/../4', '/data/workspaces', 3)).toBe('dotdot')
    expect(workingDirProblem('/data/workspaces/33', '/data/workspaces', 3)).toBe('outside')
    expect(workingDirProblem('/tmp', '/data/workspaces', 3)).toBe('outside')
  })

  it('validates credential URLs and project atomic credential bundles', () => {
    const fields = providerCredentialFields(claude)
    expect(credentialUrlProblem('')).toBeNull()
    expect(credentialUrlProblem('https://api.anthropic.com')).toBeNull()
    expect(credentialUrlProblem('ftp://bad.example.com')).toBe('invalidUrl')

    expect(
      credentialFieldsProblem(fields, { ANTHROPIC_BASE_URL: 'https://proxy.example.com' }, {}, [], {
        requireSecretForUrl: true,
      }),
    ).toBe('urlRequiresSecret')
    expect(
      credentialFieldsProblem(
        fields,
        { ANTHROPIC_BASE_URL: 'https://proxy.example.com' },
        { ANTHROPIC_API_KEY: SECRET_MASK },
        ['ANTHROPIC_API_KEY'],
        { requireSecretForUrl: true },
      ),
    ).toBeNull()
    expect(
      credentialFieldsProblem(
        fields,
        { ANTHROPIC_BASE_URL: 'https://proxy.example.com' },
        { ANTHROPIC_API_KEY: 'sk-proj' },
        [],
        { requireSecretForUrl: true },
      ),
    ).toBeNull()

    const badGlobal = normalizeGlobalConfig({
      agents: [{ id: 'c', provider: 'claude', credentials: { ANTHROPIC_BASE_URL: 'not-a-url' } }],
    })
    expect(validateGlobalConfig(badGlobal, new Map([['claude', claude]]))).toEqual({
      agentIndex: 0,
      code: 'credentials.invalidUrl',
    })
  })

  it('validates extra runners and agent runner references', () => {
    const valid = normalizeGlobalConfig({
      execution: {
        runner_url: 'http://ai-agent-runner:8790',
        runners: {
          vpn: { label: 'VPN 出口', url: 'http://ai-agent-runner-vpn:8790', vpn: true },
        },
      },
      agents: [{ id: 'claude-main', provider: 'claude', runner: 'vpn' }],
    })
    expect(validateGlobalConfig(valid)).toBeNull()

    const badKey = normalizeGlobalConfig({
      execution: {
        runner_url: 'http://ai-agent-runner:8790',
        runners: { default: { label: 'bad', url: 'http://x:8790', vpn: false } },
      },
    })
    expect(validateGlobalConfig(badKey)).toEqual({ agentIndex: null, code: 'extraRunnerKeyInvalid' })

    const missingRunner = normalizeGlobalConfig({
      execution: { runner_url: 'http://ai-agent-runner:8790', runners: {} },
      agents: [{ id: 'claude-main', provider: 'claude', runner: 'vpn' }],
    })
    expect(validateGlobalConfig(missingRunner)).toEqual({ agentIndex: 0, code: 'agentRunnerMissing' })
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
  it('serializes the global config without leaking unknown options and keeps the runner token', () => {
    const raw = {
      execution: { runner_url: 'http://runner:8790', runner_token: SECRET_MASK },
      agents: [
        {
          id: 'claude-main',
          provider: 'claude',
          extra_args: ['--verbose', ' ', ''],
          env: { FOO: 'bar' },
          credentials: { ANTHROPIC_BASE_URL: ' https://proxy.example.com ', IGNORED_URL: 'https://no.example.com' },
          secret_env: { ANTHROPIC_API_KEY: SECRET_MASK },
          options: { permission_mode: 'bypassPermissions', removed_option: 1, full_auto: 'true' },
          available_models: ['sonnet', 'sonnet', ' opus '],
        },
      ],
    }
    const baseline = normalizeGlobalConfig(raw)
    const form = normalizeGlobalConfig(raw)
    const payload = serializeGlobalConfig(form, baseline, new Map([['claude', claude]]), '')
    expect(payload.execution.runner_token).toBe(SECRET_MASK)
    expect(payload.agents[0]).toMatchObject({
      id: 'claude-main',
      name: 'claude-main',
      extra_args: ['--verbose'],
      env: { FOO: 'bar' },
      credentials: { ANTHROPIC_BASE_URL: 'https://proxy.example.com' },
      secret_env: { ANTHROPIC_API_KEY: SECRET_MASK },
      options: { permission_mode: 'bypassPermissions', full_auto: true },
      available_models: ['sonnet', 'opus'],
    })
    expect(serializeGlobalConfig(form, baseline, new Map(), 'new-token').execution.runner_token).toBe(
      'new-token',
    )
  })

  it('clears models when the provider does not support model override', () => {
    const fixedProvider: ProviderMeta = {
      ...claude,
      provider: 'deepseek',
      supports_model_override: false,
      suggested_models: [],
    }
    const raw = {
      agents: [
        {
          id: 'dsh',
          provider: 'deepseek',
          default_model: 'stale-model',
          available_models: ['stale-model'],
        },
      ],
    }
    const baseline = normalizeGlobalConfig(raw)
    const payload = serializeGlobalConfig(
      normalizeGlobalConfig(raw),
      baseline,
      new Map([['deepseek', fixedProvider]]),
      '',
    )
    expect(payload.agents[0].default_model).toBe('')
    expect(payload.agents[0].available_models).toEqual([])
  })

  it('serializes only restricted project fields and drops empty overrides', () => {
    const baseline = normalizeProjectConfig({
      inherit_global_agents: false,
      bound_agent_ids: ['claude-main'],
      agent_overrides: { 'claude-main': { secret_env: { ANTHROPIC_API_KEY: SECRET_MASK } } },
      workspace_root: '/data/workspaces',
    })
    const form = {
      ...baseline,
      default_agent_id: 'claude-main',
      agent_overrides: {
        'claude-main': {
          working_dir: ' /data/workspaces/3/repo ',
          default_model: 'opus',
          timeout_seconds: 600,
          credentials: { ANTHROPIC_BASE_URL: ' https://proj.example.com ' },
          secret_env: {},
        },
        codex: { working_dir: '', default_model: '', timeout_seconds: 0, credentials: {}, secret_env: {} },
        gone: { working_dir: '/data/workspaces/3', default_model: '', timeout_seconds: 0, credentials: {}, secret_env: {} },
      },
    }
    const payload = serializeProjectConfig(form, baseline, {
      knownAgentIds: ['claude-main', 'codex'],
      secretKeysFor: (agentId) => (agentId === 'claude-main' ? ['ANTHROPIC_API_KEY'] : []),
      credentialKeysFor: (agentId) => (agentId === 'claude-main' ? ['ANTHROPIC_BASE_URL'] : []),
    })
    expect(payload).toEqual({
      inherit_global_agents: false,
      bound_agent_ids: ['claude-main'],
      default_agent_id: 'claude-main',
      agent_overrides: {
        'claude-main': {
          working_dir: '/data/workspaces/3/repo',
          default_model: 'opus',
          timeout_seconds: 600,
          credentials: { ANTHROPIC_BASE_URL: 'https://proj.example.com' },
          secret_env: { ANTHROPIC_API_KEY: '' },
        },
      },
    })
  })
})
