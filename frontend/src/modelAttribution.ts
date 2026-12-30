/**
 * 模型归属（model_attribution）防御式读取与归一。
 *
 * 后端形状（定版）：
 * { agent, agent_label, task_type, stage, model_name, model_display_name,
 *   provider_type, provider_label, model_config_id, call_id, call_ids[],
 *   models: [{ model_name, model_display_name, provider_label, fallback_used, call_id }],
 *   model_names[], fallback_used, fallback_from_name, attempts,
 *   thinking_mode, reasoning_effort, thinking_downgraded,
 *   prompt_tokens, completion_tokens, total_tokens, latency_ms, cost,
 *   derived, recorded }
 * recorded=false = 未记录（存量推导不出），界面显示「模型未记录」，不编造。
 * derived=true = 由用量记录推导，界面标注「据用量记录推导」。
 *
 * 本模块只做展示归一，绝不把归属文本拼进正文/复制内容。
 */
import {
  AGENT_LABELS,
  PROVIDER_LABELS,
  REASONING_EFFORT_LABELS,
  STAGE_LABELS,
  TASK_TYPE_LABELS,
  THINKING_MODE_LABELS,
  type LabelMap,
} from './labels'

export interface ModelEntry {
  name: string
  providerLabel: string
  fallbackUsed: boolean
}

export interface NormalizedAttribution {
  /** 是否有可展示的模型名 */
  recorded: boolean
  derived: boolean
  /** 角色人话前缀，如「主笔」「质量审查」；未知英文枚举不直出，返回 '' */
  prefix: string
  agentLabel: string
  taskLabel: string
  stageLabel: string
  models: ModelEntry[]
  names: string[]
  fallbackUsed: boolean
  fallbackFromName: string
  providerLabel: string
  providerTypeLabel: string
  thinkingLabel: string
  reasoningLabel: string
  thinkingDowngraded: boolean
  attempts: number | null
  promptTokens: number | null
  completionTokens: number | null
  totalTokens: number | null
  latencyMs: number | null
  cost: number | null
  callCount: number | null
  calledAt: string
  estimated: boolean
}

const ATTRIBUTION_KEYS = [
  'model_attribution',
  'attribution',
  'outline_attribution',
  'meta_attribution',
  'metadata_attribution',
  'publishing_attribution',
  'publish_attribution',
  'plan_attribution',
  'bible_attribution',
  'world_attribution',
  'characters_attribution',
  'character_attribution',
  'chapter_plan_attribution',
  'chapter_plans_attribution',
  'setting_attribution',
  'settings_attribution',
  'content_attribution',
  'version_attribution',
  'current_version_attribution',
  'summary_attribution',
  'report_attribution',
  'topic_attribution',
  'memory_attribution',
  'review_attribution',
]

function isObj(v: any): boolean {
  return v != null && typeof v === 'object' && !Array.isArray(v)
}

function num(v: any): number | null {
  if (v == null || v === '' || isNaN(Number(v))) return null
  return Number(v)
}

function str(v: any): string {
  return v == null ? '' : String(v).trim()
}

const hasCjk = (s: string) => /[\u4e00-\u9fff]/.test(s)

/** 枚举值转中文：有映射用映射，本身是中文直通，未知英文枚举不直出（返回 ''） */
export function chineseLabel(map: LabelMap, v: any): string {
  const s = str(v)
  if (!s) return ''
  if (map[s]) return map[s]
  if (hasCjk(s)) return s
  return ''
}

/** 服务商名是专名（如 MiMo）可保留；蛇形英文枚举则映射或隐藏 */
function providerName(v: any): string {
  const s = str(v)
  if (!s) return ''
  if (PROVIDER_LABELS[s]) return PROVIDER_LABELS[s]
  if (/^[a-z][a-z0-9]*(_[a-z0-9]+)+$/.test(s)) return ''
  return s
}

/** 对象本身是否就是一份归属/调用记录 */
function looksLikeAttribution(o: any): boolean {
  if (!isObj(o)) return false
  return (
    'recorded' in o ||
    'model_attribution' in o === false &&
      (Boolean(o.model_name || o.model_display_name) ||
        (Array.isArray(o.models) && o.models.length > 0) ||
        (Array.isArray(o.model_names) && o.model_names.length > 0))
  )
}

