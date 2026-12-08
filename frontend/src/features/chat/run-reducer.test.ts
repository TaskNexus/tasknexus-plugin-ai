import type { ChatHistoryMessage, RunEvent } from '@/service/chat'
import {
  applyRunEvent,
  createTurn,
  failTurn,
  finishTurn,
  historyHasRun,
  itemsFromHistory,
  turnFromMessage,
  turnText,
  updateRunItem,
  visibleParts,
  type AssistantTurn,
} from './run-reducer'

let seq = 0
function event(type: string, payload: Record<string, unknown>, at?: number): RunEvent {
  seq = at ?? seq + 1
  return { seq, type, payload }
}

function fold(events: RunEvent[], turn: AssistantTurn = createTurn(9)) {
  return events.reduce(applyRunEvent, turn)
}

beforeEach(() => {
  seq = 0
})

describe('applyRunEvent', () => {
  it('merges consecutive deltas and thoughts into interleaved parts', () => {
    const turn = fold([
      event('status', { status: 'running' }),
      event('thought', { text: 'Let me ' }),
      event('thought', { text: 'look.' }),
      event('delta', { text: 'Hello' }),
      event('delta', { text: ', world' }),
      event('tool_call', { id: 't1', name: 'Bash', input: { command: 'ls' } }),
      event('delta', { text: 'Done.' }),
    ])
    expect(turn.status).toBe('running')
    expect(turn.parts).toEqual([
      { kind: 'thought', text: 'Let me look.' },
      { kind: 'text', text: 'Hello, world' },
      {
        kind: 'tool',
        call: { id: 't1', name: 'Bash', input: { command: 'ls' }, output: null, isError: false },
      },
      { kind: 'text', text: 'Done.' },
    ])
    expect(turn.lastSeq).toBe(7)
    expect(turnText(turn)).toBe('Hello, worldDone.')
  })

  it('matches tool results to calls by id, falling back to the last pending call', () => {
    const turn = fold([
      event('tool_call', { id: 'a', name: 'Read', input: { file_path: '/x' } }),
      event('tool_call', { id: 'b', name: 'Bash', input: { command: 'pwd' } }),
      event('tool_result', { id: 'a', output: 'file body', is_error: false }),
      event('tool_result', { id: 'b', output: 'permission denied', is_error: true }),
      event('tool_call', { id: '', name: 'Grep', input: {} }),
      event('tool_result', { output: { matches: 2 } }),
    ])
    const calls = turn.parts.flatMap((part) => (part.kind === 'tool' ? [part.call] : []))
    expect(calls.map((call) => [call.id, call.output, call.isError])).toEqual([
      ['a', 'file body', false],
      ['b', 'permission denied', true],
      ['', JSON.stringify({ matches: 2 }, null, 2), false],
    ])
  })

  it('adds a standalone tool card for a result without a matching call', () => {
    const turn = fold([event('tool_result', { id: 'zz', output: 'orphan' })])
    expect(turn.parts).toEqual([
      { kind: 'tool', call: { id: 'zz', name: 'tool', input: null, output: 'orphan', isError: false } },
    ])
  })

  it('ignores duplicate and older seqs (reconnect replay)', () => {
    const first = fold([event('delta', { text: 'a' }, 1), event('delta', { text: 'b' }, 2)])
    const replayed = fold([event('delta', { text: 'b' }, 2), event('delta', { text: 'c' }, 3)], first)
    expect(turnText(replayed)).toBe('abc')
    expect(replayed.lastSeq).toBe(3)
  })

  it('keeps the first native session id, merges usage and collects errors', () => {
    const turn = fold([
      event('session', { native_session_id: 'uuid-1' }),
      event('session', { native_session_id: 'uuid-2' }),
      event('usage', { input_tokens: 10, output_tokens: 3 }),
      event('usage', { cost_usd: 0.01, duration_ms: 1200, bogus: 'x' }),
      event('error', { message: 'rate limited' }),
      event('error', { message: '' }),
      event('unknown_type', { foo: 1 }),
    ])
    expect(turn.nativeSessionId).toBe('uuid-1')
    expect(turn.usage).toEqual({ input_tokens: 10, output_tokens: 3, cost_usd: 0.01, duration_ms: 1200 })
    expect(turn.errors).toEqual(['rate limited'])
    expect(turn.lastSeq).toBe(7)
  })

  it('uses the message text only when no delta was streamed', () => {
    const silent = fold([
      event('tool_call', { id: 't', name: 'Bash', input: {} }),
      event('message', { text: 'Last answer' }),
    ])
    expect(visibleParts(silent).at(-1)).toEqual({ kind: 'text', text: 'Last answer' })
    expect(turnText(silent)).toBe('Last answer')
  })

  it('prefers the concatenation of all deltas over the message event', () => {
    const streamed = fold([
      event('delta', { text: 'First I read the file. ' }),
      event('tool_call', { id: 't', name: 'Read', input: {} }),
      event('tool_result', { id: 't', output: 'x' }),
      event('delta', { text: 'Then I fixed it.' }),
      event('message', { text: 'Then I fixed it.' }),
    ])
    expect(turnText(streamed)).toBe('First I read the file. Then I fixed it.')
    expect(visibleParts(streamed).filter((part) => part.kind === 'text')).toEqual([
      { kind: 'text', text: 'First I read the file. ' },
      { kind: 'text', text: 'Then I fixed it.' },
    ])
  })
})

