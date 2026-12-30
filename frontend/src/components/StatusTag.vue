<template>
  <el-tag :type="tagType" :effect="effect" size="small">{{ label }}</el-tag>
</template>

<script setup lang="ts">
import { computed } from 'vue'

const props = withDefaults(
  defineProps<{
    value: any
    effect?: 'light' | 'dark' | 'plain'
  }>(),
  { effect: 'light' },
)

/** 状态 → Element Plus 标签类型（颜色）映射，未匹配时使用默认 */
const STATUS_MAP: Record<string, { type: 'primary' | 'success' | 'warning' | 'info' | 'danger'; label: string }> = {
  // 任务 / 章节状态
  PENDING: { type: 'info', label: 'PENDING 待处理' },
  RUNNING: { type: 'primary', label: 'RUNNING 进行中' },
  REVIEWING: { type: 'warning', label: 'REVIEWING 审查中' },
  REVISING: { type: 'warning', label: 'REVISING 修订中' },
  APPROVED: { type: 'success', label: 'APPROVED 已通过' },
  ARCHIVED: { type: 'info', label: 'ARCHIVED 已归档' },
  PUBLISH_PENDING: { type: 'warning', label: 'PUBLISH_PENDING 待发布' },
  PUBLISHED: { type: 'success', label: 'PUBLISHED 已发布' },
  FAILED: { type: 'danger', label: 'FAILED 失败' },
  QUARANTINED: { type: 'danger', label: 'QUARANTINED 隔离' },
  // 项目状态
  draft: { type: 'info', label: 'draft 草稿' },
  planning: { type: 'primary', label: 'planning 策划中' },
  writing: { type: 'primary', label: 'writing 创作中' },
  archived: { type: 'info', label: 'archived 已归档' },
  published: { type: 'success', label: 'published 已发布' },
  // 选题状态
  candidate: { type: 'info', label: 'candidate 候选' },
  shortlisted: { type: 'success', label: 'shortlisted 入围' },
  adopted: { type: 'primary', label: 'adopted 已采用' },
  rejected: { type: 'info', label: 'rejected 未入选' },
  // 剧情 / 计划 / 伏笔
  active: { type: 'primary', label: 'active 进行中' },
  completed: { type: 'success', label: 'completed 已完成' },
  paused: { type: 'info', label: 'paused 已暂停' },
  planned: { type: 'info', label: 'planned 已计划' },
  written: { type: 'primary', label: 'written 已创作' },
  open: { type: 'warning', label: 'open 未回收' },
  resolved: { type: 'success', label: 'resolved 已回收' },
  planted: { type: 'info', label: 'planted 已埋设' },
  // 日志级别
  INFO: { type: 'info', label: 'INFO' },
  WARNING: { type: 'warning', label: 'WARNING' },
  ERROR: { type: 'danger', label: 'ERROR' },
  // 风险等级
  low: { type: 'success', label: 'low 低风险' },
  medium: { type: 'warning', label: 'medium 中风险' },
  high: { type: 'danger', label: 'high 高风险' },
  unknown: { type: 'info', label: 'unknown 未知' },
  无: { type: 'success', label: '无风险' },
  低: { type: 'success', label: '低风险' },
  中: { type: 'warning', label: '中风险' },
  高: { type: 'danger', label: '高风险' },
}

const tagType = computed<'primary' | 'success' | 'warning' | 'info' | 'danger'>(() => {
  const v = props.value
  if (v === true) return 'success'
  if (v === false) return 'danger'
  if (v == null || v === '') return 'info'
  const m = STATUS_MAP[String(v)]
  return m ? m.type : 'info'
})

const label = computed(() => {
  const v = props.value
  if (v === true) return '通过'
  if (v === false) return '未通过'
  if (v == null || v === '') return '—'
  const m = STATUS_MAP[String(v)]
  return m ? m.label : String(v)
})
</script>
