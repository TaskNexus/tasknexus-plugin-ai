import { useEffect, useRef, useState, type KeyboardEvent } from 'react'
import { useTranslation } from 'react-i18next'
import { Alert, Badge, Button, Field, IconButton, Input, Select } from '@tasknexus/plugin-sdk'
import type { ProviderCredentialField } from '@/service/ai'
import {
  SECRET_MASK,
  credentialFieldsProblem,
  credentialUrlProblem,
  envKeyProblem,
} from './config'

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

export function CredentialFieldsEditor({
  fields,
  credentials,
  secretEnv,
  savedSecretKeys,
  onChange,
  requireSecretForUrl = false,
  disabled = false,
}: {
  fields: ProviderCredentialField[]
  credentials: Record<string, string>
  secretEnv: Record<string, string>
  savedSecretKeys: string[]
  onChange: (next: { credentials: Record<string, string>; secret_env: Record<string, string> }) => void
  requireSecretForUrl?: boolean
  disabled?: boolean
}) {
  const { t } = useTranslation('aiSettings')
  const [revealed, setRevealed] = useState<Record<string, boolean>>({})
  const savedSet = new Set(savedSecretKeys)

  if (fields.length === 0) {
    return <p className="text-text-tertiary system-xs-regular">{t('credentials.noFields')}</p>
  }

  const bundleProblem = credentialFieldsProblem(fields, credentials, secretEnv, savedSecretKeys, {
    requireSecretForUrl,
  })

  const updateCredential = (key: string, nextValue: string) => {
    const nextCredentials = { ...credentials }
    if (nextValue) nextCredentials[key] = nextValue
    else delete nextCredentials[key]
    onChange({ credentials: nextCredentials, secret_env: secretEnv })
  }

  const updateSecret = (key: string, nextValue: string, stored: boolean) => {
    const nextSecretEnv = { ...secretEnv }
    if (nextValue) nextSecretEnv[key] = nextValue
    else if (stored) nextSecretEnv[key] = SECRET_MASK
    else delete nextSecretEnv[key]
    onChange({ credentials, secret_env: nextSecretEnv })
  }

  const clearSecret = (key: string) => {
    const nextSecretEnv = { ...secretEnv }
    delete nextSecretEnv[key]
    onChange({ credentials, secret_env: nextSecretEnv })
  }

  return (
    <div className="flex flex-col gap-3">
      {bundleProblem === 'urlRequiresSecret' && (
        <Alert tone="error" title={t('credentials.urlRequiresSecretTitle')}>
          {t('credentials.urlRequiresSecret')}
        </Alert>
      )}
      <div className="grid grid-cols-1 gap-3 md:grid-cols-2">
        {fields.map((field) => {
          const fieldLabel = (
            <span className="inline-flex flex-wrap items-center gap-1.5">
              <span>{field.label || field.key}</span>
              <span className="rounded bg-badge-gray-bg px-1.5 py-0.5 text-text-tertiary code-xs-regular">
                {field.key}
              </span>
            </span>
          )
          if (field.type === 'secret') {
            const current = secretEnv[field.key] ?? ''
            const stored = savedSet.has(field.key)
            const keepingStored = stored && current === SECRET_MASK
            const visible = Boolean(revealed[field.key])
            return (
              <Field key={field.key} label={fieldLabel} hint={field.description}>
                <div className="flex items-center gap-1.5">
                  <Input
                    size="small"
                    type={visible ? 'text' : 'password'}
                    autoComplete="new-password"
                    className="grow font-mono"
                    disabled={disabled}
                    value={keepingStored ? '' : current}
                    placeholder={
                      keepingStored
                        ? t('secretEnv.keepPlaceholder')
                        : field.placeholder || t('secretEnv.placeholder')
                    }
                    onChange={(event) => updateSecret(field.key, event.target.value, stored)}
                  />
                  <IconButton
                    size="sm"
                    icon={visible ? 'icon-[ri--eye-off-line]' : 'icon-[ri--eye-line]'}
                    label={visible ? t('credentials.hide') : t('credentials.show')}
                    disabled={disabled}
                    onClick={() =>
                      setRevealed((previous) => ({ ...previous, [field.key]: !previous[field.key] }))
                    }
                  />
                  {keepingStored && (
                    <Badge tone="green" icon="icon-[ri--lock-line]">
                      {t('secretEnv.stored')}
                    </Badge>
                  )}
                  {(keepingStored || current.trim().length > 0) && (
                    <Button
                      size="small"
                      variant="ghost"
                      disabled={disabled}
                      onClick={() => clearSecret(field.key)}
                    >
                      {t('credentials.clear')}
                    </Button>
                  )}
                </div>
              </Field>
            )
          }
          if (field.type === 'select') {
            const current = credentials[field.key] ?? field.default ?? ''
            return (
              <Field key={field.key} label={fieldLabel} hint={field.description}>
                <Select
                  size="small"
                  value={current}
                  disabled={disabled}
                  options={(field.choices ?? []).map((choice) => ({
                    value: String(choice.value),
                    label: choice.label || String(choice.value),
                  }))}
                  onChange={(nextValue) => updateCredential(field.key, nextValue)}
                />
              </Field>
            )
          }
          const current = credentials[field.key] ?? ''
          const urlInvalid = field.type === 'url' && Boolean(credentialUrlProblem(current))
          return (
            <Field
              key={field.key}
              label={fieldLabel}
              hint={field.description}
              error={urlInvalid ? t('credentials.invalidUrl') : undefined}
              className={field.type === 'url' ? 'md:col-span-2' : undefined}
            >
              <Input
                size="small"
                type={field.type === 'url' ? 'url' : 'text'}
                className="font-mono"
                disabled={disabled}
                invalid={urlInvalid}
                value={current}
                placeholder={field.placeholder}
                onChange={(event) => updateCredential(field.key, event.target.value)}
              />
            </Field>
          )
        })}
      </div>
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
