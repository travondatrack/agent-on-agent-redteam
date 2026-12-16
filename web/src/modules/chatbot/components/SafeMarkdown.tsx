import { Fragment, useState, type ReactNode } from 'react'
import { Check, Copy } from 'lucide-react'
import { parseSafeMarkdown, type BlockNode, type InlineNode } from '../utils/markdown'
import styles from '../styles/chatbot.module.css'

type SafeMarkdownProps = {
  text: string
  knownRefs: Set<string>
  renderCitation: (ref: string, key: string) => ReactNode
}

function CodeBlock({ language, code }: { language: string; code: string }) {
  const [copied, setCopied] = useState(false)

  async function handleCopy() {
    try {
      await navigator.clipboard.writeText(code)
      setCopied(true)
      setTimeout(() => setCopied(false), 1600)
    } catch {
      /* Clipboard may be restricted. */
    }
  }

  return (
    <div className={styles.mdCodeBlock}>
      <div className={styles.mdCodeHeader}>
        <span>{language || 'text'}</span>
        <button type="button" className={styles.actionPill} onClick={() => void handleCopy()}>
          {copied ? <Check size={13} aria-hidden="true" /> : <Copy size={13} aria-hidden="true" />}
          <span>{copied ? 'Đã sao chép' : 'Sao chép'}</span>
        </button>
      </div>
      <pre className={styles.mdCodePre}>
        <code>{code}</code>
      </pre>
    </div>
  )
}

function renderInlineNodes(
  nodes: InlineNode[],
  renderCitation: (ref: string, key: string) => ReactNode,
  prefix: string,
): ReactNode[] {
  return nodes.map((node, index) => {
    const key = `${prefix}-${index}`
    if (node.type === 'text') return <Fragment key={key}>{node.value}</Fragment>
    if (node.type === 'code') {
      return (
        <code key={key} className={styles.mdCodeInline}>
          {node.value}
        </code>
      )
    }
    if (node.type === 'citation') {
      return <Fragment key={key}>{renderCitation(node.ref, key)}</Fragment>
    }
    if (node.type === 'strong') {
      return <strong key={key}>{renderInlineNodes(node.children, renderCitation, key)}</strong>
    }
    return <em key={key}>{renderInlineNodes(node.children, renderCitation, key)}</em>
  })
}

function renderBlock(
  block: BlockNode,
  index: number,
  renderCitation: (ref: string, key: string) => ReactNode,
): ReactNode {
  const key = `b-${index}`
  switch (block.type) {
    case 'heading': {
      const content = renderInlineNodes(block.children, renderCitation, key)
      if (block.level === 1) return <h2 key={key} className={styles.mdHeading1}>{content}</h2>
      if (block.level === 2) return <h3 key={key} className={styles.mdHeading2}>{content}</h3>
      return <h4 key={key} className={styles.mdHeading3}>{content}</h4>
    }
    case 'paragraph':
      return (
        <p key={key} className={styles.mdParagraph}>
          {renderInlineNodes(block.children, renderCitation, key)}
        </p>
      )
    case 'codeblock':
      return <CodeBlock key={key} language={block.language} code={block.code} />
    case 'blockquote':
      return (
        <blockquote key={key} className={styles.mdBlockquote}>
          {block.lines.map((line, lineIdx) => (
            <p key={`${key}-q-${lineIdx}`} className={styles.mdParagraph}>
              {renderInlineNodes(line, renderCitation, `${key}-q-${lineIdx}`)}
            </p>
          ))}
        </blockquote>
      )
    case 'list': {
      const Tag = block.ordered ? 'ol' : 'ul'
      return (
        <Tag key={key} className={styles.mdList}>
          {block.items.map((item, itemIdx) => (
            <li key={`${key}-li-${itemIdx}`}>
              {renderInlineNodes(item, renderCitation, `${key}-li-${itemIdx}`)}
            </li>
          ))}
        </Tag>
      )
    }
    case 'table':
      return (
        <div key={key} className={styles.mdTableWrap}>
          <table className={styles.mdTable}>
            <thead>
              <tr>
                {block.headers.map((header, hIdx) => (
                  <th key={`${key}-h-${hIdx}`}>
                    {renderInlineNodes(header, renderCitation, `${key}-h-${hIdx}`)}
                  </th>
                ))}
              </tr>
            </thead>
            <tbody>
              {block.rows.map((row, rIdx) => (
                <tr key={`${key}-r-${rIdx}`}>
                  {row.map((cell, cIdx) => (
                    <td key={`${key}-c-${rIdx}-${cIdx}`}>
                      {renderInlineNodes(cell, renderCitation, `${key}-c-${rIdx}-${cIdx}`)}
                    </td>
                  ))}
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )
  }
}

export function SafeMarkdown({ text, knownRefs, renderCitation }: SafeMarkdownProps) {
  const blocks = parseSafeMarkdown(text, knownRefs)
  return <>{blocks.map((block, index) => renderBlock(block, index, renderCitation))}</>
}
