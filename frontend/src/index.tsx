import { definePlugin } from '@tasknexus/plugin-sdk'
import { chatLocale } from '@/features/chat/locales'
import ChatPage from '@/features/chat/pages/chat'
import PipelineSessionChatPage from '@/features/chat/pages/pipeline-session-chat'
import { ProjectAiSection } from '@/features/project-settings/ai-section'
import { GeneralAiSection } from '@/features/settings/general-ai-section'
import { aiSettingsLocale } from '@/features/settings/locales'
import { MachineAccountsSettingsPanel } from '@/features/settings/machine-accounts-section'
import { aiTaskExecutionExtension } from '@/features/task-execution/ai-node-panel-actions'
import { aiWorkflowExtension } from '@/features/workflow/workflow-extension'
import './style.css'

const aiPlugin = definePlugin({
  id: 'ai',
  version: __TASKNEXUS_PLUGIN_VERSION__,
  routes: [
    {
      path: 'chat',
      handle: { name: 'chat' },
      element: <ChatPage />,
    },
    {
      path: 'ai/sessions/:sessionId',
      handle: { name: 'ai-pipeline-session', detail: true },
      element: <PipelineSessionChatPage />,
    },
  ],
  navigation: [
    {
      id: 'ai-assistant',
      labelKey: 'navGroup',
      namespace: 'chat',
      order: 25,
      items: [
        {
          id: 'ai-chat',
          to: '/chat',
          labelKey: 'title',
          namespace: 'chat',
          icon: 'icon-[ri--sparkling-2-line]',
          activeIcon: 'icon-[ri--sparkling-2-fill]',
          routeNames: ['chat'],
          permission: 'agent.chat',
          keywords: 'ai chat assistant agent claude codex gemini zhushou duihua',
        },
      ],
    },
  ],
  settings: {
    general: [
      {
        key: 'agents',
        labelKey: 'nav.general',
        titleKey: 'generalTitle',
        descriptionKey: 'generalDescription',
        namespace: 'aiSettings',
        icon: 'icon-[ri--robot-2-line]',
        wide: true,
        component: GeneralAiSection,
      },
    ],
    project: [
      {
        key: 'ai',
        group: 'integration',
        labelKey: 'nav.project',
        titleKey: 'projectTitle',
        descriptionKey: 'projectDescription',
        namespace: 'aiSettings',
        icon: 'icon-[ri--robot-2-line]',
        wide: true,
        component: ProjectAiSection,
      },
    ],
    clientAgents: [
      {
        key: 'machine-accounts',
        labelKey: 'nav.machineAccounts',
        titleKey: 'machineAccountsTitle',
        descriptionKey: 'machineAccountsDescription',
        namespace: 'aiSettings',
        icon: 'icon-[ri--shield-keyhole-line]',
        activeIcon: 'icon-[ri--shield-keyhole-fill]',
        order: 10,
        wide: true,
        component: MachineAccountsSettingsPanel,
      },
    ],
    clientAgentDetail: [
      {
        key: 'machine-accounts',
        labelKey: 'nav.machineAccounts',
        titleKey: 'machineAccountsTitle',
        descriptionKey: 'machineAccountsDescription',
        namespace: 'aiSettings',
        icon: 'icon-[ri--shield-keyhole-line]',
        activeIcon: 'icon-[ri--shield-keyhole-fill]',
        feature: 'ai',
        order: 10,
        component: MachineAccountsSettingsPanel,
      },
    ],
  },
  permissionGroups: [
    {
      key: 'agent',
      labelZh: 'AI 助手',
      labelEn: 'AI Assistant',
      permissions: [
        {
          key: 'agent.chat',
          defaultRole: 'REPORTER',
          labelZh: '访问 AI 对话',
          labelEn: 'Access AI chat',
        },
        {
          key: 'agent.run',
          defaultRole: 'DEVELOPER',
          labelZh: '发起 AI Agent 运行',
          labelEn: 'Run AI agents',
        },
      ],
    },
  ],
  workflowDesigner: aiWorkflowExtension,
  taskExecution: aiTaskExecutionExtension,
  locales: {
    zh: { chat: chatLocale.zh, aiSettings: aiSettingsLocale.zh },
    en: { chat: chatLocale.en, aiSettings: aiSettingsLocale.en },
  },
})

export default aiPlugin
