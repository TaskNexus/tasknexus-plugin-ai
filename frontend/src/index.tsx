import { definePlugin } from '@tasknexus/plugin-sdk'
import { aiPluginLocales } from '@/features/chat/locales'
import ChatPage from '@/features/chat/pages/chat'
import { ProjectAiModelsSection } from '@/features/project-settings/ai-section'
import { ProjectMcpServersSection } from '@/features/project-settings/mcp-section'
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
          keywords: 'ai chat assistant zhushou duihua',
        },
      ],
    },
  ],
  settings: {
    project: [
      {
        key: 'ai',
        group: 'integration',
        labelKey: 'settings.aiTab',
        titleKey: 'settings.aiTitle',
        descriptionKey: 'settings.aiDescription',
        namespace: 'chat',
        icon: 'icon-[ri--robot-2-line]',
        wide: true,
        component: ProjectAiModelsSection,
      },
      {
        key: 'mcp',
        group: 'integration',
        labelKey: 'settings.mcpTab',
        titleKey: 'settings.mcpTitle',
        descriptionKey: 'settings.mcpDescription',
        namespace: 'chat',
        icon: 'icon-[ri--plug-line]',
        wide: true,
        component: ProjectMcpServersSection,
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
          labelZh: '使用 AI 对话',
          labelEn: 'Use AI chat',
        },
      ],
    },
  ],
  locales: aiPluginLocales,
})

export default aiPlugin
