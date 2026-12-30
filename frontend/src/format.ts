/** 通用展示格式化工具（不涉及业务数据推断） */

export function fmtTime(v: any): string {
  if (!v) return '—'
  try {
    const d = new Date(v)
    if (isNaN(d.getTime())) return String(v)
    const p = (n: number) => String(n).padStart(2, '0')
    return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())} ${p(d.getHours())}:${p(d.getMinutes())}:${p(d.getSeconds())}`
  } catch (e) {
    return String(v)
  }
}

export function fmtDate(v: any): string {
  if (!v) return '—'
  try {
    const d = new Date(v)
    if (isNaN(d.getTime())) return String(v)
    const p = (n: number) => String(n).padStart(2, '0')
    return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())}`
  } catch (e) {
    return String(v)
  }
}

export function fmtNum(v: any, digits = 0): string {
  if (v == null || v === '' || isNaN(Number(v))) return '未知'
  return Number(v).toLocaleString('zh-CN', { maximumFractionDigits: digits, minimumFractionDigits: 0 })
}

export function fmtCost(v: any): string {
  if (v == null || isNaN(Number(v))) return '未知'
  return `¥${Number(v).toFixed(4)}`
}

export function orUnknown(v: any, suffix = ''): string {
  if (v == null || v === '' || v === undefined) return '未知'
  return `${v}${suffix}`
}

export function orNone(v: any): string {
  if (v == null || v === '' || v === undefined) return '暂无数据'
  return String(v)
}

/** 分页对象兼容：{items,total,...} */
export function itemsOf(data: any): any[] {
  if (Array.isArray(data)) return data
  return data?.items || []
}

/** 直引号转中文引号：按段配对（段内成对才转），与后端 normalize_quotes 一致 */
function normalizeQuotesSegment(t: string): string {
  if (t.includes('"') && (t.match(/"/g) || []).length % 2 === 0) {
    let opening = true
    t = t.replace(/"/g, () => {
      const q = opening ? '“' : '”'
      opening = !opening
      return q
    })
  }
  const cand: number[] = []
  const ctx = (c: string) => c === '' || /\s/.test(c) || (c >= '\u4e00' && c <= '\u9fff') || '，。！？；：、…—“”‘’「」『』《》〈〉【】（）'.includes(c)
  for (let i = 0; i < t.length; i++) {
    if (t[i] === "'" && ctx(t[i - 1] || '') && ctx(t[i + 1] || '')) cand.push(i)
  }
  if (cand.length && cand.length % 2 === 0) {
    const chars = t.split('')
    cand.forEach((pos, k) => { chars[pos] = k % 2 === 0 ? '‘' : '’' })
    t = chars.join('')
  }
  return t
}

export function normalizeQuotes(text: any): string {
  return String(text || '').split('\n').map(normalizeQuotesSegment).join('\n')
}

/** 段落规范化：段间统一空行 + 直引号转中文引号，粘贴到番茄作家后台保留段落 */
export function normalizeParagraphs(text: any): string {
  return normalizeQuotes(String(text || '')
    .replace(/\r\n/g, '\n')
    .replace(/\r/g, '\n')
    .split(/\n+/)
    .map((p) => p.trim())
    .filter(Boolean)
    .join('\n\n'))
}

/** 「第N章 标题」；标题已带第N章前缀时不重复（与后端 chapter_heading 一致） */
export function chapterHeading(chapterNumber: any, title: any): string {
  const head = String(title || '').trim()
  if (chapterNumber == null) return head
  if (new RegExp(`^第\\s*${chapterNumber}\\s*章`).test(head)) return head
  return `第${chapterNumber}章 ${head}`.trim()
}

/** 可直接粘贴的正文：标题单独一行 + 空行 + 规范化正文 */
export function publishText(chapterNumber: any, title: any, content: any): string {
  const head = chapterHeading(chapterNumber, title)
  const body = normalizeParagraphs(content)
  return head ? `${head}\n\n${body}\n` : `${body}\n`
}
