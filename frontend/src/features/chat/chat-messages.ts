import type { AgentInfo, ChatProject } from '@/service/chat'

export type ChatSelection = {
  projectId: number | null
  agentId: string | null
  /** Empty string or null = the agent's default model. */
  model: string | null
}

export type ResolvedSelection = {
  projectId: number | null
  project: ChatProject | undefined
  agentId: string
  agent: AgentInfo | undefined
  agents: AgentInfo[]
  model: string
  models: string[]
}

/**
 * Resolves the Project -> Agent -> Model chain. When `locked` (an existing session is open),
 * the agent never falls back to another one: a session belongs to exactly one agent.
 */
export function resolveSelection(
  projects: ChatProject[],
  selection: ChatSelection,
  fallbackProjectId: number | null,
  locked = false,
  dynamicModels: string[] = [],
): ResolvedSelection {
  const projectId = selection.projectId ?? fallbackProjectId
  const project = projects.find((item) => item.id === projectId)
  const agents = project?.agents ?? []
  const requested = selection.agentId
    ? agents.find((agent) => agent.id === selection.agentId)
    : undefined
  const agent = locked
    ? requested
    : (requested ??
      agents.find((item) => item.id === project?.default_agent_id && item.available) ??
      agents.find((item) => item.available) ??
      agents[0])
  const configuredModels = (agent?.available_models ?? []).filter(Boolean)
  const models =
    agent?.supports_model_override === false
      ? []
      : Array.from(
          new Set(configuredModels.length > 0 ? configuredModels : dynamicModels.filter(Boolean)),
        )
  const model = selection.model && models.includes(selection.model) ? selection.model : ''
  return {
    projectId,
    project,
    agentId: agent?.id ?? (locked ? (selection.agentId ?? '') : ''),
    agent,
    agents,
    model,
    models,
  }
}

function linkMarkdown(element: Element) {
  const href = element.getAttribute('href') ?? ''
  const text = element.textContent ?? ''
  return href && text && href !== text ? `[${text}](${href})` : href || text
}

function nodeToMarkdown(node: Node): string {
  let result = ''
  node.childNodes.forEach((child) => {
    if (child.nodeType === Node.TEXT_NODE) {
      result += child.textContent ?? ''
      return
    }
    if (child.nodeType !== Node.ELEMENT_NODE) return
    const element = child as Element
    if (element.tagName === 'A') result += linkMarkdown(element)
    else if (element.tagName === 'BR') result += '\n'
    else if (['DIV', 'P', 'LI'].includes(element.tagName)) {
      if (result && !result.endsWith('\n')) result += '\n'
      result += nodeToMarkdown(element)
    } else result += nodeToMarkdown(element)
  })
  return result
}

export function clipboardHtmlToMarkdown(html: string) {
  const document = new DOMParser().parseFromString(html, 'text/html')
  return nodeToMarkdown(document.body).trim()
}

export function toolShortName(name: string) {
  return name.split('__').pop() || name
}
