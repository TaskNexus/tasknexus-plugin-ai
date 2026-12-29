import type {
  AgentRun,
  ChatHistoryMessage,
  KnowledgeCitation,
  RunEvent,
  RunStatus,
  RunUsage,
  ToolCallRecord,
} from '@/service/chat'

export type ToolCallView = {
  id: string
  name: string
  input: unknown
  /** `null` while the tool is still running. */
  output: string | null
  isError: boolean
}

export type TurnPart =
  | { kind: 'text'; text: string }
  | { kind: 'thought'; text: string }
  | { kind: 'tool'; call: ToolCallView }

/** One assistant reply: either replayed live from run events or rebuilt from a stored message. */
export type AssistantTurn = {
  runId: number | null
  parts: TurnPart[]
  /** Last answer segment from a `message` event; used only when no `delta` arrived. */
  messageText: string
  usage: RunUsage | null
  errors: string[]
  status: RunStatus | null
  nativeSessionId: string
  lastSeq: number
  finished: boolean
  citations?: KnowledgeCitation[]
}

export type ChatItem =
  | { kind: 'user'; key: string; content: string; commentedBy?: string; commentedByAvatarUrl?: string }
  | { kind: 'assistant'; key: string; turn: AssistantTurn }
  | { kind: 'notice'; key: string; tone: 'error' | 'info'; content: string }

export function createTurn(runId: number | null = null): AssistantTurn {
  return {
    runId,
    parts: [],
    messageText: '',
    usage: null,
    errors: [],
    status: runId === null ? null : 'queued',
    nativeSessionId: '',
    lastSeq: 0,
    finished: false,
  }
}

function asString(value: unknown) {
  return typeof value === 'string' ? value : value === null || value === undefined ? '' : String(value)
}

function outputText(value: unknown) {
  if (typeof value === 'string') return value
  if (value === null || value === undefined) return ''
  try {
    return JSON.stringify(value, null, 2)
  } catch {
    return String(value)
  }
}

function appendText(parts: TurnPart[], kind: 'text' | 'thought', text: string): TurnPart[] {
  if (!text) return parts
  const last = parts[parts.length - 1]
  if (last && last.kind === kind) {
    return [...parts.slice(0, -1), { kind, text: last.text + text }]
  }
  return [...parts, { kind, text }]
}

function mergeUsage(current: RunUsage | null, next: Record<string, unknown>): RunUsage {
  const merged: RunUsage = { ...(current ?? {}) }
  for (const key of [
    'input_tokens',
    'output_tokens',
    'cache_read_tokens',
    'cost_usd',
    'duration_ms',
  ] as const) {
    const value = next[key]
    if (typeof value === 'number' && Number.isFinite(value)) merged[key] = value
  }
  return merged
}

function findToolIndex(parts: TurnPart[], id: string) {
  for (let index = parts.length - 1; index >= 0; index -= 1) {
    const part = parts[index]
    if (part.kind !== 'tool') continue
    if (id ? part.call.id === id : part.call.output === null) return index
  }
  return -1
}

