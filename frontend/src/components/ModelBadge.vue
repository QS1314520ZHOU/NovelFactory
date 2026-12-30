<template>
  <span v-if="visible" class="nf-model-badge-wrap">
    <el-popover
      v-if="norm && norm.recorded"
      trigger="click"
      placement="bottom-start"
      :width="340"
      popper-class="nf-model-popover"
    >
      <template #reference>
        <button type="button" class="nf-model-badge" :title="titleText">
          <span v-if="prefixText" class="nf-model-badge-prefix">{{ prefixText }} ·</span>
          <span class="nf-model-badge-names">{{ norm.names.join(' + ') }}</span>
          <span v-if="norm.fallbackUsed" class="nf-model-badge-flag is-fallback">备用模型</span>
          <span v-else class="nf-model-badge-flag is-primary">主用</span>
          <span v-if="norm.derived" class="nf-model-badge-flag is-derived">推导</span>
        </button>
      </template>
      <div class="nf-model-detail">
        <div class="nf-model-detail-title">{{ prefixText || '模型' }} · {{ norm.names.join(' + ') }}</div>
        <div v-if="norm.derived" class="nf-model-detail-note">据用量记录推导</div>
        <dl>
          <template v-if="norm.agentLabel"><dt>角色</dt><dd>{{ norm.agentLabel }}</dd></template>
          <template v-if="norm.taskLabel"><dt>任务</dt><dd>{{ norm.taskLabel }}</dd></template>
          <template v-if="norm.stageLabel"><dt>阶段</dt><dd>{{ norm.stageLabel }}</dd></template>
          <template v-if="norm.models.length > 1">
            <dt>参与模型</dt>
            <dd>
              <div v-for="m in norm.models" :key="m.name">
                {{ m.name }}<span v-if="m.providerLabel" class="nf-model-detail-muted">（{{ m.providerLabel }}）</span>
                <span v-if="m.fallbackUsed" class="nf-model-badge-flag is-fallback">备用模型</span>
              </div>
            </dd>
          </template>
          <template v-if="norm.providerLabel"><dt>服务商</dt><dd>{{ norm.providerLabel }}</dd></template>
          <template v-if="norm.providerTypeLabel"><dt>接口类型</dt><dd>{{ norm.providerTypeLabel }}</dd></template>
          <template v-if="norm.fallbackUsed">
            <dt>主备</dt>
            <dd>备用模型{{ norm.fallbackFromName ? `（由 ${norm.fallbackFromName} 切换）` : '' }}</dd>
          </template>
          <template v-else><dt>主备</dt><dd>主用模型</dd></template>
          <template v-if="norm.thinkingLabel"><dt>思考模式</dt><dd>{{ norm.thinkingLabel }}</dd></template>
          <template v-if="norm.reasoningLabel"><dt>推理强度</dt><dd>{{ norm.reasoningLabel }}</dd></template>
          <template v-if="norm.thinkingDowngraded">
            <dt>去参重试</dt><dd>是（思考参数被降级后重试成功）</dd>
          </template>
          <template v-if="norm.attempts != null">
            <dt>重试</dt>
            <dd>{{ norm.attempts > 1 ? `重试过，共尝试 ${norm.attempts} 次` : '未重试（1 次成功）' }}</dd>
          </template>
          <template v-if="norm.callCount != null && norm.callCount > 1">
            <dt>调用次数</dt><dd>{{ norm.callCount }} 次</dd>
          </template>
          <template v-if="norm.promptTokens != null || norm.completionTokens != null || norm.totalTokens != null">
            <dt>词元量</dt>
            <dd>
              输入 {{ norm.promptTokens != null ? fmtNum(norm.promptTokens) : '未知' }} ·
              输出 {{ norm.completionTokens != null ? fmtNum(norm.completionTokens) : '未知' }}
              <span v-if="norm.totalTokens != null">· 合计 {{ fmtNum(norm.totalTokens) }}</span>
            </dd>
          </template>
          <template v-if="norm.latencyMs != null"><dt>耗时</dt><dd>{{ fmtLatency(norm.latencyMs) }}</dd></template>
          <template v-if="norm.cost != null">
            <dt>费用估算</dt><dd>{{ fmtCost(norm.cost) }}{{ norm.estimated ? '（估算）' : '' }}</dd>
          </template>
          <template v-if="norm.calledAt"><dt>调用时间</dt><dd>{{ fmtTime(norm.calledAt) }}</dd></template>
        </dl>
      </div>
    </el-popover>
    <span v-else class="nf-model-badge is-unrecorded" :title="unrecordedTitle">
      <span v-if="prefixText" class="nf-model-badge-prefix">{{ prefixText }} ·</span>
      <span>模型未记录</span>
    </span>
  </span>
</template>

