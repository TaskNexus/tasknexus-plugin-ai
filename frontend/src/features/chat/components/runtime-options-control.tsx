import { useState } from 'react'
import { useTranslation } from 'react-i18next'
import {
  Badge,
  Button,
  Drawer,
  Field,
  Input,
  Select,
  Switch,
} from '@tasknexus/plugin-sdk'
import { isDangerousValue, optionValue } from '@/features/settings/config'
import type { ProviderOptionField } from '@/service/ai'
import type { AgentInfo } from '@/service/chat'

export type ChatRuntimeOptionsState = {
  executionMode: string
  reasoningEffort: string
  options: Record<string, unknown>
}

export const EMPTY_RUNTIME_OPTIONS: ChatRuntimeOptionsState = {
  executionMode: '',
  reasoningEffort: '',
  options: {},
}

type RuntimeOptionsControlProps = {
  agent: AgentInfo | null
  value: ChatRuntimeOptionsState
  disabled: boolean
  onChange: (next: ChatRuntimeOptionsState) => void
}

function RuntimeOptionInput({
  field,
  value,
  disabled,
  onChange,
}: {
  field: ProviderOptionField
  value: unknown
  disabled: boolean
  onChange: (value: unknown) => void
}) {
  const { t } = useTranslation('chat')
  const elevated = isDangerousValue(field, value)
  const label = (
    <span className="inline-flex items-center gap-1.5">
      <span>{field.label || field.key}</span>
      {elevated && <Badge tone="orange">{t('runtimeOptions.modeAuto')}</Badge>}
    </span>
  )
  const hint = elevated ? t('runtimeOptions.elevatedHint') : field.description
  if (field.type === 'bool') {
    return (
      <div className="flex items-start justify-between gap-4 rounded-lg border-[0.5px] border-divider-regular px-3 py-2.5">
        <div className="flex min-w-0 flex-col gap-0.5">
          <span className="system-sm-medium text-text-primary">{label}</span>
          {hint && <span className="text-text-tertiary system-xs-regular">{hint}</span>}
        </div>
        <Switch checked={value === true || value === 'true'} disabled={disabled} onChange={onChange} />
      </div>
    )
  }
  if (field.type === 'select') {
    return (
      <Field label={label} hint={hint}>
        <Select
          value={String(value ?? '')}
          disabled={disabled}
          options={(field.choices ?? []).map((choice) => ({
            value: String(choice.value),
            label: choice.label || String(choice.value),
          }))}
          onChange={onChange}
        />
      </Field>
    )
  }
  return (
    <Field label={label} hint={hint}>
      <Input
        value={String(value ?? '')}
        disabled={disabled}
        onChange={(event) => onChange(event.target.value)}
      />
    </Field>
  )
}

export function RuntimeOptionsControl({
  agent,
  value,
  disabled,
  onChange,
}: RuntimeOptionsControlProps) {
  const { t } = useTranslation('chat')
  const [drawerOpen, setDrawerOpen] = useState(false)

  if (!agent) return null

  const supportedModes = agent.supported_presets?.execution_mode ?? []
  const supportedEfforts = agent.supported_presets?.reasoning_effort ?? []
  const runtimeFields = agent.runtime_option_fields ?? []
  const defaultOptions = agent.default_options ?? {}
  const customCount = Object.keys(value.options).length

  if (supportedModes.length === 0 && supportedEfforts.length === 0 && runtimeFields.length === 0) {
    return null
  }

  const modeLabels: Record<string, string> = {
    read_only: t('runtimeOptions.modeReadOnly'),
    workspace_edit: t('runtimeOptions.modeWorkspaceEdit'),
    auto: t('runtimeOptions.modeAuto'),
  }

  return (
    <>
      {supportedModes.length > 0 && (
        <Select
          size="small"
          className="max-w-40"
          value={value.executionMode}
          disabled={disabled}
          onChange={(executionMode) => onChange({ ...value, executionMode })}
          renderValue={(option) => (
            <span className="flex items-center gap-1">
              <span
                className={
                  value.executionMode === 'auto'
                    ? 'icon-[ri--shield-flash-line] size-3.5 shrink-0 text-text-warning'
                    : 'icon-[ri--shield-check-line] size-3.5 shrink-0 text-text-tertiary'
                }
              />
              <span className="truncate">{option?.label ?? t('runtimeOptions.modeDefault')}</span>
            </span>
          )}
          options={[
            { value: '', label: t('runtimeOptions.modeDefault') },
            ...supportedModes.map((mode) => ({
              value: mode,
              label: modeLabels[mode] ?? mode,
            })),
          ]}
        />
      )}

      {supportedEfforts.length > 0 && (
        <Select
          size="small"
          className="max-w-32"
          value={value.reasoningEffort}
          disabled={disabled}
          onChange={(reasoningEffort) => onChange({ ...value, reasoningEffort })}
          renderValue={(option) => (
            <span className="flex items-center gap-1">
              <span className="icon-[ri--flashlight-line] size-3.5 shrink-0 text-text-tertiary" />
              <span className="truncate">{option?.label ?? t('runtimeOptions.effortDefault')}</span>
            </span>
          )}
          options={[
            { value: '', label: t('runtimeOptions.effortDefault') },
            ...supportedEfforts.map((effort) => ({ value: effort, label: effort })),
          ]}
        />
      )}

      {runtimeFields.length > 0 && (
        <>
          <Button
            size="small"
            variant="ghost"
            disabled={disabled}
            onClick={() => setDrawerOpen(true)}
          >
            <span className="icon-[ri--equalizer-line] size-3.5" />
            <span>{t('runtimeOptions.moreOptions')}</span>
            {customCount > 0 && <Badge tone="accent">{customCount}</Badge>}
          </Button>
          <Drawer
            open={drawerOpen}
            onOpenChange={setDrawerOpen}
            side="right"
            width={360}
            title={t('runtimeOptions.drawerTitle')}
          >
            <div className="flex flex-col gap-4">
              <p className="text-text-tertiary system-xs-regular">{t('runtimeOptions.drawerHint')}</p>
              <div className="flex flex-col gap-3">
                {runtimeFields.map((field) => (
                  <RuntimeOptionInput
                    key={field.key}
                    field={field}
                    disabled={disabled}
                    value={optionValue(field, { ...defaultOptions, ...value.options })}
                    onChange={(nextValue) =>
                      onChange({
                        ...value,
                        options: { ...value.options, [field.key]: nextValue },
                      })
                    }
                  />
                ))}
              </div>
              {(value.executionMode || value.reasoningEffort || customCount > 0) && (
                <Button
                  size="small"
                  variant="secondary"
                  disabled={disabled}
                  onClick={() => onChange(EMPTY_RUNTIME_OPTIONS)}
                >
                  {t('runtimeOptions.reset')}
                </Button>
              )}
            </div>
          </Drawer>
        </>
      )}
    </>
  )
}
