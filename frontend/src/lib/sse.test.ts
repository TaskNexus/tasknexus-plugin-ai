import { createSseParser, type SseMessage } from './sse'

function parse(chunks: string[], end = true) {
  const messages: SseMessage[] = []
  const parser = createSseParser((message) => messages.push(message))
  for (const chunk of chunks) parser.push(chunk)
  if (end) parser.end()
  return messages
}

describe('createSseParser', () => {
  it('parses the contract format with id, event and data', () => {
    const messages = parse([
      'id: 5\nevent: delta\ndata: {"seq": 5, "type": "delta", "payload": {"text": "hi"}}\n\n',
      'event: done\ndata: {"run": {"id": 9}}\n\n',
    ])
    expect(messages).toEqual([
      { id: '5', event: 'delta', data: '{"seq": 5, "type": "delta", "payload": {"text": "hi"}}' },
      { event: 'done', data: '{"run": {"id": 9}}' },
    ])
  })

  it('ignores keepalive comment lines', () => {
    const messages = parse([': keepalive\n\n', 'id: 1\ndata: a\n\n', ':\n\n', ': keepalive\n\n'])
    expect(messages).toEqual([{ id: '1', event: 'message', data: 'a' }])
  })

  it('handles events split across chunks at any position', () => {
    const raw = 'id: 7\nevent: thought\ndata: {"text":"abc"}\n\nid: 8\nevent: delta\ndata: x\n\n'
    for (let size = 1; size <= 7; size += 1) {
      const chunks: string[] = []
      for (let index = 0; index < raw.length; index += size) chunks.push(raw.slice(index, index + size))
      expect(parse(chunks)).toEqual([
        { id: '7', event: 'thought', data: '{"text":"abc"}' },
        { id: '8', event: 'delta', data: 'x' },
      ])
    }
  })

  it('supports CRLF and CR line endings, including a CRLF split across chunks', () => {
    expect(parse(['id: 1\r\ndata: a\r', '\n\r\n'])).toEqual([{ id: '1', event: 'message', data: 'a' }])
    expect(parse(['data: b\r\r'])).toEqual([{ event: 'message', data: 'b' }])
  })

  it('joins multi-line data with newlines and strips only one leading space', () => {
    expect(parse(['data: line 1\ndata:  line 2\ndata:line3\n\n'])).toEqual([
      { event: 'message', data: 'line 1\n line 2\nline3' },
    ])
  })

  it('does not dispatch an event without data or an unterminated trailing event', () => {
    expect(parse(['event: ping\n\n'])).toEqual([])
    expect(parse(['id: 3\ndata: {"partial"'])).toEqual([])
    expect(parse(['id: 3\ndata: complete\n'])).toEqual([])
  })

  it('ignores unknown fields and retry', () => {
    expect(parse(['retry: 1000\nfoo: bar\ndata: ok\n\n'])).toEqual([{ event: 'message', data: 'ok' }])
  })
})
