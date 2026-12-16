import '@testing-library/jest-dom/vitest'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { fireEvent, render, screen, waitFor } from '@testing-library/react'
import i18next from 'i18next'
import { I18nextProvider, initReactI18next } from 'react-i18next'
import { MemoryRouter } from 'react-router'
import { http, pluginsApi } from '@tasknexus/plugin-sdk'
import { aiSettingsLocale } from './locales'
import { GeneralAiSection } from './general-ai-section'
import { MachineAccountsSettingsPanel } from './machine-accounts-section'

const i18n = i18next.createInstance()
void i18n.use(initReactI18next).init({
  lng: 'zh',
  resources: { zh: { aiSettings: aiSettingsLocale.zh } },
  interpolation: { prefix: '{', suffix: '}' },
})

function renderWithProviders(element: React.ReactElement) {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  })
  return render(
    <MemoryRouter>
      <I18nextProvider i18n={i18n}>
        <QueryClientProvider client={client}>{element}</QueryClientProvider>
      </I18nextProvider>
    </MemoryRouter>,
  )
}

const mockProviders = [
  {
    provider: 'antigravity',
    display_name: 'Antigravity CLI',
    icon: 'icon-[ri--planet-line]',
    default_executable: 'agy',
    supports_native_session: true,
    supports_model_override: true,
    suggested_models: ['gemini-4-neon-high'],
    credential_fields: [{ key: 'GEMINI_API_KEY', label: 'Gemini API Key', type: 'secret' }],
    secret_env_keys: ['GEMINI_API_KEY'],
    auth: {
      modes: ['browser_oauth', 'adc', 'api_key'],
      default_mode: 'browser_oauth',
      browser_login: {
        supported: true,
        flow: 'browser_code',
        label: 'Google 账号浏览器登录',
        description: '打开授权链接并粘贴授权码',
        input_placeholder: '粘贴授权码',
        supports_status: true,
        supports_logout: true,
        options: [],
      },
    },
    option_fields: [],
    enabled: true,
  },
]

const mockClientAgents = [
  {
    id: 11,
    name: 'win-build-01',
    status: 'ONLINE',
    os: 'windows',
    arch: 'x64',
    features: ['ai'],
    modules_state: [{ id: 'ai.antigravity', version: '1.0.0', state: 'installed' }],
    account_count: 1,
  },
]

const mockMachineAccounts = [
  {
    id: 101,
    client_agent_id: 11,
    agent_name: 'win-build-01',
    agent_status: 'ONLINE',
    agent_os: 'windows',
    agent_arch: 'x64',
    provider_key: 'antigravity',
    provider_display_name: 'Antigravity CLI',
    provider_enabled: true,
    auth_mode: 'browser_oauth',
    credentials: {},
    secret_env: {},
    has_secret_env: false,
    max_concurrency: 2,
    egress: 'direct',
    status: 'unknown',
    cli_version: '',
    checked_at: null,
    error: '',
    available_models: [],
    module_state: { id: 'ai.antigravity', version: '1.0.0', state: 'installed' },
    vpn_status: null,
    created_at: null,
    updated_at: null,
  },
]

