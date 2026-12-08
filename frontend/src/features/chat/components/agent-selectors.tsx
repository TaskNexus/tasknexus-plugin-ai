import { useTranslation } from 'react-i18next'
import { Select } from '@tasknexus/plugin-sdk'
import { agentIconClass } from '@/lib/provider-icons'
import type { ChatProject } from '@/service/chat'
import type { ResolvedSelection } from '../chat-messages'

type AgentSelectorsProps = {
  projects: ChatProject[]
  selection: ResolvedSelection
  disabled: boolean
  locked: boolean
  loadingModels?: boolean
  onProjectChange: (projectId: number) => void
  onAgentChange: (agentId: string) => void
  onModelChange: (model: string) => void
}

export function AgentSelectors({
  projects,
  selection,
  disabled,
  locked,
  loadingModels = false,
  onProjectChange,
  onAgentChange,
  onModelChange,
}: AgentSelectorsProps) {
  const { t } = useTranslation('chat')
  const agent = selection.agent
  const defaultModelLabel = agent?.default_model
    ? t('defaultModelNamed', { model: agent.default_model })
    : t('defaultModel')
  return (
    <>
      <Select
        size="small"
        className="max-w-44"
        popupClassName="max-w-72"
        value={selection.projectId}
        onChange={onProjectChange}
        disabled={disabled || locked}
        placeholder={t('selectProject')}
        renderValue={(option) => (
          <span className="flex items-center gap-1">
            <span className="icon-[ri--folder-3-line] size-3.5 shrink-0 text-text-tertiary" />
            <span className="truncate">{option?.label ?? t('selectProject')}</span>
          </span>
        )}
        options={projects.map((project) => ({ value: project.id, label: project.name }))}
      />
      <Select
        size="small"
        className="max-w-48"
        popupClassName="max-w-80"
        value={selection.agentId || null}
        onChange={onAgentChange}
        disabled={disabled || locked || selection.projectId === null}
        placeholder={selection.agents.length ? t('selectAgent') : t('noAgents')}
        renderValue={(option) => (
          <span className="flex items-center gap-1">
            <span
              className={`${agentIconClass(agent?.icon)} size-3.5 shrink-0 text-text-tertiary`}
            />
            <span className="truncate">{option?.label ?? t('selectAgent')}</span>
          </span>
        )}
        options={selection.agents.map((item) => ({
          value: item.id,
          label: item.name || item.id,
          icon: agentIconClass(item.icon),
          description: item.available
            ? item.provider_display_name || item.provider
            : item.unavailable_reason || t('agentUnavailable'),
          disabled: !item.available,
        }))}
      />
      {(selection.models.length > 0 || loadingModels) && (
        <Select
          size="small"
          className="max-w-52"
          value={selection.model}
          onChange={onModelChange}
          disabled={disabled || (loadingModels && selection.models.length === 0)}
          placeholder={loadingModels && selection.models.length === 0 ? t('loadingModels') : t('selectModel')}
          renderValue={(option) => (
            <span className="flex items-center gap-1">
              <span className="icon-[ri--cpu-line] size-3.5 shrink-0 text-text-tertiary" />
              <span className="truncate">
                {loadingModels && selection.models.length === 0
                  ? t('loadingModels')
                  : (option?.label ?? defaultModelLabel)}
              </span>
            </span>
          )}
          options={[
            { value: '', label: defaultModelLabel },
            ...selection.models.map((model) => ({ value: model, label: model })),
          ]}
        />
      )}
    </>
  )
}
