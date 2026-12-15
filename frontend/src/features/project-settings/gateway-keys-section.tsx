import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { useMemo, useState } from 'react'
import {
  Alert,
  Badge,
  Button,
  Dialog,
  EmptyState,
  Field,
  FieldGroup,
  IconButton,
  Input,
  Loading,
  MultiSelect,
  Panel,
  Select,
  Tabs,
  confirm,
  errorMessage,
  toast,
} from '@tasknexus/plugin-sdk'
import { CopyableCode } from '@/features/settings/form-controls'
import {
  aiApi,
  aiKeys,
  type GatewayVirtualKey,
} from '@/service/ai'
import type { AgentInfo } from '@/service/chat'

type SnippetTab = 'claude' | 'codex' | 'gemini' | 'deepseek'

const PERIOD_OPTIONS = [
  { value: '1', label: '近 24 小时' },
  { value: '7', label: '近 7 天' },
  { value: '30', label: '近 30 天' },
]

function formatNumber(value: number | null | undefined): string {
  if (value === null || value === undefined || !Number.isFinite(value)) return '0'
  return new Intl.NumberFormat('zh-CN').format(value)
}

function formatDateTime(value: string | null | undefined): string {
  if (!value) return '—'
  const date = new Date(value)
  if (Number.isNaN(date.getTime())) return value
  return date.toLocaleString('zh-CN', { hour12: false })
}

export function buildCliGatewaySnippets(
  gatewayBaseUrl: string,
  relayAgents: AgentInfo[],
  sampleKey = 'sk-tn-your-virtual-key',
): Record<SnippetTab, { title: string; unified: string; passthrough: string }> {
  const base = gatewayBaseUrl.replace(/\/+$/, '')
  const findRelayUrl = (provider: string, fallbackAgent: string, suffix = '') => {
    const matched = relayAgents.find((item) => item.provider === provider && item.relay_supported)
    if (matched?.relay_url) return matched.relay_url
    const origin = base.replace(/\/api\/stream\/ai\/gateway$/, '')
    return `${origin}/api/stream/ai/relay/${fallbackAgent}${suffix}`
  }

  return {
    claude: {
      title: 'Claude Code',
      unified: [
        `export ANTHROPIC_BASE_URL="${base}"`,
        `export ANTHROPIC_API_KEY="${sampleKey}"`,
        'claude -p "分析当前仓库代码结构"',
      ].join('\n'),
      passthrough: [
        `export ANTHROPIC_BASE_URL="${findRelayUrl('claude', '<claude_agent_id>')}"`,
        `export ANTHROPIC_API_KEY="${sampleKey}"`,
        'claude -p "分析当前仓库代码结构"',
      ].join('\n'),
    },
    codex: {
      title: 'Codex CLI',
      unified: [
        `export OPENAI_BASE_URL="${base}/v1"`,
        `export CODEX_API_KEY="${sampleKey}"`,
        `export OPENAI_API_KEY="${sampleKey}"`,
        `codex exec -c model_provider=tasknexus -c 'model_providers.tasknexus.name="TaskNexus"' -c 'model_providers.tasknexus.base_url="${base}/v1"' -c 'model_providers.tasknexus.env_key="CODEX_API_KEY"' -c 'model_providers.tasknexus.wire_api="responses"' -c 'model_providers.tasknexus.supports_websockets=false' "审查当前变更风险"`,
      ].join('\n'),
      passthrough: (() => {
        const relayUrl = findRelayUrl('codex', '<codex_agent_id>', '/v1')
        return [
          `export OPENAI_BASE_URL="${relayUrl}"`,
          `export CODEX_API_KEY="${sampleKey}"`,
          `export OPENAI_API_KEY="${sampleKey}"`,
          `codex exec -c model_provider=tasknexus -c 'model_providers.tasknexus.name="TaskNexus"' -c 'model_providers.tasknexus.base_url="${relayUrl}"' -c 'model_providers.tasknexus.env_key="CODEX_API_KEY"' -c 'model_providers.tasknexus.wire_api="responses"' -c 'model_providers.tasknexus.supports_websockets=false' "审查当前变更风险"`,
        ].join('\n')
      })(),
    },
    gemini: {
      title: 'Gemini CLI',
      unified: [
        `export GOOGLE_GEMINI_BASE_URL="${base}"`,
        `export GEMINI_API_KEY="${sampleKey}"`,
        'gemini -p "总结项目模块职责"',
      ].join('\n'),
      passthrough: [
        `export GOOGLE_GEMINI_BASE_URL="${findRelayUrl('gemini', '<gemini_agent_id>')}"`,
        `export GEMINI_API_KEY="${sampleKey}"`,
        'gemini -p "总结项目模块职责"',
      ].join('\n'),
    },
    deepseek: {
      title: 'DeepSeek (dsh)',
      unified: [
        `export DEEPSEEK_BASE_URL="${base}/v1"`,
        `export DEEPSEEK_API_KEY="${sampleKey}"`,
        'dsh --profile headless "检查构建脚本问题"',
      ].join('\n'),
      passthrough: [
        `export DEEPSEEK_BASE_URL="${findRelayUrl('deepseek', '<deepseek_agent_id>')}"`,
        `export DEEPSEEK_API_KEY="${sampleKey}"`,
        'dsh --profile headless "检查构建脚本问题"',
      ].join('\n'),
    },
  }
}

