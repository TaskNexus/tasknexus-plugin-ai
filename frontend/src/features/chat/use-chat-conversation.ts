import { useQueryClient } from '@tanstack/react-query'
import { useEffect, useRef, useState } from 'react'
import { useTranslation } from 'react-i18next'
import { errorMessage, toast } from '@tasknexus/plugin-sdk'
import { chatApi, chatKeys, type ChatStreamEvent } from '@/service/chat'
import type { ChatMessage } from './chat-messages'

export type SendTarget = { projectId: number; modelGroup: string; model: string }

function applyEvent(
  messages: ChatMessage[],
  event: ChatStreamEvent,
  failure: (message: string) => string,
) {
  if (event.type === 'message') {
    return event.content.trim()
      ? [...messages, { role: event.role, content: event.content }]
      : messages
  }
  if (event.type === 'tool_call') {
    return [
      ...messages,
      { role: 'tool_call', content: '', toolCalls: event.calls, toolStatus: 'calling' as const },
    ]
  }
  if (event.type === 'tool_result') {
    const index = messages.findLastIndex(
      (message) => message.role === 'tool_call' && message.toolStatus === 'calling',
    )
    if (index < 0) return messages
    return messages.map((message, position) =>
      position === index
        ? { ...message, toolResults: event.results, toolStatus: 'done' as const }
        : message,
    )
  }
  if (event.type === 'error') {
    return [...messages, { role: 'assistant', content: failure(event.error) }]
  }
  return messages
}

export function useChatConversation() {
  const { t } = useTranslation('chat')
  const queryClient = useQueryClient()
  const [sessionId, setSessionId] = useState<number | null>(null)
  const [messages, setMessages] = useState<ChatMessage[]>([])
  const [streaming, setStreaming] = useState(false)
  const [loadingHistory, setLoadingHistory] = useState(false)
  const controllerRef = useRef<AbortController | null>(null)
  const openRequestRef = useRef(0)

  useEffect(() => () => controllerRef.current?.abort(), [])

  const failure = (message: string) => t('requestFailed', { message })

  const stop = () => controllerRef.current?.abort()

  const reset = () => {
    stop()
    openRequestRef.current += 1
    setSessionId(null)
    setMessages([])
    setLoadingHistory(false)
  }

  const open = async (id: number) => {
    if (id === sessionId) return
    stop()
    const request = ++openRequestRef.current
    setSessionId(id)
    setMessages([])
    setLoadingHistory(true)
    try {
      const history = await queryClient.fetchQuery({
        queryKey: chatKeys.messages(id),
        queryFn: () => chatApi.messages(id),
        staleTime: 0,
      })
      if (request !== openRequestRef.current) return
      setMessages(history.map((message) => ({ role: message.role, content: message.content })))
    } catch (error) {
      if (request === openRequestRef.current) toast.error(errorMessage(error))
    } finally {
      if (request === openRequestRef.current) setLoadingHistory(false)
    }
  }

  const send = async (content: string, target: SendTarget) => {
    const next = [...messages, { role: 'user', content }]
    setMessages(next)
    setStreaming(true)
    const controller = new AbortController()
    controllerRef.current = controller
    try {
      await chatApi.stream(
        {
          session_id: sessionId,
          project_id: target.projectId,
          model_group: target.modelGroup,
          model: target.model,
          messages: next.map((message) => ({ role: message.role, content: message.content })),
        },
        (event) => {
          if (event.type === 'done') {
            setSessionId(event.session_id)
            return
          }
          setMessages((current) => applyEvent(current, event, failure))
        },
        controller.signal,
      )
    } catch (error) {
      if (!controller.signal.aborted) {
        setMessages((current) => [
          ...current,
          { role: 'assistant', content: failure(errorMessage(error)) },
        ])
      }
    } finally {
      queryClient.invalidateQueries({ queryKey: chatKeys.sessions() })
      if (controllerRef.current === controller) {
        controllerRef.current = null
        setStreaming(false)
      }
    }
  }

  return { sessionId, messages, streaming, loadingHistory, open, reset, send, stop }
}
