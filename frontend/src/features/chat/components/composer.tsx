import {
  useLayoutEffect,
  useRef,
  type ClipboardEvent,
  type KeyboardEvent,
  type ReactNode,
} from 'react'
import { useTranslation } from 'react-i18next'
import { IconButton, cn } from '@tasknexus/plugin-sdk'
import { clipboardHtmlToMarkdown } from '../chat-messages'

const maxHeight = 200

type ComposerProps = {
  value: string
  onChange: (value: string) => void
  onSubmit: () => void
  onStop: () => void
  streaming: boolean
  stopping?: boolean
  readOnly: boolean
  /** Overrides the read-only placeholder (legacy session, missing permission, ...). */
  readOnlyPlaceholder?: string
  sendDisabled: boolean
  toolbar: ReactNode
  footer?: ReactNode
}

export function Composer({
  value,
  onChange,
  onSubmit,
  onStop,
  streaming,
  stopping = false,
  readOnly,
  readOnlyPlaceholder,
  sendDisabled,
  toolbar,
  footer,
}: ComposerProps) {
  const { t } = useTranslation('chat')
  const textareaRef = useRef<HTMLTextAreaElement>(null)

  useLayoutEffect(() => {
    const textarea = textareaRef.current!
    textarea.style.height = 'auto'
    textarea.style.height = `${Math.min(textarea.scrollHeight, maxHeight)}px`
  }, [value])

  const onKeyDown = (event: KeyboardEvent<HTMLTextAreaElement>) => {
    if (event.key !== 'Enter' || event.shiftKey || event.nativeEvent.isComposing) return
    event.preventDefault()
    onSubmit()
  }

  const onPaste = (event: ClipboardEvent<HTMLTextAreaElement>) => {
    const html = event.clipboardData.getData('text/html')
    if (!html.includes('<a')) return
    event.preventDefault()
    const textarea = event.currentTarget
    const inserted = clipboardHtmlToMarkdown(html)
    const start = textarea.selectionStart
    const caret = start + inserted.length
    onChange(value.slice(0, start) + inserted + value.slice(textarea.selectionEnd))
    requestAnimationFrame(() => textarea.setSelectionRange(caret, caret))
  }

  return (
    <div className="mx-auto w-full max-w-3xl px-6 pb-4">
      <div
        className={cn(
          'rounded-xl border-[0.5px] border-components-panel-border bg-components-panel-bg shadow-md transition-shadow focus-within:shadow-lg',
          readOnly && 'bg-components-input-bg-disabled',
        )}
      >
        <textarea
          ref={textareaRef}
          rows={1}
          value={value}
          disabled={readOnly}
          placeholder={readOnly ? (readOnlyPlaceholder ?? t('readOnlyPlaceholder')) : t('placeholder')}
          onChange={(event) => onChange(event.target.value)}
          onKeyDown={onKeyDown}
          onPaste={onPaste}
          className="block w-full resize-none bg-transparent px-4 pt-3 text-text-primary outline-none body-md-regular placeholder:text-text-placeholder disabled:cursor-not-allowed"
          style={{ maxHeight }}
        />
        <div className="flex items-center gap-2 px-3 pb-2.5 pt-2">
          <div className="flex min-w-0 grow flex-wrap items-center gap-1.5">{toolbar}</div>
          {streaming ? (
            <IconButton
              icon="icon-[ri--stop-fill]"
              label={t('stop')}
              variant="secondary"
              size="lg"
              disabled={stopping}
              onClick={onStop}
            />
          ) : (
            <IconButton
              icon="icon-[ri--arrow-up-line]"
              label={t('send')}
              variant="primary"
              size="lg"
              disabled={sendDisabled}
              className="disabled:bg-components-button-primary-bg-disabled disabled:text-components-button-primary-text-disabled"
              onClick={onSubmit}
            />
          )}
        </div>
      </div>
      <div className="mt-1.5 text-center text-text-quaternary system-2xs-regular">
        {footer ?? t('hint')}
      </div>
    </div>
  )
}
