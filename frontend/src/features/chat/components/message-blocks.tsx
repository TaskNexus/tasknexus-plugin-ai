import { useState } from 'react'
import { useTranslation } from 'react-i18next'
import type { ChatToolCall, ChatToolResult } from '@/service/chat'
import { Badge, Spinner, cn } from '@tasknexus/plugin-sdk'
import { toolShortName } from '../chat-messages'
import { Markdown } from './markdown'

function AssistantAvatar() {
  return (
    <div className="mt-0.5 flex size-7 shrink-0 items-center justify-center rounded-lg border-[0.5px] border-divider-regular bg-components-panel-bg shadow-xs">
      <span className="icon-[ri--robot-2-line] size-4 text-text-accent" />
    </div>
  )
}

function Chevron({ open }: { open: boolean }) {
  return (
    <span
      className={cn(
        'icon-[ri--arrow-right-s-line] size-4 shrink-0 text-text-quaternary transition-transform duration-150',
        open && 'rotate-90',
      )}
    />
  )
}

export function UserMessage({ content }: { content: string }) {
  return (
    <div className="flex justify-end">
      <div className="max-w-[85%] rounded-2xl bg-state-accent-hover px-4 py-2.5 text-text-primary body-md-regular">
        <Markdown content={content} />
      </div>
    </div>
  )
}

function ThoughtBlock({ thought }: { thought: string }) {
  const { t } = useTranslation('chat')
  const [open, setOpen] = useState(true)
  return (
    <div className="mb-2">
      <button
        type="button"
        onClick={() => setOpen(!open)}
        className="inline-flex h-6 items-center gap-1 rounded-md px-1.5 text-text-tertiary system-xs-medium hover:bg-state-base-hover"
      >
        <span className="icon-[ri--lightbulb-line] size-3.5" />
        {t('thought')}
        <Chevron open={open} />
      </button>
      {open && (
        <div className="ml-2 mt-1 whitespace-pre-wrap border-l-2 border-divider-regular pl-3 text-text-tertiary body-sm-regular">
          {thought}
        </div>
      )}
    </div>
  )
}

export function AssistantMessage({
  content,
  thought,
  continued,
}: {
  content: string
  thought?: string
  continued: boolean
}) {
  return (
    <div className={cn('flex gap-3', continued && '-mt-2')}>
      {continued ? <div className="w-7 shrink-0" /> : <AssistantAvatar />}
      <div className="min-w-0 grow pt-1 text-text-primary body-md-regular">
        {thought && <ThoughtBlock thought={thought} />}
        {content && <Markdown content={content} />}
      </div>
    </div>
  )
}

function JsonBlock({ children, className }: { children: string; className?: string }) {
  return (
    <pre
      className={cn(
        'overflow-x-auto whitespace-pre-wrap break-all rounded-lg bg-background-section-burn p-2 text-text-secondary code-xs-regular',
        className,
      )}
    >
      {children}
    </pre>
  )
}

export function ToolCallMessage({
  calls,
  results,
  done,
}: {
  calls: ChatToolCall[]
  results?: ChatToolResult[]
  done: boolean
}) {
  const { t } = useTranslation('chat')
  const [open, setOpen] = useState(false)
  return (
    <div className="pl-10">
      <div className="overflow-hidden rounded-xl border-[0.5px] border-components-panel-border bg-components-panel-bg shadow-xs">
        <button
          type="button"
          onClick={() => setOpen(!open)}
          className="flex h-9 w-full items-center gap-2 px-3 text-left hover:bg-state-base-hover"
        >
          <Chevron open={open} />
          <span className="icon-[ri--hammer-line] size-4 shrink-0 text-text-warning" />
          <span className="shrink-0 text-text-secondary system-sm-medium">{t('toolCall')}</span>
          <span className="min-w-0 grow truncate text-text-tertiary system-xs-regular">
            {calls.map((call) => toolShortName(call.name)).join(', ')}
          </span>
          {done ? (
            <Badge tone="green" icon="icon-[ri--check-line]">
              {t('toolDone')}
            </Badge>
          ) : (
            <Spinner size={12} className="text-text-warning" />
          )}
        </button>
        {open && (
          <div className="border-t-[0.5px] border-divider-regular">
            {calls.map((call, index) => (
              <div
                key={index}
                className="flex flex-col gap-2 border-b-[0.5px] border-divider-subtle px-3 py-2.5 last:border-b-0"
              >
                <span className="w-fit rounded-md bg-badge-orange-bg px-1.5 py-0.5 text-badge-orange-text code-xs-regular">
                  {toolShortName(call.name)}
                </span>
                {Object.keys(call.arguments).length > 0 && (
                  <div className="flex flex-col gap-1">
                    <span className="text-text-tertiary system-xs-medium">{t('arguments')}</span>
                    <JsonBlock>{JSON.stringify(call.arguments, null, 2)}</JsonBlock>
                  </div>
                )}
                {results?.[index] && (
                  <div className="flex flex-col gap-1">
                    <span className="text-text-success system-xs-medium">{t('result')}</span>
                    <JsonBlock className="max-h-40 overflow-y-auto">
                      {results[index].content}
                    </JsonBlock>
                  </div>
                )}
              </div>
            ))}
          </div>
        )}
      </div>
    </div>
  )
}

export function PendingMessage() {
  const { t } = useTranslation('chat')
  return (
    <div className="flex gap-3">
      <AssistantAvatar />
      <div className="flex items-center gap-2 pt-1 text-text-tertiary system-sm-regular">
        <Spinner size={16} className="text-text-accent" />
        {t('thinking')}
      </div>
    </div>
  )
}
