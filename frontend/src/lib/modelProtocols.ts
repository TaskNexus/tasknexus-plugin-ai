export const MODEL_PROTOCOLS = ['openai_compatible', 'anthropic', 'google'] as const

export type ModelProtocol = (typeof MODEL_PROTOCOLS)[number]

export const resolveModelProtocol = (group: {
  protocol?: unknown
  api_url?: unknown
}): ModelProtocol =>
  MODEL_PROTOCOLS.includes(group.protocol as ModelProtocol)
    ? (group.protocol as ModelProtocol)
    : String(group.api_url ?? '').trim()
      ? 'openai_compatible'
      : 'google'
