// Vendor plugins send the agent icon as an iconify class name (e.g. `icon-[ri--claude-line]`).
// Tailwind only generates classes that appear literally in this bundle's source, so every icon a
// vendor may send is listed here (Kiro uses ghost-line). Vendors without a Remix icon (CodeBuddy) use the fallback.
export const FALLBACK_AGENT_ICON = 'icon-[ri--robot-2-line]'

export const PROVIDER_ICON_CLASSES = [
  'icon-[ri--claude-line]',
  'icon-[ri--openai-line]',
  'icon-[ri--gemini-line]',
  'icon-[ri--cursor-ai-line]',
  'icon-[ri--deepseek-line]',
  'icon-[ri--ghost-line]',
  'icon-[ri--planet-line]',
  FALLBACK_AGENT_ICON,
] as const

const knownIcons: ReadonlySet<string> = new Set(PROVIDER_ICON_CLASSES)

/** Returns the icon class when this bundle ships CSS for it, otherwise the robot fallback. */
export function agentIconClass(icon: string | null | undefined) {
  return icon && knownIcons.has(icon) ? icon : FALLBACK_AGENT_ICON
}
