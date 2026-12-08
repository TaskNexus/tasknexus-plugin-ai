import { useEffect, useRef, useState, type KeyboardEvent } from 'react'
import { useTranslation } from 'react-i18next'
import { Badge, Button, IconButton, Input, Select } from '@tasknexus/plugin-sdk'
import { SECRET_MASK, envKeyProblem } from './config'

export function NumberInput({
  value,
  onChange,
  min = 0,
  max,
  placeholder,
  invalid,
}: {
  value: number
  onChange: (value: number) => void
  min?: number
  max?: number
  placeholder?: string
  invalid?: boolean
}) {
  return (
    <Input
      type="number"
      inputMode="numeric"
      min={min}
      max={max}
      invalid={invalid}
      placeholder={placeholder}
      value={Number.isFinite(value) ? String(value) : ''}
      onChange={(event) => {
        const parsed = Number.parseInt(event.target.value, 10)
        onChange(Number.isFinite(parsed) ? parsed : 0)
      }}
    />
  )
}

/** Tag-style editor for a list of short strings (model names). */
export function ListEditor({
  values,
  onChange,
  placeholder,
  suggestions = [],
}: {
  values: string[]
  onChange: (values: string[]) => void
  placeholder?: string
  suggestions?: string[]
}) {
  const { t } = useTranslation('aiSettings')
  const [draft, setDraft] = useState('')
  const add = (raw: string) => {
    const value = raw.trim()
    if (!value || values.includes(value)) return
    onChange([...values, value])
  }
  const onKeyDown = (event: KeyboardEvent<HTMLInputElement>) => {
    if (event.key !== 'Enter' || event.nativeEvent.isComposing) return
    event.preventDefault()
    add(draft)
    setDraft('')
  }
  const remaining = suggestions.filter((item) => !values.includes(item))
  return (
    <div className="flex flex-col gap-2">
      {values.length > 0 && (
        <div className="flex flex-wrap gap-1.5">
          {values.map((value) => (
            <span
              key={value}
              className="inline-flex h-6 items-center gap-1 rounded-md bg-badge-gray-bg pl-2 pr-1 text-text-secondary code-xs-regular"
            >
              {value}
              <button
                type="button"
                aria-label={t('common.remove')}
                className="flex size-4 items-center justify-center rounded text-text-quaternary hover:bg-state-base-hover hover:text-text-secondary"
                onClick={() => onChange(values.filter((item) => item !== value))}
              >
                <span className="icon-[ri--close-line] size-3" />
              </button>
            </span>
          ))}
        </div>
      )}
      <Input
        size="small"
        value={draft}
        placeholder={placeholder}
        onChange={(event) => setDraft(event.target.value)}
        onKeyDown={onKeyDown}
        onBlur={() => {
          add(draft)
          setDraft('')
        }}
      />
      {remaining.length > 0 && (
        <div className="flex flex-wrap items-center gap-1">
          <span className="text-text-quaternary system-2xs-regular">{t('common.suggested')}</span>
          {remaining.map((item) => (
            <button key={item} type="button" onClick={() => add(item)}>
              <Badge tone="gray" icon="icon-[ri--add-line]">
                {item}
              </Badge>
            </button>
          ))}
        </div>
      )}
    </div>
  )
}

type Row = { id: number; key: string; value: string }

function rowsToRecord(rows: Row[]) {
  const record: Record<string, string> = {}
  for (const row of rows) if (row.key.trim()) record[row.key.trim()] = row.value
  return record
}

let rowCounter = 0

function recordToRows(record: Record<string, string>): Row[] {
  return Object.entries(record).map(([key, value]) => ({ id: ++rowCounter, key, value }))
}

/** Plain environment variables (not secret). Keys are validated against the runner rules. */
export function EnvEditor({
  value,
  onChange,
}: {
  value: Record<string, string>
  onChange: (value: Record<string, string>) => void
}) {
  const { t } = useTranslation('aiSettings')
  const [rows, setRows] = useState<Row[]>(() => recordToRows(value))
  const lastEmitted = useRef(JSON.stringify(value))

  useEffect(() => {
    const incoming = JSON.stringify(value)
    if (incoming === lastEmitted.current) return
    lastEmitted.current = incoming
    setRows(recordToRows(value))
  }, [value])

  const update = (next: Row[]) => {
    setRows(next)
    const record = rowsToRecord(next)
    lastEmitted.current = JSON.stringify(record)
    onChange(record)
  }

  const keys = rows.map((row) => row.key.trim())
  return (
    <div className="flex flex-col gap-2">
      {rows.map((row) => {
        const key = row.key.trim()
        const problem = key ? envKeyProblem(key) : null
        const duplicate = key !== '' && keys.filter((item) => item === key).length > 1
        return (
          <div key={row.id} className="flex flex-col gap-1">
            <div className="flex items-center gap-2">
              <Input
                size="small"
                className="w-56 font-mono"
                value={row.key}
                invalid={Boolean(problem) || duplicate}
                placeholder="KEY"
                onChange={(event) =>
                  update(
                    rows.map((item) =>
                      item.id === row.id ? { ...item, key: event.target.value.toUpperCase() } : item,
                    ),
                  )
                }
              />
              <Input
                size="small"
                className="grow font-mono"
                value={row.value}
                placeholder={t('common.value')}
                onChange={(event) =>
                  update(
                    rows.map((item) =>
                      item.id === row.id ? { ...item, value: event.target.value } : item,
                    ),
                  )
                }
              />
              <IconButton
                size="md"
                variant="destructive"
                icon="icon-[ri--close-line]"
                label={t('common.remove')}
                onClick={() => update(rows.filter((item) => item.id !== row.id))}
              />
            </div>
            {(problem || duplicate) && (
              <span className="text-text-destructive system-xs-regular">
                {duplicate ? t('env.duplicate') : t(`env.${problem}`)}
              </span>
            )}
          </div>
        )
      })}
      <Button
        size="small"
        variant="ghost-accent"
        className="self-start"
        onClick={() => update([...rows, { id: ++rowCounter, key: '', value: '' }])}
      >
        <span className="icon-[ri--add-line] size-3.5" />
        {t('env.add')}
      </Button>
    </div>
  )
}

