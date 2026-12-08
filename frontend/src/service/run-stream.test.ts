import type { RunEvent } from './chat'
import { RunStreamError, streamRunEvents } from './run-stream'

type FakeResponse = { status: number; ok: boolean; body: ReadableStream<Uint8Array> | null; json: () => Promise<unknown> }

function sseResponse(chunks: string[]): FakeResponse {
  const encoder = new TextEncoder()
  const body = new ReadableStream<Uint8Array>({
    start(controller) {
      for (const chunk of chunks) controller.enqueue(encoder.encode(chunk))
      controller.close()
    },
  })
  return { status: 200, ok: true, body, json: async () => ({}) }
}

function jsonResponse(status: number, data: unknown): FakeResponse {
  return { status, ok: status < 400, body: null, json: async () => data }
}

function eventChunk(seq: number, type: string, payload: Record<string, unknown>) {
  return `id: ${seq}\nevent: ${type}\ndata: ${JSON.stringify({ seq, type, payload })}\n\n`
}

const doneChunk = (status = 'succeeded') =>
  `event: done\ndata: ${JSON.stringify({ run: { id: 9, status, last_seq: 3 } })}\n\n`

function setup(responses: Array<FakeResponse | Error>) {
  const calls: Array<{ url: string; headers: Record<string, string> }> = []
  const fetchImpl = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    calls.push({ url: String(input), headers: (init?.headers ?? {}) as Record<string, string> })
    const next = responses.shift()
    if (!next) throw new Error('no more responses')
    if (next instanceof Error) throw next
    return next as unknown as Response
  })
  return { calls, fetchImpl: fetchImpl as unknown as typeof fetch }
}