/**
 * 从业务对象上防御式取归属：优先指定字段名，其次通用字段名，
 * 再看 meta/metadata/manifest 等嵌套一层；对象本身是调用记录时直接用它。
 */
export function pickAttribution(source: any, fields?: string[]): any | null {
  if (!isObj(source)) return null
  const keys = fields && fields.length ? fields : ATTRIBUTION_KEYS
  for (const k of keys) {
    if (isObj(source[k])) return source[k]
  }
  if (fields && fields.length) {
    for (const nest of ['meta', 'metadata', 'manifest', 'publishing_meta', 'package_meta']) {
      if (isObj(source[nest])) {
        const hit = pickAttribution(source[nest], fields)
        if (hit) return hit
      }
    }
    return null
  }
  if (!fields || !fields.length) {
    for (const nest of ['meta', 'metadata', 'manifest', 'publishing_meta', 'package_meta']) {
      if (isObj(source[nest])) {
        const hit = pickAttribution(source[nest])
        if (hit) return hit
      }
    }
    if (looksLikeAttribution(source)) return source
  }
  return null
}

/** 业务对象上是否存在归属字段（哪怕 recorded=false），用于「有字段才显示」的页面 */
export function hasAttributionField(source: any, fields?: string[]): boolean {
  if (!isObj(source)) return false
  const keys = fields && fields.length ? fields : ATTRIBUTION_KEYS
  if (keys.some((k) => k in source && source[k] != null)) return true
  {

    for (const nest of ['meta', 'metadata', 'manifest', 'publishing_meta', 'package_meta']) {
      if (isObj(source[nest]) && hasAttributionField(source[nest])) return true
    }
  }
  return false
}

export function normalizeAttribution(raw: any): NormalizedAttribution | null {
  if (!isObj(raw)) return null
  const a = isObj(raw.model_attribution) ? raw.model_attribution : raw

  const models: ModelEntry[] = []
  const seen = new Set<string>()
  const pushModel = (name: any, provider: any, fallback: any) => {
    const n = str(name)
    if (!n || seen.has(n)) return
    seen.add(n)
    models.push({ name: n, providerLabel: providerName(provider), fallbackUsed: fallback === true })
  }
  if (Array.isArray(a.models)) {
    for (const m of a.models) {
      if (isObj(m)) pushModel(m.model_display_name || m.model_name || m.name, m.provider_label, m.fallback_used)
      else pushModel(m, '', false)
    }
  }
  if (!models.length && Array.isArray(a.model_names)) {
    for (const n of a.model_names) pushModel(n, a.provider_label, a.fallback_used)
  }
  if (!models.length) {
    pushModel(a.model_display_name || a.model_name, a.provider_label, a.fallback_used)
  }

  const agentLabel =
    chineseLabel(AGENT_LABELS, a.agent_label) ||
    chineseLabel(AGENT_LABELS, a.agent) ||
    chineseLabel(AGENT_LABELS, a.agent_name)
  const taskLabel = chineseLabel(TASK_TYPE_LABELS, a.task_type)
  const stageLabel = chineseLabel(STAGE_LABELS, a.stage)
  const fallbackUsed = a.fallback_used === true || models.some((m) => m.fallbackUsed)
  const callIds = Array.isArray(a.call_ids) ? a.call_ids.filter(Boolean) : []

  return {
    recorded: a.recorded !== false && models.length > 0,
    derived: a.derived === true,
    prefix: agentLabel || taskLabel || stageLabel,
    agentLabel,
    taskLabel,
    stageLabel,
    models,
    names: models.map((m) => m.name),
    fallbackUsed,
    fallbackFromName: str(a.fallback_from_name || a.fallback_from),
    providerLabel: providerName(a.provider_label) || models.find((m) => m.providerLabel)?.providerLabel || '',
    providerTypeLabel: chineseLabel(PROVIDER_LABELS, a.provider_type),
    thinkingLabel:
      chineseLabel(THINKING_MODE_LABELS, a.thinking_mode) || chineseLabel({}, a.thinking_label),
    reasoningLabel:
      chineseLabel(REASONING_EFFORT_LABELS, a.reasoning_effort) || chineseLabel({}, a.reasoning_label),
    thinkingDowngraded: a.thinking_downgraded === true,
    attempts: num(a.attempts ?? a.attempt ?? a.retry_count),
    promptTokens: num(a.prompt_tokens ?? a.input_tokens),
    completionTokens: num(a.completion_tokens ?? a.output_tokens),
    totalTokens: num(a.total_tokens),
    latencyMs: num(a.latency_ms),
    cost: num(a.cost ?? a.estimated_cost),
    callCount: callIds.length ? callIds.length : num(a.call_count ?? a.calls),
    calledAt: str(a.called_at || a.call_time || a.created_at || a.finished_at || a.started_at),
    estimated: a.estimated === true,
  }
}