describe('GeneralAiSection unified agent UI & remote machine login', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    vi.mocked(pluginsApi.getGlobalConfig).mockResolvedValue({
      plugin_id: 'ai',
      config: {
        execution: {
          node_version: '24.11.0',
          default_timeout_seconds: 1800,
          max_timeout_seconds: 7200,
          max_concurrency: 8,
          max_runs_per_user: 2,
        },
        agents: [
          {
            id: 'agy-main',
            name: 'Antigravity',
            provider: 'antigravity',
            enabled: true,
            executable: '',
            default_model: 'gemini-4-neon-high',
            available_models: ['gemini-4-neon-high'],
            timeout_seconds: 0,
            extra_args: [],
            env: {},
            options: {},
          },
        ],
      },
    } as never)
    vi.mocked(http.get).mockImplementation(async (url: string) => {
      if (url === '/api/ai/providers/') return { data: mockProviders } as never
      if (url === '/api/ai/machine-accounts/agents/') return { data: mockClientAgents } as never
      if (url === '/api/ai/machine-accounts/') return { data: mockMachineAccounts } as never
      if (url.startsWith('/api/ai/agents/auth/login/auth-1/')) {
        return {
          data: {
            session_id: 'auth-1',
            client_agent_id: 11,
            provider: 'antigravity',
            flow: 'browser_code',
            status: 'running',
            return_code: null,
            error: '',
            output_chunk: 'Open https://accounts.google.com/o/oauth2/auth?x=1\nEnter authorization code: ',
            next_offset: 75,
            auth_url: 'https://accounts.google.com/o/oauth2/auth?x=1',
            user_code: '',
            needs_input: true,
            input_prompt: '请输入授权码',
            hint: '',
          },
        } as never
      }
      return { data: [] } as never
    })
    vi.mocked(http.post).mockImplementation(async (url: string) => {
      if (url === '/api/ai/agents/auth/login/start/') {
        return {
          data: {
            session_id: 'auth-1',
            client_agent_id: 11,
            provider: 'antigravity',
            flow: 'browser_code',
            status: 'running',
            home_dir: '~/.tasknexus/ai-auth/antigravity',
          },
        } as never
      }
      if (url === '/api/ai/agents/auth/login/auth-1/input/') {
        return { data: { ok: true } } as never
      }
      if (url === '/api/ai/agents/auth/login/auth-1/cancel/') {
        return { data: { cancelled: true } } as never
      }
      return { data: {} } as never
    })
  })

  it('switches between Agents and Runtime & Quotas tabs with read-only node version', async () => {
    renderWithProviders(<GeneralAiSection onDirtyChange={vi.fn()} />)
    await waitFor(() => expect(screen.getByText('Antigravity')).toBeInTheDocument())
    expect(screen.queryByRole('tab', { name: /构建机账号/ })).not.toBeInTheDocument()
    expect(screen.getByRole('button', { name: /管理构建机账号/ })).toBeInTheDocument()

    fireEvent.click(screen.getByRole('tab', { name: /运行时与限流/ }))
    expect(screen.getByText('Node.js 运行时模块')).toBeInTheDocument()
    expect(screen.getByText('24.11.0')).toBeInTheDocument()
    expect(screen.getByRole('button', { name: '前往 TaskNexus Agent 配置' })).toBeInTheDocument()
    expect(screen.getByText('超时与并发配额')).toBeInTheDocument()

    fireEvent.click(screen.getByRole('tab', { name: /Agent 管理/ }))
    fireEvent.click(screen.getByRole('button', { name: /配置/ }))
    await waitFor(() => expect(screen.getByTestId('drawer')).toBeInTheDocument())
  })

  it('starts remote browser login for a machine account in standalone and single-agent panels', async () => {
    renderWithProviders(
      <MachineAccountsSettingsPanel
        agent={{
          id: 11,
          name: 'win-build-01',
          status: 'ONLINE',
          platform: 'windows',
          arch: 'x64',
          features: ['ai'],
          is_enrolled: true,
          is_revoked: false,
        }}
        onDirtyChange={vi.fn()}
      />,
    )
    await waitFor(() => expect(screen.getByText('1.0.0 · installed')).toBeInTheDocument())
    expect(screen.queryByText('全部构建机')).not.toBeInTheDocument()

    fireEvent.click(screen.getByRole('button', { name: /浏览器登录/ }))
    await waitFor(() =>
      expect(http.post).toHaveBeenCalledWith('/api/ai/agents/auth/login/start/', {
        client_agent_id: 11,
        provider: 'antigravity',
        login_options: {},
      }),
    )
    await waitFor(() =>
      expect(screen.getByText('https://accounts.google.com/o/oauth2/auth?x=1')).toBeInTheDocument(),
    )

    fireEvent.change(screen.getByPlaceholderText('粘贴授权码'), { target: { value: 'my-oauth-code' } })
    fireEvent.click(screen.getByRole('button', { name: '提交授权码' }))

    await waitFor(() =>
      expect(http.post).toHaveBeenCalledWith('/api/ai/agents/auth/login/auth-1/input/', {
        data: 'my-oauth-code\n',
      }),
    )
  })
})
