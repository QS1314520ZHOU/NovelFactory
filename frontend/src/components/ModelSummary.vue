<template>
  <div v-if="rows.length || showEmpty" class="nf-model-summary">
    <div v-if="title" class="nf-card-title">
      <span>{{ title }}</span>
      <span v-if="subtitle" class="text-muted">{{ subtitle }}</span>
    </div>
    <div v-if="rows.length" class="nf-table-scroll">
      <el-table :data="rows" size="small">
        <el-table-column label="模型" min-width="190">
          <template #default="{ row }">
            <span class="nf-model-summary-name">{{ row.name }}</span>
            <span v-if="row.fallbackUsed" class="nf-model-summary-flag">含备用切换</span>
            <div v-if="row.roleLabel || row.providerLabel" class="text-muted">
              {{ [row.roleLabel, row.providerLabel].filter(Boolean).join(' · ') }}
            </div>
          </template>
        </el-table-column>
        <el-table-column v-if="hasShare" label="占比" width="150">
          <template #default="{ row }">
            <el-progress
              v-if="row.share != null"
              :percentage="sharePercent(row.share)"
              :stroke-width="10"
              :format="(p: number) => p.toFixed(0) + '%'"
            />
            <span v-else class="text-muted">—</span>
          </template>
        </el-table-column>
        <el-table-column v-if="hasCount" label="内容数" width="90">
          <template #default="{ row }">{{ row.count != null ? fmtNum(row.count) : '—' }}</template>
        </el-table-column>
        <el-table-column v-if="hasCalls" label="调用次数" width="100">
          <template #default="{ row }">{{ row.calls != null ? fmtNum(row.calls) : '—' }}</template>
        </el-table-column>
        <el-table-column v-if="hasTokens" label="词元量（输入/输出）" min-width="170">
          <template #default="{ row }">
            {{ row.totalTokens != null ? fmtNum(row.totalTokens) : '未知' }}
            <div class="text-muted">
              {{ row.promptTokens != null ? fmtNum(row.promptTokens) : '—' }} /
              {{ row.completionTokens != null ? fmtNum(row.completionTokens) : '—' }}
            </div>
          </template>
        </el-table-column>
        <el-table-column v-if="hasCost" label="费用估算" width="110">
          <template #default="{ row }">{{ row.cost != null ? fmtCost(row.cost) : '未知' }}</template>
        </el-table-column>
        <el-table-column v-if="hasLatency" label="平均耗时" width="110">
          <template #default="{ row }">{{ row.avgLatencyMs != null ? fmtLatency(row.avgLatencyMs) : '—' }}</template>
        </el-table-column>
        <el-table-column v-if="hasFailure" label="失败率" width="90">
          <template #default="{ row }">
            <el-tag
              v-if="row.failureRate != null"
              size="small"
              :type="failurePercent(row.failureRate) > 20 ? 'danger' : failurePercent(row.failureRate) > 0 ? 'warning' : 'success'"
            >
              {{ failurePercent(row.failureRate).toFixed(1) }}%
            </el-tag>
            <span v-else class="text-muted">—</span>
          </template>
        </el-table-column>
        <el-table-column v-if="hasLastUsed" label="最近使用" width="165">
          <template #default="{ row }">{{ row.lastUsedAt ? fmtTime(row.lastUsedAt) : '—' }}</template>
        </el-table-column>
      </el-table>
    </div>
    <EmptyHint v-else :text="emptyText" />
  </div>
</template>

<script setup lang="ts">
import { computed } from 'vue'
import { fmtCost, fmtNum, fmtTime } from '../format'
import {
  normalizeModelSummary,
  pickModelSummary,
  summarizeCalls,
  type ModelSummaryRow,
} from '../modelAttribution'
import EmptyHint from './EmptyHint.vue'

/**
 * 汇总层：按模型汇总调用次数/词元/费用/平均耗时/失败率，
 * 或展示本篇（项目/短故事）的模型构成。防御式读取后端
 * model_summary / model_composition；无汇总时可由 llm_calls 前端聚合。
 */
const props = withDefaults(
  defineProps<{
    /** 直接传 model_summary / model_composition / by_model */
    summary?: any
    /** 或传业务对象，从其汇总字段读取 */
    source?: any
    /** 无后端汇总时的兜底聚合来源（任务 llm_calls） */
    calls?: any[]
    title?: string
    subtitle?: string
    showEmpty?: boolean
    emptyText?: string
  }>(),
  {
    summary: undefined,
    source: undefined,
    calls: undefined,
    title: '',
    subtitle: '',
    showEmpty: false,
    emptyText: '暂无模型汇总数据',
  },
)

const rows = computed<ModelSummaryRow[]>(() => {
  const direct = normalizeModelSummary(props.summary)
  if (direct.length) return direct
  const fromSource = pickModelSummary(props.source)
  if (fromSource.length) return fromSource
  return summarizeCalls(props.calls)
})

const has = (key: keyof ModelSummaryRow) => computed(() => rows.value.some((r) => r[key] != null))
const hasShare = has('share')
const hasCount = has('count')
const hasCalls = has('calls')
const hasTokens = computed(() =>
  rows.value.some((r) => r.totalTokens != null || r.promptTokens != null || r.completionTokens != null),
)
const hasCost = has('cost')
const hasLatency = has('avgLatencyMs')
const hasFailure = has('failureRate')
const hasLastUsed = computed(() => rows.value.some((r) => r.lastUsedAt))

function sharePercent(v: number): number {
  const p = v <= 1 ? v * 100 : v
  return Math.min(100, Math.max(0, p))
}

function failurePercent(v: number): number {
  return v <= 1 ? v * 100 : v
}

function fmtLatency(ms: number): string {
  if (ms >= 1000) return `${(ms / 1000).toFixed(ms >= 10000 ? 0 : 1)} 秒`
  return `${fmtNum(ms)} 毫秒`
}
</script>

<style scoped>
.nf-model-summary {
  max-width: 100%;
}

.nf-model-summary-name {
  font-weight: 600;
  word-break: break-all;
}

.nf-model-summary-flag {
  display: inline-block;
  margin-left: 6px;
  padding: 0 5px;
  border-radius: 4px;
  background: #fdf6ec;
  color: #b88230;
  font-size: 11px;
  line-height: 1.6;
  white-space: nowrap;
}
</style>
