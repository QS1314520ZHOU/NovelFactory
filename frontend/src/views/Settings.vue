<template>
  <div>
    <PageHeader
      title="系统配置"
      description="运行参数、发布策略、数据库备份与存储路径"
    >
      <template #actions>
        <el-button :loading="loading" @click="load">刷新</el-button>
        <el-button type="primary" :loading="saving" :disabled="!loaded" @click="save">保存配置</el-button>
      </template>
    </PageHeader>

    <AnchorNav :items="[
      { id: 'nf-sec-schedule', label: '调度与并发' },
      { id: 'nf-sec-quality', label: '质量与成本' },
      { id: 'nf-sec-model', label: '模型与发布' },
      { id: 'nf-sec-backup', label: '备份与安全' },
      { id: 'nf-sec-guard', label: '分数趋势守卫' },
      { id: 'nf-sec-token', label: '访问令牌' },
      { id: 'nf-sec-all', label: '全部配置' },
    ]" />
    <div v-loading="loading">
      <div class="notice-banner">
        <b>自动发布不可用：</b>{{ publishPolicy?.note || '仅支持生成发布包与人工回填发布结果；不提供任何非官方自动发布能力。' }}
        （自动发布开关固定关闭，本界面不提供开启入口）
      </div>

      <div class="nf-grid-2">
        <div class="nf-card" id="nf-sec-schedule">
          <div class="nf-card-title">调度与并发</div>
          <el-form label-width="200px" size="default">
            <el-form-item label="全局并发任务数（1-16）">
              <el-input-number v-model="values.worker_concurrency" :min="1" :max="16" />
            </el-form-item>
            <el-form-item label="单项目并发任务数（1-8）">
              <el-input-number v-model="values.project_concurrency" :min="1" :max="8" />
            </el-form-item>
            <el-form-item label="任务租约秒数（10-7200）">
              <el-input-number v-model="values.task_lease_seconds" :min="10" :max="7200" />
            </el-form-item>
            <el-form-item label="任务超时秒数（10-7200）">
              <el-input-number v-model="values.task_timeout_seconds" :min="10" :max="7200" />
              <div class="text-muted">默认 3600 秒：真实模型单次调用可达数分钟，整章生产可能 10-30 分钟；租约靠心跳每租约/3 秒续租，不受单次调用时长影响。</div>
            </el-form-item>
            <el-form-item label="单任务模型调用上限">
              <el-input-number v-model="values.max_llm_calls_per_task" :min="1" :max="500" />
            </el-form-item>
            <el-form-item label="启用后台任务">
              <el-switch v-model="values.worker_enabled" />
            </el-form-item>
            <el-form-item label="自动备份间隔（分钟）">
              <el-input-number v-model="values.backup_interval_minutes" :min="30" :max="10080" />
            </el-form-item>
            <el-form-item label="主动市场研究">
              <el-switch v-model="values.market_auto_enabled" />
              <div class="text-muted">默认开启：周期采集预置公开榜单，生成报告与选题候选（不自动采用）。</div>
            </el-form-item>
            <el-form-item label="市场研究间隔（小时）">
              <el-input-number v-model="values.market_auto_interval_hours" :min="1" :max="720" />
            </el-form-item>
            <el-form-item label="自动选题并创作">
              <el-switch v-model="values.auto_create_from_topics" />
              <div class="text-muted">默认关闭；开启后高分选题候选自动创建长篇或短故事并入队生产，受最低分、每轮上限与全局费用上限约束。</div>
            </el-form-item>
            <el-form-item label="自动创作最低分（50-100）">
              <el-input-number v-model="values.auto_create_min_score" :min="50" :max="100" />
            </el-form-item>
            <el-form-item label="每轮自动创作上限（1-5）">
              <el-input-number v-model="values.auto_create_max_per_run" :min="1" :max="5" />
            </el-form-item>
            <el-form-item label="头条主动采集">
              <el-switch v-model="values.toutiao_auto_enabled" />
              <div class="text-muted">周期采集头条热榜与各领域榜、微博/百度热搜交叉验证；关注领域在头条页勾选，热度权重加倍。</div>
            </el-form-item>
            <el-form-item label="头条采集间隔（小时）">
              <el-input-number v-model="values.toutiao_collect_interval_hours" :min="1" :max="72" />
            </el-form-item>
            <el-form-item label="海外榜单主动采集">
              <el-switch v-model="values.overseas_auto_enabled" />
              <div class="text-muted">周期采集 KDP/Webnovel/Dreame 公开榜单（robots 合规），算套路题材热度。</div>
            </el-form-item>
            <el-form-item label="海外采集间隔（小时）">
              <el-input-number v-model="values.overseas_collect_interval_hours" :min="1" :max="720" />
            </el-form-item>
            <el-form-item label="市场关注题材">
              <el-input v-model="marketFocusText" placeholder="如：都市、玄幻、悬疑（逗号分隔）" />
            </el-form-item>
          </el-form>
        </div>

        <div class="nf-card" id="nf-sec-quality">
          <div class="nf-card-title">质量与成本阈值</div>
          <el-form label-width="200px" size="default">
            <el-form-item label="最大返工轮数（0-5）">
              <el-input-number v-model="values.max_rework_rounds" :min="0" :max="5" />
            </el-form-item>
            <el-form-item label="质量通过分数（50-100）">
              <el-input-number v-model="values.quality_pass_score" :min="50" :max="100" />
            </el-form-item>
            <el-form-item label="短故事投稿线分数（50-100）">
              <el-input-number v-model="values.short_story_pass_score" :min="50" :max="100" />
            </el-form-item>
            <el-form-item label="单维度最低分（0-100）">
              <el-input-number v-model="values.quality_dimension_floor" :min="0" :max="100" />
              <div class="text-muted">总分达标但任一维度低于此分仍不通过，防单项极差被平均分掩盖。</div>
            </el-form-item>
            <el-form-item label="章节最少字数">
              <el-input-number v-model="values.word_count_min" :min="100" :max="20000" />
            </el-form-item>
            <el-form-item label="章节最多字数">
              <el-input-number v-model="values.word_count_max" :min="500" :max="30000" />
              <div class="text-muted">目标上限：略超不返工（见容忍倍率），严重超量自动拆章。保存后立即生效，正在生产的章节下一轮审查即按新值判定。</div>
            </el-form-item>
            <el-form-item label="字数容忍倍率（1.0-1.5）">
              <el-input-number v-model="values.word_count_tolerance_ratio" :min="1" :max="1.5" :step="0.05" />
              <div class="text-muted">默认 1.15：如上限 6000 字，6900 字以内只作建议、不阻断通过。</div>
            </el-form-item>
            <el-form-item label="严重超量拆章倍率（1.2-3.0）">
              <el-input-number v-model="values.word_count_split_ratio" :min="1.2" :max="3" :step="0.1" />
              <div class="text-muted">默认 1.5：达到上限的此倍数时在段落边界自动拆为两章，后续计划顺延；后续已有章节时不拆、留痕等人工。</div>
            </el-form-item>
            <el-form-item label="返工稿最少字数">
              <el-input-number v-model="values.rework_word_count_min" :min="100" :max="20000" />
            </el-form-item>
            <el-form-item label="项目内相似度阈值">
              <el-input-number v-model="values.originality_internal_threshold" :min="0" :max="1" :step="0.05" />
            </el-form-item>
            <el-form-item label="跨项目相似度阈值">
              <el-input-number v-model="values.originality_cross_threshold" :min="0" :max="1" :step="0.05" />
            </el-form-item>
            <el-form-item label="全局费用上限（元，0=默认100）">
              <el-input-number v-model="values.global_cost_limit" :min="0" :step="1" />
            </el-form-item>
            <el-form-item label="初始策划章节数">
              <el-input-number v-model="values.initial_plan_chapters" :min="0" :max="1000" />
            </el-form-item>
          </el-form>
        </div>
      </div>

      <div class="nf-grid-2">
        <div class="nf-card" id="nf-sec-model">
          <div class="nf-card-title">模型调用默认参数</div>
          <el-form label-width="200px" size="default">
            <el-form-item label="默认最大输出长度">
              <el-input-number v-model="values.default_max_tokens" :min="256" :max="128000" />
            </el-form-item>
            <el-form-item label="默认温度">
              <el-input-number v-model="values.default_temperature" :min="0" :max="2" :step="0.1" />
            </el-form-item>
          </el-form>

          <div class="nf-card-title mt-12">发布策略</div>
          <el-descriptions :column="1" border size="small">
            <el-descriptions-item label="自动发布是否可用">
              <el-tag size="small" type="danger">不可用（固定）</el-tag>
            </el-descriptions-item>
            <el-descriptions-item label="模式">{{ labelOf(PUBLISH_MODE_LABELS, publishPolicy?.mode || 'manual_export') }}</el-descriptions-item>
            <el-descriptions-item label="说明">{{ publishPolicy?.note || '—' }}</el-descriptions-item>
          </el-descriptions>
          <el-form label-width="200px" style="margin-top: 12px">
            <el-form-item label="自动发布开关">
              <el-switch :model-value="false" disabled />
              <span class="text-muted" style="margin-left: 8px">固定关闭，不提供开启入口</span>
            </el-form-item>
          </el-form>
        </div>

        <div class="nf-card" id="nf-sec-backup">
          <div class="nf-card-title">存储路径</div>
          <el-descriptions :column="1" border size="small">
            <el-descriptions-item v-for="(v, k) in paths" :key="k" :label="labelOf(FIELD_LABELS, String(k))">{{ v }}</el-descriptions-item>
          </el-descriptions>

          <div class="nf-card-title mt-12">数据库备份</div>
          <div class="toolbar">
            <el-button type="primary" :loading="backingUp" @click="doBackup">立即备份</el-button>
            <el-button :loading="backupLoading" @click="loadBackups">刷新备份列表</el-button>
          </div>
          <el-table :data="backups" size="small" v-loading="backupLoading" max-height="260" empty-text="暂无备份文件">
            <el-table-column label="文件名" min-width="280" show-overflow-tooltip>
              <template #default="{ row }">{{ row.name }}</template>
            </el-table-column>
            <el-table-column label="大小" width="130">
              <template #default="{ row }">{{ fmtSize(row.size_bytes) }}</template>
            </el-table-column>
            <el-table-column label="创建时间" width="180">
              <template #default="{ row }">{{ fmtTime(row.created_at) }}</template>
            </el-table-column>
            <el-table-column label="操作" width="110">
              <template #default="{ row }">
                <el-button size="small" type="danger" text :disabled="!!restoring || backingUp"
                           :loading="restoring === row.name" @click="doRestore(row)">恢复此备份</el-button>
              </template>
            </el-table-column>
          </el-table>
          <div class="text-muted" style="margin-top: 8px">
            恢复会整库替换现有数据（恢复前请先立即备份当前数据）；点击后须输入备份文件名再次确认。
          </div>
          <div class="nf-card-title mt-12">密钥轮换</div>
          <div class="text-muted" style="margin-bottom: 8px">
            流程：先把主密钥环境变量设为「新密钥,旧密钥」并重启后端，再点下方按钮把全部模型密钥重加密为新密钥，
            确认无误后去掉旧密钥重启。未按此流程操作可能导致模型密钥无法解密。
          </div>
          <el-button type="warning" :loading="rotating" :disabled="!!restoring" @click="doRotateSecret">
            密钥轮换重加密
          </el-button>
        </div>
      </div>

      <div class="nf-card" id="nf-sec-guard">
        <div class="nf-card-title">分数趋势守卫（长篇连降自动诊断并切换策略）</div>
        <el-form label-width="200px" size="default">
          <el-form-item label="启用分数趋势守卫">
            <el-switch v-model="values.score_guard_enabled" />
            <span class="text-muted" style="margin-left: 8px">连降时自动诊断并在下一章切换生产策略，不停链、不等人工；短故事不适用</span>
          </el-form-item>
          <el-form-item label="连降章数（2-10）">
            <el-input-number v-model="values.score_guard_decline_chapters" :min="2" :max="10" />
            <span class="text-muted" style="margin-left: 8px">总分或关键维度连续下降达到此章数触发，单章噪声不触发</span>
          </el-form-item>
          <el-form-item label="均分窗口（章，2-20）">
            <el-input-number v-model="values.score_guard_mean_window" :min="2" :max="20" />
          </el-form-item>
          <el-form-item label="均分下降阈值（分）">
            <el-input-number v-model="values.score_guard_mean_drop_threshold" :min="0.5" :max="20" :step="0.5" />
            <span class="text-muted" style="margin-left: 8px">近窗口均分较此前窗口下降达到此分触发</span>
          </el-form-item>
          <el-form-item label="观察章数（1-10）">
            <el-input-number v-model="values.score_guard_observation_chapters" :min="1" :max="10" />
            <span class="text-muted" style="margin-left: 8px">策略应用后观察此章数，回升解除、未回升升级策略</span>
          </el-form-item>
          <el-form-item label="换备用模型写一章">
            <el-switch v-model="values.score_guard_switch_backup_model" />
            <span class="text-muted" style="margin-left: 8px">默认关闭；开启且配有备用模型时，触发后下一章正文改用备用模型</span>
          </el-form-item>
        </el-form>
      </div>

      <div class="nf-card" id="nf-sec-token">
        <div class="nf-card-title">访问令牌（本机浏览器保存）</div>
        <el-form label-width="200px" size="default">
          <el-form-item label="访问令牌">
            <el-input v-model="apiToken" type="password" show-password clearable
                      placeholder="后端设置了访问令牌时在此填写；未设置可留空"
                      style="max-width: 480px" />
            <el-button type="primary" style="margin-left: 8px" @click="saveToken">保存令牌</el-button>
            <el-button @click="clearToken">清除</el-button>
          </el-form-item>
        </el-form>
        <div class="text-muted">令牌只保存在本机浏览器中，随请求发送给后端校验；不会上传到其他地方。</div>
      </div>

      <div class="nf-card" id="nf-sec-all">
        <div class="nf-card-title">全部配置项（只读快照）</div>
        <el-collapse>
          <el-collapse-item title="展开查看全部配置（中文）" name="all">
            <el-descriptions :column="2" border size="small">
              <el-descriptions-item v-for="r in settingsRows" :key="r.key" :label="r.label">
                {{ r.value }}
              </el-descriptions-item>
            </el-descriptions>
            <div v-if="hiddenSettingsCount" class="text-muted" style="margin-top: 8px">
              另有 {{ hiddenSettingsCount }} 项内部配置未在此展示。
            </div>
          </el-collapse-item>
        </el-collapse>
      </div>
      <div class="nf-sticky-save">
        <el-button :loading="loading" @click="load">刷新</el-button>
        <el-button type="primary" :loading="saving" :disabled="!loaded" @click="save">保存配置</el-button>
      </div>
    </div>
  </div>
