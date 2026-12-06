import { useTranslation } from 'react-i18next'
import { Select } from '@tasknexus/plugin-sdk'
import type { ChatProject } from '@/service/chat'
import type { ResolvedSelection } from '../chat-messages'

type ModelSelectorsProps = {
  projects: ChatProject[]
  selection: ResolvedSelection
  disabled: boolean
  onProjectChange: (projectId: number) => void
  onGroupChange: (group: string) => void
  onModelChange: (model: string) => void
}

export function ModelSelectors({
  projects,
  selection,
  disabled,
  onProjectChange,
  onGroupChange,
  onModelChange,
}: ModelSelectorsProps) {
  const { t } = useTranslation('chat')
  return (
    <>
      <Select
        size="small"
        className="max-w-44"
        popupClassName="max-w-72"
        value={selection.projectId}
        onChange={onProjectChange}
        disabled={disabled}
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
        className="max-w-44"
        value={selection.modelGroup || null}
        onChange={onGroupChange}
        disabled={disabled || selection.projectId === null}
        placeholder={t('selectModelGroup')}
        renderValue={(option) => (
          <span className="flex items-center gap-1">
            <span className="icon-[ri--stack-line] size-3.5 shrink-0 text-text-tertiary" />
            <span className="truncate">{option?.label ?? t('selectModelGroup')}</span>
          </span>
        )}
        options={selection.groups.map((group) => ({ value: group.title, label: group.title }))}
      />
      {selection.models.length > 0 && (
        <Select
          size="small"
          className="max-w-52"
          value={selection.model || null}
          onChange={onModelChange}
          disabled={disabled}
          placeholder={t('selectModel')}
          renderValue={(option) => (
            <span className="flex items-center gap-1">
              <span className="icon-[ri--cpu-line] size-3.5 shrink-0 text-text-tertiary" />
              <span className="truncate">{option?.label ?? t('selectModel')}</span>
            </span>
          )}
          options={selection.models.map((model) => ({ value: model, label: model }))}
        />
      )}
    </>
  )
}
