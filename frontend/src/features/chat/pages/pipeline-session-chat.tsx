import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { useEffect, useMemo, useRef, useState } from 'react'
import { Link, useParams, useSearchParams } from 'react-router'
import {
  Alert,
  Avatar,
  Badge,
  Button,
  Input,
  Loading,
  Select,
  Spinner,
  errorMessage,
  toast,
  type BadgeTone,
} from '@tasknexus/plugin-sdk'
import { agentIconClass } from '@/lib/provider-icons'
import { aiApi, aiKeys } from '@/service/ai'
import {
  chatKeys,
  pipelineSessionApi,
  type PipelineSessionDetail,
} from '@/service/chat'
import {
  pipelineSessionRunEventsPath,
  streamRunEvents,
  type StreamConnectionState,
} from '@/service/run-stream'
import { Composer } from '../components/composer'
import { MessageList } from '../components/message-list'
import {
  applyRunEvent,
  failTurn,
  finishTurn,
  historyHasRun,
  itemsFromHistory,
  updateRunItem,
  type ChatItem,
} from '../run-reducer'

const STATE_META: Record<
  PipelineSessionDetail['state'],
  { label: string; tone: BadgeTone }
> = {
  RUNNING: { label: '运行中', tone: 'blue' },
  WAITING_HUMAN: { label: '等待人工确认', tone: 'orange' },
  APPROVED: { label: '已确认放行', tone: 'green' },
  REJECTED: { label: '已驳回', tone: 'red' },
  COMPLETED: { label: '已完成', tone: 'green' },
  FAILED: { label: '运行失败', tone: 'red' },
  CANCELLED: { label: '已取消', tone: 'gray' },
}

const REASONING_OPTIONS = [
  { value: '', label: '默认推理强度' },
  { value: 'low', label: '低' },
  { value: 'medium', label: '中' },
  { value: 'high', label: '高' },
  { value: 'max', label: '最高' },
]

function formatCountdown(seconds: number): string {
  const clamped = Math.max(0, Math.floor(seconds))
  const minutes = Math.floor(clamped / 60)
  const remainder = clamped % 60
  return `${String(minutes).padStart(2, '0')}:${String(remainder).padStart(2, '0')}`
}

