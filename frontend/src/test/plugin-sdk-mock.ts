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

export const Alert = passthrough('Alert')
export const Badge = passthrough('Badge')
export const Button = passthrough('Button')
export const Drawer = passthrough('Drawer')
export const EmptyState = passthrough('EmptyState')
export const Field = passthrough('Field')
export const FieldGroup = passthrough('FieldGroup')
export const IconButton = passthrough('IconButton')
export const Input = passthrough('Input')
export const Loading = passthrough('Loading')
export const MultiSelect = passthrough('MultiSelect')
export const Panel = passthrough('Panel')
export const SaveBar = passthrough('SaveBar')
export const SecretField = passthrough('SecretField')
export const Select = passthrough('Select')
export const Skeleton = passthrough('Skeleton')
export const Spinner = passthrough('Spinner')
export const StatusDot = passthrough('StatusDot')
export const Switch = passthrough('Switch')
export const Textarea = passthrough('Textarea')
export const Tooltip = passthrough('Tooltip')