describe('streamRunEvents', () => {
  it('delivers events, skips keepalive comments and resolves with the done run', async () => {
    const { calls, fetchImpl } = setup([
      sseResponse([
        ': keepalive\n\n',
        eventChunk(1, 'status', { status: 'running' }),
        eventChunk(2, 'delta', { text: 'Hel' }).slice(0, 20),
        eventChunk(2, 'delta', { text: 'Hel' }).slice(20) + ': keepalive\n\n',
        eventChunk(3, 'delta', { text: 'lo' }),
        doneChunk(),
      ]),
    ])
    const events: RunEvent[] = []
    const run = await streamRunEvents(9, {
      signal: new AbortController().signal,
      onEvent: (item) => events.push(item),
      fetchImpl,
      baseUrl: 'http://host',
    })
    expect(run).toMatchObject({ id: 9, status: 'succeeded' })
    expect(events).toEqual([
      { seq: 1, type: 'status', payload: { status: 'running' } },
      { seq: 2, type: 'delta', payload: { text: 'Hel' } },
      { seq: 3, type: 'delta', payload: { text: 'lo' } },
    ])
    expect(calls).toHaveLength(1)
    expect(calls[0].url).toBe('http://host/api/stream/ai/runs/9/events/?after=0')
    expect(calls[0].headers.Authorization).toBe('Bearer test-access-token')
    expect(calls[0].headers['Last-Event-ID']).toBeUndefined()
  })

  it('reconnects after a dropped connection with Last-Event-ID and ?after=', async () => {
    const { calls, fetchImpl } = setup([
      sseResponse([eventChunk(1, 'delta', { text: 'a' }), eventChunk(2, 'delta', { text: 'b' })]),
      new TypeError('network down'),
      sseResponse([
        eventChunk(2, 'delta', { text: 'b' }),
        eventChunk(3, 'delta', { text: 'c' }),
        doneChunk(),
      ]),
    ])
    const states: string[] = []
    const events: RunEvent[] = []
    const run = await streamRunEvents(9, {
      after: 0,
      signal: new AbortController().signal,
      onEvent: (item) => events.push(item),
      onConnectionChange: (state) => states.push(state),
      retryDelayMs: () => 0,
      fetchImpl,
    })
    expect(run?.status).toBe('succeeded')
    expect(events.map((item) => item.payload.text)).toEqual(['a', 'b', 'c'])
    expect(calls.map((call) => call.url)).toEqual([
      '/api/stream/ai/runs/9/events/?after=0',
      '/api/stream/ai/runs/9/events/?after=2',
      '/api/stream/ai/runs/9/events/?after=2',
    ])
    expect(calls[1].headers['Last-Event-ID']).toBe('2')
    expect(states).toEqual(['open', 'reconnecting', 'reconnecting', 'open'])
  })

  it('resumes from the given seq', async () => {
    const { calls, fetchImpl } = setup([sseResponse([doneChunk('cancelled')])])
    const run = await streamRunEvents(9, {
      after: 12,
      signal: new AbortController().signal,
      onEvent: () => undefined,
      fetchImpl,
    })
    expect(run?.status).toBe('cancelled')
    expect(calls[0].url).toBe('/api/stream/ai/runs/9/events/?after=12')
    expect(calls[0].headers['Last-Event-ID']).toBe('12')
  })

  it('refreshes the token once after a 401', async () => {
    const refreshAuth = vi.fn(async () => undefined)
    const { calls, fetchImpl } = setup([
      jsonResponse(401, { detail: 'expired' }),
      sseResponse([doneChunk()]),
    ])
    const run = await streamRunEvents(9, {
      signal: new AbortController().signal,
      onEvent: () => undefined,
      fetchImpl,
      refreshAuth,
    })
    expect(refreshAuth).toHaveBeenCalledTimes(1)
    expect(calls).toHaveLength(2)
    expect(run?.status).toBe('succeeded')
  })

  it('throws backend errors that cannot be retried', async () => {
    const { fetchImpl } = setup([jsonResponse(404, { error: '运行不存在', code: 'not_found' })])
    const promise = streamRunEvents(9, {
      signal: new AbortController().signal,
      onEvent: () => undefined,
      fetchImpl,
    })
    await expect(promise).rejects.toBeInstanceOf(RunStreamError)
    await expect(promise).rejects.toMatchObject({ status: 404, code: 'not_found', message: '运行不存在' })
  })

  it('gives up after maxRetries consecutive failures without progress', async () => {
    const { calls, fetchImpl } = setup([
      jsonResponse(502, {}),
      new TypeError('down'),
      jsonResponse(503, {}),
    ])
    await expect(
      streamRunEvents(9, {
        signal: new AbortController().signal,
        onEvent: () => undefined,
        fetchImpl,
        maxRetries: 2,
        retryDelayMs: () => 0,
      }),
    ).rejects.toMatchObject({ code: 'stream_lost' })
    expect(calls).toHaveLength(3)
  })

  it('reconnects when the connection goes silent (no keepalive) for idleTimeoutMs', async () => {
    const encoder = new TextEncoder()
    const stalled: FakeResponse = {
      status: 200,
      ok: true,
      json: async () => ({}),
      body: new ReadableStream<Uint8Array>({
        start(controller) {
          controller.enqueue(encoder.encode(eventChunk(1, 'delta', { text: 'a' })))
          // never closes: simulates a half-open TCP connection
        },
      }),
    }
    const { calls, fetchImpl } = setup([stalled, sseResponse([doneChunk()])])
    const events: RunEvent[] = []
    const run = await streamRunEvents(9, {
      signal: new AbortController().signal,
      onEvent: (item) => events.push(item),
      fetchImpl,
      idleTimeoutMs: 20,
      retryDelayMs: () => 0,
    })
    expect(run?.status).toBe('succeeded')
    expect(events.map((item) => item.seq)).toEqual([1])
    expect(calls[1].url).toBe('/api/stream/ai/runs/9/events/?after=1')
  })

  it('resolves null when aborted', async () => {
    const controller = new AbortController()
    const fetchImpl = vi.fn(async () => {
      controller.abort()
      throw new DOMException('aborted', 'AbortError')
    }) as unknown as typeof fetch
    await expect(
      streamRunEvents(9, { signal: controller.signal, onEvent: () => undefined, fetchImpl }),
    ).resolves.toBeNull()
  })
})
