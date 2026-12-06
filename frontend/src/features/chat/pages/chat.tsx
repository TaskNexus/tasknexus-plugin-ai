import { useMutation, useQueryClient } from '@tanstack/react-query'
import { useMemo, useState } from 'react'
import { useTranslation } from 'react-i18next'
import { Badge, Drawer, IconButton, confirm, toast, useCurrentProjectId } from '@tasknexus/plugin-sdk'
import {
  chatApi,
  chatKeys,
  useChatProjects,
  useChatSessions,
  type ChatSession,
} from '@/service/chat'
import { resolveSelection, visibleMessages, type ChatSelection } from '../chat-messages'
import { ChatWelcome } from '../components/chat-welcome'
import { Composer } from '../components/composer'
import { MessageList } from '../components/message-list'
import { ModelSelectors } from '../components/model-selectors'
import { SessionSidebar } from '../components/session-sidebar'
import { useChatConversation } from '../use-chat-conversation'

const emptySelection: ChatSelection = { projectId: null, modelGroup: null, model: null }

export default function ChatPage() {
  const { t } = useTranslation('chat')
  const queryClient = useQueryClient()
  const currentProjectId = useCurrentProjectId()
  const sessionsQuery = useChatSessions()
  const projectsQuery = useChatProjects()
  const conversation = useChatConversation()
  const [selection, setSelection] = useState<ChatSelection>(emptySelection)
  const [input, setInput] = useState('')
  const [drawerOpen, setDrawerOpen] = useState(false)

  const sessions = useMemo(() => sessionsQuery.data ?? [], [sessionsQuery.data])
  const projects = useMemo(() => projectsQuery.data ?? [], [projectsQuery.data])
  const fallbackProjectId =
    projects.find((project) => project.id === currentProjectId)?.id ?? projects[0]?.id ?? null
  const resolved = resolveSelection(projects, selection, fallbackProjectId)
  const activeSession = sessions.find((session) => session.id === conversation.sessionId)
  const readOnly = activeSession?.source === 'pipeline'
  const busy = conversation.streaming || conversation.loadingHistory
  const shown = useMemo(() => visibleMessages(conversation.messages), [conversation.messages])

  const removeSession = useMutation({
    mutationFn: (session: ChatSession) => chatApi.removeSession(session.id),
    onSuccess: (_, session) => {
      queryClient.invalidateQueries({ queryKey: chatKeys.sessions() })
      if (session.id === conversation.sessionId) conversation.reset()
      toast.success(t('deleted'))
    },
  })

  const selectSession = (session: ChatSession) => {
    if (session.id === conversation.sessionId) return
    conversation.open(session.id)
    if (session.project_id) {
      setSelection({
        projectId: session.project_id,
        modelGroup: session.model_group,
        model: session.model,
      })
    }
  }

  const deleteSession = async (session: ChatSession) => {
    const confirmed = await confirm({
      title: t('deleteConfirmTitle'),
      description: t('deleteConfirmDescription', { title: session.title || t('untitled') }),
      confirmText: t('deleteConfirmText'),
    })
    if (confirmed) removeSession.mutate(session)
  }

  const submit = (text = input) => {
    const content = text.trim()
    if (!content || busy || readOnly) return
    if (resolved.projectId === null || !resolved.modelGroup) {
      toast.warning(t('selectionRequired'))
      return
    }
    setInput('')
    conversation.send(content, {
      projectId: resolved.projectId,
      modelGroup: resolved.modelGroup,
      model: resolved.model,
    })
  }

  const empty = shown.length === 0 && !conversation.loadingHistory && !conversation.streaming

  const sidebarProps = {
    sessions,
    loading: sessionsQuery.isPending,
    activeId: conversation.sessionId,
    onDelete: deleteSession,
  }

  return (
    <div className="flex h-full min-h-0">
      <SessionSidebar
        {...sidebarProps}
        className="hidden tablet:flex"
        onCreate={conversation.reset}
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
            conversation.reset()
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
          {readOnly && (
            <Badge tone="orange" icon="icon-[ri--lock-line]">
              {t('readOnly')}
            </Badge>
          )}
        </header>
        {empty ? (
          <ChatWelcome onSuggestion={submit} />
        ) : (
          <MessageList
            messages={shown}
            pending={conversation.streaming}
            loadingHistory={conversation.loadingHistory}
          />
        )}
        <Composer
          value={input}
          onChange={setInput}
          onSubmit={() => submit()}
          onStop={conversation.stop}
          streaming={conversation.streaming}
          readOnly={readOnly}
          sendDisabled={
            !input.trim() || busy || resolved.projectId === null || !resolved.modelGroup
          }
          toolbar={
            <ModelSelectors
              projects={projects}
              selection={resolved}
              disabled={busy}
              onProjectChange={(projectId) =>
                setSelection({ projectId, modelGroup: null, model: null })
              }
              onGroupChange={(modelGroup) =>
                setSelection({ projectId: resolved.projectId, modelGroup, model: null })
              }
              onModelChange={(model) =>
                setSelection({
                  projectId: resolved.projectId,
                  modelGroup: resolved.modelGroup,
                  model,
                })
              }
            />
          }
        />
      </div>
    </div>
  )
}
