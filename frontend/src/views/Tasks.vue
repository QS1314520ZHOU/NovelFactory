<template>
  <div>
    <PageHeader
      title="任务中心"
      description="智能体任务的检索、状态流转操作、详情日志与自动刷新"
    >
      <template #actions>
        <el-button type="primary" @click="openCreate">新建任务</el-button>
        <el-switch v-model="autoRefresh" active-text="自动刷新（3 秒）" />
        <el-button :loading="loading" @click="load">刷新</el-button>
      </template>
    </PageHeader>

    <div class="nf-card">
      <div class="toolbar">
        <el-tag
          v-for="s in allStates"
          :key="s"
          :type="stateTag(s)"
          class="nf-filter-tag"
          :class="{ 'is-selected': status === s }"
          effect="plain"
          @click="toggleState(s)"
        >
          {{ labelOf(STATUS_LABELS, s) }}{{ statusCounts[s] != null ? ` (${statusCounts[s]})` : '' }}
        </el-tag>
      </div>
      <div class="toolbar">
        <el-input v-model="search" placeholder="搜索任务 ID / 错误信息" clearable style="width: 240px" @keyup.enter="reload" />
        <el-select v-model="projectId" placeholder="项目（空=全部）" clearable filterable style="width: 240px" @change="reload">
          <el-option v-for="p in store.projects" :key="p._id" :label="p.name" :value="p._id" />
        </el-select>
        <el-select v-model="taskType" placeholder="任务类型" clearable style="width: 190px" @change="reload">
          <el-option v-for="t in taskTypes" :key="t" :label="labelOf(TASK_TYPE_LABELS, t)" :value="t" />
        </el-select>
        <el-button type="primary" @click="reload">查询</el-button>
        <el-button @click="reset">重置</el-button>
      </div>

      <el-table :data="items" v-loading="loading" empty-text="暂无任务">
        <el-table-column label="任务" min-width="180" show-overflow-tooltip>
          <template #default="{ row }">
            <el-link type="primary" :title="row._id" @click="openDetail(row)">{{ labelOf(TASK_TYPE_LABELS, row.task_type) }}</el-link>
            <div class="text-muted">{{ row.project_name || '未关联项目' }}</div>
          </template>
        </el-table-column>
        <el-table-column label="类型" width="140"><template #default="{ row }">{{ labelOf(TASK_TYPE_LABELS, row.task_type) }}</template></el-table-column>
        <el-table-column label="项目" min-width="160" show-overflow-tooltip>
          <template #default="{ row }">{{ row.project_name || row.project_id || '—' }}</template>
        </el-table-column>
        <el-table-column label="状态" width="150">
          <template #default="{ row }"><StatusTag :value="row.status" /></template>
        </el-table-column>
        <el-table-column label="优先级" width="80">
          <template #default="{ row }">{{ row.priority ?? '—' }}</template>
        </el-table-column>
        <el-table-column label="尝试/返工" width="100">
          <template #default="{ row }">{{ row.attempts ?? 0 }} / {{ row.rework_count ?? 0 }}</template>
        </el-table-column>
        <el-table-column label="暂停" width="80">
          <template #default="{ row }">
            <el-tag v-if="row.paused" size="small" type="warning">已暂停</el-tag>
            <span v-else class="text-muted">否</span>
          </template>
        </el-table-column>
        <el-table-column label="错误" min-width="200" show-overflow-tooltip>
          <template #default="{ row }">{{ row.error || '—' }}</template>
        </el-table-column>
        <el-table-column label="创建时间" width="165">
          <template #default="{ row }">{{ fmtTime(row.created_at) }}</template>
        </el-table-column>
        <el-table-column label="操作" width="310" fixed="right">
          <template #default="{ row }">
            <el-button size="small" type="primary" text @click="openDetail(row)">详情</el-button>
            <el-button size="small" text :disabled="!canPause(row) || !!actingKey" :loading="actingKey === row._id + ':pause'" @click="act(row, 'pause')">暂停</el-button>
            <el-button size="small" text :disabled="!canResume(row) || !!actingKey" :loading="actingKey === row._id + ':resume'" @click="act(row, 'resume')">恢复</el-button>
            <el-button
              size="small"
              :type="row.status === 'FAILED' ? 'primary' : undefined"
              :plain="row.status === 'FAILED'"
              :disabled="!canRetry(row) || !!actingKey"
              :loading="actingKey === row._id + ':retry'"
              @click="act(row, 'retry')"
            >重试</el-button>
            <el-button size="small" type="danger" text :disabled="!canCancel(row) || !!actingKey" :loading="actingKey === row._id + ':cancel'" @click="act(row, 'cancel')">取消</el-button>
          </template>
        </el-table-column>
      </el-table>
      <Pager v-model:page="page" v-model:page-size="pageSize" :total="total" @change="load" />
    </div>

    <!-- 详情 -->
    <el-drawer v-model="detailVisible" title="任务详情" size="min(70%, 94vw)">
      <div v-loading="detailLoading">
        <template v-if="detail">
          <el-descriptions :column="2" border size="small">
            <el-descriptions-item label="状态"><StatusTag :value="detail.status" /></el-descriptions-item>
            <el-descriptions-item label="类型">{{ labelOf(TASK_TYPE_LABELS, detail.task_type) }}</el-descriptions-item>
            <el-descriptions-item label="项目">{{ detail.project_name || '未关联项目' }}</el-descriptions-item>
            <el-descriptions-item label="优先级">{{ detail.priority ?? '—' }}</el-descriptions-item>
            <el-descriptions-item label="进度">
              <el-progress :percentage="Math.min(100, Number(detail.progress) || 0)" />
            </el-descriptions-item>
            <el-descriptions-item label="检查点阶段">{{ labelOf(STAGE_LABELS, detail.checkpoint?.stage) }}</el-descriptions-item>
            <el-descriptions-item label="尝试次数">{{ detail.attempts ?? 0 }}</el-descriptions-item>
            <el-descriptions-item label="返工次数">{{ detail.rework_count ?? 0 }}</el-descriptions-item>
            <el-descriptions-item label="暂停">{{ detail.paused ? '是' : '否' }}</el-descriptions-item>
            <el-descriptions-item label="恢复次数">{{ detail.resume_count ?? 0 }}</el-descriptions-item>
            <el-descriptions-item label="错误" :span="2">
              <span v-if="detail.error" style="color: #d4380d">{{ detail.error }}</span>
              <span v-else class="text-muted">无</span>
            </el-descriptions-item>
            <el-descriptions-item label="创建时间">{{ fmtTime(detail.created_at) }}</el-descriptions-item>
            <el-descriptions-item label="更新时间">{{ fmtTime(detail.updated_at) }}</el-descriptions-item>
          </el-descriptions>

          <el-alert v-if="detail.status === 'FAILED'" type="error" :closable="false" style="margin-top: 12px">
            <template #title>
              <span>任务已失败：{{ detail.error || '未知原因' }}</span>
              <el-button size="small" type="primary" style="margin-left: 12px" :disabled="!!actingKey" :loading="actingKey === detail._id + ':retry'" @click="act(detail, 'retry')">重试任务</el-button>
            </template>
          </el-alert>

          <div class="nf-card-title mt-12">任务参数</div>
          <JsonBlock :value="detail.payload || {}" />

          <div class="nf-card-title mt-12">状态流转日志（{{ (detail.logs || []).length }}）</div>
          <el-table :data="detail.logs || []" size="small" max-height="260" empty-text="暂无状态流转日志">
            <el-table-column label="时间" width="165">
              <template #default="{ row }">{{ fmtTime(row.created_at) }}</template>
            </el-table-column>
            <el-table-column label="从" width="130">
              <template #default="{ row }"><StatusTag :value="row.from_status" /></template>
            </el-table-column>
            <el-table-column label="到" width="130">
              <template #default="{ row }"><StatusTag :value="row.to_status" /></template>
            </el-table-column>
            <el-table-column label="原因" min-width="200" show-overflow-tooltip>
              <template #default="{ row }">{{ row.reason || '—' }}</template>
            </el-table-column>
          </el-table>

          <div class="nf-card-title mt-12">智能体运行记录（{{ (detail.runs || []).length }}）</div>
          <el-table :data="detail.runs || []" size="small" max-height="240" empty-text="暂无运行记录">
            <el-table-column label="智能体" width="150"><template #default="{ row }">{{ labelOf(AGENT_LABELS, row.agent) }}</template></el-table-column>
            <el-table-column label="阶段" width="130">
              <template #default="{ row }">{{ labelOf(STAGE_LABELS, row.stage) }}</template>
            </el-table-column>
            <el-table-column label="使用模型" min-width="210">
              <template #default="{ row }"><ModelBadge :source="row" show-missing /></template>
            </el-table-column>
            <el-table-column label="状态" width="110">
              <template #default="{ row }"><StatusTag :value="row.status" /></template>
            </el-table-column>
            <el-table-column label="耗时" width="100">
              <template #default="{ row }">{{ row.latency_ms ? fmtNum(row.latency_ms) + ' 毫秒' : '—' }}</template>
            </el-table-column>
            <el-table-column label="时间" width="165">
              <template #default="{ row }">{{ fmtTime(row.created_at) }}</template>
            </el-table-column>
          </el-table>

          <ModelSummary
            class="mt-12"
            title="本任务模型汇总"
            :summary="detail.model_summary || detail.model_composition"
            :calls="detail.llm_calls || []"
          />

          <div class="nf-card-title mt-12">模型调用（{{ (detail.llm_calls || []).length }}）</div>
          <el-table :data="detail.llm_calls || []" size="small" max-height="260" empty-text="暂无模型调用记录">
            <el-table-column label="时间" width="165">
              <template #default="{ row }">{{ fmtTime(row.created_at) }}</template>
            </el-table-column>
            <el-table-column label="智能体 / 阶段" min-width="150">
              <template #default="{ row }">
                {{ labelOf(AGENT_LABELS, row.agent) }}
                <div class="text-muted">{{ labelOf(STAGE_LABELS, row.stage || row.task_type) }}</div>
              </template>
            </el-table-column>
            <el-table-column label="模型" min-width="210">
              <template #default="{ row }"><ModelBadge :source="row" label="" show-missing /></template>
            </el-table-column>
            <el-table-column label="词元量" width="110">
              <template #default="{ row }">{{ fmtNum(row.total_tokens) }}</template>
            </el-table-column>
            <el-table-column label="成本" width="100">
              <template #default="{ row }">{{ fmtCost(row.cost) }}</template>
            </el-table-column>
            <el-table-column label="耗时" width="100">
              <template #default="{ row }">{{ row.latency_ms ? fmtNum(row.latency_ms) + ' 毫秒' : '—' }}</template>
            </el-table-column>
            <el-table-column label="尝试" width="80">
              <template #default="{ row }">{{ row.attempts ?? row.attempt ?? '—' }}</template>
            </el-table-column>
            <el-table-column label="成功" width="80">
              <template #default="{ row }"><StatusTag :value="row.success" /></template>
            </el-table-column>
          </el-table>
        </template>
      </div>
    </el-drawer>

    <!-- 新建任务 -->
    <el-dialog v-model="createVisible" title="新建任务" width="min(600px, 94vw)">
      <el-form label-width="110px">
        <el-form-item label="项目" required>
          <el-select v-model="createForm.project_id" filterable placeholder="选择项目">
            <el-option v-for="p in store.projects" :key="p._id" :label="p.name" :value="p._id" />
          </el-select>
        </el-form-item>
        <el-form-item label="任务类型" required>
          <el-select v-model="createForm.task_type">
            <el-option v-for="t in ['write_chapter', 'plan_novel', 'publish_prepare']" :key="t" :label="labelOf(TASK_TYPE_LABELS, t)" :value="t" />
          </el-select>
        </el-form-item>
        <el-form-item label="优先级（-100 到 1000）"><el-input-number v-model="createForm.priority" :min="-100" :max="1000" /></el-form-item>
        <el-form-item label="幂等键">
          <el-input v-model="createForm.idempotency_key" placeholder="可留空；相同键的任务不会重复创建" />
        </el-form-item>
        <el-form-item label="任务参数">
          <el-input v-model="createForm.payload_text" type="textarea" :rows="6" placeholder='{"chapter_number": 1}' />
        </el-form-item>
      </el-form>
      <template #footer>
        <el-button @click="createVisible = false">取消</el-button>
        <el-button type="primary" :loading="creating" @click="create">创建</el-button>
      </template>
    </el-dialog>
  </div>
