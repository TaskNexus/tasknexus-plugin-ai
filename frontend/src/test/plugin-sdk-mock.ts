import React from 'react'

export function definePlugin<T>(plugin: T): T {
  return plugin
}

export const http = {
  get: vi.fn(),
  post: vi.fn(),
  patch: vi.fn(),
  put: vi.fn(),
  delete: vi.fn(),
  defaults: { baseURL: '' },
}

export const tokenStorage = {
  access: 'test-access-token' as string | null,
  refresh: 'test-refresh-token' as string | null,
  set: vi.fn(),
  clear: vi.fn(),
}

export function errorMessage(error: unknown, fallback = '操作失败'): string {
  if (error instanceof Error && error.message) return error.message
  return fallback
}

export function cn(...inputs: Array<string | false | null | undefined | 0>) {
  return inputs.filter(Boolean).join(' ')
}

export const pluginKeys = {
  globalConfig: (pluginId: string) => ['platform-plugins', 'global-config', pluginId] as const,
  projectConfig: (projectId: number | string, pluginId: string) =>
    ['platform-plugins', 'project-config', String(projectId), pluginId] as const,
}

export const pluginsApi = {
  getGlobalConfig: vi.fn(),
  updateGlobalConfig: vi.fn(),
  getProjectConfig: vi.fn(),
  updateProjectConfig: vi.fn(),
}

export const toast = { success: vi.fn(), error: vi.fn(), warning: vi.fn(), info: vi.fn() }
export const confirm = vi.fn().mockResolvedValue(true)

export function useCurrentProjectId() {
  return null
}

export function usePermission() {
  return true
}

export function useAuthStore<T>(selector?: (state: { user: null }) => T) {
  const state = { user: null }
  return selector ? selector(state) : state
}

const passthrough = (name: string) => {
  const Component = ({ children }: { children?: React.ReactNode }) =>
    React.createElement('div', { 'data-mock': name }, children)
  Component.displayName = name
  return Component
}

export const Alert = ({
  title,
  children,
  action,
}: {
  title?: React.ReactNode
  children?: React.ReactNode
  action?: React.ReactNode
}) => React.createElement('div', { role: 'alert' }, title, children, action)
export const Badge = passthrough('Badge')
export const Button = ({
  children,
  onClick,
  disabled,
}: {
  children?: React.ReactNode
  onClick?: () => void
  disabled?: boolean
}) => React.createElement('button', { type: 'button', onClick, disabled }, children)
export const CodeSnippet = ({
  label,
  code,
}: {
  label?: React.ReactNode
  code: string
}) =>
  React.createElement(
    'div',
    { 'data-mock': 'CodeSnippet' },
    label,
    React.createElement('pre', null, code),
  )
export const Dialog = ({
  open,
  title,
  description,
  children,
  footer,
}: {
  open?: boolean
  title?: React.ReactNode
  description?: React.ReactNode
  children?: React.ReactNode
  footer?: React.ReactNode
}) =>
  open
    ? React.createElement('div', { role: 'dialog' }, title, description, children, footer)
    : null
export const Drawer = ({
  open,
  title,
  description,
  actions,
  children,
  footer,
}: {
  open?: boolean
  title?: React.ReactNode
  description?: React.ReactNode
  actions?: React.ReactNode
  children?: React.ReactNode
  footer?: React.ReactNode
}) =>
  open
    ? React.createElement('div', { 'data-testid': 'drawer' }, title, description, actions, children, footer)
    : null
export const DropdownMenu = ({
  trigger,
  items = [],
}: {
  trigger: React.ReactElement
  items?: Array<
    | { type?: 'item'; label: React.ReactNode; disabled?: boolean; onSelect: () => void }
    | { type: 'separator' }
    | { type: 'label'; label: React.ReactNode }
    | { type: 'custom'; render: React.ReactNode }
  >
}) =>
  React.createElement(
    'div',
    { 'data-mock': 'DropdownMenu' },
    trigger,
    React.createElement(
      'div',
      { role: 'menu' },
      items.map((item, index) => {
        if ('type' in item && item.type && item.type !== 'item') return null
        const entry = item as { label: React.ReactNode; disabled?: boolean; onSelect: () => void }
        return React.createElement(
          'button',
          {
            key: index,
            type: 'button',
            role: 'menuitem',
            disabled: entry.disabled,
            onClick: entry.onSelect,
          },
          entry.label,
        )
      }),
    ),
  )
