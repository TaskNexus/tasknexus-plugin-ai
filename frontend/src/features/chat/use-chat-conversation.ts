import { useQueryClient } from '@tanstack/react-query'
import { useEffect, useMemo, useRef, useState } from 'react'
import { useTranslation } from 'react-i18next'
import { errorMessage, toast } from '@tasknexus/plugin-sdk'
import { apiErrorInfo, chatApi, chatKeys, type ChatSession } from '@/service/chat'
import {
  RunStreamError,
  streamRunEvents,
  type StreamConnectionState,
} from '@/service/run-stream'
import {
  applyRunEvent,
  failTurn,
  finishTurn,
  historyHasRun,
  itemsFromHistory,
  updateRunItem,
  type ChatItem,
} from './run-reducer'

export type SendTarget = {
  projectId: number
  agentId: string
  model: string
  executionMode?: string
  reasoningEffort?: string
  options?: Record<string, unknown>
  contextAttachments?: Record<string, Record<string, unknown>>
}

export function useChatConversation() {
  const { t } = useTranslation('chat')
  const queryClient = useQueryClient()
  const [sessionId, setSessionId] = useState<number | null>(null)
  const [items, setItems] = useState<ChatItem[]>([])
  const [activeRunId, setActiveRunId] = useState<number | null>(null)
  const [loadingHistory, setLoadingHistory] = useState(false)
  const [sending, setSending] = useState(false)
  const [stopping, setStopping] = useState(false)
  const [connection, setConnection] = useState<StreamConnectionState | null>(null)
  const controllerRef = useRef<AbortController | null>(null)
  // Bumped whenever the visible session changes, so late async results are dropped.
  const requestRef = useRef(0)

  useEffect(() => () => controllerRef.current?.abort(), [])

  const streamErrorMessage = (error: unknown) => {
    if (error instanceof RunStreamError) {
      if (error.code === 'stream_lost') return t('streamLost')
      return t('requestFailed', { message: error.message })
    }
    return t('requestFailed', { message: errorMessage(error) })
  }

  const refreshSessionData = (id: number | null) => {
    void queryClient.invalidateQueries({ queryKey: chatKeys.sessions() })
    if (id !== null) void queryClient.invalidateQueries({ queryKey: chatKeys.messages(id) })
  }

  const detach = () => {
    controllerRef.current?.abort()
    controllerRef.current = null
    setActiveRunId(null)
    setStopping(false)
    setConnection(null)
  }

  /** Subscribes to a run's SSE events and folds them into its assistant turn. */
  const attach = (runId: number, ownerSessionId: number, after = 0) => {
    controllerRef.current?.abort()
    const controller = new AbortController()
    controllerRef.current = controller
    const isCurrent = () => controllerRef.current === controller
    setActiveRunId(runId)
    setStopping(false)
    setConnection(null)
    setItems((current) => updateRunItem(current, runId, (turn) => turn))
    streamRunEvents(runId, {
      after,
      signal: controller.signal,
      onEvent: (event) => {
        if (!isCurrent()) return
        setItems((current) => updateRunItem(current, runId, (turn) => applyRunEvent(turn, event)))
      },
      onConnectionChange: (state) => {
        if (isCurrent()) setConnection(state)
      },
    })
      .then((run) => {
        if (!isCurrent() || !run) return
        setItems((current) => updateRunItem(current, runId, (turn) => finishTurn(turn, run)))
      })
      .catch((error: unknown) => {
        if (!isCurrent()) return
        const message = streamErrorMessage(error)
        setItems((current) => updateRunItem(current, runId, (turn) => failTurn(turn, message)))
      })
      .finally(() => {
        if (!isCurrent()) return
        controllerRef.current = null
        setActiveRunId(null)
        setStopping(false)
        setConnection(null)
        refreshSessionData(ownerSessionId)
      })
  }

  const resumeActive = async (id: number) => {
    const request = requestRef.current
    try {
      const sessions = await queryClient.fetchQuery({
        queryKey: chatKeys.sessions(),
        queryFn: () => chatApi.sessions(),
        staleTime: 0,
      })
      if (request !== requestRef.current) return
      const runId = sessions.find((session) => session.id === id)?.active_run_id
      if (runId && controllerRef.current === null) attach(runId, id)
    } catch {
      // the toast for the original error is enough
    }
  }

  /** Opens a session; resumes its active run when the stored history does not contain it yet. */
  const open = async (id: number): Promise<boolean> => {
    if (id === sessionId) return true
    detach()
    const request = ++requestRef.current
    setSessionId(id)
    setItems([])
    setLoadingHistory(true)
    try {
      const [history, sessions] = await Promise.all([
        queryClient.fetchQuery({
          queryKey: chatKeys.messages(id),
          queryFn: () => chatApi.messages(id),
          staleTime: 0,
        }),
        queryClient.fetchQuery({
          queryKey: chatKeys.sessions(),
          queryFn: () => chatApi.sessions(),
          staleTime: 0,
        }),
      ])
      if (request !== requestRef.current) return true
      setItems(itemsFromHistory(history))
      const runId = sessions.find((session) => session.id === id)?.active_run_id
      if (runId && !historyHasRun(history, runId)) attach(runId, id)
      return true
    } catch (error) {
      if (request !== requestRef.current) return true
      toast.error(errorMessage(error))
      setSessionId(null)
      return false
    } finally {
      if (request === requestRef.current) setLoadingHistory(false)
    }
  }

  const reset = () => {
    detach()
    requestRef.current += 1
    setSessionId(null)
    setItems([])
    setLoadingHistory(false)
  }

  /** Creates a run (POST /api/chat/runs/) and tails its events. Resolves false when it failed. */
  const send = async (prompt: string, target: SendTarget): Promise<boolean> => {
    if (activeRunId !== null || sending) return false
    const request = requestRef.current
    const currentSessionId = sessionId
    const pendingKey = `pending-${Date.now()}`
    setItems((current) => [...current, { kind: 'user', key: pendingKey, content: prompt }])
    setSending(true)
    try {
      const { run, session } = await chatApi.createRun({
        project_id: target.projectId,
        agent_id: target.agentId,
        prompt,
        ...(currentSessionId !== null ? { session_id: currentSessionId } : {}),
        ...(target.model ? { model: target.model } : {}),
        ...(target.executionMode ? { execution_mode: target.executionMode } : {}),
        ...(target.reasoningEffort ? { reasoning_effort: target.reasoningEffort } : {}),
        ...(target.options && Object.keys(target.options).length > 0 ? { options: target.options } : {}),
        ...(target.contextAttachments !== undefined
          ? { context_attachments: target.contextAttachments }
          : {}),
      })
      queryClient.setQueryData<ChatSession[]>(chatKeys.sessions(), (old) => [
        session,
        ...(old ?? []).filter((item) => item.id !== session.id),
      ])
      if (request !== requestRef.current) return true
      setSessionId(session.id)
      attach(run.id, session.id)
      return true
    } catch (error) {
      if (request !== requestRef.current) return false
      setItems((current) => current.filter((item) => item.key !== pendingKey))
      const { status } = apiErrorInfo(error)
      if (status === 409) {
        toast.warning(t('sessionBusy'))
        if (currentSessionId !== null) void resumeActive(currentSessionId)
      } else if (status === 429) {
        toast.warning(t('concurrencyLimit'))
      } else if (status !== 403) {
        toast.error(t('requestFailed', { message: errorMessage(error) }))
      }
      return false
    } finally {
      setSending(false)
    }
  }

  const stop = async () => {
    if (activeRunId === null || stopping) return
    setStopping(true)
    try {
      await chatApi.cancelRun(activeRunId)
    } catch (error) {
      setStopping(false)
      toast.error(errorMessage(error))
    }
  }

  const liveNativeSessionId = useMemo(() => {
    for (let index = items.length - 1; index >= 0; index -= 1) {
      const item = items[index]
      if (item.kind === 'assistant' && item.turn.nativeSessionId) return item.turn.nativeSessionId
    }
    return ''
  }, [items])

  return {
    sessionId,
    items,
    activeRunId,
    running: activeRunId !== null,
    sending,
    stopping,
    connection,
    loadingHistory,
    liveNativeSessionId,
    open,
    reset,
    send,
    stop,
  }
}
