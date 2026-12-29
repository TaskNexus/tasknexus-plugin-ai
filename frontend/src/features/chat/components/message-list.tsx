import { useEffect, useRef, type ReactNode } from 'react'
import { useTranslation } from 'react-i18next'
import { Loading } from '@tasknexus/plugin-sdk'
import type { ChatItem } from '../run-reducer'
import { AssistantTurnMessage, NoticeMessage, UserMessage } from './message-blocks'

export function MessageList({
  items,
  loadingHistory,
  banner,
}: {
  items: ChatItem[]
  loadingHistory: boolean
  banner?: ReactNode
}) {
  const { t } = useTranslation('chat')
  const containerRef = useRef<HTMLDivElement>(null)

  useEffect(() => {
    const container = containerRef.current
    if (container) container.scrollTop = container.scrollHeight
  }, [items])

  return (
    <div ref={containerRef} className="min-h-0 grow overflow-y-auto">
      {loadingHistory ? (
        <Loading className="h-full" label={t('loadingHistory')} />
      ) : (
        <div className="mx-auto flex w-full max-w-3xl flex-col gap-5 px-6 pb-6 pt-8">
          {banner}
          {items.map((item, index) =>
            item.kind === 'user' ? (
              <UserMessage
                key={item.key}
                content={item.content}
                commentedBy={item.commentedBy}
                commentedByAvatarUrl={item.commentedByAvatarUrl}
              />
            ) : item.kind === 'assistant' ? (
              <AssistantTurnMessage
                key={item.key}
                turn={item.turn}
                continued={index > 0 && items[index - 1].kind === 'assistant'}
              />
            ) : (
              <NoticeMessage key={item.key} tone={item.tone} content={item.content} />
            ),
          )}
        </div>
      )}
    </div>
  )
}