/** Pure reducer: folds one SSE run event into the assistant turn. Duplicate seqs are ignored. */
export function applyRunEvent(turn: AssistantTurn, event: RunEvent): AssistantTurn {
  if (event.seq > 0 && event.seq <= turn.lastSeq) return turn
  const next: AssistantTurn = { ...turn, lastSeq: Math.max(turn.lastSeq, event.seq) }
  const payload = event.payload ?? {}
  switch (event.type) {
    case 'delta':
      return { ...next, parts: appendText(turn.parts, 'text', asString(payload.text)) }
    case 'thought':
      return { ...next, parts: appendText(turn.parts, 'thought', asString(payload.text)) }
    case 'message':
      return { ...next, messageText: asString(payload.text) }
    case 'tool_call': {
      const call: ToolCallView = {
        id: asString(payload.id),
        name: asString(payload.name) || 'tool',
        input: payload.input ?? null,
        output: null,
        isError: false,
      }
      return { ...next, parts: [...turn.parts, { kind: 'tool', call }] }
    }
    case 'tool_result': {
      const id = asString(payload.id)
      const output = outputText(payload.output)
      const isError = payload.is_error === true
      const index = findToolIndex(turn.parts, id)
      if (index < 0) {
        const call: ToolCallView = { id, name: 'tool', input: null, output, isError }
        return { ...next, parts: [...turn.parts, { kind: 'tool', call }] }
      }
      const parts = turn.parts.map((part, position) =>
        position === index && part.kind === 'tool'
          ? { kind: 'tool' as const, call: { ...part.call, output, isError } }
          : part,
      )
      return { ...next, parts }
    }
    case 'usage':
      return { ...next, usage: mergeUsage(turn.usage, payload) }
    case 'error': {
      const message = asString(payload.message)
      return message ? { ...next, errors: [...turn.errors, message] } : next
    }
    case 'session':
      return turn.nativeSessionId
        ? next
        : { ...next, nativeSessionId: asString(payload.native_session_id) }
    case 'status': {
      const status = asString(payload.status) as RunStatus
      return status ? { ...next, status } : next
    }
    default:
      return next
  }
}

/** Applies the final Run from the `done` event. */
export function finishTurn(turn: AssistantTurn, run: Partial<AgentRun> | null): AssistantTurn {
  const status = (run?.status as RunStatus | undefined) ?? turn.status
  const errors = [...turn.errors]
  const runError = asString(run?.error).trim()
  if (runError && status !== 'succeeded' && !errors.includes(runError)) errors.push(runError)
  const usage =
    turn.usage ?? (run?.usage && Object.keys(run.usage).length > 0 ? { ...run.usage } : null)
  return {
    ...turn,
    status,
    errors,
    usage,
    lastSeq: Math.max(turn.lastSeq, Number(run?.last_seq ?? 0) || 0),
    finished: true,
  }
}

export function failTurn(turn: AssistantTurn, message: string): AssistantTurn {
  return {
    ...turn,
    errors: message && !turn.errors.includes(message) ? [...turn.errors, message] : turn.errors,
    finished: true,
  }
}

// Contract rule: the reply text is the concatenation of every `delta`. A `message` event only
// carries the last answer segment and is used solely when the run produced no `delta` at all.
// Text parts of a live turn come only from (non-empty) deltas, so "has a text part" == "had a delta".
function hasDelta(turn: AssistantTurn) {
  return turn.parts.some((part) => part.kind === 'text')
}

/** Text of the turn: all deltas concatenated, or the `message` text when there was no delta. */
export function turnText(turn: AssistantTurn) {
  if (!hasDelta(turn)) return turn.messageText
  return turn.parts
    .filter((part): part is { kind: 'text'; text: string } => part.kind === 'text')
    .map((part) => part.text)
    .join('')
}

export function visibleParts(turn: AssistantTurn): TurnPart[] {
  if (hasDelta(turn) || !turn.messageText) return turn.parts
  return [...turn.parts, { kind: 'text', text: turn.messageText }]
}

const legacyThinkPattern = /<think>([\s\S]*?)<\/think>/i

function toolCallsFromMetadata(raw: unknown): ToolCallView[] {
  if (!Array.isArray(raw)) return []
  return raw
    .filter((item): item is ToolCallRecord => Boolean(item) && typeof item === 'object')
    .map((item) => ({
      id: asString(item.id),
      name: asString(item.name) || 'tool',
      input: item.input ?? null,
      output: item.output === undefined || item.output === null ? '' : outputText(item.output),
      isError: item.is_error === true,
    }))
}

