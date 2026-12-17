import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { useEffect, useMemo, useRef, useState } from 'react'
import { useTranslation } from 'react-i18next'
import { useSearchParams } from 'react-router'
import {
  Alert,
  Badge,
  Drawer,
  IconButton,
  MultiSelect,
  Spinner,
  Tooltip,
  confirm,
  copyToClipboard,
  toast,
  useCurrentProjectId,
  usePermission,
} from '@tasknexus/plugin-sdk'
import { agentIconClass } from '@/lib/provider-icons'
import { aiApi, aiKeys } from '@/service/ai'
import {
  chatApi,
  chatKeys,
  useChatProjects,
  useChatSessions,
  type ChatSession,
} from '@/service/chat'
import { resolveSelection, type ChatSelection } from '../chat-messages'
import { AgentSelectors } from '../components/agent-selectors'
import { ChatWelcome } from '../components/chat-welcome'
import { Composer } from '../components/composer'
import { MessageList } from '../components/message-list'
import {
  EMPTY_RUNTIME_OPTIONS,
  RuntimeOptionsControl,
  type ChatRuntimeOptionsState,
} from '../components/runtime-options-control'
import { SessionSidebar } from '../components/session-sidebar'
import { useChatConversation } from '../use-chat-conversation'

const emptySelection: ChatSelection = { projectId: null, agentId: null, model: null }

function NativeSessionChip({ id }: { id: string }) {
  const { t } = useTranslation('chat')
  const copy = async () => {
    try {
      await copyToClipboard(id)
      toast.success(t('copied'))
    } catch {
      toast.error(t('copyFailed'))
    }
  }
  return (
    <Tooltip content={t('nativeSessionTip', { id })}>
      <button
        type="button"
        onClick={() => void copy()}
        className="flex h-6 max-w-56 items-center gap-1 rounded-md border-[0.5px] border-divider-regular px-1.5 text-text-tertiary hover:bg-state-base-hover"
      >
        <span className="icon-[ri--links-line] size-3.5 shrink-0" />
        <span className="shrink-0 system-2xs-medium">{t('nativeSession')}</span>
        <span className="truncate system-xs-regular">{id}</span>
      </button>
    </Tooltip>
  )
}

