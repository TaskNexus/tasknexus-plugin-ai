// Test double for '@tasknexus/plugin-sdk' (aliased by @tasknexus/vite-plugin in test mode).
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

export const Alert = ({ title, children }: { title?: React.ReactNode; children?: React.ReactNode }) =>
  React.createElement('div', { role: 'alert' }, title, children)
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
export const EmptyState = ({
  title,
  description,
  action,
}: {
  title?: React.ReactNode
  description?: React.ReactNode
  action?: React.ReactNode
}) => React.createElement('div', null, title, description, action)
export const Field = ({ label, children, error }: { label?: React.ReactNode; children?: React.ReactNode; error?: React.ReactNode }) =>
  React.createElement('div', null, label, children, error)
export const FieldGroup = ({
  title,
  action,
  children,
}: {
  title?: React.ReactNode
  action?: React.ReactNode
  children?: React.ReactNode
}) => React.createElement('div', null, title, action, children)
export const IconButton = ({ label, onClick, disabled }: { label?: string; onClick?: () => void; disabled?: boolean }) =>
  React.createElement('button', { type: 'button', 'aria-label': label, onClick, disabled })
export const Input = ({ invalid: _invalid, ...props }: React.InputHTMLAttributes<HTMLInputElement> & { invalid?: boolean }) =>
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
export const SaveBar = ({ dirty, label, onSave }: { dirty?: boolean; label?: string; onSave?: () => void }) =>
  dirty ? React.createElement('button', { type: 'button', onClick: onSave }, label) : null
export const SecretField = passthrough('SecretField')
export const Select = ({
  value,
  options = [],
  onChange,
}: {
  value?: string | null
  options?: Array<{ value: string; label: string }>
  onChange?: (value: string) => void
}) =>
  React.createElement(
    'select',
    {
      value: value ?? '',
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
