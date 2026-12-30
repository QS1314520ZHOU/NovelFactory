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

/** 段落规范化：段间统一空行，粘贴到番茄作家后台保留段落（只动空白） */
export function normalizeParagraphs(text: any): string {
  return String(text || '')
    .replace(/\r\n/g, '\n')
    .replace(/\r/g, '\n')
    .split(/\n+/)
    .map((p) => p.trim())
    .filter(Boolean)
    .join('\n\n')
}

/** 可直接粘贴的正文：标题单独一行 + 空行 + 规范化正文 */
export function publishText(chapterNumber: any, title: any, content: any): string {
  const head = chapterNumber != null ? `第${chapterNumber}章 ${String(title || '').trim()}`.trim() : String(title || '').trim()
  const body = normalizeParagraphs(content)
  return head ? `${head}\n\n${body}\n` : `${body}\n`
}
