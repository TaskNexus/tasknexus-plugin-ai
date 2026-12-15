import type { PluginWorkflowDesignerExtension } from '@tasknexus/plugin-sdk'
import { AiAgentRunNodePanel } from './ai-agent-run-node-panel'

const MODE_LABELS: Record<string, string> = {
  auto: '全自动',
  on_decision: '按需人工确认',
  always: '总是人工确认',
}

export const aiWorkflowExtension: PluginWorkflowDesignerExtension = {
  nodeConfigPanels: {
    ai_agent_run: AiAgentRunNodePanel,
  },
  stageNodeLabels: {
    ai_agent_run: '运行 AI Agent',
  },
  stageNodeSummaries: {
    ai_agent_run: (inputs) => {
      const tags: string[] = []
      const agentId = String(inputs.agent_id ?? '').trim()
      const model = String(inputs.model ?? '').trim()
      const mode = String(inputs.interactive_mode ?? 'auto').trim()
      if (agentId) tags.push(`Agent: ${agentId}`)
      if (model) tags.push(`模型: ${model}`)
      if (mode && mode !== 'auto') tags.push(MODE_LABELS[mode] ?? mode)
      if (inputs.enable_platform_mcp === true || inputs.enable_platform_mcp === 'true') {
        tags.push('平台 MCP')
      }
      if (
        inputs.run_in_workspace === true ||
        inputs.run_in_workspace === 'true' ||
        inputs.enable_workspace_mcp === true ||
        inputs.enable_workspace_mcp === 'true'
      ) {
        tags.push('工作区本地 CLI')
      }
      return {
        subtitle: '调用项目 AI Agent 执行分析或研发任务',
        tags,
      }
    },
  },
}
