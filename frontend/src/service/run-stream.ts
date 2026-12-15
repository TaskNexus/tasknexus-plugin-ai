import { http, tokenStorage } from '@tasknexus/plugin-sdk'
import { createSseParser } from '@/lib/sse'
import type { AgentRun, RunEvent } from './chat'

export type StreamConnectionState = 'open' | 'reconnecting'

export class RunStreamError extends Error {
  readonly status: number
  readonly code: string

  constructor(message: string, status = 0, code = '') {
    super(message)
    this.name = 'RunStreamError'
    this.status = status
    this.code = code
  }
}

export type RunStreamOptions = {
  /** Resume after this seq (exclusive). 0 replays every event. */
  after?: number
  signal: AbortSignal
  onEvent: (event: RunEvent) => void
  onConnectionChange?: (state: StreamConnectionState) => void
  /** Consecutive failed connection attempts without new events before giving up. */
  maxRetries?: number
  retryDelayMs?: (attempt: number) => number
  /** Reconnects when nothing (not even a keepalive comment) arrives for this long. 0 disables. */
  idleTimeoutMs?: number
  fetchImpl?: typeof fetch
  /** Refreshes the access token after a 401. Defaults to an axios call whose interceptor refreshes. */
  refreshAuth?: () => Promise<unknown>
  baseUrl?: string
  eventsPath?: (runId: number, after: number) => string
}

const defaultRetryDelay = (attempt: number) => Math.min(1000 * 2 ** (attempt - 1), 10_000)

export function runEventsPath(runId: number, after: number) {
  return `/api/stream/ai/runs/${runId}/events/?after=${after}`
}

export function pipelineSessionRunEventsPath(runId: number, after: number) {
  return `/api/stream/ai/pipeline-sessions/runs/${runId}/events/?after=${after}`
}

function sleep(ms: number, signal: AbortSignal) {
  return new Promise<void>((resolve) => {
    if (signal.aborted) {
      resolve()
      return
    }
    const timer = setTimeout(() => {
      signal.removeEventListener('abort', onAbort)
      resolve()
    }, ms)
    const onAbort = () => {
      clearTimeout(timer)
      resolve()
    }
    signal.addEventListener('abort', onAbort, { once: true })
  })
}

async function responseError(response: Response) {
  let message = `HTTP ${response.status}`
  let code = ''
  try {
    const body = (await response.json()) as { error?: unknown; detail?: unknown; code?: unknown }
    if (typeof body.error === 'string' && body.error) message = body.error
    else if (typeof body.detail === 'string' && body.detail) message = body.detail
    if (typeof body.code === 'string') code = body.code
  } catch {
    // body is not JSON
  }
  return new RunStreamError(message, response.status, code)
}

function isRetryableStatus(status: number) {
  return status === 0 || status === 408 || status === 429 || status >= 500
}

function parseJson(text: string): unknown {
  try {
    return JSON.parse(text)
  } catch {
    return null
  }
}

/**
 * Tails `GET /api/stream/ai/runs/<id>/events/` with fetch (so the JWT can be sent as a header),
 * reconnecting with `Last-Event-ID` / `?after=` when the connection drops.
 * Resolves with the final Run from the `done` event, or `null` when aborted.
 */
export async function streamRunEvents(runId: number, options: RunStreamOptions) {
  const {
    signal,
    onEvent,
    onConnectionChange,
    maxRetries = 8,
    retryDelayMs = defaultRetryDelay,
    idleTimeoutMs = 45_000,
    fetchImpl = (input, init) => fetch(input, init),
    refreshAuth = () => http.get(`/api/chat/runs/${runId}/`),
    baseUrl = http.defaults?.baseURL ?? '',
    eventsPath = runEventsPath,
  } = options
  let lastSeq = options.after ?? 0
  let failures = 0
  let authRefreshed = false

  while (!signal.aborted) {
    // Mutated from the parser callback, so kept in an object to avoid stale narrowing.
    const attempt: { progressed: boolean; finalRun: AgentRun | null } = {
      progressed: false,
      finalRun: null,
    }
    // Per-attempt abort: the caller's signal, or no bytes (not even a keepalive) for idleTimeoutMs.
    const attemptController = new AbortController()
    const abortAttempt = () => attemptController.abort()
    signal.addEventListener('abort', abortAttempt, { once: true })
    let reader: ReadableStreamDefaultReader<Uint8Array> | null = null
    let idleTimer: ReturnType<typeof setTimeout> | undefined
    const armIdleTimer = () => {
      if (idleTimeoutMs <= 0) return
      clearTimeout(idleTimer)
      idleTimer = setTimeout(() => {
        attemptController.abort()
        void reader?.cancel().catch(() => undefined)
      }, idleTimeoutMs)
    }
    try {
      const headers: Record<string, string> = {
        Accept: 'text/event-stream',
        Authorization: `Bearer ${tokenStorage.access ?? ''}`,
      }
      if (lastSeq > 0) headers['Last-Event-ID'] = String(lastSeq)
      const response = await fetchImpl(`${baseUrl}${eventsPath(runId, lastSeq)}`, {
        method: 'GET',
        headers,
        signal: attemptController.signal,
        cache: 'no-store',
      })
      if (response.status === 401 && !authRefreshed) {
        authRefreshed = true
        await refreshAuth()
        continue
      }
      if (!response.ok || !response.body) throw await responseError(response)
      authRefreshed = false
      onConnectionChange?.('open')

      const parser = createSseParser((message) => {
        const data = parseJson(message.data) as Record<string, unknown> | null
        if (message.event === 'done') {
          attempt.finalRun = (data?.run as AgentRun | undefined) ?? ({ id: runId } as AgentRun)
          return
        }
        if (!data) return
        const seq = Number(data.seq ?? message.id ?? 0) || 0
        if (seq > 0 && seq <= lastSeq) return
        if (seq > 0) lastSeq = seq
        attempt.progressed = true
        const payload = data.payload
        onEvent({
          seq,
          type: typeof data.type === 'string' && data.type ? data.type : message.event,
          payload:
            payload && typeof payload === 'object' ? (payload as Record<string, unknown>) : {},
        })
      })

      reader = response.body.getReader()
      const decoder = new TextDecoder()
      armIdleTimer()
      for (;;) {
        const { done, value } = await reader.read()
        if (done) break
        armIdleTimer()
        parser.push(decoder.decode(value, { stream: true }))
        if (attempt.finalRun) {
          void reader.cancel().catch(() => undefined)
          break
        }
      }
      if (!attempt.finalRun) {
        parser.push(decoder.decode())
        parser.end()
      }
      if (attempt.finalRun) return attempt.finalRun
    } catch (error) {
      if (signal.aborted) return null
      if (error instanceof RunStreamError && !isRetryableStatus(error.status)) throw error
    } finally {
      clearTimeout(idleTimer)
      signal.removeEventListener('abort', abortAttempt)
    }
    if (signal.aborted) return null
    failures = attempt.progressed ? 1 : failures + 1
    if (failures > maxRetries) {
      throw new RunStreamError('stream_lost', 0, 'stream_lost')
    }
    onConnectionChange?.('reconnecting')
    await sleep(retryDelayMs(failures), signal)
  }
  return null
}
