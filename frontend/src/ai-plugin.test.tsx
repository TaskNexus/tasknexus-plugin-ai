import aiPlugin from '@/index'
import { buildCliGatewaySnippets } from '@/features/project-settings/gateway-keys-section'
import { normalizeProjectConfig } from '@/features/settings/config'
import { aiWorkflowExtension } from '@/features/workflow/workflow-extension'

describe('tasknexus-plugin-ai frontend plugin', () => {
  it('exposes the chat routes, workflow designer, task execution, and settings sections', () => {
    expect(aiPlugin.id).toBe('ai')
    expect(aiPlugin.routes?.map((route) => route.path)).toEqual(['chat', 'ai/sessions/:sessionId'])
    expect(aiPlugin.routes?.[0].handle).toEqual({ name: 'chat' })
    expect(aiPlugin.routes?.[1].handle).toEqual({ name: 'ai-pipeline-session', detail: true })
    expect(aiPlugin.workflowDesigner?.nodeConfigPanels?.ai_agent_run).toBeDefined()
    expect(aiPlugin.taskExecution?.renderNodePanelActions).toBeTypeOf('function')
    expect(aiPlugin.settings?.general?.map((section) => section.key)).toEqual(['agents'])
    expect(aiPlugin.settings?.project?.map((section) => section.key)).toEqual(['ai'])
  })

  it('declares agent.chat (REPORTER) and agent.run (DEVELOPER)', () => {
    const permissions = aiPlugin.permissionGroups?.[0].permissions ?? []
    expect(permissions.map((item) => [item.key, item.defaultRole, item.labelZh, item.labelEn])).toEqual([
      ['agent.chat', 'REPORTER', '访问 AI 对话', 'Access AI chat'],
      ['agent.run', 'DEVELOPER', '发起 AI Agent 运行', 'Run AI agents'],
    ])
  })

  it('ships matching zh and en locale keys', () => {
    const keys = (value: unknown, prefix = ''): string[] =>
      value && typeof value === 'object'
        ? Object.entries(value).flatMap(([key, item]) => keys(item, `${prefix}${key}.`))
        : [prefix.slice(0, -1)]
    const zh = aiPlugin.locales!.zh
    const en = aiPlugin.locales!.en
    expect(Object.keys(zh).sort()).toEqual(['aiSettings', 'chat'])
    for (const namespace of Object.keys(zh)) {
      expect(keys(en[namespace]).sort()).toEqual(keys(zh[namespace]).sort())
    }
  })

  it('normalizes project workspace dangerous mode and builds CLI relay snippets', () => {
    expect(normalizeProjectConfig({}).allow_workspace_dangerous_mode).toBe(false)
    expect(normalizeProjectConfig({ allow_workspace_dangerous_mode: true }).allow_workspace_dangerous_mode).toBe(true)

    const snippets = buildCliGatewaySnippets(
      'http://wf.devops.gem.io/api/stream/ai/gateway',
      [
        {
          id: 'autotest-local',
          name: 'Ollama Claude',
          provider: 'claude',
          provider_display_name: 'Claude Code',
          icon: '',
          available: true,
          unavailable_reason: '',
          default_model: 'qwen3-coder',
          available_models: ['qwen3-coder'],
          supports_native_session: true,
          supports_model_override: true,
          relay_supported: true,
          relay_protocol: 'anthropic',
          relay_url: 'http://wf.devops.gem.io/api/stream/ai/relay/projects/1/autotest-local',
        },
      ],
      'sk-tn-demo',
    )
    expect(snippets.claude.unified).toContain('ANTHROPIC_BASE_URL="http://wf.devops.gem.io/api/stream/ai/gateway"')
    expect(snippets.claude.passthrough).toContain(
      'ANTHROPIC_BASE_URL="http://wf.devops.gem.io/api/stream/ai/relay/projects/1/autotest-local"',
    )
    expect(snippets.codex.unified).toContain('OPENAI_BASE_URL="http://wf.devops.gem.io/api/stream/ai/gateway/v1"')

    const summary = aiWorkflowExtension.stageNodeSummaries?.ai_agent_run({
      agent_id: 'gemini',
      run_in_workspace: true,
      enable_platform_mcp: true,
    })
    expect(summary?.tags).toContain('工作区本地 CLI')
    expect(summary?.tags).toContain('平台 MCP')
  })
})