</template>

<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, reactive, ref, watch } from 'vue'
import { useRoute } from 'vue-router'
import { ElMessage, ElMessageBox } from 'element-plus'
import { get, post } from '../api'
import { fmtCost, fmtNum, fmtTime, itemsOf } from '../format'
import { labelOf, AGENT_LABELS, STAGE_LABELS, STATUS_LABELS, TASK_TYPE_LABELS } from '../labels'
import store from '../store'
import PageHeader from '../components/PageHeader.vue'
import Pager from '../components/Pager.vue'
import StatusTag from '../components/StatusTag.vue'
import JsonBlock from '../components/JsonBlock.vue'
import ModelBadge from '../components/ModelBadge.vue'
import ModelSummary from '../components/ModelSummary.vue'

const loading = ref(false)
const route = useRoute()
const items = ref<any[]>([])
const total = ref(0)
const page = ref(1)
const pageSize = ref(15)
const search = ref('')
const projectId = ref('')
const taskType = ref('')
const statusCounts = ref<Record<string, number>>({})
const states = ref<string[]>([])
// 与后端 agent_tasks.task_type 对齐（审查类是模型调用类型，不是任务类型）
const taskTypes = ['write_chapter', 'plan_novel', 'publish_prepare', 'write_short_story']

const autoRefresh = ref(true)
let timer: any = null
const status = ref('')