export const EmptyState = ({
  title,
  description,
  action,
}: {
  title?: React.ReactNode
  description?: React.ReactNode
  action?: React.ReactNode
}) =>
  React.createElement(
    'div',
    { 'data-mock': 'EmptyState' },
    React.createElement('div', null, title),
    description ? React.createElement('p', null, description) : null,
    action,
  )
export const Field = ({
  label,
  children,
  error,
}: {
  label?: React.ReactNode
  children?: React.ReactNode
  error?: React.ReactNode
}) => React.createElement('div', null, label, children, error)
export const FieldGroup = ({
  title,
  action,
  children,
}: {
  title?: React.ReactNode
  action?: React.ReactNode
  children?: React.ReactNode
}) => React.createElement('div', null, title, action, children)
export const IconButton = ({
  label,
  onClick,
  disabled,
}: {
  label?: string
  onClick?: () => void
  disabled?: boolean
}) => React.createElement('button', { type: 'button', 'aria-label': label, onClick, disabled })
export const Input = ({
  invalid: _invalid,
  ...props
}: React.InputHTMLAttributes<HTMLInputElement> & { invalid?: boolean }) =>
  React.createElement('input', props)
export const SearchInput = ({
  value,
  placeholder,
  onChange,
}: {
  value?: string
  placeholder?: string
  onChange?: (value: string) => void
}) =>
  React.createElement('input', {
    value: value ?? '',
    placeholder,
    onChange: (event: React.ChangeEvent<HTMLInputElement>) => onChange?.(event.target.value),
  })
export const Loading = passthrough('Loading')
export const MultiSelect = passthrough('MultiSelect')
export const Panel = passthrough('Panel')
export const PanelCollapse = ({
  title,
  actions,
  defaultOpen = true,
  open: controlledOpen,
  onOpenChange,
  children,
}: {
  title?: React.ReactNode
  actions?: React.ReactNode
  defaultOpen?: boolean
  open?: boolean
  onOpenChange?: (open: boolean) => void
  children?: React.ReactNode
}) => {
  const [internalOpen, setInternalOpen] = React.useState(defaultOpen)
  const isOpen = controlledOpen ?? internalOpen
  const toggle = () => {
    const next = !isOpen
    if (controlledOpen === undefined) setInternalOpen(next)
    onOpenChange?.(next)
  }
  return React.createElement(
    'div',
    { 'data-mock': 'PanelCollapse' },
    React.createElement(
      'div',
      null,
      React.createElement(
        'button',
        { type: 'button', 'aria-expanded': isOpen, onClick: toggle },
        title,
      ),
      actions,
    ),
    isOpen ? React.createElement('div', null, children) : null,
  )
}
export const ResourceToolbar = ({
  search,
  onSearchChange,
  searchPlaceholder,
  filters,
  summary,
  actions,
}: {
  search?: string
  onSearchChange?: (value: string) => void
  searchPlaceholder?: string
  filters?: React.ReactNode
  summary?: React.ReactNode
  actions?: React.ReactNode
}) =>
  React.createElement(
    'div',
    { 'data-mock': 'ResourceToolbar' },
    onSearchChange
      ? React.createElement(SearchInput, {
          value: search,
          placeholder: searchPlaceholder,
          onChange: onSearchChange,
        })
      : null,
    filters,
    summary,
    actions,
  )
export const SaveBar = ({
  dirty,
  loading,
  label,
  resetLabel = '重置',
  onSave,
  onReset,
}: {
  dirty?: boolean
  loading?: boolean
  label?: string
  resetLabel?: string
  onSave?: () => void
  onReset?: () => void
}) =>
  React.createElement(
    'div',
    { 'data-mock': 'SaveBar' },
    dirty && onReset
      ? React.createElement('button', { type: 'button', disabled: loading, onClick: onReset }, resetLabel)
      : null,
    dirty
      ? React.createElement('button', { type: 'button', disabled: loading, onClick: onSave }, label)
      : null,
  )