/** 去掉归属字段后的浅拷贝，供原始数据块展示，避免英文字段名直出 */
export function omitAttribution(obj: any): any {
  if (!isObj(obj)) return obj
  const out: Record<string, any> = {}
  for (const [k, v] of Object.entries(obj)) {
    if (k === 'model_attribution' || k.endsWith('_attribution')) continue
    out[k] = v
  }
  return out
}

/* ---------------- 汇总层：按模型汇总 / 本篇模型构成 ---------------- */

export interface ModelSummaryRow {
  name: string
  roleLabel: string
  providerLabel: string
  fallbackUsed: boolean
  calls: number | null
  promptTokens: number | null
  completionTokens: number | null
  totalTokens: number | null
  cost: number | null
  avgLatencyMs: number | null
  failureRate: number | null
  share: number | null
  count: number | null
  lastUsedAt: string
}

function summaryRow(raw: any, fallbackName = ''): ModelSummaryRow | null {
  if (!isObj(raw)) return null
  const name = str(raw.model_display_name || raw.model_name || raw.name || raw.model || fallbackName)
  if (!name) return null
  const calls = num(raw.calls ?? raw.call_count ?? raw.count_calls ?? raw.total_calls)
  const failed = num(raw.failed_calls ?? raw.failures ?? raw.failed ?? raw.error_calls)
  let failureRate = num(raw.failure_rate ?? raw.fail_rate ?? raw.error_rate)
  if (failureRate == null && failed != null && calls) failureRate = failed / calls
  const totalLatency = num(raw.total_latency_ms ?? raw.latency_ms_total)
  return {
    name,
    roleLabel:
      chineseLabel(AGENT_LABELS, raw.agent_label || raw.agent) ||
      chineseLabel(TASK_TYPE_LABELS, raw.task_type) ||
      chineseLabel(STAGE_LABELS, raw.stage),
    providerLabel: providerName(raw.provider_label) || chineseLabel(PROVIDER_LABELS, raw.provider_type),
    fallbackUsed: raw.fallback_used === true || num(raw.fallback_calls) != null && Number(raw.fallback_calls) > 0,
    calls,
    promptTokens: num(raw.prompt_tokens ?? raw.input_tokens),
    completionTokens: num(raw.completion_tokens ?? raw.output_tokens),
    totalTokens: num(raw.total_tokens ?? raw.tokens),
    cost: num(raw.cost ?? raw.total_cost ?? raw.estimated_cost),
    avgLatencyMs:
      num(raw.avg_latency_ms ?? raw.average_latency_ms ?? raw.mean_latency_ms) ??
      (totalLatency != null && calls ? totalLatency / calls : null),
    failureRate,
    share: num(raw.share ?? raw.ratio ?? raw.percent ?? raw.percentage),
    count: num(raw.count ?? raw.chapters ?? raw.versions ?? raw.items ?? raw.segments),
    lastUsedAt: str(
      raw.last_used_at || raw.last_called_at || raw.latest_at || raw.last_call_at || raw.recent_used_at || raw.updated_at,
    ),
  }
}