/**
 * Secret environment variables. Keys are limited to `allowedKeys` (the provider's secret_env_keys);
 * stored values arrive as SECRET_MASK and stay masked until replaced.
 */
export function SecretEnvEditor({
  value,
  savedKeys,
  allowedKeys,
  onChange,
  disabled,
}: {
  value: Record<string, string>
  savedKeys: string[]
  allowedKeys: string[]
  onChange: (value: Record<string, string>) => void
  disabled?: boolean
}) {
  const { t } = useTranslation('aiSettings')
  const entries = Object.entries(value)
  const used = new Set(entries.map(([key]) => key))
  const unused = allowedKeys.filter((key) => !used.has(key))
  const saved = new Set(savedKeys)

  const rename = (from: string, to: string) => {
    const next: Record<string, string> = {}
    for (const [key, item] of entries) {
      if (key === from) next[to] = saved.has(to) ? SECRET_MASK : ''
      else next[key] = item
    }
    onChange(next)
  }

  if (allowedKeys.length === 0 && entries.length === 0) {
    return <p className="text-text-tertiary system-xs-regular">{t('secretEnv.noKeys')}</p>
  }

  return (
    <div className="flex flex-col gap-2">
      {entries.map(([key, item]) => {
        const notAllowed = !allowedKeys.includes(key)
        const stored = saved.has(key)
        return (
          <div key={key} className="flex flex-col gap-1">
            <div className="flex items-center gap-2">
              <div className="w-56 shrink-0">
                <Select
                  size="small"
                  value={key}
                  disabled={disabled}
                  options={[key, ...unused].map((option) => ({ value: option, label: option }))}
                  onChange={(next) => rename(key, next)}
                />
              </div>
              <Input
                size="small"
                type="password"
                autoComplete="new-password"
                className="grow"
                disabled={disabled}
                value={item === SECRET_MASK ? '' : item}
                placeholder={stored ? t('secretEnv.keepPlaceholder') : t('secretEnv.placeholder')}
                onChange={(event) =>
                  onChange({
                    ...value,
                    [key]: event.target.value || (stored ? SECRET_MASK : ''),
                  })
                }
              />
              {stored && item === SECRET_MASK && (
                <Badge tone="green" icon="icon-[ri--lock-line]">
                  {t('secretEnv.stored')}
                </Badge>
              )}
              <IconButton
                size="md"
                variant="destructive"
                icon="icon-[ri--close-line]"
                label={t('common.remove')}
                disabled={disabled}
                onClick={() => {
                  const next = { ...value }
                  delete next[key]
                  onChange(next)
                }}
              />
            </div>
            {notAllowed && (
              <span className="text-text-destructive system-xs-regular">
                {t('secretEnv.notAllowed', { key })}
              </span>
            )}
          </div>
        )
      })}
      {unused.length > 0 && (
        <Button
          size="small"
          variant="ghost-accent"
          className="self-start"
          disabled={disabled}
          onClick={() =>
            onChange({ ...value, [unused[0]]: saved.has(unused[0]) ? SECRET_MASK : '' })
          }
        >
          <span className="icon-[ri--add-line] size-3.5" />
          {t('secretEnv.add')}
        </Button>
      )}
    </div>
  )
}

export function CopyableCode({ code, label }: { code: string; label?: string }) {
  const { t } = useTranslation('aiSettings')
  const [copied, setCopied] = useState(false)
  const copy = async () => {
    try {
      await navigator.clipboard.writeText(code)
      setCopied(true)
      window.setTimeout(() => setCopied(false), 1500)
    } catch {
      setCopied(false)
    }
  }
  return (
    <div className="flex flex-col gap-1">
      {label && <span className="text-text-secondary system-xs-medium">{label}</span>}
      <div className="relative">
        <pre className="overflow-x-auto whitespace-pre rounded-lg bg-background-section-burn p-3 pr-10 text-text-secondary code-xs-regular">
          {code}
        </pre>
        <IconButton
          size="sm"
          className="absolute right-2 top-2"
          icon={copied ? 'icon-[ri--check-line]' : 'icon-[ri--file-copy-line]'}
          label={t('common.copy')}
          onClick={() => void copy()}
        />
      </div>
    </div>
  )
}
