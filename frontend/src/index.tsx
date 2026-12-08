import { definePlugin } from '@tasknexus/plugin-sdk'
import { chatLocale } from '@/features/chat/locales'
import ChatPage from '@/features/chat/pages/chat'
import { ProjectAiSection } from '@/features/project-settings/ai-section'
import { GeneralAiSection } from '@/features/settings/general-ai-section'
import { aiSettingsLocale } from '@/features/settings/locales'
import './style.css'

const aiPlugin = definePlugin({
  id: 'ai',
  version: __TASKNEXUS_PLUGIN_VERSION__,
  routes: [
    {
      path: 'chat',
      handle: { name: 'chat', layout: 'immersive' },
      element: <ChatPage />,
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
  locales: {
    zh: { chat: chatLocale.zh, aiSettings: aiSettingsLocale.zh },
    en: { chat: chatLocale.en, aiSettings: aiSettingsLocale.en },
  },
})

export default aiPlugin