/** Rebuilds a turn from a stored assistant message and its metadata (tool_calls, thoughts, usage). */
export function turnFromMessage(message: ChatHistoryMessage): AssistantTurn {
  const metadata = (message.metadata ?? {}) as Record<string, unknown>
  let content = message.content ?? ''
  let thoughts = asString(metadata.thoughts)
  if (!thoughts) {
    const match = legacyThinkPattern.exec(content)
    if (match) {
      thoughts = match[1].trim()
      content = content.replace(match[0], '').trim()
    }
  }
  const parts: TurnPart[] = []
  if (thoughts.trim()) parts.push({ kind: 'thought', text: thoughts })
  for (const call of toolCallsFromMetadata(metadata.tool_calls)) parts.push({ kind: 'tool', call })
  if (content.trim()) parts.push({ kind: 'text', text: content })
  const usage =
    metadata.usage && typeof metadata.usage === 'object'
      ? mergeUsage(null, metadata.usage as Record<string, unknown>)
      : null
  const runId = Number(metadata.run_id)
  const citations = Array.isArray(metadata.citations)
    ? (metadata.citations as KnowledgeCitation[])
    : undefined
  return {
    runId: Number.isFinite(runId) && runId > 0 ? runId : null,
    parts,
    messageText: '',
    usage: usage && Object.keys(usage).length > 0 ? usage : null,
    errors: [],
    status: null,
    nativeSessionId: asString(metadata.native_session_id),
    lastSeq: 0,
    finished: true,
    ...(citations && citations.length > 0 ? { citations } : {}),
  }
}

function toolTurnFromMessage(message: ChatHistoryMessage): AssistantTurn {
  const metadata = (message.metadata ?? {}) as Record<string, unknown>
  const call: ToolCallView = {
    id: asString(metadata.tool_call_id ?? metadata.id),
    name: asString(metadata.name) || 'tool',
    input: metadata.input ?? null,
    output: message.content ?? '',
    isError: metadata.is_error === true,
  }
  return { ...createTurn(null), parts: [{ kind: 'tool', call }], finished: true }
}

export function itemsFromHistory(messages: ChatHistoryMessage[]): ChatItem[] {
  return messages.flatMap<ChatItem>((message) => {
    const key = `message-${message.id}`
    switch (message.role) {
      case 'user': {
        if (!message.content.trim()) return []
        const metadata = (message.metadata ?? {}) as Record<string, unknown>
        const rawCommenter = metadata.commented_by as
          | { display_name?: string; username?: string; avatar_url?: string }
          | undefined
        const commentedBy = rawCommenter
          ? String(rawCommenter.display_name || rawCommenter.username || '').trim()
          : ''
        const commentedByAvatarUrl = rawCommenter
          ? String(rawCommenter.avatar_url || '').trim()
          : ''
        return [
          {
            kind: 'user',
            key,
            content: message.content,
            ...(commentedBy ? { commentedBy } : {}),
            ...(commentedByAvatarUrl ? { commentedByAvatarUrl } : {}),
          },
        ]
      }
      case 'assistant': {
        const turn = turnFromMessage(message)
        return turn.parts.length > 0 ? [{ kind: 'assistant', key, turn }] : []
      }
      case 'tool':
        return [{ kind: 'assistant', key, turn: toolTurnFromMessage(message) }]
      case 'error':
        return [{ kind: 'notice', key, tone: 'error', content: message.content }]
      case 'system':
        return message.content.trim()
          ? [{ kind: 'notice', key, tone: 'info', content: message.content }]
          : []
      default:
        return []
    }
  })
}

/** True when the stored history already contains the reply for this run (no need to re-attach). */
export function historyHasRun(messages: ChatHistoryMessage[], runId: number) {
  return messages.some(
    (message) =>
      message.role !== 'user' && Number((message.metadata ?? {}).run_id) === Number(runId),
  )
}

export function runItemKey(runId: number) {
  return `run-${runId}`
}

/** Applies `update` to the live turn of `runId`, appending an empty turn first if it is missing. */
export function updateRunItem(
  items: ChatItem[],
  runId: number,
  update: (turn: AssistantTurn) => AssistantTurn,
): ChatItem[] {
  const key = runItemKey(runId)
  const index = items.findIndex((item) => item.key === key)
  if (index < 0) return [...items, { kind: 'assistant', key, turn: update(createTurn(runId)) }]
  return items.map((item, position) =>
    position === index && item.kind === 'assistant' ? { ...item, turn: update(item.turn) } : item,
  )
}
