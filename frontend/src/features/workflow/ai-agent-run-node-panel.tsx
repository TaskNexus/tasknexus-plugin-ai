import { useQuery } from '@tanstack/react-query'
import { useMemo, useState } from 'react'
import {
  Badge,
  Button,
  Field,
  Input,
  Select,
  Switch,
  Textarea,
  type PluginNodeConfigPanelProps,
} from '@tasknexus/plugin-sdk'
import { aiApi, aiKeys } from '@/service/ai'
import type { AgentInfo } from '@/service/chat'

const TEMPLATE_PATTERN = /^\$\{.+\}$/

const INTERACTIVE_MODE_OPTIONS = [
  { value: 'auto', label: '全自动（auto）' },
  { value: 'on_decision', label: '按需人工确认（on_decision）' },
  { value: 'always', label: '总是人工确认（always）' },
]

const TIMEOUT_ACTION_OPTIONS = [
  { value: 'approve_current', label: '超时按当前方案自动通过（approve_current）' },
  { value: 'reject', label: '超时驳回（reject）' },
]

const EXECUTION_MODE_OPTIONS = [
  { value: '', label: '默认（跟随 Agent 配置）' },
  { value: 'read_only', label: '只读（read_only）' },
  { value: 'workspace_edit', label: '工作区可编辑（workspace_edit）' },
  { value: 'auto', label: '自动授权（auto）' },
]

const REASONING_EFFORT_OPTIONS = [
  { value: '', label: '默认' },
  { value: 'low', label: '低（low）' },
  { value: 'medium', label: '中（medium）' },
  { value: 'high', label: '高（high）' },
  { value: 'max', label: '最高（max）' },
]

function asString(value: unknown): string {
  if (value === null || value === undefined) return ''
  return String(value)
}

function asBool(value: unknown, fallback = false): boolean {
  if (value === null || value === undefined || value === '') return fallback
  if (typeof value === 'boolean') return value
  return ['1', 'true', 'yes', 'on'].includes(String(value).trim().toLowerCase())
}

function isTemplateValue(value: string): boolean {
  return TEMPLATE_PATTERN.test(value.trim())
}

