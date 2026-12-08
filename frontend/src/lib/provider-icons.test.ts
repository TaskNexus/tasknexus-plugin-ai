import { FALLBACK_AGENT_ICON, PROVIDER_ICON_CLASSES, agentIconClass } from './provider-icons'

// Built by concatenation so Tailwind does not try to generate CSS for icon sets we do not ship.
const foreignIcon = (name: string) => ['icon-[', name, ']'].join('')

describe('agentIconClass', () => {
  it('keeps the icons this bundle ships CSS for', () => {
    for (const icon of PROVIDER_ICON_CLASSES) expect(agentIconClass(icon)).toBe(icon)
    expect(agentIconClass('icon-[ri--claude-line]')).toBe('icon-[ri--claude-line]')
    expect(agentIconClass('icon-[ri--openai-line]')).toBe('icon-[ri--openai-line]')
    expect(agentIconClass('icon-[ri--gemini-line]')).toBe('icon-[ri--gemini-line]')
    expect(agentIconClass('icon-[ri--planet-line]')).toBe('icon-[ri--planet-line]')
  })

  it('falls back to the robot icon for unknown or missing icons', () => {
    expect(agentIconClass(foreignIcon('simple-icons--anthropic'))).toBe(FALLBACK_AGENT_ICON)
    expect(agentIconClass(foreignIcon('ri--kiro-line'))).toBe(FALLBACK_AGENT_ICON)
    expect(agentIconClass('')).toBe(FALLBACK_AGENT_ICON)
    expect(agentIconClass(undefined)).toBe(FALLBACK_AGENT_ICON)
  })
})
