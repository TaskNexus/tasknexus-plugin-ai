import { useTranslation } from 'react-i18next'
import { FieldGroup, Panel } from '@tasknexus/plugin-sdk'
import { CopyableCode } from '@/features/settings/form-controls'

export function buildPatExamples(origin: string, projectId: string, agentId: string) {
  const body = (extra: Record<string, unknown>) =>
    JSON.stringify({ project_id: Number(projectId) || projectId, agent_id: agentId, ...extra })
  const auth = '-H "Authorization: Bearer $TASKNEXUS_PAT"'
  const json = '-H "Content-Type: application/json"'
  return {
    invoke: [
      `curl -sS -X POST "${origin}/api/stream/public/ai/invoke/" \\`,
      `  ${auth} \\`,
      `  ${json} \\`,
      `  -d '${body({ prompt: 'Summarize the latest commits', execution_mode: 'read_only', timeout_seconds: 300, wait_seconds: 60 })}'`,
    ].join('\n'),
    runs: [
      `RUN_ID=$(curl -sS -X POST "${origin}/api/public/ai/runs/" \\`,
      `  ${auth} \\`,
      `  ${json} \\`,
      `  -d '${body({ prompt: 'Fix the failing unit tests', execution_mode: 'auto', external_session_key: 'ticket-123' })}' \\`,
      `  | jq -r '.run.id')`,
      '',
      `curl -sS -N "${origin}/api/stream/public/ai/runs/$RUN_ID/events/" \\`,
      `  ${auth} \\`,
      `  -H "Accept: text/event-stream"`,
      '',
      `curl -sS "${origin}/api/public/ai/runs/$RUN_ID/" ${auth}`,
      `curl -sS -X POST "${origin}/api/public/ai/runs/$RUN_ID/cancel/" ${auth}`,
    ].join('\n'),
    agents: `curl -sS "${origin}/api/public/ai/agents/?project_id=${projectId}" ${auth}`,
  }
}

export function PatExamples({ projectId, agentId }: { projectId: string; agentId: string }) {
  const { t } = useTranslation('aiSettings')
  const origin = typeof window !== 'undefined' ? window.location.origin : ''
  const examples = buildPatExamples(origin, projectId, agentId)
  return (
    <Panel className="p-5">
      <FieldGroup title={t('pat.title')} description={t('pat.description')}>
        <CopyableCode label={t('pat.agents')} code={examples.agents} />
        <CopyableCode label={t('pat.invoke')} code={examples.invoke} />
        <p className="text-text-tertiary system-xs-regular">{t('pat.invokeHint')}</p>
        <CopyableCode label={t('pat.runs')} code={examples.runs} />
        <p className="text-text-tertiary system-xs-regular">{t('pat.runsHint')}</p>
      </FieldGroup>
    </Panel>
  )
}
