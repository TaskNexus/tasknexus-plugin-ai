import { useQuery } from '@tanstack/react-query'
import { http } from '@tasknexus/plugin-sdk'
import type { ProviderOptionField, ProviderSupportedPresets } from './ai'

export type RunStatus = 'queued' | 'running' | 'succeeded' | 'failed' | 'cancelled' | 'timeout'

export const finishedRunStatuses: ReadonlySet<string> = new Set([
  'succeeded',
  'failed',
  'cancelled',
  'timeout',
])

export function isRunFinished(status: string | null | undefined) {
  return Boolean(status && finishedRunStatuses.has(status))
}

export type KnowledgeDatasetBrief = {
  id: string
  project_id: number
  name: string
  description: string
  provider: string
  indexing_technique: string
  doc_form: string
  is_shared: boolean
  document_count: number
}

export type KnowledgeCitation = {
  dataset_id: string
  dataset_name: string
  document_id: string
  document_name: string
  segment_id: string
  position: number
  score: number
  content: string
}

export type ContextProviderState = {
  available: boolean
  resources: KnowledgeDatasetBrief[]
}

export type AgentInfo = {
  id: string
  name: string
  provider: string
  provider_display_name: string
  icon: string
  available: boolean
  unavailable_reason: string
  default_model: string
  available_models: string[]
  supports_native_session: boolean
  supports_model_override: boolean
  supports_dynamic_mcp?: boolean
  supported_presets?: ProviderSupportedPresets
  runtime_option_fields?: ProviderOptionField[]
  default_options?: Record<string, unknown>
  relay_supported?: boolean
  relay_protocol?: string
  relay_base_url_env_key?: string
  relay_key_env_key?: string
  relay_url?: string
}

export type ChatProject = {
  id: number
  name: string
  default_agent_id: string
  agents: AgentInfo[]
  context_providers?: Record<string, ContextProviderState>
  knowledge_available?: boolean
  knowledge_datasets?: KnowledgeDatasetBrief[]
}

export type ChatSession = {
  id: number
  project_id: number | null
  agent_id: string
  provider: string
  title: string
  source: string
  model: string
  native_session_id: string
  legacy: boolean
  active_run_id: number | null
  external_session_key: string
  context_attachments?: Record<string, Record<string, unknown>>
  knowledge_dataset_ids?: string[]
  created_at: string
  updated_at: string
}

export type RunUsage = {
  input_tokens?: number
  output_tokens?: number
  cache_read_tokens?: number
  cost_usd?: number
  duration_ms?: number
}

export type ToolCallRecord = {
  id: string
  name: string
  input: unknown
  output?: string | null
  is_error?: boolean
}

export type ChatMessageRole = 'user' | 'assistant' | 'system' | 'tool' | 'error'

export type ChatHistoryMessage = {
  id: number
  role: ChatMessageRole | string
  content: string
  metadata?: Record<string, unknown> | null
  created_at: string
}

export type AgentRun = {
  id: number
  session_id: number
  project_id: number
  agent_id: string
  provider: string
  model: string
  source: string
  quota_pool?: string
  options?: Record<string, unknown>
  status: RunStatus
  cancel_requested: boolean
  exit_code: number | null
  error: string
  usage: RunUsage
  last_seq: number
  assistant_message_id: number | null
  created_at: string
  started_at: string | null
  finished_at: string | null
}

export type RunEvent = {
  seq: number
  type: string
  payload: Record<string, unknown>
}

export type CreateRunPayload = {
  project_id: number
  agent_id: string
  prompt: string
  session_id?: number
  model?: string
  execution_mode?: string
  reasoning_effort?: string
  options?: Record<string, unknown>
  timeout_seconds?: number
  context_attachments?: Record<string, Record<string, unknown>>
  knowledge_dataset_ids?: string[]
}

export type CreateRunResponse = { run: AgentRun; session: ChatSession }

export type PipelineSessionUserBrief = {
  id: number
  username: string
  display_name: string
}

