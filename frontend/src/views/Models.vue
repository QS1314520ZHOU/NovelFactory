<template>
  <div>
    <PageHeader
      title="模型管理"
      description="模型配置、能力探测、健康检查与任务类型模型分配；「配置分配」是预先指定的模型，「实际使用」是真实调用记录，两者分开看；API Key 仅加密保存，界面永不显示明文"
    >
      <template #actions>
        <el-button type="primary" @click="openCreate">新增模型</el-button>
        <el-button :loading="loading" @click="load">刷新</el-button>
      </template>
    </PageHeader>

    <el-tabs v-model="tab" @tab-change="onTab">
      <el-tab-pane label="模型列表" name="models">
        <div class="nf-card" v-loading="loading">
          <el-table :data="models" empty-text="暂无模型配置" max-height="420">
            <el-table-column label="名称" min-width="150" show-overflow-tooltip>
              <template #default="{ row }">
                <b>{{ row.name }}</b>
                <el-tag size="small" :type="row.role === 'backup' ? 'warning' : 'success'" style="margin-left: 6px">
                  {{ labelOf(MODEL_ROLE_LABELS, row.role || 'primary') }}模型
                </el-tag>
                <el-tag v-if="row.is_default" size="small" type="warning" style="margin-left: 4px">默认</el-tag>
              </template>
            </el-table-column>
            <el-table-column label="模型" min-width="160" show-overflow-tooltip>
              <template #default="{ row }">
                {{ row.model_name }}
                <div class="text-muted">{{ labelOf(PROVIDER_LABELS, row.provider_type) }}</div>
              </template>
            </el-table-column>
            <el-table-column label="接口地址" min-width="180" show-overflow-tooltip>
              <template #default="{ row }">{{ row.base_url }}</template>
            </el-table-column>
            <el-table-column label="密钥" width="130">
              <template #default="{ row }">
                <el-tag size="small" :type="row.has_api_key ? 'success' : 'danger'">
                  {{ row.has_api_key ? row.api_key_mask || '已配置' : '未配置' }}
                </el-tag>
              </template>
            </el-table-column>
            <el-table-column label="启用" width="80">
              <template #default="{ row }">
                <el-switch :model-value="row.enabled" :disabled="!!actingKey" @change="toggleEnabled(row)" />
              </template>
            </el-table-column>
            <el-table-column label="健康" width="110">
              <template #default="{ row }"><StatusTag :value="row.health_status" /></template>
            </el-table-column>
            <el-table-column label="配置分配" min-width="190">
              <template #default="{ row }">
                <template v-if="assignedTasks(row).length">
                  <el-tag v-for="t in assignedTasks(row)" :key="t" size="small" style="margin: 2px 4px 2px 0">
                    {{ labelOf(TASK_TYPE_LABELS, t) }}
                  </el-tag>
                </template>
                <span v-else class="text-muted">{{ row.is_default ? '默认模型（未指定任务跟随它）' : '未被分配任务' }}</span>
              </template>
            </el-table-column>
            <el-table-column label="实际使用" min-width="190">
              <template #default="{ row }">
                <template v-if="actualUsage(row)">
                  {{ fmtNum(actualUsage(row).calls) }} 次调用
                  <span class="text-muted">· {{ fmtCost(actualUsage(row).cost) }}</span>
                  <div class="text-muted">
                    最近使用 {{ actualUsage(row).lastUsedAt ? fmtTime(actualUsage(row).lastUsedAt) : '未记录' }}
                    <span v-if="actualUsage(row).failureRate != null"> · 失败率 {{ actualUsage(row).failureRate.toFixed(1) }}%</span>
                    <span v-if="actualUsage(row).fallbackCalls"> · 备用切换 {{ fmtNum(actualUsage(row).fallbackCalls) }} 次</span>
                  </div>
                </template>
                <span v-else class="text-muted">暂无实际调用记录</span>
              </template>
            </el-table-column>
            <el-table-column label="上下文/输出" width="130">
              <template #default="{ row }">
                {{ fmtNum(row.context_length) }} / {{ fmtNum(row.max_output_tokens) }}
              </template>
            </el-table-column>
            <el-table-column label="操作" width="320" fixed="right">
              <template #default="{ row }">
                <el-button size="small" type="primary" text :disabled="!!actingKey" @click="openEdit(row)">编辑</el-button>
                <el-button size="small" text :disabled="!!actingKey" :loading="actingKey === row._id + ':probe'" @click="probe(row)">探测</el-button>
                <el-button size="small" text :disabled="!!actingKey" :loading="actingKey === row._id + ':health'" @click="health(row)">体检</el-button>
                <el-button size="small" text :disabled="row.is_default || !!actingKey" :loading="actingKey === row._id + ':default'" @click="makeDefault(row)">设为默认</el-button>
                <el-popconfirm title="确定删除该模型配置？" @confirm="remove(row)">
                  <template #reference><el-button size="small" type="danger" text :disabled="!!actingKey" :loading="actingKey === row._id + ':remove'">删除</el-button></template>
                </el-popconfirm>
              </template>
            </el-table-column>
          </el-table>
        </div>
      </el-tab-pane>

      <el-tab-pane label="任务模型分配" name="assignments">
        <div class="nf-card">
          <div class="nf-card-title">
            <span>配置分配：每个任务类型可指定模型，留空表示“跟随默认”；实际使用以真实调用记录为准，备用切换时两者会不一致</span>
            <el-button size="small" type="primary" :loading="assignSaving" @click="saveAssignments">保存分配</el-button>
          </div>
          <el-table :data="taskTypes" size="small" max-height="420">
            <el-table-column label="任务类型" prop="label" min-width="220" />
            <el-table-column label="配置分配模型" min-width="260">
              <template #default="{ row }">
                <el-select v-model="assignments[row.key]" clearable placeholder="跟随默认" style="width: 100%">
                  <el-option
                    v-for="m in models"
                    :key="m._id"
                    :label="`${m.name}（${m.model_name}）· ${labelOf(MODEL_ROLE_LABELS, m.role || 'primary')}`"
                    :value="m._id"
                  />
                </el-select>
                <div v-if="assignedModel(row.key)" class="text-muted" style="margin-top: 4px">
                  {{ assignedModel(row.key).model_name }} ·
                  {{ labelOf(MODEL_ROLE_LABELS, assignedModel(row.key).role || 'primary') }}模型
                  <span v-if="assignedModel(row.key).is_default">· 默认</span>
                </div>
                <div v-else class="text-muted" style="margin-top: 4px">跟随默认模型</div>
              </template>
            </el-table-column>
            <el-table-column label="实际使用" min-width="230">
              <template #default="{ row }">
                <template v-if="assignmentActual(row.key)">
                  <ModelBadge
                    v-if="assignmentActual(row.key).attribution"
                    :attribution="assignmentActual(row.key).attribution"
                    label=""
                  />
                  <div class="text-muted">
                    <span v-if="assignmentActual(row.key).calls != null">{{ fmtNum(assignmentActual(row.key).calls) }} 次调用</span>
                    <span v-if="assignmentActual(row.key).cost != null"> · {{ fmtCost(assignmentActual(row.key).cost) }}</span>
                    <span v-if="assignmentActual(row.key).lastUsedAt"> · 最近 {{ fmtTime(assignmentActual(row.key).lastUsedAt) }}</span>
                  </div>
                </template>
                <span v-else class="text-muted">暂无实际调用记录</span>
              </template>
            </el-table-column>
          </el-table>

          <div class="nf-card-title mt-12">默认模型</div>
          <el-select v-model="defaultModelId" clearable placeholder="选择默认模型" style="width: 320px">
            <el-option v-for="m in models" :key="m._id" :label="`${m.name}（${m.model_name}）`" :value="m._id" />
          </el-select>
        </div>
      </el-tab-pane>
    </el-tabs>

    <!-- 新增/编辑模型 -->
    <el-dialog v-model="formVisible" :title="form._id ? '编辑模型配置' : '新增模型配置'" width="min(720px, 94vw)">
      <el-form label-width="130px">
        <el-row :gutter="12">
          <el-col :span="12">
            <el-form-item label="名称" required><el-input v-model="form.name" maxlength="40" /></el-form-item>
          </el-col>
          <el-col :span="12">
            <el-form-item label="提供商类型">
              <el-select v-model="form.provider_type" style="width: 100%">
                <el-option v-for="p in providerTypes" :key="p.value" :label="p.label" :value="p.value" />
              </el-select>
            </el-form-item>
          </el-col>
          <el-col :span="24">
            <el-form-item label="接口地址" required>
              <el-input v-model="form.base_url" maxlength="500" placeholder="https://api.example.com/v1" />
            </el-form-item>
          </el-col>
          <el-col :span="24">
            <el-form-item label="模型名" required><el-input v-model="form.model_name" maxlength="200" /></el-form-item>
          </el-col>
          <el-col :span="24">
            <el-form-item :label="form._id ? 'API Key（留空不修改）' : 'API Key'" :required="!form._id">
              <el-input
                v-model="form.api_key"
                type="password"
                show-password
                autocomplete="new-password"
                placeholder="仅加密保存，界面不显示明文"
                @input="keyTouched = true"
              />
            </el-form-item>
          </el-col>
          <el-col v-if="form._id" :span="24">
            <el-form-item label="清除密钥">
              <el-switch v-model="form.clear_api_key" active-text="保存时清除已存密钥" />
            </el-form-item>
          </el-col>
          <el-col :span="12">
            <el-form-item label="上下文长度（1024-2000000）"><el-input-number v-model="form.context_length" :min="1024" :max="2000000" style="width: 100%" /></el-form-item>
          </el-col>
          <el-col :span="12">
            <el-form-item label="最大输出（1-128000）"><el-input-number v-model="form.max_output_tokens" :min="1" :max="128000" style="width: 100%" /></el-form-item>
          </el-col>
          <el-col :span="12">
            <el-form-item label="输入单价（每千词元，0-1000）"><el-input-number v-model="form.input_cost_per_1k" :min="0" :max="1000" :step="0.1" style="width: 100%" /></el-form-item>
          </el-col>
          <el-col :span="12">
            <el-form-item label="输出单价（每千词元，0-1000）"><el-input-number v-model="form.output_cost_per_1k" :min="0" :max="1000" :step="0.1" style="width: 100%" /></el-form-item>
          </el-col>
          <el-col :span="12">
            <el-form-item label="超时(秒，1-3600)"><el-input-number v-model="form.timeout_seconds" :min="1" :max="3600" style="width: 100%" /></el-form-item>
          </el-col>
          <el-col :span="12">
            <el-form-item label="思考模式">
              <el-select v-model="form.thinking_mode" style="width: 100%">
                <el-option label="自动（MiMo 默认关闭思考）" value="auto" />
                <el-option label="关闭思考" value="disabled" />
                <el-option label="开启思考" value="enabled" />
              </el-select>
            </el-form-item>
          </el-col>
          <el-col :span="12">
            <el-form-item label="推理强度">
              <el-select v-model="form.reasoning_effort" style="width: 100%">
                <el-option label="不指定（网关默认）" value="" />
                <el-option label="关闭（none，推荐用于 vLLM/Adaption 等）" value="none" />
                <el-option label="低（low）" value="low" />
                <el-option label="中（medium）" value="medium" />
                <el-option label="高（high）" value="high" />
              </el-select>
            </el-form-item>
          </el-col>
          <el-col :span="12">
            <el-form-item label="最大重试"><el-input-number v-model="form.max_retries" :min="0" :max="5" style="width: 100%" /></el-form-item>
          </el-col>
          <el-col :span="12">
            <el-form-item label="优先级（-100 到 1000）"><el-input-number v-model="form.priority" :min="-100" :max="1000" style="width: 100%" /></el-form-item>
          </el-col>
          <el-col :span="12">
            <el-form-item label="角色">
              <el-select v-model="form.role" style="width: 100%">
                <el-option label="主用" value="primary" />
                <el-option label="备用" value="backup" />
              </el-select>
            </el-form-item>
          </el-col>
          <el-col :span="12">
            <el-form-item label="启用"><el-switch v-model="form.enabled" /></el-form-item>
          </el-col>
          <el-col :span="12">
            <el-form-item label="设为默认"><el-switch v-model="form.is_default" /></el-form-item>
          </el-col>
        </el-row>
      </el-form>
      <div class="text-muted">系统不会显示已保存的密钥明文；提交后输入框内容会立即清空。思考模式「自动」对 MiMo 默认关闭思考（防思考耗尽输出额度返回空正文），其他模型不下发该参数；「推理强度」是 OpenAI 兼容 reasoning_effort 参数，vLLM 类网关（如 Adaption）建议设为「关闭（none）」，否则思考 token 可能占满输出额度导致正文为空；存量模型超时不随新默认值改变。</div>
      <template #footer>
        <el-button @click="formVisible = false">取消</el-button>
        <el-button type="primary" :loading="saving" @click="save">保存</el-button>
      </template>
    </el-dialog>

    <!-- 探测/体检结果 -->
    <el-dialog v-model="resultVisible" :title="resultTitle" width="min(620px, 94vw)">
      <template v-if="result">
        <el-descriptions :column="2" border size="small">
          <template v-for="(v, k) in result" :key="k">
            <el-descriptions-item :label="labelOf(FIELD_LABELS, String(k))">
              <el-tag v-if="typeof v === 'boolean'" size="small" :type="v ? 'success' : 'danger'">{{ v ? '支持/正常' : '不支持/异常' }}</el-tag>
              <JsonBlock v-else-if="v !== null && typeof v === 'object'" :value="v" />
              <span v-else>{{ v ?? '—' }}</span>
            </el-descriptions-item>
          </template>
        </el-descriptions>
      </template>
    </el-dialog>
  </div>
