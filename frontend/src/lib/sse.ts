export type SseMessage = {
  /** Value of the `id:` field of this event, if present. */
  id?: string
  /** Value of the `event:` field, `message` when absent. */
  event: string
  /** All `data:` lines joined with `\n`. */
  data: string
}

export type SseParser = {
  /** Feeds a decoded text chunk; chunks may split lines and events anywhere. */
  push: (chunk: string) => void
  /** Ends the stream. An event without its terminating blank line is discarded (per the SSE spec). */
  end: () => void
}

/**
 * Incremental text/event-stream parser following the WHATWG SSE rules:
 * lines end with CRLF, LF or CR; a blank line dispatches the event; lines starting with `:`
 * are comments (keepalive) and are ignored; `retry:` and unknown fields are ignored.
 */
export function createSseParser(onMessage: (message: SseMessage) => void): SseParser {
  let buffer = ''
  let dataLines: string[] = []
  let eventName = ''
  let eventId: string | undefined
  let hasData = false

  const resetEvent = () => {
    dataLines = []
    eventName = ''
    eventId = undefined
    hasData = false
  }

  const dispatch = () => {
    if (hasData) {
      onMessage({
        ...(eventId !== undefined ? { id: eventId } : {}),
        event: eventName || 'message',
        data: dataLines.join('\n'),
      })
    }
    resetEvent()
  }

  const processLine = (line: string) => {
    if (line === '') {
      dispatch()
      return
    }
    if (line.startsWith(':')) return
    const colon = line.indexOf(':')
    const field = colon < 0 ? line : line.slice(0, colon)
    let value = colon < 0 ? '' : line.slice(colon + 1)
    if (value.startsWith(' ')) value = value.slice(1)
    if (field === 'data') {
      dataLines.push(value)
      hasData = true
    } else if (field === 'event') {
      eventName = value
    } else if (field === 'id') {
      if (!value.includes('\0')) eventId = value
    }
  }

  return {
    push(chunk: string) {
      buffer += chunk
      let start = 0
      for (let index = 0; index < buffer.length; index += 1) {
        const char = buffer[index]
        if (char !== '\n' && char !== '\r') continue
        // A trailing CR may be the first half of a CRLF split across chunks: wait for more input.
        if (char === '\r' && index === buffer.length - 1) break
        processLine(buffer.slice(start, index))
        if (char === '\r' && buffer[index + 1] === '\n') index += 1
        start = index + 1
      }
      buffer = buffer.slice(start)
    },
    end() {
      if (buffer.endsWith('\r')) {
        processLine(buffer.slice(0, -1))
        buffer = ''
      }
      buffer = ''
      resetEvent()
    },
  }
}
