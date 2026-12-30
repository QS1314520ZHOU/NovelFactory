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
