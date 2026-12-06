import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { useEffect, useState } from 'react'
import { useTranslation } from 'react-i18next'
import {
  Button,
  Checkbox,
  EmptyState,
  Field,
  IconButton,
  Input,
  Loading,
  Panel,
  SaveBar,
  Select,
  Switch,
  errorMessage,
  pluginKeys,
  pluginsApi,
  toast,
  type PluginProjectSettingsSectionProps,
} from '@tasknexus/plugin-sdk'
import { MODEL_PROTOCOLS, resolveModelProtocol, type ModelProtocol } from '@/lib/modelProtocols'

type ModelItem = { name: string; enabled: boolean }

type ModelGroup = {
  title: string
  enabled: boolean
  protocol?: ModelProtocol
  api_url: string
  api_key: string
  models: ModelItem[]
}

function normalizeGroups(raw: unknown): ModelGroup[] {
  if (!Array.isArray(raw)) return []
  return raw
    .filter((item): item is Record<string, unknown> => Boolean(item) && typeof item === 'object')
    .map((item) => ({
      title: String(item.title ?? ''),
      enabled: item.enabled !== false,
      protocol: resolveModelProtocol(item),
      api_url: String(item.api_url ?? ''),
      api_key: String(item.api_key ?? ''),
      models: Array.isArray(item.models)
        ? item.models
            .filter((model): model is Record<string, unknown> => Boolean(model) && typeof model === 'object')
            .map((model) => ({ name: String(model.name ?? ''), enabled: model.enabled !== false }))
        : [],
    }))
}

function ModelGroupCard({
  group,
  onChange,
  onRemove,
}: {
  group: ModelGroup
  onChange: (next: ModelGroup) => void
  onRemove: () => void
}) {
  const { t } = useTranslation('chat')
  const updateModel = (modelIndex: number, patch: Partial<ModelItem>) =>
    onChange({
      ...group,
      models: group.models.map((model, index) =>
        index === modelIndex ? { ...model, ...patch } : model,
      ),
    })

  return (
    <Panel className="flex flex-col gap-4 p-4">
      <div className="flex items-center gap-3">
        <Switch
          checked={!!group.enabled}
          onChange={(enabled) => onChange({ ...group, enabled })}
          label={<span className="sr-only">{t('settings.ai.enabled')}</span>}
        />
        <Input
          className="grow system-md-semibold"
          value={group.title}
          placeholder={t('settings.ai.groupTitlePlaceholder')}
          onChange={(event) => onChange({ ...group, title: event.target.value })}
        />
        <IconButton
          variant="destructive"
          icon="icon-[ri--delete-bin-line]"
          label={t('settings.ai.removeGroup')}
          onClick={onRemove}
        />
      </div>
      <div className="grid grid-cols-1 gap-4 md:grid-cols-3">
        <Field label={t('settings.ai.protocol')}>
          <Select
            value={resolveModelProtocol(group)}
            options={MODEL_PROTOCOLS.map((protocol) => ({
              value: protocol,
              label: t(`settings.ai.protocols.${protocol}`),
            }))}
            onChange={(protocol) => onChange({ ...group, protocol: protocol as ModelProtocol })}
          />
        </Field>
        <Field label={t('settings.ai.apiUrl')}>
          <Input
            value={group.api_url}
            placeholder="https://api.example.com/..."
            onChange={(event) => onChange({ ...group, api_url: event.target.value })}
          />
        </Field>
        <Field label={t('settings.ai.apiKey')}>
          <Input
            type="password"
            autoComplete="new-password"
            value={group.api_key}
            placeholder="sk-..."
            onChange={(event) => onChange({ ...group, api_key: event.target.value })}
          />
        </Field>
      </div>
      <div className="flex flex-col gap-2 rounded-lg bg-background-section p-3">
        <div className="flex items-center justify-between">
          <span className="text-text-tertiary system-xs-medium-uppercase">
            {t('settings.ai.models')}
          </span>
          <Button
            size="small"
            variant="ghost-accent"
            onClick={() =>
              onChange({ ...group, models: [...group.models, { name: '', enabled: true }] })
            }
          >
            <span className="icon-[ri--add-line] size-3.5" />
            {t('settings.ai.addModel')}
          </Button>
        </div>
        {group.models.length === 0 ? (
          <p className="py-1 text-text-tertiary system-xs-regular">{t('settings.ai.noModels')}</p>
        ) : (
          group.models.map((model, modelIndex) => (
            <div key={modelIndex} className="flex items-center gap-2">
              <Checkbox
                checked={!!model.enabled}
                onChange={(enabled) => updateModel(modelIndex, { enabled })}
              />
              <Input
                size="small"
                className="grow"
                value={model.name}
                placeholder={t('settings.ai.modelPlaceholder')}
                onChange={(event) => updateModel(modelIndex, { name: event.target.value })}
              />
              <IconButton
                size="md"
                variant="destructive"
                icon="icon-[ri--close-line]"
                label={t('settings.ai.removeModel')}
                onClick={() =>
                  onChange({
                    ...group,
                    models: group.models.filter((_, index) => index !== modelIndex),
                  })
                }
              />
            </div>
          ))
        )}
      </div>
    </Panel>
  )
}

