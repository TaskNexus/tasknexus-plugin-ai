import { useState } from 'react'
import { useTranslation } from 'react-i18next'
import { Alert, Avatar, Badge, Spinner, cn } from '@tasknexus/plugin-sdk'
import type { KnowledgeCitation, RunUsage } from '@/service/chat'
import { toolShortName } from '../chat-messages'
import { visibleParts, type AssistantTurn, type ToolCallView } from '../run-reducer'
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

export function UserMessage({
  content,
  commentedBy,
  commentedByAvatarUrl,
}: {
  content: string
  commentedBy?: string
  commentedByAvatarUrl?: string
}) {
  return (
    <div className="flex flex-col items-end gap-1">
      {commentedBy && (
        <span className="inline-flex items-center gap-1.5 px-1 text-text-tertiary system-2xs-medium">
          <Avatar
            name={commentedBy}
            src={commentedByAvatarUrl}
            size={16}
            className="rounded-full"
          />
          {commentedBy}
        </span>
      )}
      <div className="max-w-[85%] rounded-2xl bg-state-accent-hover px-4 py-2.5 text-text-primary body-md-regular">
        <Markdown content={content} />
      </div>
    </div>
  )
}

function ThoughtBlock({ text, defaultOpen }: { text: string; defaultOpen: boolean }) {
  const { t } = useTranslation('chat')
  const [open, setOpen] = useState(defaultOpen)
  return (
    <div>
      <button
        type="button"
        aria-expanded={open}
        onClick={() => setOpen(!open)}
        className="inline-flex h-6 items-center gap-1 rounded-md px-1.5 text-text-tertiary system-xs-medium hover:bg-state-base-hover"
      >
        <span className="icon-[ri--lightbulb-line] size-3.5" />
        {t('thought')}
        <Chevron open={open} />
      </button>
      {open && (
        <div className="ml-2 mt-1 whitespace-pre-wrap border-l-2 border-divider-regular pl-3 text-text-tertiary body-sm-regular">
          {text}
        </div>
      )}
    </div>
  )
}