</template>

<script setup lang="ts">
import { onMounted, reactive, ref } from 'vue'
import { ElMessage } from 'element-plus'
import { del, get, post, put } from '../api'
import { fmtCost, fmtNum, fmtTime } from '../format'
import { labelOf, FIELD_LABELS, MODEL_ROLE_LABELS, PROVIDER_LABELS, TASK_TYPE_LABELS } from '../labels'
import PageHeader from '../components/PageHeader.vue'
import StatusTag from '../components/StatusTag.vue'
import JsonBlock from '../components/JsonBlock.vue'
import ModelBadge from '../components/ModelBadge.vue'

const loading = ref(false)
const tab = ref('models')
const models = ref<any[]>([])
const taskTypes = ref<any[]>([])
const providerTypes = ref<{ value: string; label: string }[]>([])
const assignments = ref<Record<string, string>>({})
/** 后端 assignments 原始形状（值可能是模型 id，也可能是含实际使用的对象） */
const assignmentsRaw = ref<any>({})
/** 后端 actual_usage 原始形状（按模型或按任务类型，防御式读取） */
const actualUsageRaw = ref<any>(null)
const defaultModelId = ref('')
const assignSaving = ref(false)

const formVisible = ref(false)
const saving = ref(false)
const keyTouched = ref(false)
const form = reactive<any>({})