</template>

<script setup lang="ts">
import { computed, onMounted, reactive, ref } from 'vue'
import { ElMessage, ElMessageBox } from 'element-plus'
import { get, post, put, getApiToken, setApiToken } from '../api'
import { fmtTime } from '../format'
import { labelOf, FIELD_LABELS, PUBLISH_MODE_LABELS } from '../labels'
import PageHeader from '../components/PageHeader.vue'
import AnchorNav from '../components/AnchorNav.vue'

const loading = ref(false)
const saving = ref(false)
const loaded = ref(false)
const settingsRaw = ref<Record<string, any>>({})
const publishPolicy = ref<any>(null)
const paths = ref<Record<string, string>>({})

const values = reactive<Record<string, any>>({
  worker_concurrency: 2,
  project_concurrency: 1,
  task_lease_seconds: 90,
  task_timeout_seconds: 3600,
  max_rework_rounds: 3,
  quality_pass_score: 85,
  short_story_pass_score: 88,
  quality_dimension_floor: 50,
  word_count_min: 2000,
  word_count_max: 6000,
  word_count_tolerance_ratio: 1.15,
  word_count_split_ratio: 1.5,
  rework_word_count_min: 1200,
  originality_internal_threshold: 0.55,
  originality_cross_threshold: 0.55,
  global_cost_limit: 100,
  max_llm_calls_per_task: 60,
  worker_enabled: true,
  default_max_tokens: 4096,
  default_temperature: 0.8,
  initial_plan_chapters: 6,
  backup_interval_minutes: 360,
  market_auto_enabled: true,
  market_auto_interval_hours: 24,
  market_focus_keywords: [] as string[],
  auto_create_from_topics: false,
  auto_create_min_score: 80,
  auto_create_max_per_run: 1,
  toutiao_focus_domains: [] as string[],
  toutiao_auto_enabled: true,
  toutiao_collect_interval_hours: 6,
  overseas_auto_enabled: true,
  overseas_collect_interval_hours: 24,
  score_guard_enabled: true,
  score_guard_decline_chapters: 3,
  score_guard_mean_window: 5,
  score_guard_mean_drop_threshold: 3,
  score_guard_observation_chapters: 2,
  score_guard_switch_backup_model: false,
})
const marketFocusText = ref('')

