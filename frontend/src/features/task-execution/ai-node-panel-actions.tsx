import { useMutation, useQueryClient } from '@tanstack/react-query'
import { useEffect, useState } from 'react'
import { Link } from 'react-router'
import {
  Badge,
  Button,
  errorMessage,
  taskExecutionKeys,
  toast,
  type PluginTaskExecutionExtension,
} from '@tasknexus/plugin-sdk'
import { pipelineSessionApi } from '@/service/chat'

function formatRemaining(deadlineIso: string, nowMs: number): string {
  const seconds = Math.max(0, Math.floor((Date.parse(deadlineIso) - nowMs) / 1000))
  const minutes = Math.floor(seconds / 60)
  const remainder = seconds % 60
  return `${String(minutes).padStart(2, '0')}:${String(remainder).padStart(2, '0')}`
}

function AiNodePanelActionsCard({
  taskId,
  sessionId,
  waitingInteraction,
  waitDeadline,
  interactionState,
}: {
  taskId: number
  sessionId: number
  waitingInteraction: boolean
  waitDeadline: string | null
  interactionState: string
}) {
  const queryClient = useQueryClient()
  const [nowMs, setNowMs] = useState(() => Date.now())

  useEffect(() => {
    if (!waitingInteraction || !waitDeadline) return
    const timer = setInterval(() => setNowMs(Date.now()), 1000)
    return () => clearInterval(timer)
  }, [waitingInteraction, waitDeadline])

  const decideMutation = useMutation({
    mutationFn: (action: 'approve' | 'reject') =>
      pipelineSessionApi.decide(sessionId, { action }),
    onSuccess: (_data, action) => {
      toast.success(action === 'approve' ? '已确认放行' : '已驳回当前方案')
      void queryClient.invalidateQueries({ queryKey: taskExecutionKeys.allNodeStates(String(taskId)) })
    },
    onError: (error) => {
      toast.error(errorMessage(error, '提交决策失败'))
    },
  })

  const chatPath = `/ai/sessions/${sessionId}?back=${encodeURIComponent(`/tasks/${taskId}`)}`

  return (
    <div
      className={
        waitingInteraction
          ? 'flex flex-col gap-2 rounded-xl border border-amber-500/40 bg-amber-500/5 p-3'
          : 'flex flex-col gap-2 rounded-xl border-[0.5px] border-divider-regular bg-background-section p-3'
      }
    >
      <div className="flex flex-wrap items-center justify-between gap-2">
        <span className="inline-flex items-center gap-1.5 text-text-primary system-xs-semibold">
          <span className="icon-[ri--sparkling-2-line] size-4 text-text-accent" />
          <span>AI 节点会话</span>
        </span>
        <div className="flex items-center gap-1.5">
          {waitingInteraction ? (
            <Badge tone="orange">等待人工确认</Badge>
          ) : interactionState ? (
            <Badge tone="gray">{interactionState}</Badge>
          ) : null}
          {waitingInteraction && waitDeadline && (
            <Badge tone="orange" icon="icon-[ri--time-line]">
              <span className="tabular-nums">{formatRemaining(waitDeadline, nowMs)}</span>
            </Badge>
          )}
        </div>
      </div>
      <div className="flex flex-wrap items-center gap-2">
        <Link
          to={chatPath}
          className="inline-flex h-7 items-center gap-1 rounded-lg bg-components-button-secondary-bg px-2.5 text-text-primary system-xs-medium hover:bg-state-base-hover"
        >
          <span className="icon-[ri--discuss-line] size-3.5" />
          <span>{waitingInteraction ? '打开多轮对话确认' : '查看多轮对话'}</span>
        </Link>
        {waitingInteraction && (
          <>
            <Button
              size="small"
              variant="primary"
              loading={decideMutation.isPending && decideMutation.variables === 'approve'}
              disabled={decideMutation.isPending}
              onClick={() => decideMutation.mutate('approve')}
            >
              确认放行
            </Button>
            <Button
              size="small"
              tone="destructive"
              loading={decideMutation.isPending && decideMutation.variables === 'reject'}
              disabled={decideMutation.isPending}
              onClick={() => decideMutation.mutate('reject')}
            >
              驳回
            </Button>
          </>
        )}
      </div>
    </div>
  )
}

export const aiTaskExecutionExtension: PluginTaskExecutionExtension = {
  renderNodePanelActions: ({ task, nodeOutputs, componentCode, nodeState }) => {
    const isAiNode = componentCode === 'ai_agent_run'
    const rawSessionId = nodeState?.ai_session_id ?? nodeOutputs?.session_id
    const sessionId = Number(rawSessionId)
    if (!isAiNode && (!Number.isInteger(sessionId) || sessionId <= 0)) {
      return null
    }
    if (!Number.isInteger(sessionId) || sessionId <= 0) {
      return null
    }
    const waitingInteraction =
      nodeState?.waiting_interaction === true ||
      nodeOutputs?.interaction_state === 'waiting_human'
    const waitDeadline =
      typeof nodeState?.wait_deadline === 'string' && nodeState.wait_deadline
        ? nodeState.wait_deadline
        : null
    const interactionState =
      typeof nodeOutputs?.interaction_state === 'string' ? nodeOutputs.interaction_state : ''
    return (
      <AiNodePanelActionsCard
        taskId={task.id}
        sessionId={sessionId}
        waitingInteraction={waitingInteraction}
        waitDeadline={waitDeadline}
        interactionState={interactionState}
      />
    )
  },
}