const actingKey = ref('')
const resultVisible = ref(false)
const resultTitle = ref('')
const result = ref<any>(null)

function onTab() {
  if (tab.value === 'assignments') return
}

async function load() {
  loading.value = true
  try {
    const data: any = await get('/api/models')
    models.value = data?.items || []
    taskTypes.value = data?.task_types || []
    providerTypes.value = data?.provider_types || []
    assignmentsRaw.value = data?.assignments || {}
    assignments.value = normalizeAssignments(data?.assignments)
    actualUsageRaw.value = data?.actual_usage ?? null
    defaultModelId.value = data?.default_model_id || ''
  } catch (e) {
    /* 拦截器已提示 */
  } finally {
    loading.value = false
  }
}

/** assignments 值防御式归一为模型 id（字符串 / {model_config_id|model_id|id} / {model:{_id}}） */
function assignmentModelId(v: any): string {
  if (!v) return ''
  if (typeof v === 'string') return v
  return String(v.model_config_id || v.model_id || v.id || v._id || v.model?._id || v.model?.id || '')
}

function normalizeAssignments(raw: any): Record<string, string> {
  const out: Record<string, string> = {}
  if (raw && typeof raw === 'object') {
    for (const [k, v] of Object.entries(raw)) {
      const id = assignmentModelId(v)
      if (id) out[k] = id
    }
  }
  return out
}