function CodeBlock({ children, className }: { children: string; className?: string }) {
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

function formatInput(input: unknown) {
  if (input === null || input === undefined) return ''
  if (typeof input === 'string') return input
  try {
    const text = JSON.stringify(input, null, 2)
    return text === '{}' ? '' : text
  } catch {
    return String(input)
  }
}

function toolSummary(input: unknown) {
  if (!input || typeof input !== 'object') return typeof input === 'string' ? input : ''
  const record = input as Record<string, unknown>
  for (const key of ['command', 'file_path', 'path', 'pattern', 'query', 'url', 'description']) {
    if (typeof record[key] === 'string' && record[key]) return record[key] as string
  }
  return ''
}

export function ToolCallCard({ call, done }: { call: ToolCallView; done: boolean }) {
  const { t } = useTranslation('chat')
  const [open, setOpen] = useState(false)
  const input = formatInput(call.input)
  const summary = toolSummary(call.input)
  const finished = done || call.output !== null
  return (
    <div className="overflow-hidden rounded-xl border-[0.5px] border-components-panel-border bg-components-panel-bg shadow-xs">
      <button
        type="button"
        aria-expanded={open}
        onClick={() => setOpen(!open)}
        className="flex h-9 w-full items-center gap-2 px-3 text-left hover:bg-state-base-hover"
      >
        <Chevron open={open} />
        <span
          className={cn(
            'icon-[ri--hammer-line] size-4 shrink-0',
            call.isError ? 'text-text-destructive' : 'text-text-warning',
          )}
        />
        <span className="shrink-0 text-text-secondary system-sm-medium">
          {toolShortName(call.name)}
        </span>
        <span className="min-w-0 grow truncate text-text-tertiary system-xs-regular">{summary}</span>
        {call.isError ? (
          <Badge tone="red" icon="icon-[ri--close-line]">
            {t('toolFailed')}
          </Badge>
        ) : call.output !== null ? (
          <Badge tone="green" icon="icon-[ri--check-line]">
            {t('toolDone')}
          </Badge>
        ) : finished ? null : (
          <Spinner size={12} className="text-text-warning" />
        )}
      </button>
      {open && (
        <div className="flex flex-col gap-2 border-t-[0.5px] border-divider-regular px-3 py-2.5">
          {input && (
            <div className="flex flex-col gap-1">
              <span className="text-text-tertiary system-xs-medium">{t('arguments')}</span>
              <CodeBlock className="max-h-60 overflow-y-auto">{input}</CodeBlock>
            </div>
          )}
          {call.output !== null && (
            <div className="flex flex-col gap-1">
              <span
                className={cn(
                  'system-xs-medium',
                  call.isError ? 'text-text-destructive' : 'text-text-success',
                )}
              >
                {t('result')}
              </span>
              <CodeBlock className="max-h-60 overflow-y-auto">
                {call.output || t('emptyOutput')}
              </CodeBlock>
            </div>
          )}
          {!input && call.output === null && (
            <span className="text-text-quaternary system-xs-regular">{t('toolRunning')}</span>
          )}
        </div>
      )}
    </div>
  )
}

function formatNumber(value: number) {
  return new Intl.NumberFormat().format(value)
}

function UsageLine({ usage }: { usage: RunUsage }) {
  const { t } = useTranslation('chat')
  const entries: string[] = []
  if (usage.input_tokens !== undefined)
    entries.push(t('usage.input', { value: formatNumber(usage.input_tokens) }))
  if (usage.output_tokens !== undefined)
    entries.push(t('usage.output', { value: formatNumber(usage.output_tokens) }))
  if (usage.cache_read_tokens)
    entries.push(t('usage.cache', { value: formatNumber(usage.cache_read_tokens) }))
  if (usage.cost_usd !== undefined) entries.push(`$${usage.cost_usd.toFixed(4)}`)
  if (usage.duration_ms !== undefined)
    entries.push(t('usage.duration', { value: (usage.duration_ms / 1000).toFixed(1) }))
  if (entries.length === 0) return null
  return (
    <div className="flex flex-wrap items-center gap-x-2 gap-y-1 text-text-quaternary system-2xs-regular">
      <span className="icon-[ri--bar-chart-2-line] size-3" />
      {entries.map((entry, index) => (
        <span key={index}>{entry}</span>
      ))}
    </div>
  )
}

function CitationsBlock({ citations }: { citations: KnowledgeCitation[] }) {
  const [open, setOpen] = useState(false)
  if (!citations.length) return null
  return (
    <div className="overflow-hidden rounded-xl border-[0.5px] border-components-panel-border bg-components-panel-bg">
      <button
        type="button"
        aria-expanded={open}
        onClick={() => setOpen(!open)}
        className="flex h-8 w-full items-center gap-2 px-3 text-left text-text-secondary system-xs-medium hover:bg-state-base-hover"
      >
        <Chevron open={open} />
        <span className="icon-[ri--book-open-line] size-3.5 text-text-accent" />
        <span>知识库引用来源（{citations.length}）</span>
      </button>
      {open && (
        <div className="flex flex-col gap-2 border-t-[0.5px] border-divider-regular px-3 py-2.5">
          {citations.map((item, index) => (
            <div
              key={`${item.segment_id}-${index}`}
              className="rounded-lg bg-background-section-burn p-2.5 text-xs"
            >
              <div className="mb-1 flex items-center justify-between gap-2 text-text-tertiary">
                <span className="font-medium text-text-primary">
                  [{index + 1}] {item.dataset_name} / {item.document_name}
                </span>
                <span>相关度 {Number(item.score || 0).toFixed(2)}</span>
              </div>
              <div className="whitespace-pre-wrap leading-5 text-text-secondary">{item.content}</div>
            </div>
          ))}
        </div>
      )}
    </div>
  )
}

const statusTone = { cancelled: 'gray', timeout: 'orange', failed: 'red' } as const

export function AssistantTurnMessage({
  turn,
  continued,
}: {
  turn: AssistantTurn
  continued: boolean
}) {
  const { t } = useTranslation('chat')
  const parts = visibleParts(turn)
  const waiting = !turn.finished && parts.length === 0
  const tone =
    turn.status === 'cancelled' || turn.status === 'timeout' || turn.status === 'failed'
      ? statusTone[turn.status]
      : null
  return (
    <div className={cn('flex gap-3', continued && '-mt-2')}>
      {continued ? <div className="w-7 shrink-0" /> : <AssistantAvatar />}
      <div className="flex min-w-0 grow flex-col gap-2 pt-1 text-text-primary body-md-regular">
        {parts.map((part, index) =>
          part.kind === 'text' ? (
            part.text.trim() ? <Markdown key={index} content={part.text} /> : null
          ) : part.kind === 'thought' ? (
            <ThoughtBlock key={index} text={part.text} defaultOpen={!turn.finished} />
          ) : (
            <ToolCallCard key={index} call={part.call} done={turn.finished} />
          ),
        )}
        {waiting && (
          <div className="flex items-center gap-2 text-text-tertiary system-sm-regular">
            <Spinner size={16} className="text-text-accent" />
            {turn.status === 'queued' ? t('queued') : t('thinking')}
          </div>
        )}
        {!turn.finished && parts.length > 0 && (
          <Spinner size={12} className="text-text-quaternary" />
        )}
        {turn.errors.map((error, index) => (
          <Alert key={index} tone="error">
            <span className="whitespace-pre-wrap break-words">{error}</span>
          </Alert>
        ))}
        {turn.citations && turn.citations.length > 0 && <CitationsBlock citations={turn.citations} />}
        {(tone || turn.usage) && (
          <div className="flex flex-wrap items-center gap-2">
            {tone && turn.status && (
              <Badge tone={tone} size="small">
                {t(`runStatus.${turn.status}`)}
              </Badge>
            )}
            {turn.usage && <UsageLine usage={turn.usage} />}
          </div>
        )}
      </div>
    </div>
  )
}

export function NoticeMessage({ tone, content }: { tone: 'error' | 'info'; content: string }) {
  return (
    <div className="pl-10">
      <Alert tone={tone}>
        <span className="whitespace-pre-wrap break-words">{content}</span>
      </Alert>
    </div>
  )
}
