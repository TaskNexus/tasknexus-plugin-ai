import { useMutation } from '@tanstack/react-query'
import { useCallback, useEffect, useRef, useState } from 'react'
import { useTranslation } from 'react-i18next'
import {
  Alert,
  Badge,
  Button,
  Dialog,
  Field,
  Input,
  Select,
  Spinner,
  cn,
  copyToClipboard,
  errorMessage,
  toast,
} from '@tasknexus/plugin-sdk'
import { agentIconClass } from '@/lib/provider-icons'
import {
  aiApi,
  type AgentAuthStatusResult,
  type AuthLoginSessionStatus,
  type AuthLoginStartResponse,
  type ProviderAuthFlow,
  type ProviderMeta,
} from '@/service/ai'

function isSafeHttpsUrl(value: string) {
  return /^https:\/\/[^\s<>]+$/.test(value.trim())
}

export type AuthLoginTarget = {
  clientAgentId: number
  clientAgentName: string
  providerKey: string
  label: string
}

export type AuthLoginDialogProps = {
  open: boolean
  target: AuthLoginTarget | null
  provider: ProviderMeta | undefined
  onOpenChange: (open: boolean) => void
  onCompleted: (authStatus?: AgentAuthStatusResult) => void
}

export function AuthLoginDialog({
  open,
  target,
  provider,
  onOpenChange,
  onCompleted,
}: AuthLoginDialogProps) {
  const { t } = useTranslation('aiSettings')
  const loginMeta = provider?.auth?.browser_login
  const loginOptionsDefs = loginMeta?.options ?? []
  const hasPreOptions = loginOptionsDefs.length > 0

  const [loginOptions, setLoginOptions] = useState<Record<string, string>>({})
  const [session, setSession] = useState<AuthLoginStartResponse | null>(null)
  const [status, setStatus] = useState<AuthLoginSessionStatus | 'idle'>('idle')
  const [flow, setFlow] = useState<ProviderAuthFlow>('browser_code')
  const [authUrl, setAuthUrl] = useState('')
  const [userCode, setUserCode] = useState('')
  const [needsInput, setNeedsInput] = useState(false)
  const [inputPrompt, setInputPrompt] = useState('')
  const [hint, setHint] = useState('')
  const [errorText, setErrorText] = useState('')
  const [terminalOutput, setTerminalOutput] = useState('')
  const [terminalExpanded, setTerminalExpanded] = useState(false)
  const [authCodeInput, setAuthCodeInput] = useState('')
  const [manualInput, setManualInput] = useState('')
  const [completedStatus, setCompletedStatus] = useState<AgentAuthStatusResult | undefined>(undefined)
  const [copiedKey, setCopiedKey] = useState<'url' | 'code' | null>(null)

  const offsetRef = useRef(0)
  const sessionIdRef = useRef<string | null>(null)
  const statusRef = useRef<AuthLoginSessionStatus | 'idle'>('idle')
  const terminalRef = useRef<HTMLDivElement | null>(null)

  useEffect(() => {
    statusRef.current = status
  }, [status])

  const resetSessionState = useCallback(() => {
    setSession(null)
    setStatus('idle')
    setFlow(loginMeta?.flow ?? 'browser_code')
    setAuthUrl('')
    setUserCode('')
    setNeedsInput(false)
    setInputPrompt('')
    setHint('')
    setErrorText('')
    setTerminalOutput('')
    setAuthCodeInput('')
    setManualInput('')
    setCompletedStatus(undefined)
    offsetRef.current = 0
    sessionIdRef.current = null
  }, [loginMeta?.flow])

  const startMutation = useMutation({
    mutationFn: (payload: { client_agent_id: number; provider: string; login_options: Record<string, string> }) =>
      aiApi.startAgentAuthLogin(payload),
    onSuccess: (started) => {
      setSession(started)
      sessionIdRef.current = started.session_id
      setFlow(started.flow)
      setStatus(started.status)
      setErrorText('')
      offsetRef.current = 0
    },
    onError: (error) => {
      setStatus('failed')
      setErrorText(errorMessage(error))
    },
  })

  const inputMutation = useMutation({
    mutationFn: ({ sessionId, data }: { sessionId: string; data: string }) =>
      aiApi.sendAgentAuthLoginInput(sessionId, data),
    onError: (error) => toast.error(errorMessage(error)),
  })

  const cancelActiveSession = useCallback(() => {
    const activeId = sessionIdRef.current
    if (activeId && statusRef.current === 'running') {
      void aiApi.cancelAgentAuthLogin(activeId).catch(() => {})
    }
  }, [])

  useEffect(() => {
    if (!open || !target) return
    resetSessionState()
    const defaults: Record<string, string> = {}
    for (const option of loginOptionsDefs) {
      defaults[option.key] = option.default ?? ''
    }
    setLoginOptions(defaults)
    setTerminalExpanded(false)
    if (!hasPreOptions) {
      startMutation.mutate({
        client_agent_id: target.clientAgentId,
        provider: target.providerKey,
        login_options: {},
      })
    }
    return () => {
      cancelActiveSession()
    }
  }, [open, target?.clientAgentId, target?.providerKey])

  useEffect(() => {
    if (!open || !session || status !== 'running') return
    let active = true
    let timer: number | undefined

    const poll = async () => {
      try {
        const snapshot = await aiApi.pollAgentAuthLogin(session.session_id, offsetRef.current)
        if (!active) return
        offsetRef.current = snapshot.next_offset
        if (snapshot.output_chunk) {
          setTerminalOutput((previous) => previous + snapshot.output_chunk)
        }
        if (snapshot.auth_url) setAuthUrl(snapshot.auth_url)
        if (snapshot.user_code) setUserCode(snapshot.user_code)
        setNeedsInput(snapshot.needs_input)
        if (snapshot.input_prompt) setInputPrompt(snapshot.input_prompt)
        if (snapshot.hint) setHint(snapshot.hint)
        if (snapshot.error) setErrorText(snapshot.error)
        if (snapshot.auth_status) setCompletedStatus(snapshot.auth_status)
        setStatus(snapshot.status)
        if (snapshot.status === 'running') {
          timer = window.setTimeout(() => void poll(), 800)
        }
      } catch (error) {
        if (!active) return
        setStatus('failed')
        setErrorText(errorMessage(error))
      }
    }

    timer = window.setTimeout(() => void poll(), 350)
    return () => {
      active = false
      if (timer !== undefined) window.clearTimeout(timer)
    }
  }, [open, session, status])

  useEffect(() => {
    if (terminalRef.current) {
      terminalRef.current.scrollTop = terminalRef.current.scrollHeight
    }
  }, [terminalOutput, terminalExpanded])

  const copyText = async (value: string, key: 'url' | 'code') => {
    try {
      await copyToClipboard(value)
      setCopiedKey(key)
      window.setTimeout(() => setCopiedKey(null), 1500)
    } catch {
      toast.error(t('common.copy'))
    }
  }

  const handleOpenChange = (nextOpen: boolean) => {
    if (!nextOpen) {
      cancelActiveSession()
      if (status === 'succeeded') {
        onCompleted(completedStatus)
      }
    }
    onOpenChange(nextOpen)
  }

  const handleStart = () => {
    if (!target) return
    resetSessionState()
    startMutation.mutate({
      client_agent_id: target.clientAgentId,
      provider: target.providerKey,
      login_options: loginOptions,
    })
  }

  const submitAuthCode = () => {
    if (!session || !authCodeInput.trim()) return
    inputMutation.mutate(
      { sessionId: session.session_id, data: `${authCodeInput.trim()}\n` },
      { onSuccess: () => setAuthCodeInput('') },
    )
  }

  const sendManualLine = (text: string) => {
    if (!session) return
    inputMutation.mutate(
      { sessionId: session.session_id, data: text },
      { onSuccess: () => setManualInput('') },
    )
  }

  const safeUrl = isSafeHttpsUrl(authUrl) ? authUrl.trim() : ''
  const showCodeInput = status === 'running' && (flow === 'browser_code' || needsInput)
  const currentStep = status === 'succeeded' ? 3 : safeUrl || userCode || status === 'running' ? 2 : 1
  const loggedInAccount = completedStatus?.cli_login?.account || ''

  const footer = (() => {
    if (status === 'succeeded') {
      return (
        <Button
          variant="primary"
          onClick={() => {
            onCompleted(completedStatus)
            onOpenChange(false)
          }}
        >
          <span className="icon-[ri--check-line] size-4" />
          {t('authLogin.finishAndRefresh')}
        </Button>
      )
    }
    if (status === 'running') {
      return (
        <Button
          variant="secondary"
          onClick={() => {
            cancelActiveSession()
            setStatus('cancelled')
          }}
        >
          {t('authLogin.cancelLogin')}
        </Button>
      )
    }
    if (status === 'idle' && hasPreOptions) {
      return (
        <>
          <Button onClick={() => onOpenChange(false)}>{t('common.cancel')}</Button>
          <Button variant="primary" loading={startMutation.isPending} onClick={handleStart}>
            <span className="icon-[ri--login-box-line] size-4" />
            {t('authLogin.startButton')}
          </Button>
        </>
      )
    }
    return (
      <>
        <Button onClick={() => onOpenChange(false)}>{t('common.cancel')}</Button>
        <Button variant="primary" loading={startMutation.isPending} onClick={handleStart}>
          <span className="icon-[ri--refresh-line] size-4" />
          {t('authLogin.retry')}
        </Button>
      </>
    )
  })()

  return (
    <Dialog
      open={open}
      onOpenChange={handleOpenChange}
      width={580}
      title={
        <div className="flex items-center gap-2.5">
          <span className={cn(agentIconClass(provider?.icon), 'size-5 text-text-secondary')} />
          <span>{loginMeta?.label || t('authLogin.title')}</span>
        </div>
      }
      description={target ? t('authLogin.subtitle', { name: target.label }) : undefined}
      footer={footer}
    >
      <div className="flex flex-col gap-4">
        <div className="grid grid-cols-3 gap-2">
          {[
            { step: 1, label: t('authLogin.stepStart') },
            { step: 2, label: t('authLogin.stepAuthorize') },
            { step: 3, label: t('authLogin.stepFinish') },
          ].map((item) => {
            const done = currentStep > item.step || status === 'succeeded'
            const active = currentStep === item.step && status !== 'succeeded'
            return (
              <div
                key={item.step}
                className={cn(
                  'flex items-center gap-2 rounded-lg border-[0.5px] px-2.5 py-2 system-xs-medium',
                  done
                    ? 'border-divider-subtle bg-badge-green-bg text-badge-green-text'
                    : active
                      ? 'border-components-button-primary-bg bg-state-accent-hover-alt text-text-accent'
                      : 'border-divider-subtle bg-background-section text-text-tertiary',
                )}
              >
                <span className="flex size-4 shrink-0 items-center justify-center rounded-full bg-components-panel-bg system-2xs-semibold tabular-nums">
                  {done ? <span className="icon-[ri--check-line] size-3" /> : item.step}
                </span>
                <span className="truncate">{item.label}</span>
              </div>
            )
          })}
        </div>

        {(target || session) && (
          <div className="flex flex-wrap items-center gap-x-4 gap-y-1.5 rounded-lg bg-background-section px-3 py-2 text-text-tertiary system-xs-regular">
            {target && (
              <span className="inline-flex items-center gap-1.5">
                <span>{t('authLogin.machineLabel')}:</span>
                <Badge tone="gray">{target.clientAgentName}</Badge>
              </span>
            )}
            {session && (
              <span className="inline-flex items-center gap-1.5 truncate">
                <span>{t('authLogin.homeLabel')}:</span>
                <span className="truncate text-text-secondary">{session.home_dir}</span>
              </span>
            )}
          </div>
        )}

        {status === 'idle' && hasPreOptions && (
          <div className="flex flex-col gap-3 rounded-xl border-[0.5px] border-divider-regular bg-background-section p-4">
            <span className="text-text-secondary system-xs-semibold">{t('authLogin.optionsTitle')}</span>
            {loginMeta?.description && (
              <p className="text-text-tertiary system-xs-regular">{loginMeta.description}</p>
            )}
            <div className="flex flex-col gap-3">
              {loginOptionsDefs.map((option) => (
                <Field key={option.key} label={option.label} hint={option.description}>
                  {option.type === 'select' ? (
                    <Select
                      value={loginOptions[option.key] ?? option.default ?? ''}
                      options={(option.choices ?? []).map((choice) => ({
                        value: choice.value,
                        label: choice.label || choice.value,
                      }))}
                      onChange={(value) =>
                        setLoginOptions((previous) => ({ ...previous, [option.key]: value }))
                      }
                    />
                  ) : (
                    <Input
                      value={loginOptions[option.key] ?? ''}
                      placeholder={option.placeholder}
                      onChange={(event) =>
                        setLoginOptions((previous) => ({
                          ...previous,
                          [option.key]: event.target.value,
                        }))
                      }
                    />
                  )}
                </Field>
              ))}
            </div>
          </div>
        )}

        {(startMutation.isPending || (status === 'running' && !safeUrl && !userCode)) && (
          <div className="flex items-center gap-3 rounded-xl border-[0.5px] border-divider-regular bg-background-section p-4">
            <Spinner size={16} />
            <span className="text-text-secondary system-sm-regular">
              {startMutation.isPending ? t('authLogin.starting') : t('authLogin.urlPending')}
            </span>
          </div>
        )}

        {safeUrl && status !== 'succeeded' && (
          <div className="flex flex-col gap-3 rounded-xl border border-divider-regular bg-background-section p-4">
            <span className="text-text-primary system-sm-semibold">{t('authLogin.urlTitle')}</span>
            <div className="break-all rounded-lg border-[0.5px] border-divider-subtle bg-components-panel-bg px-3 py-2 text-text-secondary system-xs-regular">
              {safeUrl}
            </div>
            <div className="flex flex-wrap items-center gap-2">
              <Button
                variant="primary"
                onClick={() => window.open(safeUrl, '_blank', 'noopener,noreferrer')}
              >
                <span className="icon-[ri--external-link-line] size-4" />
                {t('authLogin.openBrowser')}
              </Button>
              <Button onClick={() => void copyText(safeUrl, 'url')}>
                <span
                  className={cn(
                    copiedKey === 'url' ? 'icon-[ri--check-line]' : 'icon-[ri--file-copy-line]',
                    'size-4',
                  )}
                />
                {copiedKey === 'url' ? t('common.copied') : t('authLogin.copyUrl')}
              </Button>
            </div>
          </div>
        )}

        {userCode && status !== 'succeeded' && (
          <div className="flex flex-col gap-2.5 rounded-xl border border-divider-regular bg-background-section p-4">
            <span className="text-text-primary system-sm-semibold">{t('authLogin.codeTitle')}</span>
            <div className="flex items-center justify-between gap-3 rounded-lg border-[0.5px] border-divider-subtle bg-components-panel-bg px-4 py-3">
              <span className="select-all tracking-widest text-text-primary title-xl-semi-bold tabular-nums">
                {userCode}
              </span>
              <Button size="small" variant="secondary-accent" onClick={() => void copyText(userCode, 'code')}>
                <span
                  className={cn(
                    copiedKey === 'code' ? 'icon-[ri--check-line]' : 'icon-[ri--file-copy-line]',
                    'size-3.5',
                  )}
                />
                {copiedKey === 'code' ? t('common.copied') : t('authLogin.copyCode')}
              </Button>
            </div>
          </div>
        )}

        {showCodeInput && (
          <div className="flex flex-col gap-2.5 rounded-xl border border-divider-regular bg-background-section p-4">
            <span className="text-text-primary system-sm-semibold">{t('authLogin.pasteCodeTitle')}</span>
            {(inputPrompt || loginMeta?.description) && (
              <span className="text-text-tertiary system-xs-regular">
                {inputPrompt || loginMeta?.description}
              </span>
            )}
            <div className="flex items-center gap-2">
              <Input
                className="min-w-0 grow"
                value={authCodeInput}
                placeholder={loginMeta?.input_placeholder || t('authLogin.pasteCodePlaceholder')}
                onChange={(event) => setAuthCodeInput(event.target.value)}
                onKeyDown={(event) => {
                  if (event.key === 'Enter') {
                    event.preventDefault()
                    submitAuthCode()
                  }
                }}
              />
              <Button
                variant="primary"
                disabled={!authCodeInput.trim()}
                loading={inputMutation.isPending}
                onClick={submitAuthCode}
              >
                {inputMutation.isPending ? t('authLogin.submittingCode') : t('authLogin.submitCode')}
              </Button>
            </div>
          </div>
        )}

        {status === 'running' && !showCodeInput && (safeUrl || userCode) && (
          <div className="flex items-center gap-2.5 rounded-lg bg-state-accent-hover-alt px-3.5 py-2.5 text-text-accent system-xs-medium">
            <Spinner size={16} />
            <span>{hint || t('authLogin.waitingAuto')}</span>
          </div>
        )}

        {status === 'succeeded' && (
          <Alert tone="success" title={t('authLogin.succeededTitle')}>
            <div className="flex flex-col gap-1">
              <span>{t('authLogin.succeededDescription')}</span>
              {loggedInAccount && (
                <span className="text-text-primary system-xs-semibold">
                  {t('authLogin.succeededAccount', { account: loggedInAccount })}
                </span>
              )}
            </div>
          </Alert>
        )}

        {(status === 'failed' || status === 'timeout' || status === 'cancelled') && (
          <Alert tone="error" title={t('authLogin.failedTitle')}>
            <div className="flex flex-col gap-1">
              {hint && <span className="system-xs-medium">{hint}</span>}
              {errorText && <span className="whitespace-pre-wrap break-words system-xs-regular">{errorText}</span>}
            </div>
          </Alert>
        )}

        {session && (
          <div className="flex flex-col gap-2 rounded-xl border-[0.5px] border-divider-regular bg-components-panel-bg p-3">
            <button
              type="button"
              onClick={() => setTerminalExpanded((previous) => !previous)}
              className="flex items-center justify-between gap-2 text-left text-text-secondary system-xs-medium hover:text-text-primary"
            >
              <span className="inline-flex items-center gap-1.5">
                <span className="icon-[ri--terminal-box-line] size-4" />
                <span>{t('authLogin.terminalToggle')}</span>
              </span>
              <span
                className={cn(
                  terminalExpanded ? 'icon-[ri--arrow-up-s-line]' : 'icon-[ri--arrow-down-s-line]',
                  'size-4',
                )}
              />
            </button>
            {terminalExpanded && (
              <div className="flex flex-col gap-2">
                <div
                  ref={terminalRef}
                  className="max-h-48 overflow-auto whitespace-pre-wrap break-all rounded-lg bg-background-section-burn p-3 text-text-secondary system-xs-regular"
                >
                  {terminalOutput || t('authLogin.terminalEmpty')}
                </div>
                {status === 'running' && (
                  <div className="flex items-center gap-2">
                    <Input
                      size="small"
                      className="min-w-0 grow"
                      value={manualInput}
                      placeholder={t('authLogin.manualInputPlaceholder')}
                      onChange={(event) => setManualInput(event.target.value)}
                      onKeyDown={(event) => {
                        if (event.key === 'Enter') {
                          event.preventDefault()
                          sendManualLine(`${manualInput}\n`)
                        }
                      }}
                    />
                    <Button
                      size="small"
                      disabled={!manualInput}
                      loading={inputMutation.isPending}
                      onClick={() => sendManualLine(`${manualInput}\n`)}
                    >
                      {t('authLogin.sendInput')}
                    </Button>
                    <Button
                      size="small"
                      variant="ghost"
                      loading={inputMutation.isPending}
                      onClick={() => sendManualLine('\n')}
                    >
                      {t('authLogin.sendEnter')}
                    </Button>
                  </div>
                )}
              </div>
            )}
          </div>
        )}
      </div>
    </Dialog>
  )
}
