import { useTranslation } from 'react-i18next'
import { useAuthStore } from '@tasknexus/plugin-sdk'

const suggestionKeys = ['workflows', 'workflowInfo', 'periodicTask', 'currentTime']

function resolveDisplayName(
  user: { nickname?: string; alias?: string; username?: string } | null | undefined,
  fallback: string,
) {
  return String(user?.nickname || user?.alias || user?.username || fallback).trim() || fallback
}

export function ChatWelcome({ onSuggestion }: { onSuggestion: (text: string) => void }) {
  const { t } = useTranslation('chat')
  const user = useAuthStore((state) => state.user)
  return (
    <div className="flex min-h-0 grow flex-col items-center justify-center overflow-y-auto px-6 py-10">
      <div className="mb-4 flex size-12 items-center justify-center rounded-xl border-[0.5px] border-divider-regular bg-components-panel-bg shadow-md">
        <span className="icon-[ri--sparkling-2-fill] size-6 text-text-accent" />
      </div>
      <h1 className="text-text-primary title-3xl-semi-bold">
        {t('greeting', { name: resolveDisplayName(user, t('greetingFallback')) })}
      </h1>
      <p className="mt-2 text-center text-text-tertiary system-md-regular">{t('emptyHint')}</p>
      <div className="mt-8 flex max-w-xl flex-wrap justify-center gap-2">
        {suggestionKeys.map((key) => {
          const text = t(`suggestions.${key}`)
          return (
            <button
              key={key}
              type="button"
              onClick={() => onSuggestion(text)}
              className="flex h-8 items-center gap-1.5 rounded-lg border-[0.5px] border-components-button-secondary-border bg-components-button-secondary-bg px-3 text-text-secondary shadow-xs system-sm-medium transition-colors hover:border-components-button-secondary-border-hover hover:bg-components-button-secondary-bg-hover"
            >
              <span className="icon-[ri--chat-smile-2-line] size-4 text-text-tertiary" />
              {text}
            </button>
          )
        })}
      </div>
    </div>
  )
}
