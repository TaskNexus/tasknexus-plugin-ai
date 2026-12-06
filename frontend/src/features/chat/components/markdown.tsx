import hljs from 'highlight.js/lib/common'
import MarkdownIt from 'markdown-it'
import { useMemo } from 'react'
import { cn } from '@tasknexus/plugin-sdk'
import './markdown.css'

const markdown: MarkdownIt = new MarkdownIt({
  html: false,
  linkify: true,
  typographer: true,
  highlight: (code, language) => {
    const body =
      language && hljs.getLanguage(language)
        ? hljs.highlight(code, { language, ignoreIllegals: true }).value
        : markdown.utils.escapeHtml(code)
    return `<pre class="hljs"><code>${body}</code></pre>`
  },
})

markdown.renderer.rules.link_open = (tokens, index, options, _environment, self) => {
  tokens[index].attrSet('target', '_blank')
  tokens[index].attrSet('rel', 'noopener noreferrer')
  return self.renderToken(tokens, index, options)
}

export function Markdown({ content, className }: { content: string; className?: string }) {
  const html = useMemo(() => markdown.render(content), [content])
  return (
    <div className={cn('chat-markdown', className)} dangerouslySetInnerHTML={{ __html: html }} />
  )
}
