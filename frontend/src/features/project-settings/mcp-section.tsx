import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { useEffect, useState } from 'react'
import { useTranslation } from 'react-i18next'
import {
  Badge,
  Button,
  EmptyState,
  Field,
  IconButton,
  Input,
  Loading,
  Panel,
  SaveBar,
  Switch,
  cn,
  errorMessage,
  pluginKeys,
  pluginsApi,
  toast,
  type PluginProjectSettingsSectionProps,
} from '@tasknexus/plugin-sdk'
import { chatApi, type McpTestResult } from '@/service/chat'

type McpServerItem = {
  uiId: string
  id: string
  name: string
  url: string
  enabled: boolean
  description: string
}

let serverCounter = 0

function nextUiId() {
  serverCounter += 1
  return `mcp-server-${serverCounter}`
}

function normalizeServers(raw: unknown): McpServerItem[] {
  if (!Array.isArray(raw)) return []
  return raw
    .filter((item): item is Record<string, unknown> => Boolean(item) && typeof item === 'object')
    .map((item) => ({
      uiId: nextUiId(),
      id: String(item.id ?? ''),
      name: String(item.name ?? ''),
      url: String(item.url ?? ''),
      enabled: item.enabled !== false,
      description: String(item.description ?? ''),
    }))
}

function stripUiIds(servers: McpServerItem[]) {
  return servers.map(({ id, name, url, enabled, description }) => ({
    id,
    name,
    url,
    enabled,
    description,
  }))
}

function TestResult({ result }: { result: McpTestResult }) {
  const { t } = useTranslation('chat')
  return (
    <div
      className={cn(
        'flex flex-col gap-2 rounded-lg border-[0.5px] p-3 system-xs-regular',
        result.success
          ? 'border-components-panel-border bg-state-success-hover text-text-success'
          : 'border-components-panel-border bg-state-destructive-hover text-text-destructive',
      )}
    >
      <div className="flex items-center gap-1.5">
        <span
          className={cn(
            'size-4',
            result.success ? 'icon-[ri--checkbox-circle-fill]' : 'icon-[ri--error-warning-fill]',
          )}
        />
        <span className="system-xs-semibold">
          {result.success ? t('settings.mcp.connected') : t('settings.mcp.failed')}
        </span>
        <span className="text-text-secondary">
          {result.success
            ? t('settings.mcp.toolsAvailable', { count: result.tools_count ?? 0 })
            : result.error}
        </span>
      </div>
      {result.success && !!result.tools?.length && (
        <div className="flex flex-wrap gap-1">
          {result.tools.map((tool) => (
            <Badge key={tool.name} tone="green">
              {tool.name}
            </Badge>
          ))}
        </div>
      )}
    </div>
  )
}

function McpServerCard({
  server,
  onChange,
  onRemove,
}: {
  server: McpServerItem
  onChange: (next: McpServerItem) => void
  onRemove: () => void
}) {
  const { t } = useTranslation('chat')
  const [result, setResult] = useState<McpTestResult | null>(null)
  const testMutation = useMutation({
    mutationFn: chatApi.testMcpServer,
    onMutate: () => setResult(null),
    onSuccess: setResult,
    onError: (error) =>
      setResult({
        success: false,
        error: errorMessage(error, t('settings.mcp.connectionFailed')),
      }),
  })

  const test = () => {
    if (!server.url) {
      toast.warning(t('settings.mcp.urlRequired'))
      return
    }
    testMutation.mutate(server.url)
  }

  return (
    <Panel className="flex flex-col gap-4 p-4">
      <div className="flex items-center gap-3">
        <Switch
          checked={server.enabled}
          onChange={(enabled) => onChange({ ...server, enabled })}
          label={<span className="sr-only">{t('settings.mcp.enabled')}</span>}
        />
        <Input
          className="grow system-md-semibold"
          value={server.name}
          placeholder={t('settings.mcp.namePlaceholder')}
          onChange={(event) => onChange({ ...server, name: event.target.value })}
        />
        <Button size="small" loading={testMutation.isPending} onClick={test}>
          <span className="icon-[ri--plug-line] size-3.5" />
          {t('settings.mcp.test')}
        </Button>
        <IconButton
          variant="destructive"
          icon="icon-[ri--delete-bin-line]"
          label={t('settings.mcp.remove')}
          onClick={onRemove}
        />
      </div>
      <div className="grid grid-cols-1 gap-4 md:grid-cols-2">
        <Field label={t('settings.mcp.serverId')}>
          <Input
            value={server.id}
            placeholder={t('settings.mcp.serverIdPlaceholder')}
            onChange={(event) => onChange({ ...server, id: event.target.value })}
          />
        </Field>
        <Field label={t('settings.mcp.url')}>
          <Input
            value={server.url}
            placeholder={t('settings.mcp.urlPlaceholder')}
            onChange={(event) => onChange({ ...server, url: event.target.value })}
          />
        </Field>
      </div>
      <Field label={t('settings.mcp.description')}>
        <Input
          value={server.description}
          placeholder={t('settings.mcp.descriptionPlaceholder')}
          onChange={(event) => onChange({ ...server, description: event.target.value })}
        />
      </Field>
      {result && <TestResult result={result} />}
    </Panel>
  )
}