export function ProjectAiModelsSection({ projectId }: PluginProjectSettingsSectionProps) {
  const { t } = useTranslation('chat')
  const queryClient = useQueryClient()
  const configQuery = useQuery({
    queryKey: pluginKeys.projectConfig(projectId, 'ai'),
    queryFn: () => pluginsApi.getProjectConfig(projectId, 'ai'),
  })

  const [groups, setGroups] = useState<ModelGroup[]>([])
  const [baseline, setBaseline] = useState<ModelGroup[]>([])

  useEffect(() => {
    if (!configQuery.data) return
    const next = normalizeGroups(configQuery.data.config?.model_groups)
    setGroups(next)
    setBaseline(next)
  }, [configQuery.data])

  const saveMutation = useMutation({
    mutationFn: (nextGroups: ModelGroup[]) =>
      pluginsApi.updateProjectConfig(projectId, 'ai', { model_groups: nextGroups }),
    onSuccess: (response) => {
      const next = normalizeGroups(response.config?.model_groups)
      setGroups(next)
      setBaseline(next)
      queryClient.invalidateQueries({ queryKey: pluginKeys.projectConfig(projectId, 'ai') })
      toast.success(t('settings.saved'))
    },
    onError: (error) => toast.error(errorMessage(error)),
  })

  if (configQuery.isPending) {
    return <Loading />
  }

  const dirty = JSON.stringify(groups) !== JSON.stringify(baseline)

  return (
    <div className="flex flex-col gap-4">
      <div className="flex items-center justify-between gap-4">
        <p className="text-text-tertiary system-sm-regular">{t('settings.ai.intro')}</p>
        <Button
          variant="secondary-accent"
          onClick={() =>
            setGroups((current) => [
              ...current,
              {
                title: 'New Provider',
                enabled: true,
                protocol: 'openai_compatible',
                api_url: '',
                api_key: '',
                models: [],
              },
            ])
          }
        >
          <span className="icon-[ri--add-line] size-4" />
          {t('settings.ai.addGroup')}
        </Button>
      </div>
      {groups.length === 0 ? (
        <Panel>
          <EmptyState
            icon="icon-[ri--robot-2-line]"
            title={t('settings.ai.empty')}
            description={t('settings.ai.emptyHint')}
          />
        </Panel>
      ) : (
        <div className="flex flex-col gap-3">
          {groups.map((group, groupIndex) => (
            <ModelGroupCard
              key={groupIndex}
              group={group}
              onChange={(next) =>
                setGroups((current) =>
                  current.map((item, index) => (index === groupIndex ? next : item)),
                )
              }
              onRemove={() =>
                setGroups((current) => current.filter((_, index) => index !== groupIndex))
              }
            />
          ))}
        </div>
      )}
      <SaveBar
        dirty={dirty}
        loading={saveMutation.isPending}
        label={t('settings.save')}
        onSave={() => saveMutation.mutate(groups)}
      />
    </div>
  )
}