function assignedModel(taskKey: string): any {
  const id = assignments.value[taskKey]
  return models.value.find((m: any) => m._id === id) || null
}

/** 该模型被配置分配到的任务类型 */
function assignedTasks(model: any): string[] {
  const fromRow = model?.configured_for || model?.assignments || model?.assigned_task_types || model?.task_types
  if (Array.isArray(fromRow) && fromRow.length) {
    return fromRow.map((t: any) => (typeof t === 'string' ? t : t?.task_type || t?.key || '')).filter(Boolean)
  }
  return Object.entries(assignments.value)
    .filter(([, id]) => id === model?._id)
    .map(([k]) => k)
}

interface ActualUsage {
  calls: number | null
  cost: number | null
  lastUsedAt: string
  failureRate: number | null
  fallbackCalls: number | null
  attribution: any
}

function toActualUsage(raw: any): ActualUsage | null {
  if (!raw || typeof raw !== 'object') return null
  const num = (v: any) => (v == null || v === '' || isNaN(Number(v)) ? null : Number(v))
  const calls = num(raw.calls ?? raw.call_count ?? raw.total_calls ?? raw.count)
  const failed = num(raw.failed_calls ?? raw.failures ?? raw.failed)
  let failureRate = num(raw.failure_rate ?? raw.fail_rate)
  if (failureRate != null && failureRate <= 1) failureRate *= 100
  if (failureRate == null && failed != null && calls) failureRate = (failed / calls) * 100
  const attribution =
    raw.model_attribution ||
    (raw.model_name || raw.model_display_name
      ? {
          model_name: raw.model_name,
          model_display_name: raw.model_display_name,
          provider_label: raw.provider_label,
          fallback_used: raw.fallback_used,
          recorded: raw.recorded,
        }
      : null)
  if (!attribution && (calls == null || calls === 0)) return null
  return {
    calls,
    cost: num(raw.cost ?? raw.total_cost ?? raw.estimated_cost),
    lastUsedAt: String(raw.last_used_at || raw.last_called_at || raw.latest_at || raw.last_call_at || raw.recent_used_at || ''),
    failureRate,
    fallbackCalls: num(raw.fallback_calls ?? raw.fallback_count),
    attribution,
  }
}