export default function ChatPage() {
  const { t } = useTranslation('chat')
  const queryClient = useQueryClient()
  const currentProjectId = useCurrentProjectId()
  const [searchParams, setSearchParams] = useSearchParams()
  const sessionsQuery = useChatSessions()
  const projectsQuery = useChatProjects()
  const conversation = useChatConversation()
  const [selection, setSelection] = useState<ChatSelection>(emptySelection)
  const [runtimeOptions, setRuntimeOptions] = useState<ChatRuntimeOptionsState>(EMPTY_RUNTIME_OPTIONS)
  const [selectedKnowledgeIds, setSelectedKnowledgeIds] = useState<string[]>([])
  const [input, setInput] = useState('')
  const [drawerOpen, setDrawerOpen] = useState(false)
  const restoredRef = useRef(false)
  const pendingRestoreRef = useRef<number | null>(null)

  const sessions = useMemo(() => sessionsQuery.data ?? [], [sessionsQuery.data])
  const projects = useMemo(() => projectsQuery.data ?? [], [projectsQuery.data])
  const activeSession = sessions.find((session) => session.id === conversation.sessionId)
  const locked = conversation.sessionId !== null
  const fallbackProjectId =
    projects.find((project) => project.id === currentProjectId)?.id ?? projects[0]?.id ?? null
  const baseResolved = resolveSelection(projects, selection, fallbackProjectId, locked)
  const shouldFetchModels =
    baseResolved.projectId !== null &&
    Boolean(baseResolved.agent) &&
    baseResolved.agent!.available &&
    baseResolved.agent!.supports_model_override !== false &&
    (baseResolved.agent!.available_models ?? []).length === 0
  const dynamicModelsQuery = useQuery({
    queryKey: aiKeys.models(baseResolved.agent?.id ?? '', baseResolved.projectId),
    queryFn: () =>
      aiApi.listAgentModels({
        agent_id: baseResolved.agent!.id,
        project_id: baseResolved.projectId!,
      }),
    enabled: shouldFetchModels,
    staleTime: 5 * 60_000,
  })
  const resolved = resolveSelection(
    projects,
    selection,
    fallbackProjectId,
    locked,
    dynamicModelsQuery.data?.models ?? [],
  )
  const canRun = usePermission('agent.run', resolved.projectId)
  const legacy = activeSession?.legacy === true
  const readOnly = legacy || !canRun
  const busy = conversation.running || conversation.sending || conversation.loadingHistory
  const agent = resolved.agent
  const activeProject = projects.find((project) => project.id === resolved.projectId) ?? null
  const knowledgeProvider = activeProject?.context_providers?.knowledge
  const availableKnowledgeDatasets = knowledgeProvider?.resources ?? activeProject?.knowledge_datasets ?? []
  const knowledgeEnabled = Boolean(
    (knowledgeProvider?.available ?? activeProject?.knowledge_available) &&
      availableKnowledgeDatasets.length > 0,
  )
  const nativeSessionId = conversation.liveNativeSessionId || activeSession?.native_session_id || ''

  // Restore the session from ?session= once, so a page refresh re-attaches to its active run.
  useEffect(() => {
    if (restoredRef.current) return
    restoredRef.current = true
    const id = Number(searchParams.get('session'))
    if (!Number.isInteger(id) || id <= 0) return
    pendingRestoreRef.current = id
    void conversation.open(id).then((ok) => {
      if (!ok) {
        pendingRestoreRef.current = null
        const params = new URLSearchParams(window.location.search)
        params.delete('session')
        setSearchParams(params, { replace: true })
      }
    })
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [])

  useEffect(() => {
    const pending = pendingRestoreRef.current
    if (pending !== null) {
      if (conversation.sessionId !== pending) return
      pendingRestoreRef.current = null
    }
    const current = searchParams.get('session')
    const next = conversation.sessionId === null ? null : String(conversation.sessionId)
    if (current === next) return
    const params = new URLSearchParams(searchParams)
    if (next) params.set('session', next)
    else params.delete('session')
    setSearchParams(params, { replace: true })
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [conversation.sessionId])

  useEffect(() => {
    if (!activeSession) return
    setSelection({
      projectId: activeSession.project_id,
      agentId: activeSession.agent_id || null,
      model: activeSession.model || null,
    })
    const kbAttachment = activeSession.context_attachments?.knowledge
    const attachedIds = Array.isArray(kbAttachment?.dataset_ids)
      ? kbAttachment.dataset_ids.map(String)
      : (activeSession.knowledge_dataset_ids ?? [])
    setSelectedKnowledgeIds(attachedIds)
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [activeSession?.id])

  useEffect(() => {
    setRuntimeOptions(EMPTY_RUNTIME_OPTIONS)
    if (!activeSession) setSelectedKnowledgeIds([])
  }, [activeSession, agent?.id])

  const removeSession = useMutation({
    mutationFn: (session: ChatSession) => chatApi.removeSession(session.id),
    onSuccess: (_, session) => {
      void queryClient.invalidateQueries({ queryKey: chatKeys.sessions() })
      if (session.id === conversation.sessionId) startNew()
      toast.success(t('deleted'))
    },
  })

  const startNew = () => {
    conversation.reset()
    setSelection((current) => ({ projectId: current.projectId, agentId: null, model: null }))
  }

  const selectSession = (session: ChatSession) => {
    if (session.id === conversation.sessionId) return
    setSelection({
      projectId: session.project_id,
      agentId: session.agent_id || null,
      model: session.model || null,
    })
    void conversation.open(session.id)
  }

  const deleteSession = async (session: ChatSession) => {
    const confirmed = await confirm({
      title: t('deleteConfirmTitle'),
      description: t('deleteConfirmDescription', { title: session.title || t('untitled') }),
      confirmText: t('deleteConfirmText'),
      destructive: true,
    })
    if (confirmed) removeSession.mutate(session)
  }

  const submit = async (text = input) => {
    const content = text.trim()
    if (!content || busy || readOnly) return
    if (resolved.projectId === null || !agent) {
      toast.warning(t('selectionRequired'))
      return
    }
    if (!agent.available) {
      toast.warning(agent.unavailable_reason || t('agentUnavailable'))
      return
    }
    setSelection({
      projectId: resolved.projectId,
      agentId: agent.id,
      model: resolved.model || null,
    })
    setInput('')
    const ok = await conversation.send(content, {
      projectId: resolved.projectId,
      agentId: agent.id,
      model: resolved.model,
      executionMode: runtimeOptions.executionMode,
      reasoningEffort: runtimeOptions.reasoningEffort,
      options: runtimeOptions.options,
      ...(knowledgeEnabled
        ? {
            contextAttachments:
              selectedKnowledgeIds.length > 0
                ? { knowledge: { dataset_ids: selectedKnowledgeIds } }
                : {},
          }
        : {}),
    })
    if (!ok) setInput((current) => current || content)
  }

  const empty =
    conversation.items.length === 0 &&
    !conversation.loadingHistory &&
    !conversation.running &&
    !conversation.sending

  const sidebarProps = {
    sessions,
    loading: sessionsQuery.isPending,
    activeId: conversation.sessionId,
    onDelete: deleteSession,
  }

  const readOnlyPlaceholder = legacy ? t('legacyPlaceholder') : t('noRunPermission')

  const footerNote = (() => {
    if (projectsQuery.isSuccess && projects.length === 0) return t('noProjects')
    if (locked && activeSession && !agent && !legacy) return t('sessionAgentMissing')
    if (agent && !agent.available) return agent.unavailable_reason || t('agentUnavailable')
    if (agent && !agent.supports_native_session) return t('noNativeSession')
    return null
  })()

  return (
    <div className="flex h-full min-h-0">
      <SessionSidebar
        {...sidebarProps}
        className="hidden tablet:flex"
        onCreate={startNew}
        onSelect={selectSession}
      />
      <Drawer
        open={drawerOpen}
        onOpenChange={setDrawerOpen}
        side="left"
        width={280}
        title={t('history')}
        bodyClassName="px-0 pb-0"
      >
        <SessionSidebar
          {...sidebarProps}
          className="h-full w-full border-r-0 bg-transparent"
          onCreate={() => {
            startNew()
            setDrawerOpen(false)
          }}
          onSelect={(session) => {
            selectSession(session)
            setDrawerOpen(false)
          }}
        />
      </Drawer>
      <div className="flex min-w-0 grow flex-col bg-background-body">
        <header className="flex h-12 shrink-0 items-center gap-2 border-b-[0.5px] border-divider-subtle px-6">
          <IconButton
            icon="icon-[ri--menu-line]"
            label={t('history')}
            size="md"
            className="-ml-2 tablet:hidden"
            onClick={() => setDrawerOpen(true)}
          />
          <span className="min-w-0 truncate text-text-primary system-md-semibold">
            {activeSession?.title || t('untitled')}
          </span>
          {locked && agent && (
            <Badge tone="gray" icon={agentIconClass(agent.icon)}>
              {agent.name || agent.id}
            </Badge>
          )}
          {legacy && (
            <Badge tone="orange" icon="icon-[ri--lock-line]">
              {t('legacyBadge')}
            </Badge>
          )}
          <div className="ml-auto flex min-w-0 items-center gap-2">
            {conversation.connection === 'reconnecting' && (
              <span className="flex shrink-0 items-center gap-1 text-text-warning system-xs-medium">
                <Spinner size={12} />
                {t('reconnecting')}
              </span>
            )}
            {nativeSessionId && <NativeSessionChip id={nativeSessionId} />}
          </div>
        </header>
        {empty ? (
          <ChatWelcome onSuggestion={(text) => void submit(text)} />
        ) : (
          <MessageList
            items={conversation.items}
            loadingHistory={conversation.loadingHistory}
            banner={
              legacy ? (
                <Alert tone="warning" title={t('legacyTitle')}>
                  {t('legacyDescription')}
                </Alert>
              ) : undefined
            }
          />
        )}
        <Composer
          value={input}
          onChange={setInput}
          onSubmit={() => void submit()}
          onStop={() => void conversation.stop()}
          streaming={conversation.running}
          stopping={conversation.stopping}
          readOnly={readOnly}
          readOnlyPlaceholder={readOnlyPlaceholder}
          sendDisabled={
            !input.trim() ||
            busy ||
            resolved.projectId === null ||
            !agent ||
            !agent.available
          }
          footer={
            footerNote ? (
              <span className="inline-flex items-center gap-1 text-text-tertiary">
                <span className="icon-[ri--information-line] size-3" />
                {footerNote}
              </span>
            ) : undefined
          }
          toolbar={
            <>
              <AgentSelectors
                projects={projects}
                selection={resolved}
                disabled={busy}
                locked={locked}
                loadingModels={shouldFetchModels && dynamicModelsQuery.isPending}
                onProjectChange={(projectId) =>
                  setSelection({ projectId, agentId: null, model: null })
                }
                onAgentChange={(agentId) =>
                  setSelection({ projectId: resolved.projectId, agentId, model: null })
                }
                onModelChange={(model) =>
                  setSelection({
                    projectId: resolved.projectId,
                    agentId: resolved.agentId || null,
                    model: model || null,
                  })
                }
              />
              <RuntimeOptionsControl
                agent={agent ?? null}
                value={runtimeOptions}
                disabled={busy || readOnly}
                onChange={setRuntimeOptions}
              />
              {knowledgeEnabled && (
                <div className="min-w-[160px] max-w-[260px]">
                  <MultiSelect
                    value={selectedKnowledgeIds}
                    disabled={busy || readOnly}
                    placeholder={t('runtimeOptions.knowledgePlaceholder')}
                    options={availableKnowledgeDatasets.map((dataset) => ({
                      value: dataset.id,
                      label: dataset.is_shared
                        ? `${dataset.name}${t('runtimeOptions.knowledgeSharedSuffix')}`
                        : dataset.name,
                    }))}
                    onChange={(nextIds) => setSelectedKnowledgeIds(nextIds)}
                  />
                </div>
              )}
            </>
          }
        />
      </div>
    </div>
  )
}