const detailVisible = ref(false)
const detailLoading = ref(false)
const current = ref<any>(null)
const detail = ref<any>(null)

const createVisible = ref(false)
const creating = ref(false)
const createForm = reactive({
  project_id: '',
  task_type: 'write_chapter',
  priority: 5,
  idempotency_key: '',
  payload_text: '{}',
})

const allStates = computed(() =>
  states.value.length
    ? states.value
    : ['PENDING', 'RUNNING', 'REVIEWING', 'REVISING', 'APPROVED', 'ARCHIVED', 'PUBLISH_PENDING', 'PUBLISHED', 'FAILED', 'QUARANTINED'],
)

function stateTag(s: string): 'primary' | 'success' | 'warning' | 'danger' | 'info' {
  return (
    ({
      PENDING: 'info',
      RUNNING: 'primary',
      REVIEWING: 'warning',
      REVISING: 'warning',
      APPROVED: 'success',
      ARCHIVED: 'info',
      PUBLISH_PENDING: 'warning',
      PUBLISHED: 'success',
      FAILED: 'danger',
      QUARANTINED: 'danger',
    } as any)[s] || 'info'
  )
}

function toggleState(s: string) {
  status.value = status.value === s ? '' : s
  reload()
}

function reload() {
  page.value = 1
  load()
}