describe('finishTurn / failTurn', () => {
  it('applies the final run status, error and usage from the done event', () => {
    const turn = finishTurn(fold([event('delta', { text: 'x' })]), {
      status: 'failed',
      error: 'exit code 1',
      usage: { output_tokens: 5 },
      last_seq: 4,
    })
    expect(turn).toMatchObject({
      status: 'failed',
      finished: true,
      errors: ['exit code 1'],
      usage: { output_tokens: 5 },
      lastSeq: 4,
    })
  })

  it('does not duplicate an error that was already streamed', () => {
    const turn = finishTurn(fold([event('error', { message: 'boom' })]), {
      status: 'failed',
      error: 'boom',
    })
    expect(turn.errors).toEqual(['boom'])
  })

  it('ignores run.error for succeeded runs and keeps streamed usage', () => {
    const turn = finishTurn(fold([event('usage', { input_tokens: 1 })]), {
      status: 'succeeded',
      error: 'warning',
      usage: { input_tokens: 99 },
    })
    expect(turn.errors).toEqual([])
    expect(turn.usage).toEqual({ input_tokens: 1 })
  })

  it('marks a turn finished with a stream error', () => {
    expect(failTurn(createTurn(1), 'lost')).toMatchObject({ finished: true, errors: ['lost'] })
  })
})

function message(partial: Partial<ChatHistoryMessage> & { id: number; role: string }): ChatHistoryMessage {
  return { content: '', metadata: null, created_at: '2026-01-01T00:00:00Z', ...partial }
}

describe('history conversion', () => {
  it('renders metadata.thoughts and metadata.tool_calls of stored assistant messages', () => {
    const turn = turnFromMessage(
      message({
        id: 2,
        role: 'assistant',
        content: 'All tests pass.',
        metadata: {
          run_id: 9,
          thoughts: 'Run the tests first.',
          tool_calls: [
            { id: 't1', name: 'Bash', input: { command: 'npm test' }, output: 'ok', is_error: false },
            { id: 't2', name: 'Read', input: { file_path: 'a.ts' } },
          ],
          usage: { input_tokens: 12 },
          native_session_id: 'uuid',
        },
      }),
    )
    expect(turn).toMatchObject({ runId: 9, finished: true, nativeSessionId: 'uuid', usage: { input_tokens: 12 } })
    expect(turn.parts).toEqual([
      { kind: 'thought', text: 'Run the tests first.' },
      {
        kind: 'tool',
        call: { id: 't1', name: 'Bash', input: { command: 'npm test' }, output: 'ok', isError: false },
      },
      { kind: 'tool', call: { id: 't2', name: 'Read', input: { file_path: 'a.ts' }, output: '', isError: false } },
      { kind: 'text', text: 'All tests pass.' },
    ])
  })

  it('extracts legacy <think> blocks when there is no thoughts metadata', () => {
    const turn = turnFromMessage(
      message({ id: 3, role: 'assistant', content: '<think>hmm</think>\nAnswer' }),
    )
    expect(turn.parts).toEqual([
      { kind: 'thought', text: 'hmm' },
      { kind: 'text', text: 'Answer' },
    ])
  })

  it('maps every role to a chat item', () => {
    const items = itemsFromHistory([
      message({ id: 1, role: 'user', content: 'hi' }),
      message({ id: 2, role: 'assistant', content: 'hello' }),
      message({ id: 3, role: 'tool', content: 'out', metadata: { name: 'Bash', tool_call_id: 'x' } }),
      message({ id: 4, role: 'error', content: 'failed' }),
      message({ id: 5, role: 'system', content: 'note' }),
      message({ id: 6, role: 'assistant', content: '   ' }),
      message({ id: 7, role: 'user', content: '' }),
    ])
    expect(items.map((item) => [item.key, item.kind])).toEqual([
      ['message-1', 'user'],
      ['message-2', 'assistant'],
      ['message-3', 'assistant'],
      ['message-4', 'notice'],
      ['message-5', 'notice'],
    ])
    const tool = items[2]
    expect(tool.kind === 'assistant' && tool.turn.parts[0]).toEqual({
      kind: 'tool',
      call: { id: 'x', name: 'Bash', input: null, output: 'out', isError: false },
    })
  })

  it('detects whether the stored history already holds a run reply', () => {
    const history = [
      message({ id: 1, role: 'user', content: 'q', metadata: { run_id: 9 } }),
      message({ id: 2, role: 'assistant', content: 'a', metadata: { run_id: 8 } }),
    ]
    expect(historyHasRun(history, 9)).toBe(false)
    expect(historyHasRun(history, 8)).toBe(true)
  })
})

describe('updateRunItem', () => {
  it('appends the live turn once and updates it in place afterwards', () => {
    let items = updateRunItem([{ kind: 'user', key: 'u', content: 'q' }], 5, (turn) => turn)
    items = updateRunItem(items, 5, (turn) => applyRunEvent(turn, event('delta', { text: 'a' })))
    items = updateRunItem(items, 5, (turn) => applyRunEvent(turn, event('delta', { text: 'b' })))
    expect(items).toHaveLength(2)
    const live = items[1]
    expect(live.key).toBe('run-5')
    expect(live.kind === 'assistant' && turnText(live.turn)).toBe('ab')
  })
})