export default function PipelineSessionChatPage() {
  const { sessionId = '' } = useParams()
  const [searchParams] = useSearchParams()
  const queryClient = useQueryClient()
  const backUrl = searchParams.get('back') || ''
  const initialPrompt = searchParams.get('prompt') || ''

  const [input, setInput] = useState(initialPrompt)
  const [decisionComment, setDecisionComment] = useState('')
  const [selectedModel, setSelectedModel] = useState('')
  const [selectedEffort, setSelectedEffort] = useState('')
  const [items, setItems] = useState<ChatItem[]>([])
  const [streamingRunId, setStreamingRunId] = useState<number | null>(null)
  const [connection, setConnection] = useState<StreamConnectionState | null>(null)
  const [nowMs, setNowMs] = useState(() => Date.now())
  const controllerRef = useRef<AbortController | null>(null)
  const modelInitializedRef = useRef(false)

  const detailQuery = useQuery({
    queryKey: chatKeys.pipelineSession(sessionId),
    queryFn: () => pipelineSessionApi.get(sessionId),
    enabled: Boolean(sessionId),
    refetchInterval: (query) => {
      const state = query.state.data?.state
      if (state === 'RUNNING' || state === 'WAITING_HUMAN') return 3000
      return false
    },
  })

  const detail = detailQuery.data
  const agent = detail?.agent ?? null

  useEffect(() => {
    if (!detail || modelInitializedRef.current) return
    modelInitializedRef.current = true
    setSelectedModel(detail.session.model || detail.agent?.default_model || '')
    setSelectedEffort(detail.reasoning_effort || '')
  }, [detail])

  useEffect(() => {
    if (detail?.state !== 'WAITING_HUMAN' || !detail.wait_deadline) return
    const timer = setInterval(() => setNowMs(Date.now()), 1000)
    return () => clearInterval(timer)
  }, [detail?.state, detail?.wait_deadline])

  const shouldFetchModels =
    Boolean(detail) &&
    Boolean(agent) &&
    agent!.available &&
    agent!.supports_model_override !== false &&
    (agent!.available_models ?? []).length === 0

  const dynamicModelsQuery = useQuery({
    queryKey: aiKeys.models(agent?.id ?? '', detail?.project_id ?? null),
    queryFn: () =>
      aiApi.listAgentModels({
        agent_id: agent!.id,
        project_id: detail!.project_id,
      }),
    enabled: shouldFetchModels,
    staleTime: 5 * 60_000,
  })

  const modelOptions = useMemo(() => {
    const models = [
      ...(agent?.available_models ?? []),
      ...(dynamicModelsQuery.data?.models ?? []),
    ]
    if (agent?.default_model && !models.includes(agent.default_model)) {
      models.unshift(agent.default_model)
    }
    if (selectedModel && !models.includes(selectedModel)) {
      models.unshift(selectedModel)
    }
    const unique = Array.from(new Set(models.filter(Boolean)))
    return [
      { value: '', label: agent?.default_model ? `默认（${agent.default_model}）` : '默认模型' },
      ...unique.map((name) => ({ value: name, label: name })),
    ]
  }, [agent, dynamicModelsQuery.data?.models, selectedModel])

  useEffect(() => {
    if (!detail) return
    const historyItems = itemsFromHistory(detail.messages)
    const activeRunId = detail.session.active_run_id
    if (activeRunId && !historyHasRun(detail.messages, activeRunId)) {
      setItems((current) => {
        const liveTurn = current.find(
          (item) => item.kind === 'assistant' && item.key === `run-${activeRunId}`,
        )
        return liveTurn ? [...historyItems, liveTurn] : historyItems
      })
    } else {
      setItems(historyItems)
    }
  }, [detail])

  useEffect(() => {
    const activeRunId = detail?.session.active_run_id
    if (!activeRunId || !detail) {
      controllerRef.current?.abort()
      controllerRef.current = null
      setStreamingRunId(null)
      setConnection(null)
      return
    }
    if (streamingRunId === activeRunId && controllerRef.current) return
    controllerRef.current?.abort()
    const controller = new AbortController()
    controllerRef.current = controller
    setStreamingRunId(activeRunId)
    setItems((current) => updateRunItem(current, activeRunId, (turn) => turn))
    void streamRunEvents(activeRunId, {
      after: 0,
      signal: controller.signal,
      eventsPath: pipelineSessionRunEventsPath,
      refreshAuth: () => pipelineSessionApi.get(sessionId),
      onEvent: (event) => {
        if (controllerRef.current !== controller) return
        setItems((current) =>
          updateRunItem(current, activeRunId, (turn) => applyRunEvent(turn, event)),
        )
      },
      onConnectionChange: (state) => {
        if (controllerRef.current === controller) setConnection(state)
      },
    })
      .then((run) => {
        if (controllerRef.current !== controller || !run) return
        setItems((current) =>
          updateRunItem(current, activeRunId, (turn) => finishTurn(turn, run)),
        )
      })
      .catch((error: unknown) => {
        if (controllerRef.current !== controller) return
        setItems((current) =>
          updateRunItem(current, activeRunId, (turn) => failTurn(turn, errorMessage(error))),
        )
      })
      .finally(() => {
        if (controllerRef.current !== controller) return
        controllerRef.current = null
        setStreamingRunId(null)
        setConnection(null)
        void queryClient.invalidateQueries({ queryKey: chatKeys.pipelineSession(sessionId) })
      })
  }, [detail?.session.active_run_id, sessionId, queryClient, streamingRunId, detail])

  useEffect(() => () => controllerRef.current?.abort(), [])

  const sendMutation = useMutation({
    mutationFn: (prompt: string) =>
      pipelineSessionApi.sendMessage(sessionId, {
        prompt,
        ...(selectedModel ? { model: selectedModel } : {}),
        ...(selectedEffort ? { reasoning_effort: selectedEffort } : {}),
      }),
    onSuccess: (nextDetail) => {
      setInput('')
      queryClient.setQueryData(chatKeys.pipelineSession(sessionId), nextDetail)
    },
    onError: (error) => {
      toast.error(errorMessage(error, '发送评论失败'))
    },
  })

  const decideMutation = useMutation({
    mutationFn: (action: 'approve' | 'reject') =>
      pipelineSessionApi.decide(sessionId, {
        action,
        comment: decisionComment.trim(),
      }),
    onSuccess: (nextDetail, action) => {
      queryClient.setQueryData(chatKeys.pipelineSession(sessionId), nextDetail)
      toast.success(action === 'approve' ? '已确认放行，节点将继续执行' : '已驳回当前方案')
    },
    onError: (error) => {
      toast.error(errorMessage(error, '提交决策失败'))
    },
  })

  const cancelMutation = useMutation({
    mutationFn: (runId: number) => pipelineSessionApi.cancelRun(runId),
    onSuccess: (nextDetail) => {
      queryClient.setQueryData(chatKeys.pipelineSession(sessionId), nextDetail)
      toast.info('已停止当前轮次')
    },
    onError: (error) => {
      toast.error(errorMessage(error, '停止运行失败'))
    },
  })

  if (detailQuery.isPending) {
    return <Loading className="h-full" label="正在加载节点多轮对话..." />
  }

  if (detailQuery.isError || !detail) {
    return (
      <div className="mx-auto max-w-2xl p-6">
        <Alert tone="error" title="加载失败">
          {errorMessage(detailQuery.error, '未找到对应的 AI 节点会话')}
        </Alert>
      </div>
    )
  }

  const stateMeta = STATE_META[detail.state]
  const resolvedBack = backUrl || (detail.task.id ? `/tasks/${detail.task.id}` : '/tasks')
  const remainingSeconds =
    detail.state === 'WAITING_HUMAN' && detail.wait_deadline
      ? Math.max(0, Math.floor((Date.parse(detail.wait_deadline) - nowMs) / 1000))
      : detail.remaining_seconds
  const isStreaming = Boolean(detail.session.active_run_id || streamingRunId !== null)
  const canSend = detail.can_interact && !sendMutation.isPending && !isStreaming

  const handleSubmit = () => {
    const trimmed = input.trim()
    if (!trimmed || !canSend) return
    sendMutation.mutate(trimmed)
  }

  const handleStop = () => {
    const runId = detail.session.active_run_id ?? streamingRunId
    if (!runId || cancelMutation.isPending) return
    cancelMutation.mutate(runId)
  }

  const readOnlyHint =
    detail.state === 'RUNNING'
      ? 'AI 正在执行当前轮次，完成后可继续追问或确认放行'
      : detail.state === 'WAITING_HUMAN'
        ? '你没有当前项目的 agent.run 权限，仅可查看对话记录'
        : '当前节点已结束，对话记录处于只读状态'

  return (
    <div className="flex h-full min-h-0 flex-col bg-background-body">
      <header className="flex shrink-0 flex-wrap items-center gap-2 border-b-[0.5px] border-divider-subtle px-6 py-3">
        <Link
          to={resolvedBack}
          className="inline-flex h-8 items-center gap-1 rounded-lg px-2 text-text-secondary system-sm-medium hover:bg-state-base-hover"
        >
          <span className="icon-[ri--arrow-left-line] size-4" />
          <span>返回</span>
        </Link>
        <div className="flex min-w-0 flex-col">
          <div className="flex flex-wrap items-center gap-2">
            <span className="truncate text-text-primary system-md-semibold">
              {detail.node.name} · 多轮对话确认
            </span>
            <Badge tone={stateMeta.tone}>{stateMeta.label}</Badge>
            {detail.state === 'WAITING_HUMAN' && remainingSeconds !== null && (
              <Badge tone="orange" icon="icon-[ri--time-line]">
                <span className="tabular-nums">
                  剩余 {formatCountdown(remainingSeconds)}
                </span>
              </Badge>
            )}
            <Badge tone="gray">
              <span className="tabular-nums">第 {detail.turn_count} 轮</span>
            </Badge>
          </div>
          <div className="flex flex-wrap items-center gap-2 text-text-tertiary system-xs-regular">
            <span>{detail.project_name}</span>
            {detail.task.id > 0 && (
              <>
                <span>·</span>
                <Link to={`/tasks/${detail.task.id}`} className="text-text-accent hover:underline">
                  任务 #{detail.task.id} {detail.task.name}
                </Link>
              </>
            )}
          </div>
        </div>
        <div className="ml-auto flex flex-wrap items-center gap-1.5">
          {agent && (
            <Badge tone="gray" icon={agentIconClass(agent.icon)}>
              {agent.name}
            </Badge>
          )}
          {detail.capabilities.map((capability) => (
            <Badge key={capability} tone="blue">
              {capability}
            </Badge>
          ))}
          {connection === 'reconnecting' && (
            <span className="inline-flex items-center gap-1 text-text-warning system-xs-medium">
              <Spinner size={12} />
              重连中
            </span>
          )}
        </div>
      </header>

      {detail.state === 'WAITING_HUMAN' && (
        <div className="shrink-0 border-b-[0.5px] border-amber-500/30 bg-amber-500/5 px-6 py-3">
          <div className="mx-auto flex w-full max-w-3xl flex-col gap-2.5">
            <div className="flex flex-wrap items-center justify-between gap-2">
              <div className="flex items-center gap-1.5 text-amber-700 system-sm-semibold dark:text-amber-400">
                <span className="icon-[ri--discuss-line] size-4" />
                <span>等待人工审阅与决策</span>
              </div>
              <span className="text-text-tertiary system-xs-regular tabular-nums">
                {detail.timeout_action === 'reject'
                  ? '超时后自动驳回'
                  : '超时后按当前方案自动通过'}
                {remainingSeconds !== null ? `（剩余 ${formatCountdown(remainingSeconds)}）` : ''}
              </span>
            </div>
            {detail.decision_summary && (
              <p className="whitespace-pre-wrap text-text-secondary body-sm-regular">
                {detail.decision_summary}
              </p>
            )}
            {detail.can_interact && (
              <div className="flex flex-wrap items-center gap-2">
                <Input
                  size="small"
                  className="min-w-56 grow"
                  value={decisionComment}
                  disabled={decideMutation.isPending}
                  placeholder="可选：填写决策备注（将写入节点输出 decision_comment）"
                  onChange={(event) => setDecisionComment(event.target.value)}
                />
                <Button
                  size="small"
                  variant="primary"
                  loading={decideMutation.isPending && decideMutation.variables === 'approve'}
                  disabled={decideMutation.isPending}
                  onClick={() => decideMutation.mutate('approve')}
                >
                  <span className="icon-[ri--check-line] size-3.5" />
                  确认放行
                </Button>
                <Button
                  size="small"
                  tone="destructive"
                  loading={decideMutation.isPending && decideMutation.variables === 'reject'}
                  disabled={decideMutation.isPending}
                  onClick={() => decideMutation.mutate('reject')}
                >
                  <span className="icon-[ri--close-line] size-3.5" />
                  驳回终止
                </Button>
              </div>
            )}
          </div>
        </div>
      )}

      {(detail.state === 'APPROVED' || detail.state === 'REJECTED') && (
        <div className="shrink-0 border-b-[0.5px] border-divider-subtle px-6 py-2.5">
          <div className="mx-auto w-full max-w-3xl">
            <Alert
              tone={detail.state === 'APPROVED' ? 'success' : 'error'}
              title={
                detail.decision_source === 'timeout' ? (
                  detail.state === 'APPROVED'
                    ? '等待超时，已按当前方案自动通过'
                    : '等待超时，已按策略自动驳回'
                ) : (
                  <span className="inline-flex flex-wrap items-center gap-1.5">
                    <span>已由</span>
                    {detail.decided_by && (
                      <Avatar
                        name={detail.decided_by.display_name || detail.decided_by.username}
                        src={detail.decided_by.avatar_url}
                        size={16}
                        className="rounded-full"
                      />
                    )}
                    <span>{detail.decided_by?.display_name || '成员'}</span>
                    <span>{detail.state === 'APPROVED' ? '确认放行' : '驳回'}</span>
                  </span>
                )
              }
            >
              {detail.decision_comment || '节点已结束，本页面为只读归档记录。'}
            </Alert>
          </div>
        </div>
      )}

      <MessageList items={items} loadingHistory={false} />

      <Composer
        value={input}
        onChange={setInput}
        onSubmit={handleSubmit}
        onStop={handleStop}
        streaming={isStreaming}
        stopping={cancelMutation.isPending}
        readOnly={!canSend}
        readOnlyPlaceholder={readOnlyHint}
        sendDisabled={!canSend || !input.trim()}
        toolbar={
          <>
            {agent?.supports_model_override !== false && (
              <Select
                size="small"
                className="max-w-52"
                value={selectedModel}
                disabled={!canSend}
                options={modelOptions}
                onChange={setSelectedModel}
              />
            )}
            <Select
              size="small"
              className="max-w-36"
              value={selectedEffort}
              disabled={!canSend}
              options={REASONING_OPTIONS}
              onChange={setSelectedEffort}
            />
          </>
        }
        footer={
          detail.can_interact
            ? '发送评论后将沿用原会话上下文与已挂载 MCP 工具，支持按轮切换模型，不能切换 Agent'
            : readOnlyHint
        }
      />
    </div>
  )
}