/** 每模型实际使用：行内 actual_usage/usage 优先，其次顶层 actual_usage 按 id/模型名查 */
function actualUsage(model: any): ActualUsage | null {
  const own = toActualUsage(model?.actual_usage) || toActualUsage(model?.usage)
  if (own) return own
  const top = actualUsageRaw.value
  if (Array.isArray(top)) {
    const hit = top.find(
      (x: any) =>
        x?.model_config_id === model?._id || x?.model_id === model?._id || x?._id === model?._id ||
        x?.model_name === model?.model_name,
    )
    return toActualUsage(hit)
  }
  if (top && typeof top === 'object') {
    return toActualUsage(top[model?._id] || top[model?.model_name] || top.by_model?.[model?.model_name])
  }
  return null
}

/** 每任务类型实际使用：assignments 原始对象内嵌、或顶层 actual_usage 按任务查 */
function assignmentActual(taskKey: string): ActualUsage | null {
  const rawAssign = assignmentsRaw.value?.[taskKey]
  if (rawAssign && typeof rawAssign === 'object') {
    const hit = toActualUsage(rawAssign.actual_usage) || toActualUsage(rawAssign.usage)
    if (hit) return hit
  }
  const top = actualUsageRaw.value
  if (Array.isArray(top)) {
    return toActualUsage(top.find((x: any) => x?.task_type === taskKey || x?.key === taskKey))
  }
  if (top && typeof top === 'object') {
    return (
      toActualUsage(top[taskKey]) ||
      toActualUsage(top.by_task_type?.[taskKey]) ||
      toActualUsage(top.by_task?.[taskKey])
    )
  }
  return null
}

function baseForm() {
  return {
    _id: undefined,
    name: '',
    provider_type: 'openai_compatible',
    base_url: '',
    model_name: '',
    api_key: '',
    clear_api_key: false,
    context_length: 32768,
    max_output_tokens: 4096,
    input_cost_per_1k: 0,
    output_cost_per_1k: 0,
    timeout_seconds: 300,
    thinking_mode: 'auto',
    reasoning_effort: '',
    max_retries: 1,
    enabled: true,
    is_default: false,
    priority: 100,
    role: 'primary',
  }
}

function openCreate() {
  Object.assign(form, baseForm())
  formVisible.value = true
}

