import type { ChatModelGroup, ChatProject, ChatToolCall, ChatToolResult } from '@/service/chat'

export type ChatMessage = {
  role: string
  content: string
  toolCalls?: ChatToolCall[]
  toolResults?: ChatToolResult[]
  toolStatus?: 'calling' | 'done'
}

export type VisibleMessage =
  | { kind: 'user'; content: string }
  | { kind: 'assistant'; content: string; thought?: string }
  | { kind: 'tool'; calls: ChatToolCall[]; results?: ChatToolResult[]; done: boolean }

const thinkPattern = /<think>([\s\S]*?)<\/think>/i

export function visibleMessages(messages: ChatMessage[]): VisibleMessage[] {
  return messages.flatMap<VisibleMessage>((message) => {
    if (message.role === 'tool') return []
    if (message.role === 'tool_call') {
      return [
        {
          kind: 'tool',
          calls: message.toolCalls ?? [],
          results: message.toolResults,
          done: message.toolStatus === 'done',
        },
      ]
    }
    if (!message.content.trim()) return []
    if (message.role === 'user') return [{ kind: 'user', content: message.content }]
    const match = thinkPattern.exec(message.content)
    if (!match) return [{ kind: 'assistant', content: message.content }]
    return [
      {
        kind: 'assistant',
        thought: match[1].trim(),
        content: message.content.replace(match[0], '').trim(),
      },
    ]
  })
}

export function toolShortName(name: string) {
  return name.split('__').pop()
}

export type ChatSelection = {
  projectId: number | null
  modelGroup: string | null
  model: string | null
}

export type ResolvedSelection = {
  projectId: number | null
  modelGroup: string
  model: string
  groups: ChatModelGroup[]
  models: string[]
}

export function resolveSelection(
  projects: ChatProject[],
  selection: ChatSelection,
  fallbackProjectId: number | null,
): ResolvedSelection {
  const projectId = selection.projectId ?? fallbackProjectId
  const project = projects.find((item) => item.id === projectId)
  const groups = (project?.model_groups ?? []).filter((group) => group.enabled !== false)
  const group = groups.find((item) => item.title === selection.modelGroup) ?? groups[0]
  const models = (group?.models ?? [])
    .filter((model) => model.enabled !== false)
    .map((model) => model.name)
  const model = models.find((name) => name === selection.model) ?? models[0]
  return {
    projectId,
    modelGroup: group?.title ?? '',
    model: model ?? '',
    groups,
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
