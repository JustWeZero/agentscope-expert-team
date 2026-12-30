import MarkdownIt from 'markdown-it'
import { h } from 'vue'
import { answerParts } from '../job-card/references.js'

const markdown = new MarkdownIt({ html: false })
markdown.validateLink = href => /^https?:\/\/[^/\s]/i.test(href)

function references(text, jobs, locate) {
  if (!jobs?.length) return text
  return answerParts(text, jobs).map(part => part.job
    ? h('button', { type: 'button', class: 'job-link', onClick: () => locate(part.job) }, part.text)
    : part.text)
}

// Build Vue nodes from parser tokens. Only the parser supplies tags and attributes.
export function renderAnswer(text, jobs, locate) {
  const stack = [[]]
  let inLink = false
  for (const block of markdown.parse(text, {})) {
    for (const token of block.children || [block]) {
      if (token.hidden) continue
      const nodes = stack.at(-1)
      if (token.nesting === 1) {
        const children = []
        const attrs = Object.fromEntries(token.attrs || [])
        if (token.tag === 'a') {
          inLink = true
          attrs.target = '_blank'
          attrs.rel = 'noopener noreferrer'
        }
        const node = h(token.tag === 'h1' ? 'h2' : token.tag, attrs, children)
        nodes.push(token.tag === 'table' ? h('div', { class: 'table-scroll', tabindex: 0 }, [node]) : node)
        stack.push(children)
      } else if (token.nesting === -1) {
        if (token.tag === 'a') inLink = false
        stack.pop()
      } else if (token.type === 'softbreak' || token.type === 'hardbreak') {
        nodes.push(h('br'))
      } else if (token.type === 'hr') {
        nodes.push(h('hr'))
      } else if (token.type === 'fence' || token.type === 'code_block') {
        nodes.push(h('pre', [h('code', token.content)]))
      } else if (token.type === 'code_inline' || token.type === 'text') {
        const content = inLink ? token.content : references(token.content, jobs, locate)
        nodes.push(token.type === 'code_inline' ? h('code', content) : content)
      } else {
        nodes.push(token.content)
      }
    }
  }
  return stack[0]
}