<script setup lang="ts">
import { computed } from 'vue'
import { fmtCost, fmtNum, fmtTime } from '../format'
import {
  hasAttributionField,
  normalizeAttribution,
  pickAttribution,
} from '../modelAttribution'

/**
 * 「内容是哪个模型写的」徽标：一眼层只显角色 + 模型名 + 主/备标记，
 * 服务商/思考模式/词元/耗时/费用等详情点开看，不堆小字。
 * 只放在元数据区，绝不拼进正文与复制内容。
 */
const props = withDefaults(
  defineProps<{
    /** 直接传 model_attribution 对象 */
    attribution?: any
    /** 或传业务对象，组件防御式从其归属字段读取 */
    source?: any
    /** 指定归属字段名（优先于通用字段名） */
    fields?: string[]
    /** 前缀覆盖：不传=按角色自动，传 ''=不显前缀 */
    label?: string
    /** 无归属字段时也显示灰色「模型未记录」（版本/审查等必有归属的位置） */
    showMissing?: boolean
  }>(),
  { attribution: undefined, source: undefined, fields: undefined, label: undefined, showMissing: false },
)

const raw = computed(() => {
  if (props.attribution != null) return props.attribution
  return pickAttribution(props.source, props.fields)
})

const norm = computed(() => normalizeAttribution(raw.value))

const hasField = computed(
  () => props.attribution != null || hasAttributionField(props.source, props.fields) || raw.value != null,
)

const visible = computed(() => hasField.value || props.showMissing)

const prefixText = computed(() => {
  if (props.label !== undefined) return props.label
  return norm.value?.prefix || ''
})

function fmtLatency(ms: number): string {
  if (ms >= 1000) return `${(ms / 1000).toFixed(ms >= 10000 ? 0 : 1)} 秒`
  return `${fmtNum(ms)} 毫秒`
}

const titleText = computed(() => {
  const n = norm.value
  if (!n) return ''
  const parts = [
    prefixText.value ? `${prefixText.value} · ${n.names.join(' + ')}` : n.names.join(' + '),
    n.fallbackUsed ? '备用模型' : '主用模型',
  ]
  if (n.providerLabel) parts.push(`服务商 ${n.providerLabel}`)
  if (n.derived) parts.push('据用量记录推导')
  parts.push('点击查看详情')
  return parts.join(' · ')
})

const unrecordedTitle = computed(() =>
  norm.value?.derived ? '据用量记录推导仍无模型记录' : '该内容生成时未记录所用模型',
)
</script>

<style scoped>
.nf-model-badge-wrap {
  display: inline-flex;
  max-width: 100%;
  vertical-align: middle;
}

.nf-model-badge {
  display: inline-flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 4px 6px;
  max-width: 100%;
  padding: 2px 8px;
  border: 1px solid #c6e2ff;
  border-radius: 999px;
  background: #ecf5ff;
  color: #1d6fd1;
  font-size: 12px;
  line-height: 1.5;
  font-family: inherit;
  text-align: left;
  cursor: pointer;
  white-space: normal;
  word-break: break-all;
}

button.nf-model-badge:hover {
  background: #d9ecff;
}

.nf-model-badge.is-unrecorded {
  border-color: #e4e7ed;
  background: #f4f4f5;
  color: #909399;
  cursor: default;
}

.nf-model-badge-prefix {
  color: inherit;
  opacity: 0.75;
  white-space: nowrap;
}

.nf-model-badge-names {
  font-weight: 600;
  word-break: break-all;
}

.nf-model-badge-flag {
  display: inline-block;
  padding: 0 5px;
  border-radius: 4px;
  font-size: 11px;
  line-height: 1.6;
  white-space: nowrap;
}

.nf-model-badge-flag.is-primary {
  background: #e1f3d8;
  color: #529b2e;
}

.nf-model-badge-flag.is-fallback {
  background: #fdf6ec;
  color: #b88230;
}

.nf-model-badge-flag.is-derived {
  background: #f4f4f5;
  color: #909399;
}

.nf-model-detail {
  font-size: 13px;
  color: #2b3245;
  max-width: 100%;
}

.nf-model-detail-title {
  font-weight: 600;
  margin-bottom: 6px;
  word-break: break-all;
}

.nf-model-detail-note {
  color: #909399;
  font-size: 12px;
  margin-bottom: 6px;
}

.nf-model-detail dl {
  display: grid;
  grid-template-columns: 72px 1fr;
  gap: 4px 10px;
  margin: 0;
}

.nf-model-detail dt {
  color: #8a92a6;
  white-space: nowrap;
}

.nf-model-detail dd {
  margin: 0;
  word-break: break-word;
  min-width: 0;
}

.nf-model-detail-muted {
  color: #8a92a6;
}

:global(.nf-model-popover) {
  max-width: 92vw;
}
</style>
