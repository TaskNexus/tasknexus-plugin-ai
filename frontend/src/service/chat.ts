import { useQuery } from '@tanstack/react-query'
import { http, streamSse } from '@tasknexus/plugin-sdk'

export type ChatSession = {
  id: number
  user: number
  project_id: number | null
  model_group: string | null
  model: string | null
  title: string
  source: string
  created_at: string
  updated_at: string
}

export type ChatHistoryMessage = {
  id: number
  role: string
  content: string
  created_at: string
}

export type ChatModel = { name: string; enabled?: boolean }

export type ChatModelGroup = { title: string; enabled?: boolean; models?: ChatModel[] }

export type ChatProject = {
  id: number
  name: string
  model_groups?: ChatModelGroup[]
}

export type ChatToolCall = { name: string; arguments: Record<string, unknown> }

export type ChatToolResult = { name: string; content: string }

export type ChatStreamEvent =
  | { type: 'message'; role: string; content: string }
  | { type: 'tool_call'; calls: ChatToolCall[]; status: string }
  | { type: 'tool_result'; results: ChatToolResult[] }
  | { type: 'done'; session_id: number; session_title: string }
  | { type: 'error'; error: string }

export type ChatCompletionPayload = {
  session_id: number | null
  project_id: number
  model_group: string
  model: string
  messages: Array<{ role: string; content: string }>
}

export type McpTestResult = {
  success: boolean
  tools_count?: number
  tools?: Array<{ name: string; description?: string }>
  error?: string
}

export const chatKeys = {
  all: ['ai-plugin-chat'] as const,
  sessions: () => [...chatKeys.all, 'sessions'] as const,
  messages: (sessionId: number) => [...chatKeys.all, 'messages', sessionId] as const,
  projects: () => [...chatKeys.all, 'projects'] as const,
}

export const chatApi = {
  sessions: () => http.get<ChatSession[]>('/api/chat/sessions/').then((response) => response.data),
  messages: (sessionId: number) =>
    http
      .get<ChatHistoryMessage[]>(`/api/chat/${sessionId}/messages/`)
      .then((response) => response.data),
  removeSession: (sessionId: number) => http.delete(`/api/chat/${sessionId}/session/`),
  projects: () => http.get<ChatProject[]>('/api/chat/projects/').then((response) => response.data),
  testMcpServer: (url: string) =>
    http.post<McpTestResult>('/api/mcp/test/', { url }).then((response) => response.data),
  stream: (
    payload: ChatCompletionPayload,
    onEvent: (event: ChatStreamEvent) => void,
    signal: AbortSignal,
  ) =>
    streamSse(
      '/api/chat/completions/stream/',
      payload,
      (event) => onEvent(JSON.parse(event.data) as ChatStreamEvent),
      signal,
    ),
}

export function useChatSessions() {
  return useQuery({ queryKey: chatKeys.sessions(), queryFn: chatApi.sessions })
}

export function useChatProjects() {
  return useQuery({ queryKey: chatKeys.projects(), queryFn: chatApi.projects, staleTime: 60_000 })
}
