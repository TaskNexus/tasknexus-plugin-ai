import { useEffect, useRef } from 'react'
import { useTranslation } from 'react-i18next'
import { Loading } from '@tasknexus/plugin-sdk'
import type { VisibleMessage } from '../chat-messages'
import { AssistantMessage, PendingMessage, ToolCallMessage, UserMessage } from './message-blocks'

export function MessageList({
  messages,
  pending,
  loadingHistory,
}: {
  messages: VisibleMessage[]
  pending: boolean
  loadingHistory: boolean
}) {
  const { t } = useTranslation('chat')
  const containerRef = useRef<HTMLDivElement>(null)

  useEffect(() => {
    const container = containerRef.current!
    container.scrollTop = container.scrollHeight
  }, [messages, pending])

  return (
    <div ref={containerRef} className="min-h-0 grow overflow-y-auto">
      {loadingHistory ? (
        <Loading className="h-full" label={t('loadingHistory')} />
      ) : (
        <div className="mx-auto flex w-full max-w-3xl flex-col gap-5 px-6 pb-6 pt-8">
          {messages.map((message, index) =>
            message.kind === 'user' ? (
              <UserMessage key={index} content={message.content} />
            ) : message.kind === 'assistant' ? (
              <AssistantMessage
                key={index}
                content={message.content}
                thought={message.thought}
                continued={index > 0 && messages[index - 1].kind !== 'user'}
              />
            ) : (
              <ToolCallMessage
                key={index}
                calls={message.calls}
                results={message.results}
                done={message.done}
              />
            ),
          )}
          {pending && <PendingMessage />}
        </div>
      )}
    </div>
  )
}
