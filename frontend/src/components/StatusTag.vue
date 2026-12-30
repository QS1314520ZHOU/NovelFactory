<template>
  <el-tag :type="tagType" :effect="effect" size="small">{{ label }}</el-tag>
</template>

<script setup lang="ts">
import { computed } from 'vue'
import { labelOf, LEVEL_LABELS, RISK_LABELS, STATUS_LABELS, type LabelMap } from '../labels'

const props = withDefaults(
  defineProps<{
    value: any
    effect?: 'light' | 'dark' | 'plain'
    /** 语境专属标签（如投稿状态 rejected=已退稿），优先于通用状态表 */
    labels?: LabelMap
  }>(),
  { effect: 'light', labels: undefined },
)

/** 只维护颜色映射；文案统一来自 labels.ts 单一数据源 */
const TYPE_MAP: Record<string, 'primary' | 'success' | 'warning' | 'info' | 'danger'> = {
  PENDING: 'info', RUNNING: 'primary', REVIEWING: 'warning', REVISING: 'warning',
  APPROVED: 'success', ARCHIVED: 'info', PUBLISH_PENDING: 'warning',
  PUBLISHED: 'success', FAILED: 'danger', QUARANTINED: 'danger',
  draft: 'info', planning: 'primary', writing: 'primary', archived: 'info',
  published: 'success', candidate: 'info', shortlisted: 'success',
  adopted: 'primary', rejected: 'info', active: 'primary', completed: 'success',
  paused: 'info', planned: 'info', written: 'primary', open: 'warning',
  resolved: 'success', planted: 'info', in_progress: 'primary',
  revised: 'primary', done: 'success', success: 'success', failed: 'danger',
  error: 'danger', blocked: 'danger', quarantined: 'danger', not_ready: 'info',
  ok: 'success', degraded: 'warning', healthy: 'success', unhealthy: 'danger',
  unknown: 'info', split_in: 'primary', split_out: 'primary',
  queued: 'info', generating: 'primary', reviewing: 'warning', revising: 'warning',
  ready: 'success', eliminated: 'danger', not_submitted: 'info', submitted: 'primary', signed: 'success',
  INFO: 'info', WARNING: 'warning', ERROR: 'danger',
  low: 'success', medium: 'warning', high: 'danger',
  无: 'success', 低: 'success', 中: 'warning', 高: 'danger',
}

const tagType = computed<'primary' | 'success' | 'warning' | 'info' | 'danger'>(() => {
  const v = props.value
  if (v === true) return 'success'
  if (v === false) return 'danger'
  if (v == null || v === '') return 'info'
  return TYPE_MAP[String(v)] || 'info'
})

const label = computed(() => {
  const v = props.value
  if (v === true) return '通过'
  if (v === false) return '未通过'
  if (v == null || v === '') return '—'
  const key = String(v)
  if (props.labels?.[key]) return labelOf(props.labels, key)
  if (STATUS_LABELS[key]) return labelOf(STATUS_LABELS, key)
  if (LEVEL_LABELS[key]) return labelOf(LEVEL_LABELS, key)
  if (RISK_LABELS[key]) return labelOf(RISK_LABELS, key)
  return key
})
</script>