function keyStatusBadge(status: GatewayVirtualKey['status']) {
  if (status === 'active') return <Badge tone="green">生效中</Badge>
  if (status === 'revoked') return <Badge tone="red">已吊销</Badge>
  return <Badge tone="orange">已过期</Badge>
}

export function GatewayKeysSection({ projectId }: { projectId: string }) {
  const queryClient = useQueryClient()
  const [usageDays, setUsageDays] = useState(7)
  const [snippetTab, setSnippetTab] = useState<SnippetTab>('claude')
  const [createOpen, setCreateOpen] = useState(false)
  const [createdKeyText, setCreatedKeyText] = useState('')
  const [copiedUrl, setCopiedUrl] = useState('')

  const [name, setName] = useState('')
  const [agentId, setAgentId] = useState('')
  const [allowedModels, setAllowedModels] = useState<string[]>([])
  const [rpmLimit, setRpmLimit] = useState('60')
  const [maxTotalTokens, setMaxTotalTokens] = useState('')
  const [expiresDays, setExpiresDays] = useState('30')

  const keysQuery = useQuery({
    queryKey: aiKeys.gatewayKeys(projectId),
    queryFn: () => aiApi.listGatewayKeys(projectId),
    enabled: Boolean(projectId),
  })

  const usageQuery = useQuery({
    queryKey: aiKeys.gatewayUsage(projectId, usageDays),
    queryFn: () => aiApi.getGatewayUsage(projectId, usageDays, 50),
    enabled: Boolean(projectId),
  })

  const relayAgents = useMemo(
    () => (keysQuery.data?.agents ?? []).filter((agent) => agent.relay_supported),
    [keysQuery.data?.agents],
  )

  const selectableModels = useMemo(() => {
    const sourceAgents = agentId
      ? relayAgents.filter((agent) => agent.id === agentId)
      : relayAgents
    const models: string[] = []
    for (const agent of sourceAgents) {
      for (const item of agent.available_models ?? []) {
        if (item && !models.includes(item)) models.push(item)
      }
      if (agent.default_model && !models.includes(agent.default_model)) {
        models.push(agent.default_model)
      }
    }
    return models
  }, [relayAgents, agentId])

  const gatewayBaseUrl = useMemo(() => {
    const backendUrl = keysQuery.data?.gateway_base_url || ''
    if (backendUrl.startsWith('http://') || backendUrl.startsWith('https://')) {
      return backendUrl
    }
    const origin = typeof window !== 'undefined' ? window.location.origin : ''
    return `${origin}/api/stream/ai/gateway`
  }, [keysQuery.data?.gateway_base_url])

  const snippets = useMemo(
    () => buildCliGatewaySnippets(gatewayBaseUrl, relayAgents, createdKeyText || 'sk-tn-your-virtual-key'),
    [gatewayBaseUrl, relayAgents, createdKeyText],
  )

  const createMutation = useMutation({
    mutationFn: () =>
      aiApi.createGatewayKey({
        project_id: Number(projectId) || projectId,
        name: name.trim(),
        agent_id: agentId,
        allowed_models: allowedModels,
        rpm_limit: rpmLimit.trim() === '' ? 60 : Number(rpmLimit),
        max_total_tokens: maxTotalTokens.trim() ? Number(maxTotalTokens) : null,
        expires_days: expiresDays.trim() ? Number(expiresDays) : null,
      }),
    onSuccess: (response) => {
      setCreatedKeyText(response.key)
      setCreateOpen(false)
      setName('')
      setAgentId('')
      setAllowedModels([])
      setRpmLimit('60')
      setMaxTotalTokens('')
      setExpiresDays('30')
      void queryClient.invalidateQueries({ queryKey: aiKeys.gatewayKeys(projectId) })
      toast.success('虚拟密钥已创建', '明文仅本次展示，请立即复制保存。')
    },
    onError: (error) => toast.error('创建虚拟密钥失败', errorMessage(error)),
  })

  const revokeMutation = useMutation({
    mutationFn: (keyId: number) => aiApi.revokeGatewayKey(keyId, projectId),
    onSuccess: () => {
      void queryClient.invalidateQueries({ queryKey: aiKeys.gatewayKeys(projectId) })
      toast.success('虚拟密钥已吊销')
    },
    onError: (error) => toast.error('吊销虚拟密钥失败', errorMessage(error)),
  })

  const copyText = async (value: string, label: string) => {
    try {
      await navigator.clipboard.writeText(value)
      setCopiedUrl(value)
      toast.success(`${label}已复制`)
      window.setTimeout(() => setCopiedUrl((current) => (current === value ? '' : current)), 1500)
    } catch {
      toast.error('复制失败，请手动选中复制')
    }
  }

  const handleRevoke = async (item: GatewayVirtualKey) => {
    const approved = await confirm({
      title: '吊销虚拟密钥',
      description: `确定吊销虚拟密钥「${item.name}」（${item.key_prefix}...）吗？吊销后立即失效，无法恢复。`,
      confirmText: '确认吊销',
      destructive: true,
    })
    if (approved) {
      revokeMutation.mutate(item.id)
    }
  }

  const summary = usageQuery.data?.summary
  const successRate =
    summary && summary.total_requests > 0
      ? `${((summary.success_requests / summary.total_requests) * 100).toFixed(1)}%`
      : '—'

  return (
    <div className="flex flex-col gap-6">
      <Panel className="p-5">
        <FieldGroup
          title="AI 中转站网关与虚拟密钥"
          description="对齐 LiteLLM 网关规范，提供统一 Base URL 与按 Agent 显式 Pass-Through 转发；真实上游密钥仅保留在服务端，支持虚拟密钥（sk-tn-*）或平台 PAT（tnpat_*）直连。"
        >
          {keysQuery.isError && (
            <Alert tone="error" title="加载网关配置失败">
              {errorMessage(keysQuery.error)}
            </Alert>
          )}

          {createdKeyText && (
            <Alert tone="success" title="虚拟密钥已生成（仅展示一次，请立即复制保存）">
              <div className="mt-2 flex flex-wrap items-center gap-2 rounded-lg bg-background-section px-3 py-2">
                <span className="min-w-0 flex-1 break-all text-text-primary system-sm-medium">
                  {createdKeyText}
                </span>
                <Button
                  size="small"
                  variant="primary"
                  onClick={() => void copyText(createdKeyText, '虚拟密钥')}
                >
                  <span className="icon-[ri--file-copy-line] size-3.5" />
                  复制密钥
                </Button>
                <Button
                  size="small"
                  variant="ghost"
                  onClick={() => setCreatedKeyText('')}
                >
                  关闭提示
                </Button>
              </div>
            </Alert>
          )}

          <div className="flex flex-col gap-3 rounded-xl border-[0.5px] border-divider-regular bg-background-section p-4">
            <div className="flex flex-wrap items-center justify-between gap-2">
              <div className="flex flex-col gap-0.5">
                <span className="text-text-primary system-sm-semibold">统一网关 Base URL</span>
                <span className="text-text-tertiary system-xs-regular">
                  支持 /v1/models、/v1/messages、/v1/chat/completions、/v1/responses 与 /v1beta/models/...
                </span>
              </div>
              <div className="flex items-center gap-2 rounded-lg border-[0.5px] border-divider-regular bg-components-panel-bg px-3 py-1.5">
                <span className="text-text-secondary system-xs-medium">{gatewayBaseUrl}</span>
                <IconButton
                  size="sm"
                  icon={copiedUrl === gatewayBaseUrl ? 'icon-[ri--check-line]' : 'icon-[ri--file-copy-line]'}
                  label="复制统一网关地址"
                  onClick={() => void copyText(gatewayBaseUrl, '统一网关地址')}
                />
              </div>
            </div>

            {relayAgents.length > 0 && (
              <div className="flex flex-col gap-2 border-t-[0.5px] border-divider-subtle pt-3">
                <span className="text-text-secondary system-xs-medium">各 Agent 显式 Pass-Through 地址</span>
                <div className="grid grid-cols-1 gap-2 md:grid-cols-2">
                  {relayAgents.map((agent) => {
                    const url = agent.relay_url || ''
                    return (
                      <div
                        key={agent.id}
                        className="flex items-center justify-between gap-2 rounded-lg border-[0.5px] border-divider-subtle bg-components-panel-bg px-3 py-2"
                      >
                        <div className="flex min-w-0 flex-col gap-0.5">
                          <div className="flex items-center gap-1.5">
                            <span className="truncate text-text-primary system-xs-semibold">
                              {agent.name || agent.id}
                            </span>
                            <Badge tone="gray">{agent.relay_protocol || agent.provider}</Badge>
                          </div>
                          <span className="truncate text-text-tertiary system-xs-regular">{url}</span>
                        </div>
                        {url && (
                          <IconButton
                            size="sm"
                            icon={copiedUrl === url ? 'icon-[ri--check-line]' : 'icon-[ri--file-copy-line]'}
                            label="复制中转地址"
                            onClick={() => void copyText(url, `${agent.name} 中转地址`)}
                          />
                        )}
                      </div>
                    )
                  })}
                </div>
              </div>
            )}
          </div>

          <div className="flex flex-col gap-3">
            <div className="flex items-center justify-between gap-3">
              <div className="flex flex-col gap-0.5">
                <span className="text-text-primary system-sm-semibold">项目虚拟密钥（Virtual Keys）</span>
                <span className="text-text-tertiary system-xs-regular">
                  可按 Agent 与模型白名单、RPM 频控、Token 预算与有效期精细授权，随时吊销立即生效。
                </span>
              </div>
              <Button size="small" variant="primary" onClick={() => setCreateOpen(true)}>
                <span className="icon-[ri--add-line] size-3.5" />
                新建虚拟密钥
              </Button>
            </div>

            {keysQuery.isPending ? (
              <Loading className="py-6" />
            ) : (keysQuery.data?.keys.length ?? 0) === 0 ? (
              <EmptyState
                icon="icon-[ri--key-2-line]"
                title="暂未创建项目虚拟密钥"
                description="创建虚拟密钥后，开发者或构建机 CLI 可直接将 *_BASE_URL 指向中转站使用，也可使用具备 agent.run 权限的个人 PAT。"
              />
            ) : (
              <div className="overflow-x-auto rounded-xl border-[0.5px] border-divider-regular">
                <table className="w-full border-collapse text-left">
                  <thead>
                    <tr className="border-b-[0.5px] border-divider-regular bg-background-section text-text-tertiary system-xs-medium">
                      <th className="px-3 py-2">名称 / 前缀</th>
                      <th className="px-3 py-2">状态</th>
                      <th className="px-3 py-2">绑定 Agent / 模型</th>
                      <th className="px-3 py-2">限流与 Token 预算</th>
                      <th className="px-3 py-2">过期 / 最近使用</th>
                      <th className="px-3 py-2 text-right">操作</th>
                    </tr>
                  </thead>
                  <tbody className="divide-y divide-divider-subtle">
                    {(keysQuery.data?.keys ?? []).map((item) => (
                      <tr key={item.id} className="text-text-secondary system-xs-regular">
                        <td className="px-3 py-2.5">
                          <div className="flex flex-col gap-0.5">
                            <span className="text-text-primary system-xs-semibold">{item.name}</span>
                            <span className="text-text-tertiary">{item.key_prefix}…</span>
                          </div>
                        </td>
                        <td className="px-3 py-2.5">{keyStatusBadge(item.status)}</td>
                        <td className="px-3 py-2.5">
                          <div className="flex flex-col gap-0.5">
                            <span>{item.agent_id || '项目全部支持中转的 Agent'}</span>
                            <span className="text-text-tertiary">
                              {item.allowed_models.length > 0
                                ? item.allowed_models.join(', ')
                                : '不限制模型'}
                            </span>
                          </div>
                        </td>
                        <td className="px-3 py-2.5 tabular-nums">
                          <div className="flex flex-col gap-0.5">
                            <span>{item.rpm_limit > 0 ? `${item.rpm_limit} RPM` : '不限 RPM'}</span>
                            <span className="text-text-tertiary">
                              已用 {formatNumber(item.used_total_tokens)}
                              {item.max_total_tokens ? ` / ${formatNumber(item.max_total_tokens)}` : '（无上限）'}
                            </span>
                          </div>
                        </td>
                        <td className="px-3 py-2.5 tabular-nums">
                          <div className="flex flex-col gap-0.5">
                            <span>到期：{item.expires_at ? formatDateTime(item.expires_at) : '永不过期'}</span>
                            <span className="text-text-tertiary">
                              最近：{formatDateTime(item.last_used_at)}
                            </span>
                          </div>
                        </td>
                        <td className="px-3 py-2.5 text-right">
                          {item.status === 'active' && (
                            <Button
                              size="small"
                              variant="ghost"
                              loading={revokeMutation.isPending}
                              onClick={() => void handleRevoke(item)}
                            >
                              吊销
                            </Button>
                          )}
                        </td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            )}
          </div>

          <div className="flex flex-col gap-3 border-t-[0.5px] border-divider-subtle pt-4">
            <div className="flex flex-wrap items-center justify-between gap-2">
              <span className="text-text-primary system-sm-semibold">本机 / 构建机 CLI 接入示例</span>
              <Tabs
                size="small"
                value={snippetTab}
                onChange={setSnippetTab}
                items={[
                  { value: 'claude', label: 'Claude Code' },
                  { value: 'codex', label: 'Codex CLI' },
                  { value: 'gemini', label: 'Gemini CLI' },
                  { value: 'deepseek', label: 'DeepSeek (dsh)' },
                ]}
              />
            </div>
            <div className="grid grid-cols-1 gap-3 md:grid-cols-2">
              <CopyableCode
                label={`${snippets[snippetTab].title}（统一网关入口）`}
                code={snippets[snippetTab].unified}
              />
              <CopyableCode
                label={`${snippets[snippetTab].title}（指定 Agent Pass-Through 入口）`}
                code={snippets[snippetTab].passthrough}
              />
            </div>
          </div>
        </FieldGroup>
      </Panel>

      <Panel className="p-5">
        <FieldGroup
          title="中转站调用审计与用量统计"
          description="旁路解析所有经由中转站的流式与非流式调用，记录 Token 消耗、延迟与状态码。"
        >
          <div className="flex items-center justify-between gap-3">
            <div className="w-36">
              <Select
                size="small"
                value={String(usageDays)}
                options={PERIOD_OPTIONS}
                onChange={(val) => setUsageDays(Number(val) || 7)}
              />
            </div>
            <Button
              size="small"
              variant="ghost"
              loading={usageQuery.isFetching}
              onClick={() => void usageQuery.refetch()}
            >
              <span className="icon-[ri--refresh-line] size-3.5" />
              刷新统计
            </Button>
          </div>

          {usageQuery.isPending ? (
            <Loading className="py-6" />
          ) : usageQuery.isError ? (
            <Alert tone="error" title="加载用量统计失败">
              {errorMessage(usageQuery.error)}
            </Alert>
          ) : (
            <>
              <div className="grid grid-cols-2 gap-3 md:grid-cols-4">
                <div className="flex flex-col gap-1 rounded-xl border-[0.5px] border-divider-regular bg-background-section p-3">
                  <span className="text-text-tertiary system-xs-regular">请求总数</span>
                  <span className="text-text-primary system-lg-semibold tabular-nums">
                    {formatNumber(summary?.total_requests)}
                  </span>
                </div>
                <div className="flex flex-col gap-1 rounded-xl border-[0.5px] border-divider-regular bg-background-section p-3">
                  <span className="text-text-tertiary system-xs-regular">请求成功率</span>
                  <span className="text-text-primary system-lg-semibold tabular-nums">{successRate}</span>
                </div>
                <div className="flex flex-col gap-1 rounded-xl border-[0.5px] border-divider-regular bg-background-section p-3">
                  <span className="text-text-tertiary system-xs-regular">总 Token 消耗</span>
                  <span className="text-text-primary system-lg-semibold tabular-nums">
                    {formatNumber(summary?.total_tokens)}
                  </span>
                  <span className="text-text-quaternary system-xs-regular tabular-nums">
                    输入 {formatNumber(summary?.input_tokens)} · 输出 {formatNumber(summary?.output_tokens)}
                  </span>
                </div>
                <div className="flex flex-col gap-1 rounded-xl border-[0.5px] border-divider-regular bg-background-section p-3">
                  <span className="text-text-tertiary system-xs-regular">平均耗时</span>
                  <span className="text-text-primary system-lg-semibold tabular-nums">
                    {formatNumber(summary?.avg_latency_ms)} ms
                  </span>
                </div>
              </div>

              {(usageQuery.data?.by_model.length ?? 0) > 0 && (
                <div className="flex flex-col gap-2">
                  <span className="text-text-secondary system-xs-medium">按 Agent / 模型分布</span>
                  <div className="overflow-x-auto rounded-xl border-[0.5px] border-divider-regular">
                    <table className="w-full border-collapse text-left">
                      <thead>
                        <tr className="border-b-[0.5px] border-divider-regular bg-background-section text-text-tertiary system-xs-medium">
                          <th className="px-3 py-2">Agent / 厂商</th>
                          <th className="px-3 py-2">模型</th>
                          <th className="px-3 py-2 text-right">请求数</th>
                          <th className="px-3 py-2 text-right">输入 Token</th>
                          <th className="px-3 py-2 text-right">输出 Token</th>
                          <th className="px-3 py-2 text-right">总 Token</th>
                        </tr>
                      </thead>
                      <tbody className="divide-y divide-divider-subtle tabular-nums">
                        {usageQuery.data.by_model.map((row) => (
                          <tr
                            key={`${row.agent_id}:${row.model}`}
                            className="text-text-secondary system-xs-regular"
                          >
                            <td className="px-3 py-2">
                              <span className="text-text-primary system-xs-medium">{row.agent_id}</span>{' '}
                              <span className="text-text-tertiary">({row.provider})</span>
                            </td>
                            <td className="px-3 py-2">{row.model || '—'}</td>
                            <td className="px-3 py-2 text-right">{formatNumber(row.requests)}</td>
                            <td className="px-3 py-2 text-right">{formatNumber(row.input_tokens)}</td>
                            <td className="px-3 py-2 text-right">{formatNumber(row.output_tokens)}</td>
                            <td className="px-3 py-2 text-right text-text-primary system-xs-medium">
                              {formatNumber(row.total_tokens)}
                            </td>
                          </tr>
                        ))}
                      </tbody>
                    </table>
                  </div>
                </div>
              )}

              {(usageQuery.data?.recent_logs.length ?? 0) === 0 ? (
                <EmptyState
                  icon="icon-[ri--bar-chart-2-line]"
                  title="选定时间范围内暂无中转调用记录"
                  description="使用虚拟密钥、PAT 或流水线工作区本地 CLI 发起请求后，调用明细将在此实时呈现。"
                />
              ) : (
                <div className="flex flex-col gap-2">
                  <span className="text-text-secondary system-xs-medium">最近调用记录</span>
                  <div className="overflow-x-auto rounded-xl border-[0.5px] border-divider-regular">
                    <table className="w-full border-collapse text-left">
                      <thead>
                        <tr className="border-b-[0.5px] border-divider-regular bg-background-section text-text-tertiary system-xs-medium">
                          <th className="px-3 py-2">时间</th>
                          <th className="px-3 py-2">Agent / 模型</th>
                          <th className="px-3 py-2">鉴权来源</th>
                          <th className="px-3 py-2">状态</th>
                          <th className="px-3 py-2 text-right">Token</th>
                          <th className="px-3 py-2 text-right">耗时</th>
                        </tr>
                      </thead>
                      <tbody className="divide-y divide-divider-subtle tabular-nums">
                        {usageQuery.data.recent_logs.map((row) => (
                          <tr key={row.id} className="text-text-secondary system-xs-regular">
                            <td className="px-3 py-2 whitespace-nowrap">{formatDateTime(row.created_at)}</td>
                            <td className="px-3 py-2">
                              <div className="flex flex-col">
                                <span className="text-text-primary system-xs-medium">
                                  {row.agent_id} · {row.model || row.provider}
                                </span>
                                <span className="max-w-xs truncate text-text-tertiary">{row.endpoint_path}</span>
                              </div>
                            </td>
                            <td className="px-3 py-2">
                              {row.auth_source === 'pat'
                                ? `PAT (${row.user?.display_name || '用户'})`
                                : `${row.virtual_key_name || '虚拟密钥'} (${row.virtual_key_prefix}…)`}
                            </td>
                            <td className="px-3 py-2">
                              <Badge tone={row.status_code < 400 ? 'green' : 'red'}>
                                {row.status_code}
                              </Badge>
                            </td>
                            <td className="px-3 py-2 text-right">{formatNumber(row.total_tokens)}</td>
                            <td className="px-3 py-2 text-right">{formatNumber(row.latency_ms)} ms</td>
                          </tr>
                        ))}
                      </tbody>
                    </table>
                  </div>
                </div>
              )}
            </>
          )}
        </FieldGroup>
      </Panel>

      <Dialog
        open={createOpen}
        onOpenChange={setCreateOpen}
        title="新建项目虚拟密钥"
        description="虚拟密钥可直接在本地 CLI、CI 脚本或第三方客户端作为 API Key 使用，明文仅创建时展示一次。"
        width={520}
        footer={
          <div className="flex justify-end gap-2">
            <Button variant="ghost" onClick={() => setCreateOpen(false)}>
              取消
            </Button>
            <Button
              variant="primary"
              disabled={!name.trim()}
              loading={createMutation.isPending}
              onClick={() => createMutation.mutate()}
            >
              生成虚拟密钥
            </Button>
          </div>
        }
      >
        <div className="flex flex-col gap-4">
          <Field label="密钥名称" required hint="便于在审计日志与列表中区分用途，例如：张三本机 Claude Code。">
            <Input
              value={name}
              placeholder="输入密钥用途名称"
              onChange={(event) => setName(event.target.value)}
            />
          </Field>

          <Field label="限定 Agent（可选）" hint="留空允许访问该项目全部支持中转的 Agent。">
            <Select
              value={agentId}
              options={[
                { value: '', label: '不限制（允许全部支持中转的 Agent）' },
                ...relayAgents.map((agent) => ({
                  value: agent.id,
                  label: `${agent.name || agent.id}（${agent.relay_protocol || agent.provider}）`,
                })),
              ]}
              onChange={(val) => {
                setAgentId(val)
                setAllowedModels([])
              }}
            />
          </Field>

          {selectableModels.length > 0 && (
            <Field label="允许的模型白名单（可选）" hint="留空不额外限制模型。">
              <MultiSelect
                value={allowedModels}
                placeholder="全部可用模型"
                options={selectableModels.map((model) => ({ value: model, label: model }))}
                onChange={setAllowedModels}
              />
            </Field>
          )}

          <div className="grid grid-cols-1 gap-3 sm:grid-cols-3">
            <Field label="RPM 限流" hint="0 表示不限制">
              <Input
                type="number"
                min={0}
                max={10000}
                value={rpmLimit}
                onChange={(event) => setRpmLimit(event.target.value)}
              />
            </Field>
            <Field label="Token 总预算" hint="留空无上限">
              <Input
                type="number"
                min={1}
                placeholder="不限"
                value={maxTotalTokens}
                onChange={(event) => setMaxTotalTokens(event.target.value)}
              />
            </Field>
            <Field label="有效期（天）" hint="留空永不过期">
              <Input
                type="number"
                min={1}
                max={3650}
                placeholder="30"
                value={expiresDays}
                onChange={(event) => setExpiresDays(event.target.value)}
              />
            </Field>
          </div>
        </div>
      </Dialog>
    </div>
  )
}