function openEdit(row: any) {
  Object.assign(form, baseForm(), {
    _id: row._id,
    name: row.name || '',
    provider_type: row.provider_type || 'openai_compatible',
    base_url: row.base_url || '',
    model_name: row.model_name || '',
    context_length: row.context_length ?? 32768,
    max_output_tokens: row.max_output_tokens ?? 4096,
    input_cost_per_1k: row.input_cost_per_1k ?? 0,
    output_cost_per_1k: row.output_cost_per_1k ?? 0,
    timeout_seconds: row.timeout_seconds ?? 300,
    thinking_mode: row.thinking_mode || 'auto',
    reasoning_effort: row.reasoning_effort || '',
    max_retries: row.max_retries ?? 1,
    enabled: row.enabled !== false,
    is_default: !!row.is_default,
    priority: row.priority ?? 100,
    role: row.role || 'primary',
  })
  formVisible.value = true
}

async function save() {
  if (saving.value) return
  if (!String(form.name || '').trim()) { ElMessage.warning('请填写名称'); return }
  if (!String(form.base_url || '').trim()) { ElMessage.warning('请填写接口地址'); return }
  if (!String(form.model_name || '').trim()) { ElMessage.warning('请填写模型名'); return }
  if (!form._id && !String(form.api_key || '').trim()) { ElMessage.warning('请填写 API Key'); return }
  const body: any = {
    name: form.name,
    provider_type: form.provider_type,
    base_url: form.base_url,
    model_name: form.model_name,
    context_length: form.context_length,
    max_output_tokens: form.max_output_tokens,
    input_cost_per_1k: form.input_cost_per_1k,
    output_cost_per_1k: form.output_cost_per_1k,
    timeout_seconds: form.timeout_seconds,
    thinking_mode: form.thinking_mode || 'auto',
    reasoning_effort: form.reasoning_effort || '',
    max_retries: form.max_retries,
    enabled: form.enabled,
    is_default: form.is_default,
    priority: form.priority,
    role: form.role,
  }
  saving.value = true
  try {
    if (form._id) {
      body.api_key = form.api_key || undefined
      body.clear_api_key = !!form.clear_api_key
      await put(`/api/models/${form._id}`, body)
    } else {
      body.api_key = form.api_key
      await post('/api/models', body)
    }
    ElMessage.success('模型配置已保存，API Key 已加密')
    formVisible.value = false
    form.api_key = ''
    keyTouched.value = false
    load()
  } catch (e) {
    /* 拦截器已提示 */
  } finally {
    saving.value = false
    // 提交后立即清空密码框，避免明文残留
    form.api_key = ''
  }
}

async function runRowAction(row: any, action: string, fn: () => Promise<void>) {
  if (actingKey.value) return
  actingKey.value = `${row._id}:${action}`
  try { await fn() } catch (e) { /* 拦截器已提示 */ } finally { actingKey.value = '' }
}

async function remove(row: any) {
  await runRowAction(row, 'remove', async () => {
    await del(`/api/models/${row._id}`)
    ElMessage.success('模型配置已删除')
    load()
  })
}

async function toggleEnabled(row: any) {
  await runRowAction(row, 'toggle', async () => {
    await put(`/api/models/${row._id}`, { enabled: !row.enabled })
    ElMessage.success('已更新启用状态')
    load()
  })
}

async function makeDefault(row: any) {
  await runRowAction(row, 'default', async () => {
    await put(`/api/models/${row._id}`, { is_default: true })
    ElMessage.success('已设为默认模型')
    load()
  })
}

async function probe(row: any) {
  await runRowAction(row, 'probe', async () => {
    result.value = await post(`/api/models/${row._id}/probe`)
    resultTitle.value = `能力探测 · ${row.name}`
    resultVisible.value = true
  })
}

async function health(row: any) {
  await runRowAction(row, 'health', async () => {
    result.value = await post(`/api/models/${row._id}/health`)
    resultTitle.value = `健康检查 · ${row.name}`
    resultVisible.value = true
  })
}

async function saveAssignments() {
  if (assignSaving.value) return
  assignSaving.value = true
  try {
    await put('/api/models/assignments', {
      assignments: assignments.value,
      default_model_id: defaultModelId.value || null,
    })
    ElMessage.success('模型分配已保存')
    load()
  } catch (e) {
    /* 拦截器已提示 */
  } finally {
    assignSaving.value = false
  }
}

onMounted(load)
</script>