/**
 * 防御式归一 model_summary / model_composition / by_model 等形状：
 * 数组、{models:[...]}、{by_model:[...]}、{模型名:{...}}、{角色:{model_name,...}} 均可。
 */
export function normalizeModelSummary(raw: any): ModelSummaryRow[] {
  if (!raw) return []
  let list: any[] = []
  if (Array.isArray(raw)) list = raw
  else if (isObj(raw)) {
    const inner = raw.models || raw.by_model || raw.items || raw.rows || raw.composition || raw.summary
    if (Array.isArray(inner)) list = inner
    else {
      list = Object.entries(raw)
        .filter(([, v]) => isObj(v))
        .map(([k, v]: [string, any]) => ({ ...v, __key: k }))
    }
  }
  const rows: ModelSummaryRow[] = []
  for (const item of list) {
    const key = str(item?.__key)
    const row = summaryRow(item, key && !/^[a-z][a-z0-9]*(_[a-z0-9]+)+$/.test(key) ? key : '')
    if (!row) continue
    if (!row.roleLabel && key) {
      row.roleLabel = chineseLabel(AGENT_LABELS, key) || chineseLabel(TASK_TYPE_LABELS, key) || chineseLabel(STAGE_LABELS, key)
    }
    rows.push(row)
  }
  return rows
}

const SUMMARY_KEYS = [
  'model_summary',
  'model_composition',
  'model_usage_summary',
  'models_summary',
  'composition',
  'by_model',
]

export function pickModelSummary(source: any): ModelSummaryRow[] {
  if (!isObj(source)) return []
  for (const k of SUMMARY_KEYS) {
    if (source[k] != null) {
      const rows = normalizeModelSummary(source[k])
      if (rows.length) return rows
    }
  }
  return []
}

export function hasModelSummary(source: any): boolean {
  return pickModelSummary(source).length > 0
}

/** 无后端汇总时，由任务 llm_calls 在前端按模型聚合（仅展示，不回写） */
export function summarizeCalls(calls: any): ModelSummaryRow[] {
  if (!Array.isArray(calls) || !calls.length) return []
  const groups = new Map<string, any>()
  for (const c of calls) {
    if (!isObj(c)) continue
    const name = str(c.model_display_name || c.model_name || c.name) || '模型未记录'
    const g =
      groups.get(name) ||
      {
        model_name: name,
        provider_label: c.provider_label,
        fallback_used: false,
        calls: 0,
        failed_calls: 0,
        prompt_tokens: 0,
        completion_tokens: 0,
        total_tokens: 0,
        cost: 0,
        total_latency_ms: 0,
        latency_calls: 0,
        last_used_at: '',
        __hasCost: false,
        __hasTokens: false,
      }
    g.calls += 1
    if (c.success === false) g.failed_calls += 1
    if (c.fallback_used) g.fallback_used = true
    const pt = num(c.prompt_tokens ?? c.input_tokens)
    const ct = num(c.completion_tokens ?? c.output_tokens)
    const tt = num(c.total_tokens) ?? (pt != null || ct != null ? (pt || 0) + (ct || 0) : null)
    if (pt != null) g.prompt_tokens += pt
    if (ct != null) g.completion_tokens += ct
    if (tt != null) {
      g.total_tokens += tt
      g.__hasTokens = true
    }
    const cost = num(c.cost)
    if (cost != null) {
      g.cost += cost
      g.__hasCost = true
    }
    const lat = num(c.latency_ms)
    if (lat != null) {
      g.total_latency_ms += lat
      g.latency_calls += 1
    }
    const at = str(c.created_at || c.called_at)
    if (at && at > g.last_used_at) g.last_used_at = at
    groups.set(name, g)
  }
  return [...groups.values()].map((g) => {
    const row = summaryRow({
      ...g,
      cost: g.__hasCost ? g.cost : null,
      total_tokens: g.__hasTokens ? g.total_tokens : null,
      avg_latency_ms: g.latency_calls ? g.total_latency_ms / g.latency_calls : null,
    }) as ModelSummaryRow
    return row
  })
}