export function ProjectMcpServersSection({ projectId }: PluginProjectSettingsSectionProps) {
  const { t } = useTranslation('chat')
  const queryClient = useQueryClient()
  const configQuery = useQuery({
    queryKey: pluginKeys.projectConfig(projectId, 'ai'),
    queryFn: () => pluginsApi.getProjectConfig(projectId, 'ai'),
  })

  const [servers, setServers] = useState<McpServerItem[]>([])
  const [baseline, setBaseline] = useState<string>('[]')

  useEffect(() => {
    if (!configQuery.data) return
    const next = normalizeServers(configQuery.data.config?.mcp_servers)
    setServers(next)
    setBaseline(JSON.stringify(stripUiIds(next)))
  }, [configQuery.data])

  const saveMutation = useMutation({
    mutationFn: (nextServers: McpServerItem[]) =>
      pluginsApi.updateProjectConfig(projectId, 'ai', { mcp_servers: stripUiIds(nextServers) }),
    onSuccess: (response) => {
      const next = normalizeServers(response.config?.mcp_servers)
      setServers(next)
      setBaseline(JSON.stringify(stripUiIds(next)))
      queryClient.invalidateQueries({ queryKey: pluginKeys.projectConfig(projectId, 'ai') })
      toast.success(t('settings.saved'))
    },
    onError: (error) => toast.error(errorMessage(error)),
  })

  if (configQuery.isPending) {
    return <Loading />
  }

  const dirty = JSON.stringify(stripUiIds(servers)) !== baseline

  return (
    <div className="flex flex-col gap-4">
      <div className="flex items-center justify-between gap-4">
        <p className="text-text-tertiary system-sm-regular">{t('settings.mcp.intro')}</p>
        <Button
          variant="secondary-accent"
          onClick={() =>
            setServers((current) => [
              ...current,
              { uiId: nextUiId(), id: '', name: '', url: '', enabled: true, description: '' },
            ])
          }
        >
          <span className="icon-[ri--add-line] size-4" />
          {t('settings.mcp.add')}
        </Button>
      </div>
      {servers.length === 0 ? (
        <Panel>
          <EmptyState
            icon="icon-[ri--plug-line]"
            title={t('settings.mcp.empty')}
            description={t('settings.mcp.emptyHint')}
          />
        </Panel>
      ) : (
        <div className="flex flex-col gap-3">
          {servers.map((server) => (
            <McpServerCard
              key={server.uiId}
              server={server}
              onChange={(next) =>
                setServers((current) =>
                  current.map((item) => (item.uiId === server.uiId ? next : item)),
                )
              }
              onRemove={() =>
                setServers((current) => current.filter((item) => item.uiId !== server.uiId))
              }
            />
          ))}
        </div>
      )}
      <SaveBar
        dirty={dirty}
        loading={saveMutation.isPending}
        label={t('settings.save')}
        onSave={() => saveMutation.mutate(servers)}
      />
    </div>
  )
}