const apiToken = ref(getApiToken())
function saveToken() {
  if (setApiToken(apiToken.value.trim())) {
    ElMessage.success('访问令牌已保存到本机浏览器')
    load()
  } else {
    ElMessage.error('令牌保存失败：浏览器本地存储不可用')
  }
}
function clearToken() {
  apiToken.value = ''
  if (setApiToken('')) ElMessage.success('访问令牌已清除')
  else ElMessage.error('令牌清除失败：浏览器本地存储不可用')
}

const restoring = ref('')
const rotating = ref(false)
const backups = ref<any[]>([])
const backupLoading = ref(false)
const backingUp = ref(false)

function fmtSize(n: any): string {
  if (n == null) return '未知'
  const v = Number(n)
  if (v < 1024) return `${v} B`
  if (v < 1024 * 1024) return `${(v / 1024).toFixed(1)} KB`
  return `${(v / 1024 / 1024).toFixed(2)} MB`
}

function fmtSettingValue(k: string, v: any): string {
  if (v == null || v === '') return '未设置'
  if (typeof v === 'boolean') return v ? '是' : '否'
  if (Array.isArray(v)) return v.length ? v.join('、') : '无'
  if (typeof v === 'object') {
    const n = Object.keys(v).length
    return n ? `已配置 ${n} 项` : '无'
  }
  if (k === 'publish_mode') return labelOf(PUBLISH_MODE_LABELS, v)
  return String(v)
}
const settingsRows = computed(() =>
  Object.entries(settingsRaw.value)
    .filter(([k]) => k in FIELD_LABELS)
    .map(([k, v]) => ({ key: k, label: FIELD_LABELS[k], value: fmtSettingValue(k, v) })),
)
const hiddenSettingsCount = computed(
  () => Object.keys(settingsRaw.value).filter((k) => !(k in FIELD_LABELS)).length,
)