export const SecretField = passthrough('SecretField')
export const SettingSwitch = ({
  title,
  description,
  badge,
  checked,
  disabled,
  onChange,
}: {
  title: React.ReactNode
  description?: React.ReactNode
  badge?: React.ReactNode
  checked: boolean
  disabled?: boolean
  onChange: (checked: boolean) => void
}) =>
  React.createElement(
    'label',
    { 'data-mock': 'SettingSwitch' },
    React.createElement('span', null, title),
    badge,
    description ? React.createElement('span', null, description) : null,
    React.createElement('button', {
      type: 'button',
      role: 'switch',
      'aria-checked': checked,
      disabled,
      onClick: () => onChange(!checked),
    }),
  )
export const SettingsQueryGuard = ({
  isLoading,
  isError,
  error,
  errorTitle,
  onRetry,
  children,
}: {
  isLoading: boolean
  isError: boolean
  error?: unknown
  errorTitle?: React.ReactNode
  onRetry?: () => void
  children: React.ReactNode
}) => {
  if (isLoading) return React.createElement(Loading, null)
  if (isError) {
    return React.createElement(
      Alert,
      {
        title: errorTitle,
        action: onRetry
          ? React.createElement('button', { type: 'button', onClick: onRetry }, '重试')
          : undefined,
      },
      errorMessage(error),
    )
  }
  return React.createElement(React.Fragment, null, children)
}
export const SettingsSection = ({
  title,
  description,
  badge,
  actions,
  children,
}: {
  title: React.ReactNode
  description?: React.ReactNode
  badge?: React.ReactNode
  actions?: React.ReactNode
  children?: React.ReactNode
}) =>
  React.createElement(
    'section',
    { 'data-mock': 'SettingsSection' },
    React.createElement(
      'div',
      null,
      React.createElement('h3', null, title),
      badge,
      description ? React.createElement('p', null, description) : null,
      actions,
    ),
    children,
  )
export const Select = ({
  value,
  options = [],
  onChange,
  disabled,
}: {
  value?: string | null
  options?: Array<{ value: string; label: string }>
  onChange?: (value: string) => void
  disabled?: boolean
}) =>
  React.createElement(
    'select',
    {
      value: value ?? '',
      disabled,
      onChange: (event: React.ChangeEvent<HTMLSelectElement>) => onChange?.(event.target.value),
    },
    options.map((option) =>
      React.createElement('option', { key: option.value, value: option.value }, option.label),
    ),
  )
export const SegmentedControl = ({
  options = [],
  onChange,
}: {
  options?: Array<{ value: string; label: React.ReactNode }>
  onChange?: (value: string) => void
}) =>
  React.createElement(
    'div',
    { role: 'radiogroup' },
    options.map((option) =>
      React.createElement(
        'button',
        { key: option.value, type: 'button', role: 'radio', onClick: () => onChange?.(option.value) },
        option.label,
      ),
    ),
  )
export const Tabs = ({
  items = [],
  onChange,
}: {
  items?: Array<{ value: string; label: React.ReactNode; badge?: React.ReactNode }>
  onChange?: (value: string) => void
}) =>
  React.createElement(
    'div',
    { role: 'tablist' },
    items.map((item) =>
      React.createElement(
        'button',
        { key: item.value, type: 'button', role: 'tab', onClick: () => onChange?.(item.value) },
        item.label,
        item.badge,
      ),
    ),
  )
export const Skeleton = passthrough('Skeleton')
export const Spinner = passthrough('Spinner')
export const StatusDot = passthrough('StatusDot')
export const Switch = ({
  checked,
  label,
  onChange,
}: {
  checked?: boolean
  label?: React.ReactNode
  onChange?: (next: boolean) => void
}) =>
  React.createElement(
    'button',
    { type: 'button', role: 'switch', 'aria-checked': checked, onClick: () => onChange?.(!checked) },
    label,
  )
export const Textarea = (props: React.TextareaHTMLAttributes<HTMLTextAreaElement>) =>
  React.createElement('textarea', props)
export const Tooltip = passthrough('Tooltip')