export function AiAgentRunNodePanel({
  projectId,
  inputs,
  readOnly,
  onInputChange,
}: PluginNodeConfigPanelProps) {
  const numericProjectId =
    projectId !== undefined && projectId !== null && String(projectId).trim() !== ''
      ? Number(projectId)
      : null
  const agentIdValue = asString(inputs.agent_id)
  const modelValue = asString(inputs.model)
  const interactiveModeValue = asString(inputs.interactive_mode) || 'auto'
  const timeoutActionValue = asString(inputs.timeout_action) || 'approve_current'
  const waitTimeoutValue = asString(inputs.human_wait_timeout_seconds) || '300'
  const executionModeValue = asString(inputs.execution_mode)
  const reasoningEffortValue = asString(inputs.reasoning_effort)
  const timeoutSecondsValue = asString(inputs.timeout_seconds)
  const promptValue = asString(inputs.prompt)
  const externalSessionKeyValue = asString(inputs.external_session_key)
  const autotestDeviceIdValue = asString(inputs.autotest_device_id)
  const enablePlatformMcp = asBool(inputs.enable_platform_mcp, false)
  const platformMcpToolsValue = asString(inputs.platform_mcp_tools)

  const [agentTemplateMode, setAgentTemplateMode] = useState(() => isTemplateValue(agentIdValue))
  const [modelTemplateMode, setModelTemplateMode] = useState(() => isTemplateValue(modelValue))
  const [interactiveTemplateMode, setInteractiveTemplateMode] = useState(() =>
    isTemplateValue(interactiveModeValue),
  )

  const agentsQuery = useQuery({
    queryKey: aiKeys.agents(numericProjectId),
    queryFn: () => aiApi.agents(numericProjectId),
    enabled: numericProjectId !== null && Number.isFinite(numericProjectId),
    staleTime: 60_000,
  })
  const agents: AgentInfo[] = useMemo(() => agentsQuery.data ?? [], [agentsQuery.data])

  const selectedAgent = useMemo(() => {
    if (!agentIdValue || agentTemplateMode) {
      return agents[0] ?? null
    }
    return agents.find((item) => item.id === agentIdValue) ?? null
  }, [agents, agentIdValue, agentTemplateMode])

  const shouldProbeModels =
    numericProjectId !== null &&
    Boolean(selectedAgent) &&
    selectedAgent!.available &&
    selectedAgent!.supports_model_override !== false &&
    (selectedAgent!.available_models ?? []).length === 0

  const dynamicModelsQuery = useQuery({
    queryKey: aiKeys.models(selectedAgent?.id ?? '', numericProjectId),
    queryFn: () =>
      aiApi.listAgentModels({
        agent_id: selectedAgent!.id,
        project_id: numericProjectId!,
      }),
    enabled: shouldProbeModels,
    staleTime: 5 * 60_000,
  })

  const modelOptions = useMemo(() => {
    const raw = [
      ...(selectedAgent?.available_models ?? []),
      ...(dynamicModelsQuery.data?.models ?? []),
    ]
    if (selectedAgent?.default_model && !raw.includes(selectedAgent.default_model)) {
      raw.unshift(selectedAgent.default_model)
    }
    const unique = Array.from(new Set(raw.filter(Boolean)))
    if (modelValue && !isTemplateValue(modelValue) && !unique.includes(modelValue)) {
      unique.unshift(modelValue)
    }
    return [
      {
        value: '',
        label: selectedAgent?.default_model
          ? `Agent 默认（${selectedAgent.default_model}）`
          : 'Agent 默认模型',
      },
      ...unique.map((name) => ({ value: name, label: name })),
    ]
  }, [selectedAgent, dynamicModelsQuery.data?.models, modelValue])

  const agentOptions = useMemo(() => {
    const list = [
      { value: '', label: '项目默认 Agent' },
      ...agents.map((item) => ({
        value: item.id,
        label: item.available ? `${item.name}（${item.provider_display_name}）` : `${item.name}（不可用）`,
      })),
    ]
    if (
      agentIdValue &&
      !isTemplateValue(agentIdValue) &&
      !agents.some((item) => item.id === agentIdValue)
    ) {
      list.push({ value: agentIdValue, label: agentIdValue })
    }
    return list
  }, [agents, agentIdValue])

  const requiresDynamicMcp =
    enablePlatformMcp ||
    Boolean(autotestDeviceIdValue.trim()) ||
    (Array.isArray(inputs.mcp_servers) && inputs.mcp_servers.length > 0)
  const selectedAgentUnsupportedDynamicMcp =
    requiresDynamicMcp &&
    !agentTemplateMode &&
    Boolean(selectedAgent) &&
    selectedAgent!.supports_dynamic_mcp === false

  const showInteractiveOptions =
    interactiveTemplateMode || interactiveModeValue !== 'auto'

  return (
    <div className="flex flex-col gap-4">
      <Field
        label={
          <span className="flex items-center justify-between gap-2">
            <span>AI Agent</span>
            {!readOnly && (
              <Button
                size="small"
                variant="ghost"
                onClick={() => setAgentTemplateMode((current) => !current)}
              >
                {agentTemplateMode ? '切换下拉选择' : '使用变量 ${...}'}
              </Button>
            )}
          </span>
        }
        hint="留空自动使用项目默认 AI Agent；支持输入 ${变量名} 动态传参。"
      >
        {agentTemplateMode ? (
          <Input
            value={agentIdValue}
            disabled={readOnly}
            placeholder="${ai_agent_id}"
            onChange={(event) => onInputChange('agent_id', event.target.value)}
          />
        ) : (
          <Select
            value={agentIdValue}
            disabled={readOnly}
            options={agentOptions}
            onChange={(value) => {
              onInputChange('agent_id', value)
              if (!modelTemplateMode) onInputChange('model', '')
            }}
          />
        )}
        {selectedAgentUnsupportedDynamicMcp && (
          <div className="mt-1.5 flex items-center gap-1.5 rounded-md border border-state-warning-border bg-state-warning-hover px-2.5 py-1.5 text-text-warning system-xs-regular">
            <span className="icon-[ri--alert-line] size-3.5 shrink-0" />
            <span>
              当前选中的 {selectedAgent!.name}（{selectedAgent!.provider_display_name}）暂不支持按次动态挂载 MCP，请切换支持动态 MCP 的 Agent 或关闭动态 MCP 配置。
            </span>
          </div>
        )}
      </Field>

      <Field
        label={
          <span className="flex items-center justify-between gap-2">
            <span>模型</span>
            {!readOnly && (
              <Button
                size="small"
                variant="ghost"
                onClick={() => setModelTemplateMode((current) => !current)}
              >
                {modelTemplateMode ? '切换下拉选择' : '使用变量 ${...}'}
              </Button>
            )}
          </span>
        }
        hint={
          dynamicModelsQuery.isFetching
            ? '正在动态加载可用模型列表...'
            : '可选覆盖 Agent 默认模型；支持 ${ai_model} 动态注入。'
        }
      >
        {modelTemplateMode ? (
          <Input
            value={modelValue}
            disabled={readOnly}
            placeholder="${ai_model}"
            onChange={(event) => onInputChange('model', event.target.value)}
          />
        ) : (
          <Select
            value={modelValue}
            disabled={readOnly}
            options={modelOptions}
            onChange={(value) => onInputChange('model', value)}
          />
        )}
      </Field>

      <Field
        label={
          <span className="flex items-center justify-between gap-2">
            <span>人工确认模式</span>
            {!readOnly && (
              <Button
                size="small"
                variant="ghost"
                onClick={() => setInteractiveTemplateMode((current) => !current)}
              >
                {interactiveTemplateMode ? '切换下拉选择' : '使用变量 ${...}'}
              </Button>
            )}
          </span>
        }
        hint="auto 全自动放行；on_decision / always 会在节点运行中暂停并开启独立多轮对话页供评论确认。"
      >
        {interactiveTemplateMode ? (
          <Input
            value={interactiveModeValue}
            disabled={readOnly}
            placeholder="${interactive_mode}"
            onChange={(event) => onInputChange('interactive_mode', event.target.value)}
          />
        ) : (
          <Select
            value={interactiveModeValue}
            disabled={readOnly}
            options={INTERACTIVE_MODE_OPTIONS}
            onChange={(value) => onInputChange('interactive_mode', value)}
          />
        )}
      </Field>

      {showInteractiveOptions && (
        <div className="flex flex-col gap-3 rounded-xl border-[0.5px] border-divider-regular bg-background-section p-3">
          <div className="flex items-center gap-2">
            <Badge tone="orange">运行期人工确认设置</Badge>
            <span className="text-text-tertiary system-xs-regular">最长等待 300 秒</span>
          </div>
          <Field label="人工等待超时（秒）" hint="默认 300 秒，最大 300 秒。">
            <Input
              type="number"
              min={1}
              max={300}
              value={waitTimeoutValue}
              disabled={readOnly}
              onChange={(event) => {
                const raw = event.target.value.trim()
                if (!raw) {
                  onInputChange('human_wait_timeout_seconds', 300)
                  return
                }
                const parsed = Number(raw)
                onInputChange(
                  'human_wait_timeout_seconds',
                  Number.isFinite(parsed) ? Math.max(1, Math.min(300, Math.round(parsed))) : 300,
                )
              }}
            />
          </Field>
          <Field label="超时处理策略">
            <Select
              value={timeoutActionValue}
              disabled={readOnly}
              options={TIMEOUT_ACTION_OPTIONS}
              onChange={(value) => onInputChange('timeout_action', value)}
            />
          </Field>
        </div>
      )}

      <div className="grid grid-cols-2 gap-3">
        <Field label="执行模式">
          <Select
            value={executionModeValue}
            disabled={readOnly}
            options={EXECUTION_MODE_OPTIONS}
            onChange={(value) => onInputChange('execution_mode', value)}
          />
        </Field>
        <Field label="推理强度">
          <Select
            value={reasoningEffortValue}
            disabled={readOnly}
            options={REASONING_EFFORT_OPTIONS}
            onChange={(value) => onInputChange('reasoning_effort', value)}
          />
        </Field>
      </div>

      <div className="flex flex-col gap-2.5 rounded-xl border-[0.5px] border-divider-regular p-3">
        <div className="flex items-center justify-between gap-3">
          <div className="flex flex-col">
            <span className="text-text-primary system-sm-medium">挂载 TaskNexus 平台 MCP</span>
            <span className="text-text-tertiary system-xs-regular">
              签发短期任务令牌，使 AI 可调用平台与性能报告检索工具
            </span>
          </div>
          <Switch
            checked={enablePlatformMcp}
            disabled={readOnly}
            onChange={(checked) => onInputChange('enable_platform_mcp', checked)}
          />
        </div>
        {enablePlatformMcp && (
          <Field
            label="平台 MCP 工具白名单（可选）"
            hint="逗号分隔的工具名或 * 通配符，留空挂载全部工具。"
          >
            <Input
              value={platformMcpToolsValue}
              disabled={readOnly}
              placeholder="autotest_perf_*，留空挂载全部工具"
              onChange={(event) => onInputChange('platform_mcp_tools', event.target.value)}
            />
          </Field>
        )}
        <div className="flex items-center justify-between gap-3 border-t-[0.5px] border-divider-subtle pt-2.5">
          <div className="flex flex-col gap-0.5">
            <span className="text-text-primary system-sm-medium">在客户端工作区本地运行 CLI</span>
            <span className="text-text-tertiary system-xs-regular">
              直接在当前 TaskNexus Agent 工作区目录运行本地官方 CLI，使用该构建机配置的厂商账号直连或经本机 VPN 访问
            </span>
          </div>
          <Switch
            checked={
              asBool(inputs.run_in_workspace, false) || asBool(inputs.enable_workspace_mcp, false)
            }
            disabled={readOnly}
            onChange={(checked) => {
              onInputChange('run_in_workspace', checked)
              if (inputs.enable_workspace_mcp !== undefined) {
                onInputChange('enable_workspace_mcp', false)
              }
            }}
          />
        </div>
        <div className="flex items-center justify-between gap-3 border-t-[0.5px] border-divider-subtle pt-2.5">
          <div className="flex flex-col">
            <span className="text-text-primary system-sm-medium">运行失败时阻断流程</span>
            <span className="text-text-tertiary system-xs-regular">
              关闭后即使 AI 运行失败也继续执行下游节点
            </span>
          </div>
          <Switch
            checked={asBool(inputs.fail_on_error, true)}
            disabled={readOnly}
            onChange={(checked) => onInputChange('fail_on_error', checked)}
          />
        </div>
      </div>

      <Field label="提示词（Prompt）" required>
        <Textarea
          rows={8}
          value={promptValue}
          disabled={readOnly}
          placeholder="输入发送给 AI Agent 的任务指令，支持 ${变量名}"
          onChange={(event) => onInputChange('prompt', event.target.value)}
        />
      </Field>

      <div className="grid grid-cols-2 gap-3">
        <Field label="单轮超时（秒）">
          <Input
            type="number"
            min={30}
            value={timeoutSecondsValue}
            disabled={readOnly}
            placeholder="默认使用 Agent 配置"
            onChange={(event) =>
              onInputChange(
                'timeout_seconds',
                event.target.value.trim() ? Number(event.target.value) : '',
              )
            }
          />
        </Field>
        <Field label="自动化测试真机 ID">
          <Input
            value={autotestDeviceIdValue}
            disabled={readOnly}
            placeholder="可选，挂载 gat 真机 MCP"
            onChange={(event) => onInputChange('autotest_device_id', event.target.value)}
          />
        </Field>
      </div>

      <Field label="外部会话键（可选）">
        <Input
          value={externalSessionKeyValue}
          disabled={readOnly}
          placeholder="同一流水线多节点复用上下文时填写"
          onChange={(event) => onInputChange('external_session_key', event.target.value)}
        />
      </Field>
    </div>
  )
}