async function load() {
  loading.value = true
  try {
    const data: any = await get('/api/settings')
    settingsRaw.value = data?.settings || {}
    publishPolicy.value = data?.publish_policy || null
    paths.value = data?.paths || {}
    for (const k of Object.keys(values)) {
      if (settingsRaw.value[k] !== undefined) values[k] = settingsRaw.value[k]
    }
    marketFocusText.value = (values.market_focus_keywords || []).join('、')
    loaded.value = true
  } catch (e) {
    loaded.value = false // 加载失败禁用保存，避免用前端默认值覆盖后端配置
  } finally {
    loading.value = false
  }
}

async function save() {
  if (!loaded.value || saving.value) return
  saving.value = true
  try {
    // 头条关注领域在头条页维护，本页保存不得用旧快照覆盖它
    const { toutiao_focus_domains: _omit, ...rest } = values
    await put('/api/settings', { values: {
      ...rest,
      market_focus_keywords: marketFocusText.value.split(/[,，;；\s]+/).map((x) => x.trim()).filter(Boolean),
    } })
    ElMessage.success('系统配置已保存')
    load()
  } catch (e) {
    /* 拦截器已提示 */
  } finally {
    saving.value = false
  }
}

async function loadBackups() {
  backupLoading.value = true
  try {
    const data: any = await get('/api/system/backups')
    backups.value = data?.items || []
  } catch (e) {
    /* 拦截器已提示 */
  } finally {
    backupLoading.value = false
  }
}