function reset() {
  search.value = ''
  projectId.value = ''
  taskType.value = ''
  status.value = ''
  reload()
}

// 轮询守卫：silent 轮询在途时不重发；序号校验丢弃筛选/切项目后
// 才回来的旧响应，防旧列表覆盖新筛选结果
let loadSeq = 0
let loadInFlight = false
async function load(silent = false) {
  if (silent && loadInFlight) return
  const seq = ++loadSeq
  loadInFlight = true
  loading.value = true
  try {
    const data: any = await get('/api/tasks', {
      page: page.value,
      page_size: pageSize.value,
      search: search.value,
      project_id: projectId.value,
      task_type: taskType.value,
      status: status.value,
    }, { silent })
    if (seq !== loadSeq) return
    items.value = itemsOf(data)
    total.value = data?.total ?? items.value.length
    statusCounts.value = data?.status_counts || {}
    if (data?.states?.length) states.value = data.states
  } catch (e) {
    /* 拦截器已提示（silent 轮询不弹窗） */
  } finally {
    if (seq === loadSeq) {
      loadInFlight = false
      loading.value = false
    }
  }
}

async function openDetail(row: any) {
  current.value = row
  detailVisible.value = true
  detail.value = null
  detailLoading.value = true
  try {
    detail.value = await get(`/api/tasks/${row._id}`)
  } catch (e) {
    /* 拦截器已提示 */
  } finally {
    detailLoading.value = false
  }
}

