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
  PENDING: { type: 'info', label: '待处理' },
  RUNNING: { type: 'primary', label: '进行中' },
  REVIEWING: { type: 'warning', label: '审查中' },
  REVISING: { type: 'warning', label: '修订中' },
  APPROVED: { type: 'success', label: '已通过' },
  ARCHIVED: { type: 'info', label: '已归档' },
  PUBLISH_PENDING: { type: 'warning', label: '待发布' },
  PUBLISHED: { type: 'success', label: '已发布' },
  FAILED: { type: 'danger', label: '失败' },
  QUARANTINED: { type: 'danger', label: '隔离' },
  // 项目状态
  draft: { type: 'info', label: '草稿' },
  planning: { type: 'primary', label: '策划中' },
  writing: { type: 'primary', label: '创作中' },
  archived: { type: 'info', label: '已归档' },
  published: { type: 'success', label: '已发布' },
  // 选题状态
  candidate: { type: 'info', label: '候选' },
  shortlisted: { type: 'success', label: '入围' },
  adopted: { type: 'primary', label: '已采用' },
  rejected: { type: 'info', label: '未入选' },
  // 剧情 / 计划 / 伏笔
  active: { type: 'primary', label: '进行中' },
  completed: { type: 'success', label: '已完成' },
  paused: { type: 'info', label: '已暂停' },
  planned: { type: 'info', label: '已计划' },
  written: { type: 'primary', label: '已创作' },
  open: { type: 'warning', label: '未回收' },
  resolved: { type: 'success', label: '已回收' },
  planted: { type: 'info', label: '已埋设' },
  in_progress: { type: 'primary', label: '推进中' },
  revised: { type: 'primary', label: '已修订' },
  done: { type: 'success', label: '已完成' },
  success: { type: 'success', label: '成功' },
  failed: { type: 'danger', label: '失败' },
  error: { type: 'danger', label: '出错' },
  // 日志级别
  INFO: { type: 'info', label: '信息' },
  WARNING: { type: 'warning', label: '警告' },
  ERROR: { type: 'danger', label: '错误' },
  // 风险等级
  low: { type: 'success', label: '低风险' },
  medium: { type: 'warning', label: '中风险' },
  high: { type: 'danger', label: '高风险' },
  unknown: { type: 'info', label: '未知' },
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
