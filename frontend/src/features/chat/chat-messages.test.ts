import type { AgentInfo, ChatProject } from '@/service/chat'
import { resolveSelection } from './chat-messages'

function agent(id: string, patch: Partial<AgentInfo> = {}): AgentInfo {
  return {
    id,
    name: id,
    provider: 'claude',
    provider_display_name: 'Claude Code',
    icon: '',
    available: true,
    unavailable_reason: '',
    default_model: 'sonnet',
    available_models: ['sonnet', 'opus'],
    supports_native_session: true,
    supports_model_override: true,
    ...patch,
  }
}

const projects: ChatProject[] = [
  {
    id: 1,
    name: 'One',
    default_agent_id: 'b',
    agents: [agent('a'), agent('b'), agent('c', { available: false })],
  },
  {
    id: 2,
    name: 'Two',
    default_agent_id: 'missing',
    agents: [agent('x', { available: false }), agent('y', { supports_model_override: false })],
  },
]

describe('resolveSelection', () => {
  it('uses the fallback project and its default agent', () => {
    const resolved = resolveSelection(projects, { projectId: null, agentId: null, model: null }, 1)
    expect(resolved.projectId).toBe(1)
    expect(resolved.agentId).toBe('b')
    expect(resolved.models).toEqual(['sonnet', 'opus'])
    expect(resolved.model).toBe('')
  })

  it('falls back to the first available agent and hides models without override support', () => {
    const resolved = resolveSelection(projects, { projectId: 2, agentId: null, model: 'opus' }, null)
    expect(resolved.agentId).toBe('y')
    expect(resolved.models).toEqual([])
    expect(resolved.model).toBe('')
  })

  it('keeps an explicit agent and a valid model', () => {
    const resolved = resolveSelection(projects, { projectId: 1, agentId: 'a', model: 'opus' }, null)
    expect(resolved.agentId).toBe('a')
    expect(resolved.model).toBe('opus')
    expect(resolveSelection(projects, { projectId: 1, agentId: 'a', model: 'gpt' }, null).model).toBe('')
  })

  it('never swaps the agent of a locked session', () => {
    const resolved = resolveSelection(projects, { projectId: 1, agentId: 'deleted', model: null }, null, true)
    expect(resolved.agent).toBeUndefined()
    expect(resolved.agentId).toBe('deleted')
    expect(resolved.models).toEqual([])
  })

  it('uses dynamic models when available_models is empty and ignores them when unsupported', () => {
    const dynamicProjects: ChatProject[] = [
      {
        id: 3,
        name: 'Three',
        default_agent_id: 'open',
        agents: [
          agent('open', { available_models: [] }),
          agent('fixed', { available_models: [], supports_model_override: false }),
        ],
      },
    ]
    const dynamicResolved = resolveSelection(
      dynamicProjects,
      { projectId: 3, agentId: 'open', model: 'dyn-2' },
      null,
      false,
      ['dyn-1', 'dyn-2'],
    )
    expect(dynamicResolved.models).toEqual(['dyn-1', 'dyn-2'])
    expect(dynamicResolved.model).toBe('dyn-2')

    const fixedResolved = resolveSelection(
      dynamicProjects,
      { projectId: 3, agentId: 'fixed', model: 'dyn-2' },
      null,
      false,
      ['dyn-1', 'dyn-2'],
    )
    expect(fixedResolved.models).toEqual([])
    expect(fixedResolved.model).toBe('')
  })
})