const actingKey = ref('')
const IN_PROGRESS = ['PENDING', 'RUNNING', 'REVIEWING', 'REVISING', 'APPROVED', 'ARCHIVED']
function canPause(row: any) { return IN_PROGRESS.includes(row?.status) && !row?.paused }
function canResume(row: any) {
  return row?.status !== 'QUARANTINED' && (!!row?.paused || ['FAILED', 'PENDING'].includes(row?.status))
}
function canRetry(row: any) { return ['FAILED', 'PENDING', 'APPROVED', 'ARCHIVED'].includes(row?.status) }
function canCancel(row: any) { return IN_PROGRESS.includes(row?.status) }

async function act(row: any, action: 'pause' | 'resume' | 'retry' | 'cancel') {
  if (actingKey.value) return
  if (action === 'cancel') {
    try {
      await ElMessageBox.confirm(
        `确认取消该${labelOf(TASK_TYPE_LABELS, row.task_type)}任务？进行中的任务将在检查点停止。`,
        '取消任务', { type: 'warning', confirmButtonText: '确认取消', cancelButtonText: '不取消' })
    } catch (e) { return }
  }
  actingKey.value = `${row._id}:${action}`
  try {
    await post(`/api/tasks/${row._id}/${action}`)
    ElMessage.success(`已执行：${{ pause: '暂停', resume: '恢复', retry: '重试', cancel: '取消' }[action]}`)
    load()
    if (detailVisible.value && current.value?._id === row._id) openDetail(row)
  } catch (e) {
    /* 拦截器已提示（409 会展示原因） */
  } finally {
    actingKey.value = ''
  }
}

function openCreate() {
  Object.assign(createForm, {
    project_id: store.currentProjectId,
    task_type: 'write_chapter',
    priority: 5,
    idempotency_key: '',
    payload_text: '{}',
  })
  createVisible.value = true
}

async function create() {
  if (creating.value) return
  if (!createForm.project_id) { ElMessage.warning('请选择项目'); return }
  let payload: any = {}
  try {
    payload = JSON.parse(createForm.payload_text || '{}')
  } catch (e) {
    ElMessage.warning('任务参数不是合法的 JSON')
    return
  }
  creating.value = true
  try {
    await post('/api/tasks', {
      project_id: createForm.project_id || null,
      task_type: createForm.task_type,
      payload,
      priority: createForm.priority,
      idempotency_key: createForm.idempotency_key || null,
    })
    ElMessage.success('任务已创建')
    createVisible.value = false
    reload()
  } catch (e) {
    /* 拦截器已提示 */
  } finally {
    creating.value = false
  }
}

function startPoll() {
  stopPoll()
  timer = setInterval(() => {
    if (autoRefresh.value && !detailVisible.value) load(true)
  }, 3000)
}

function stopPoll() {
  if (timer) {
    clearInterval(timer)
    timer = null
  }
}

watch(
  () => route.query.task_id,
  (tid) => {
    search.value = String(tid || '')
    reload()
  },
)
watch(
  () => store.currentProjectId,
  (id) => {
    projectId.value = id || ''
    reload()
  },
)

onMounted(() => {
  store.loadProjects()
  const tid = String(route.query.task_id || '')
  if (tid) search.value = tid
  if (store.currentProjectId) projectId.value = store.currentProjectId
  load()
  startPoll()
})

onBeforeUnmount(stopPoll)
</script>
