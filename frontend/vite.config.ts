import { createTaskNexusPluginConfig } from '@tasknexus/vite-plugin'
import { defineConfig } from 'vitest/config'

export default defineConfig(createTaskNexusPluginConfig({ rootUrl: import.meta.url }))