async function doBackup() {
  if (backingUp.value || restoring.value) return
  backingUp.value = true
  try {
    await post('/api/system/backups')
    ElMessage.success('备份已创建')
    loadBackups()
  } catch (e) {
    /* 拦截器已提示 */
  } finally {
    backingUp.value = false
  }
}

async function doRestore(row: any) {
  if (restoring.value || backingUp.value) return
  try {
    const { value } = await ElMessageBox.prompt(
      `恢复将整库替换现有数据，当前数据会被备份「${row.name}」覆盖且不可撤销。请输入备份文件名确认：`,
      '恢复备份（危险操作）',
      {
        type: 'error',
        confirmButtonText: '确认恢复',
        cancelButtonText: '取消',
        inputPlaceholder: row.name,
        inputValidator: (v: string) => (v === row.name ? true : '输入的文件名与备份不一致'),
      },
    )
    if (value !== row.name) return
  } catch (e) { return }
  restoring.value = row.name
  try {
    const res: any = await post('/api/system/backups/restore', { filename: row.name, confirm: true })
    ElMessage.success(`数据库已恢复（${res?.documents ?? '—'} 条文档），请刷新页面核对`)
    await Promise.all([load(), loadBackups()])
  } catch (e) { /* 拦截器已提示 */ } finally { restoring.value = '' }
}

async function doRotateSecret() {
  if (rotating.value || restoring.value) return
  try {
    const { value } = await ElMessageBox.prompt(
      '确认已把主密钥设为「新密钥,旧密钥」并重启后端？轮换会把全部模型密钥重加密为新密钥。请输入「轮换」确认：',
      '密钥轮换重加密',
      {
        type: 'warning',
        confirmButtonText: '确认轮换',
        cancelButtonText: '取消',
        inputPlaceholder: '轮换',
        inputValidator: (v: string) => (v === '轮换' ? true : '请输入「轮换」二字确认'),
      },
    )
    if (value !== '轮换') return
  } catch (e) { return }
  rotating.value = true
  try {
    const res: any = await post('/api/system/secret/rotate')
    ElMessage.success(`密钥轮换完成：已重加密 ${res?.rotated ?? 0} 个模型密钥，确认后可去掉旧密钥重启`)
  } catch (e) { /* 拦截器已提示 */ } finally { rotating.value = false }
}

onMounted(() => {
  load()
  loadBackups()
})
</script>