export type PipelineSessionDetail = {
  id: number
  session_id: number
  project_id: number
  project_name: string
  task: {
    id: number
    name: string
    status: string
    workflow_id: number | null
    workflow_name: string
  }
  node: {
    backend_node_id: string
    frontend_node_id: string
    name: string
  }
  state: 'RUNNING' | 'WAITING_HUMAN' | 'APPROVED' | 'REJECTED' | 'COMPLETED' | 'FAILED' | 'CANCELLED'
  interactive_mode: 'auto' | 'on_decision' | 'always'
  turn_count: number
  human_wait_timeout_seconds: number
  wait_deadline: string | null
  remaining_seconds: number | null
  timeout_action: 'approve_current' | 'reject'
  decision_summary: string
  decision_comment: string
  decision_source: string
  decided_by: PipelineSessionUserBrief | null
  decided_at: string | null
  capabilities: string[]
  execution_mode: string
  reasoning_effort: string
  execution_target?: string
  agent: AgentInfo | null
  session: ChatSession
  current_run: AgentRun | null
  messages: ChatHistoryMessage[]
  can_interact: boolean
  can_cancel: boolean
  can_run: boolean
  read_only: boolean
  created_at: string
  updated_at: string
  run?: AgentRun
}

export const chatKeys = {
  all: ['ai-plugin-chat'] as const,
  sessions: () => [...chatKeys.all, 'sessions'] as const,
  messages: (sessionId: number) => [...chatKeys.all, 'messages', sessionId] as const,
  projects: () => [...chatKeys.all, 'projects'] as const,
  pipelineSession: (sessionId: number | string) =>
    [...chatKeys.all, 'pipeline-session', String(sessionId)] as const,
}

export const pipelineSessionApi = {
  get: (sessionId: number | string) =>
    http
      .get<PipelineSessionDetail>(`/api/ai/pipeline-sessions/${sessionId}/`)
      .then((response) => response.data),
  sendMessage: (
    sessionId: number | string,
    payload: { prompt: string; model?: string; reasoning_effort?: string },
  ) =>
    http
      .post<PipelineSessionDetail>(`/api/ai/pipeline-sessions/${sessionId}/messages/`, payload)
      .then((response) => response.data),
  decide: (
    sessionId: number | string,
    payload: { action: 'approve' | 'reject'; comment?: string },
  ) =>
    http
      .post<PipelineSessionDetail>(`/api/ai/pipeline-sessions/${sessionId}/decide/`, payload)
      .then((response) => response.data),
  cancelRun: (runId: number) =>
    http
      .post<PipelineSessionDetail>(`/api/ai/pipeline-sessions/runs/${runId}/cancel/`)
      .then((response) => response.data),
}

export const chatApi = {
  projects: () => http.get<ChatProject[]>('/api/chat/projects/').then((response) => response.data),
  sessions: (projectId?: number) =>
    http
      .get<ChatSession[]>('/api/chat/sessions/', {
        params: projectId === undefined ? undefined : { project_id: projectId },
      })
      .then((response) => response.data),
  messages: (sessionId: number) =>
    http
      .get<ChatHistoryMessage[]>(`/api/chat/${sessionId}/messages/`)
      .then((response) => response.data),
  renameSession: (sessionId: number, title: string) =>
    http
      .patch<ChatSession>(`/api/chat/${sessionId}/session/`, { title })
      .then((response) => response.data),
  removeSession: (sessionId: number) => http.delete(`/api/chat/${sessionId}/session/`),
  createRun: (payload: CreateRunPayload) =>
    http.post<CreateRunResponse>('/api/chat/runs/', payload).then((response) => response.data),
  getRun: (runId: number) =>
    http.get<AgentRun>(`/api/chat/runs/${runId}/`).then((response) => response.data),
  cancelRun: (runId: number) =>
    http.post<AgentRun>(`/api/chat/runs/${runId}/cancel/`).then((response) => response.data),
}

export function useChatSessions() {
  return useQuery({ queryKey: chatKeys.sessions(), queryFn: () => chatApi.sessions() })
}

export function useChatProjects() {
  return useQuery({ queryKey: chatKeys.projects(), queryFn: chatApi.projects, staleTime: 60_000 })
}

/** Reads the HTTP status and backend error code ({"error", "code"}) from an axios-like error. */
export function apiErrorInfo(error: unknown): { status: number; code: string } {
  const response = (error as { response?: { status?: number; data?: unknown } } | null)?.response
  const data = response?.data
  const code =
    data && typeof data === 'object' && typeof (data as { code?: unknown }).code === 'string'
      ? (data as { code: string }).code
      : ''
  return { status: response?.status ?? 0, code }
}
