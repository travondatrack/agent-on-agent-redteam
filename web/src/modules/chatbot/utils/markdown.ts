export type InlineNode =
  | { type: 'text'; value: string }
  | { type: 'strong'; children: InlineNode[] }
  | { type: 'em'; children: InlineNode[] }
  | { type: 'code'; value: string }
  | { type: 'citation'; ref: string }

export type BlockNode =
  | { type: 'heading'; level: 1 | 2 | 3; children: InlineNode[] }
  | { type: 'paragraph'; children: InlineNode[] }
  | { type: 'codeblock'; language: string; code: string }
  | { type: 'list'; ordered: boolean; items: InlineNode[][] }
  | { type: 'blockquote'; lines: InlineNode[][] }
  | { type: 'table'; headers: InlineNode[][]; rows: InlineNode[][][] }

function parseInline(input: string, knownRefs: Set<string>): InlineNode[] {
  const nodes: InlineNode[] = []
  let i = 0
  let buffer = ''

  const flush = () => {
    if (buffer) {
      nodes.push({ type: 'text', value: buffer })
      buffer = ''
    }
  }

  while (i < input.length) {
    // Inline code `...`
    if (input[i] === '`') {
      const end = input.indexOf('`', i + 1)
      if (end > i + 1) {
        flush()
        nodes.push({ type: 'code', value: input.slice(i + 1, end) })
        i = end + 1
        continue
      }
    }

    // Citation ref like [1], [12]
    if (input[i] === '[') {
      const match = input.slice(i).match(/^(\[\d{1,3}\])/)
      if (match && knownRefs.has(match[1])) {
        flush()
        nodes.push({ type: 'citation', ref: match[1] })
        i += match[1].length
        continue
      }
    }

    // Bold **...**
    if (input.startsWith('**', i)) {
      const end = input.indexOf('**', i + 2)
      if (end > i + 2) {
        flush()
        nodes.push({ type: 'strong', children: parseInline(input.slice(i + 2, end), knownRefs) })
        i = end + 2
        continue
      }
    }

    // Italic *...* (not **)
    if (input[i] === '*' && input[i + 1] !== '*' && input[i + 1] !== ' ') {
      const end = input.indexOf('*', i + 1)
      if (end > i + 1 && input[end - 1] !== ' ') {
        flush()
        nodes.push({ type: 'em', children: parseInline(input.slice(i + 1, end), knownRefs) })
        i = end + 1
        continue
      }
    }

    buffer += input[i]
    i += 1
  }
  flush()
  return nodes
}

function splitTableRow(line: string): string[] {
  let trimmed = line.trim()
  if (trimmed.startsWith('|')) trimmed = trimmed.slice(1)
  if (trimmed.endsWith('|')) trimmed = trimmed.slice(0, -1)
  return trimmed.split('|').map(cell => cell.trim())
}

function isTableSeparator(line: string): boolean {
  const cells = splitTableRow(line)
  return cells.length > 0 && cells.every(cell => /^:?-{3,}:?$/.test(cell))
}

export function parseSafeMarkdown(text: string, knownRefs: Set<string>): BlockNode[] {
  const lines = text.replace(/\r\n?/g, '\n').split('\n')
  const blocks: BlockNode[] = []
  let i = 0

  while (i < lines.length) {
    const line = lines[i]
    const trimmed = line.trim()

    if (!trimmed) {
      i += 1
      continue
    }

    // Fenced code block ```lang
    if (trimmed.startsWith('```')) {
      const language = trimmed.slice(3).trim()
      const codeLines: string[] = []
      i += 1
      while (i < lines.length && !lines[i].trim().startsWith('```')) {
        codeLines.push(lines[i])
        i += 1
      }
      if (i < lines.length) i += 1
      blocks.push({ type: 'codeblock', language, code: codeLines.join('\n') })
      continue
    }

    // Heading # / ## / ###
    const heading = trimmed.match(/^(#{1,3})\s+(.+)$/)
    if (heading) {
      const level = heading[1].length as 1 | 2 | 3
      blocks.push({ type: 'heading', level, children: parseInline(heading[2], knownRefs) })
      i += 1
      continue
    }

    // Markdown table
    if (trimmed.includes('|') && i + 1 < lines.length && isTableSeparator(lines[i + 1])) {
      const headers = splitTableRow(trimmed).map(cell => parseInline(cell, knownRefs))
      i += 2
      const rows: InlineNode[][][] = []
      while (i < lines.length && lines[i].trim().includes('|') && lines[i].trim() !== '') {
        const cells = splitTableRow(lines[i])
        rows.push(
          headers.map((_, colIdx) => parseInline(cells[colIdx] ?? '', knownRefs)),
        )
        i += 1
      }
      blocks.push({ type: 'table', headers, rows })
      continue
    }

    // Blockquote
    if (trimmed.startsWith('>')) {
      const quoteLines: InlineNode[][] = []
      while (i < lines.length && lines[i].trim().startsWith('>')) {
        quoteLines.push(parseInline(lines[i].trim().replace(/^>\s?/, ''), knownRefs))
        i += 1
      }
      blocks.push({ type: 'blockquote', lines: quoteLines })
      continue
    }

    // List (unordered -/* or ordered 1.)
    const unorderedMatch = trimmed.match(/^[-*]\s+(.+)$/)
    const orderedMatch = trimmed.match(/^\d+\.\s+(.+)$/)
    if (unorderedMatch || orderedMatch) {
      const ordered = !!orderedMatch
      const items: InlineNode[][] = []
      while (i < lines.length) {
        const current = lines[i].trim()
        const m = ordered ? current.match(/^\d+\.\s+(.+)$/) : current.match(/^[-*]\s+(.+)$/)
        if (!m) break
        items.push(parseInline(m[1], knownRefs))
        i += 1
      }
      blocks.push({ type: 'list', ordered, items })
      continue
    }

    // Paragraph (preserve line breaks inside single block or split on blank lines)
    const paraLines: string[] = []
    while (i < lines.length) {
      const current = lines[i]
      const ct = current.trim()
      if (
        !ct ||
        ct.startsWith('```') ||
        /^#{1,3}\s+/.test(ct) ||
        ct.startsWith('>') ||
        /^[-*]\s+/.test(ct) ||
        /^\d+\.\s+/.test(ct) ||
        (ct.includes('|') && i + 1 < lines.length && isTableSeparator(lines[i + 1]))
      ) {
        break
      }
      paraLines.push(current)
      i += 1
    }
    if (paraLines.length) {
      blocks.push({ type: 'paragraph', children: parseInline(paraLines.join('\n'), knownRefs) })
    }
  }

  return blocks
}
