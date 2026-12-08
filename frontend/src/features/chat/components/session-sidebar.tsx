import { useTranslation } from 'react-i18next'
import type { ChatSession } from '@/service/chat'
import { Badge, Button, IconButton, Skeleton, StatusDot, cn } from '@tasknexus/plugin-sdk'

type SessionSidebarProps = {
  sessions: ChatSession[]
  loading: boolean
  activeId: number | null
  onCreate: () => void
  onSelect: (session: ChatSession) => void
  onDelete: (session: ChatSession) => void
  className?: string
}

export function SessionSidebar({
  sessions,
  loading,
  activeId,
  onCreate,
  onSelect,
  onDelete,
  className,
}: SessionSidebarProps) {
  const { t } = useTranslation('chat')
  return (
    <aside
      className={cn(
        'flex w-60 shrink-0 flex-col border-r-[0.5px] border-divider-regular bg-components-panel-bg',
        className,
      )}
    >
      <div className="shrink-0 p-3">
        <Button variant="secondary-accent" className="w-full" onClick={onCreate}>
          <span className="icon-[ri--chat-new-line] size-4" />
          {t('newChat')}
        </Button>
      </div>
      <div className="px-4 pb-1 pt-2 text-text-tertiary system-xs-medium-uppercase">
        {t('history')}
      </div>
      <div className="min-h-0 grow overflow-y-auto px-2 pb-3">
        {loading ? (
          <div className="flex flex-col gap-2 px-2 pt-2">
            {Array.from({ length: 6 }, (_, index) => (
              <Skeleton key={index} className="h-4 w-full" />
            ))}
          </div>
        ) : sessions.length === 0 ? (
          <div className="px-2 py-6 text-center text-text-quaternary system-xs-regular">
            {t('noHistory')}
          </div>
        ) : (
          sessions.map((session) => {
            const active = session.id === activeId
            const pipeline = session.source === 'pipeline'
            return (
              <div
                key={session.id}
                role="button"
                tabIndex={0}
                onClick={() => onSelect(session)}
                onKeyDown={(event) => event.key === 'Enter' && onSelect(session)}
                className={cn(
                  'group flex h-8 cursor-pointer items-center gap-2 rounded-lg px-2 outline-none transition-colors focus-visible:ring-2 focus-visible:ring-state-accent-solid',
                  active
                    ? 'bg-state-accent-active text-text-accent'
                    : 'text-text-secondary hover:bg-state-base-hover',
                )}
              >
                <span
                  className={cn(
                    'icon-[ri--chat-3-line] size-4 shrink-0',
                    active ? 'text-text-accent' : 'text-text-tertiary',
                  )}
                />
                <span className="min-w-0 grow truncate system-sm-medium">
                  {session.title || t('untitled')}
                </span>
                {session.active_run_id ? (
                  <StatusDot tone="success" pulse className="shrink-0" />
                ) : null}
                {session.legacy && (
                  <Badge tone="gray" className="group-focus-within:hidden group-hover:hidden">
                    {t('legacy')}
                  </Badge>
                )}
                {pipeline ? (
                  <Badge tone="orange">{t('pipeline')}</Badge>
                ) : (
                  <IconButton
                    icon="icon-[ri--delete-bin-line]"
                    label={t('deleteSession')}
                    size="md"
                    variant="destructive"
                    className="hidden group-focus-within:flex group-hover:flex"
                    onClick={(event) => {
                      event.stopPropagation()
                      onDelete(session)
                    }}
                  />
                )}
              </div>
            )
          })
        )}
      </div>
    </aside>
  )
}
