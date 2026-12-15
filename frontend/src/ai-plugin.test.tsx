import aiPlugin from '@/index'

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
})
