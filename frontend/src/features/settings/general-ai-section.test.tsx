import '@testing-library/jest-dom/vitest'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { fireEvent, render, screen, waitFor } from '@testing-library/react'
import i18next from 'i18next'
import { I18nextProvider, initReactI18next } from 'react-i18next'
import { http, pluginsApi } from '@tasknexus/plugin-sdk'
import { aiSettingsLocale } from './locales'
import { GeneralAiSection } from './general-ai-section'

const i18n = i18next.createInstance()
void i18n.use(initReactI18next).init({
  lng: 'zh',
  resources: { zh: { aiSettings: aiSettingsLocale.zh } },
  interpolation: { prefix: '{', suffix: '}' },
})

function renderSection() {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  })
  return render(
    <I18nextProvider i18n={i18n}>
      <QueryClientProvider client={client}>
        <GeneralAiSection onDirtyChange={vi.fn()} />
      </QueryClientProvider>
    </I18nextProvider>,
  )
}

const mockProviders = [
  {
    provider: 'antigravity',
    display_name: 'Antigravity CLI',
    icon: 'icon-[ri--planet-line]',
    default_executable: 'agy',
    default_runner: 'vpn',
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
  {
    provider: 'cursor',
    display_name: 'Cursor CLI',
    icon: 'icon-[ri--cursor-ai-line]',
    default_executable: 'cursor-agent',
    supports_native_session: true,
    supports_model_override: true,
    suggested_models: ['auto'],
    credential_fields: [{ key: 'CURSOR_API_KEY', label: 'API Key', type: 'secret' }],
    secret_env_keys: ['CURSOR_API_KEY'],
    auth: {
      modes: ['browser_oauth', 'api_key'],
      default_mode: 'browser_oauth',
      browser_login: {
        supported: true,
        flow: 'browser_poll',
        label: 'Cursor 账号浏览器登录',
        description: '自动轮询完成',
        input_placeholder: '',
        supports_status: true,
        supports_logout: true,
        options: [],
      },
    },
    option_fields: [],
    enabled: true,
  },
]

describe('GeneralAiSection refactored UI & browser login', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    vi.mocked(pluginsApi.getGlobalConfig).mockResolvedValue({
      plugin_id: 'ai',
      config: {
        execution: {
          mode: 'remote_runner',
          runner_url: 'http://ai-agent-runner:8790',
          runner_token: '***',
          runners: {
            vpn: { label: 'VPN 出口', url: 'http://ai-agent-runner-vpn:8790', vpn: true },
          },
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
            runner: 'vpn',
            executable: '',
            default_model: 'gemini-4-neon-high',
            available_models: ['gemini-4-neon-high'],
            home_dir: '',
            timeout_seconds: 0,
            extra_args: [],
            env: {},
            credentials: {},
            secret_env: {},
            options: {},
          },
        ],
      },
    } as never)
    vi.mocked(http.get).mockImplementation(async (url: string) => {
      if (url === '/api/ai/providers/') return { data: mockProviders } as never
      if (url.startsWith('/api/ai/agents/auth/login/auth-1/')) {
        return {
          data: {
            session_id: 'auth-1',
            agent_id: 'agy-main',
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
            agent_id: 'agy-main',
            provider: 'antigravity',
            flow: 'browser_code',
            status: 'running',
            home_dir: '/data/home/agy-main',
            runner: { key: 'vpn', label: 'VPN 出口', vpn: true },
          },
        } as never
      }
      if (url === '/api/ai/agents/auth/login/auth-1/input/') {
        return { data: { ok: true } } as never
      }
      if (url === '/api/ai/agents/auth/login/auth-1/cancel/') {
        return { data: { cancelled: true } } as never
      }
      if (url === '/api/ai/agents/models/') {
        return { data: { models: ['gemini-4-neon-high'], source: 'cli', error: '' } } as never
      }
      if (url === '/api/ai/agents/auth/status/') {
        return {
          data: {
            agent_id: 'agy-main',
            api_key_configured: false,
            adc_enabled: false,
            cli_login: {
              supported: true,
              logged_in: false,
              auth_method: 'none',
              account: '',
              detail: '',
              error: '',
            },
          },
        } as never
      }
      return { data: {} } as never
    })
  })

  it('switches between Agents tab and Runners & Quotas tab, and opens drawer', async () => {
    renderSection()
    await waitFor(() => expect(screen.getByText('Antigravity')).toBeInTheDocument())
    expect(screen.getByText('VPN 出口')).toBeInTheDocument()

    fireEvent.click(screen.getByRole('tab', { name: /执行通道与限流/ }))
    expect(screen.getByText('执行配置')).toBeInTheDocument()
    expect(screen.getByText('超时与并发配额')).toBeInTheDocument()

    fireEvent.click(screen.getByRole('tab', { name: /Agent 管理/ }))
    fireEvent.click(screen.getByRole('button', { name: /配置/ }))
    await waitFor(() => expect(screen.getByTestId('drawer')).toBeInTheDocument())
  })

  it('starts browser login dialog, shows authorization URL and submits code', async () => {
    renderSection()
    await waitFor(() => expect(screen.getByText('Antigravity')).toBeInTheDocument())

    fireEvent.click(screen.getByRole('button', { name: /浏览器登录/ }))
    await waitFor(() =>
      expect(screen.getByText('https://accounts.google.com/o/oauth2/auth?x=1')).toBeInTheDocument(),
    )

    const input = screen.getByPlaceholderText('粘贴授权码')
    fireEvent.change(input, { target: { value: 'my-oauth-code' } })
    fireEvent.click(screen.getByRole('button', { name: '提交授权码' }))

    await waitFor(() =>
      expect(http.post).toHaveBeenCalledWith('/api/ai/agents/auth/login/auth-1/input/', {
        data: 'my-oauth-code\n',
      }),
    )
  })
})
