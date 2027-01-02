<template>
  <div>
    <PageHeader
      title="题材选题"
      description="人工或主动市场研究生成候选方向并量化评分；候选不会自动采用，人工确认后才创建/绑定项目"
    >
      <template #actions>
        <el-button type="primary" @click="openGenerate">生成选题</el-button>
        <el-button :loading="loading" @click="load">刷新</el-button>
      </template>
    </PageHeader>

    <div class="nf-card">
      <div class="toolbar">
        <el-input v-model="search" placeholder="搜索标题 / 题材" clearable style="width: 220px" @keyup.enter="reload" />
        <el-select v-model="status" placeholder="状态" clearable style="width: 160px" @change="reload">
          <el-option v-for="s in ['candidate', 'shortlisted', 'adopted', 'rejected']" :key="s" :label="labelOf(STATUS_LABELS, s)" :value="s" />
        </el-select>
        <el-select v-model="projectId" placeholder="按项目筛选（可空=全部）" clearable filterable style="width: 240px" @change="reload">
          <el-option v-for="p in store.projects" :key="p._id" :label="p.name" :value="p._id" />
        </el-select>
        <el-select v-model="batchId" placeholder="按批次筛选" clearable filterable style="width: 220px" @change="reload">
          <el-option
            v-for="b in batches"
            :key="b.batch_id"
            :label="`${b.batch_id}（${b.count}条 / 入围${b.shortlisted}）`"
            :value="b.batch_id"
          />
        </el-select>
        <el-button type="primary" @click="reload">查询</el-button>
        <el-button @click="reset">重置</el-button>
      </div>

      <el-table :data="items" v-loading="loading" row-key="_id" empty-text="暂无选题候选，点击右上角生成选题">
        <el-table-column type="expand">
          <template #default="{ row }">
            <div style="padding: 12px 20px; background: #f8fafd">
              <el-descriptions :column="2" border size="small">
                <el-descriptions-item label="前提" :span="2">{{ row.premise || '暂无数据' }}</el-descriptions-item>
                <el-descriptions-item label="核心冲突" :span="2">{{ row.core_conflict || '暂无数据' }}</el-descriptions-item>
                <el-descriptions-item label="钩子" :span="2">{{ row.hook || '暂无数据' }}</el-descriptions-item>
                <el-descriptions-item label="主角">{{ row.protagonist || '暂无数据' }}</el-descriptions-item>
                <el-descriptions-item label="目标读者">{{ row.target_audience || '暂无数据' }}</el-descriptions-item>
                <el-descriptions-item label="原创说明" :span="2">{{ row.originality_notes || '暂无数据' }}</el-descriptions-item>
                <el-descriptions-item label="评分理由" :span="2">{{ row.rationale || '暂无数据' }}</el-descriptions-item>
                <el-descriptions-item label="候选来源">{{ row.source || '人工选题' }}</el-descriptions-item>
                <el-descriptions-item label="生成模型"><ModelBadge :source="row" show-missing /></el-descriptions-item>
                <el-descriptions-item label="依据榜单">{{ (row.evidence?.rankings || []).join('、') || '—' }}</el-descriptions-item>
              </el-descriptions>
              <div class="nf-card-title mt-12">评分维度</div>
              <div style="display: flex; gap: 18px; flex-wrap: wrap">
                <div v-for="(v, k) in row.scores || {}" :key="k" style="min-width: 150px">
                  <div class="text-muted">{{ labelOf(TOPIC_SCORE_LABELS, k) }}</div>
                  <el-progress :percentage="Number(v) || 0" :stroke-width="12" />
                </div>
              </div>
            </div>
          </template>
        </el-table-column>
        <el-table-column label="排名" width="70">
          <template #default="{ row }">{{ row.ranking ?? '—' }}</template>
        </el-table-column>
        <el-table-column label="标题" min-width="200">
          <template #default="{ row }">
            <b>{{ row.title }}</b>
            <div class="text-muted">{{ row.genre || '—' }} · 第{{ row.round ?? '?' }}轮</div>
            <ModelBadge :source="row" show-missing />
          </template>
        </el-table-column>
        <el-table-column label="总分" width="90" sortable :sort-method="(a: any, b: any) => (a.total_score || 0) - (b.total_score || 0)">
          <template #default="{ row }"><b>{{ row.total_score ?? '—' }}</b></template>
        </el-table-column>
        <el-table-column label="维度分" min-width="300">
          <template #default="{ row }">
            <el-tag v-for="(v, k) in row.scores || {}" :key="k" size="small" style="margin: 2px 4px 2px 0">
              {{ labelOf(TOPIC_SCORE_LABELS, k) }}：{{ v }}
            </el-tag>
          </template>
        </el-table-column>
        <el-table-column label="状态" width="130">
          <template #default="{ row }"><StatusTag :value="row.status" /></template>
        </el-table-column>
        <el-table-column label="操作" width="130" fixed="right">
          <template #default="{ row }">
            <el-button
              v-if="isHotspotCandidate(row)"
              size="small"
              type="warning"
              text
              disabled
              title="新闻热点请到头条模块写微头条/文章，不能采用建长篇/短故事"
            >
              热点请去头条
            </el-button>
            <el-button
              v-else-if="row.status === 'candidate' || row.status === 'shortlisted' || row.status === 'adopted'"
              size="small"
              type="success"
              text
              @click="openAdopt(row)"
            >
              采用
            </el-button>
          </template>
        </el-table-column>
      </el-table>
      <Pager v-model:page="page" v-model:page-size="pageSize" :total="total" @change="load" />
    </div>

    <!-- 生成 -->
    <el-dialog v-model="generateVisible" title="生成选题候选（每轮 10 个）" width="min(560px, 94vw)">
      <el-form label-width="110px">
        <el-form-item label="轮次"><el-input-number v-model="generateForm.round" :min="1" /></el-form-item>
        <el-form-item label="绑定项目">
          <el-select v-model="generateForm.project_id" clearable filterable placeholder="可不选">
            <el-option v-for="p in store.projects" :key="p._id" :label="p.name" :value="p._id" />
          </el-select>
        </el-form-item>
      </el-form>
      <div class="text-muted">将优先使用最近一份市场报告作为输入；生成过程会调用模型，可能需要数十秒。</div>
      <template #footer>
        <el-button @click="generateVisible = false">取消</el-button>
        <el-button type="primary" :loading="generating" @click="generate">生成</el-button>
      </template>
    </el-dialog>

    <!-- 生成结果 -->
    <el-dialog v-model="resultVisible" title="生成结果" width="min(860px, 94vw)">
      <template v-if="generateResult">
        <div class="text-muted" style="margin-bottom: 8px">
          本轮候选 {{ (generateResult.candidates || []).length }} 个，
          入围 {{ (generateResult.shortlisted || []).length }} 个
        </div>
        <el-table :data="generateResult.shortlisted || []" size="small" max-height="260">
          <el-table-column label="排名" width="70" prop="ranking" />
          <el-table-column label="标题" prop="title" min-width="180" show-overflow-tooltip />
          <el-table-column label="题材" width="120" prop="genre" />
          <el-table-column label="总分" width="90" prop="total_score" />
          <el-table-column label="生成模型" min-width="200">
            <template #default="{ row }"><ModelBadge :source="row" show-missing /></template>
          </el-table-column>
        </el-table>
        <div class="nf-card-title mt-12">全部候选</div>
        <el-table :data="generateResult.candidates || []" size="small" max-height="300">
          <el-table-column label="排名" width="70" prop="ranking" />
          <el-table-column label="标题" prop="title" min-width="180" show-overflow-tooltip />
          <el-table-column label="题材" width="120" prop="genre" />
          <el-table-column label="总分" width="90" prop="total_score" />
          <el-table-column label="状态" width="120">
            <template #default="{ row }"><StatusTag :value="row.status" /></template>
          </el-table-column>
          <el-table-column label="生成模型" min-width="200">
            <template #default="{ row }"><ModelBadge :source="row" show-missing /></template>
          </el-table-column>
        </el-table>
      </template>
    </el-dialog>

    <!-- 采用 -->
    <el-dialog v-model="adoptVisible" title="采用选题" width="min(520px, 94vw)">
      <div class="text-muted" style="margin-bottom: 10px">
        将采用《{{ adoptTarget?.title }}》（总分 {{ adoptTarget?.total_score ?? '—' }}）。
      </div>
      <el-form label-width="100px">
        <el-form-item label="选择项目" required>
          <el-select v-model="adoptProjectId" filterable placeholder="选择要绑定/更新的项目">
            <el-option v-for="p in store.projects" :key="p._id" :label="p.name" :value="p._id" />
          </el-select>
        </el-form-item>
      </el-form>
      <template #footer>
        <el-button @click="adoptVisible = false">取消</el-button>
        <el-button type="primary" :loading="adopting" @click="adopt">采用</el-button>
      </template>
    </el-dialog>
  </div>
</template>

<script setup lang="ts">
import { onMounted, reactive, ref, watch } from 'vue'
import { ElMessage } from 'element-plus'
import { get, post } from '../api'
import { itemsOf } from '../format'
import { labelOf, STATUS_LABELS, TOPIC_SCORE_LABELS } from '../labels'
import store from '../store'
import PageHeader from '../components/PageHeader.vue'
import Pager from '../components/Pager.vue'
import StatusTag from '../components/StatusTag.vue'
import ModelBadge from '../components/ModelBadge.vue'

const loading = ref(false)
const items = ref<any[]>([])
const total = ref(0)
const page = ref(1)
const pageSize = ref(12)
const search = ref('')
const status = ref('')
const projectId = ref('')
const batchId = ref('')
const batches = ref<any[]>([])

const generateVisible = ref(false)
const generating = ref(false)
const generateForm = reactive({ round: 1, project_id: '' })
const resultVisible = ref(false)
const generateResult = ref<any>(null)

const adoptVisible = ref(false)
const adopting = ref(false)
const adoptTarget = ref<any>(null)
const adoptProjectId = ref('')

/** 新闻热点候选识别（与后端同口径）：只进头条，不采用建长篇/短故事 */
function isHotspotCandidate(c: any): boolean {
  if (!c || typeof c !== 'object') return false
  if (String(c.toutiao_type || '').trim()) return true
  if (String(c.toutiao_dedupe_key || '').trim()) return true
  if (c.routed_to === 'toutiao') return true
  const source = String(c.source || '')
  if (source.includes('头条') || source.includes('热点') || source.toLowerCase().includes('toutiao')) return true
  if (/^【(资讯解读|微头条观点|短故事素材|长篇题材)】/.test(String(c.title || '').trim())) return true
  return !!(c.evidence && String(c.evidence.event_title || '').trim())
}

function reload() {
  page.value = 1
  load()
}

function reset() {
  search.value = ''
  status.value = ''
  projectId.value = ''
  batchId.value = ''
  reload()
}

async function load() {
  loading.value = true
  try {
    const data: any = await get('/api/topics', {
      page: page.value,
      page_size: pageSize.value,
      search: search.value,
      status: status.value,
      project_id: projectId.value,
      batch_id: batchId.value,
    })
    items.value = itemsOf(data)
    total.value = data?.total ?? items.value.length
    if (data?.batches) batches.value = data.batches
  } catch (e) {
    /* 拦截器已提示 */
  } finally {
    loading.value = false
  }
}

function openGenerate() {
  generateForm.round = 1
  generateForm.project_id = store.currentProjectId
  generateVisible.value = true
}

async function generate() {
  generating.value = true
  try {
    const body: any = { round: generateForm.round }
    if (generateForm.project_id) body.project_id = generateForm.project_id
    generateResult.value = await post('/api/topics/generate', body)
    generateVisible.value = false
    resultVisible.value = true
    ElMessage.success('已生成 10 个候选方向并选出 3 个进入策划阶段')
    reload()
  } catch (e) {
    /* 拦截器已提示 */
  } finally {
    generating.value = false
  }
}

function openAdopt(row: any) {
  adoptTarget.value = row
  adoptProjectId.value = store.currentProjectId
  adoptVisible.value = true
}

async function adopt() {
  if (!adoptProjectId.value) {
    ElMessage.warning('请选择要绑定的项目')
    return
  }
  adopting.value = true
  try {
    await post(`/api/topics/${adoptTarget.value._id}/adopt`, { project_id: adoptProjectId.value })
    ElMessage.success('选题已采用，项目已更新')
    adoptVisible.value = false
    store.loadProjects()
    reload()
  } catch (e) {
    /* 拦截器已提示（未进前 3 会 400） */
  } finally {
    adopting.value = false
  }
}

watch(
  () => store.currentProjectId,
  (id) => {
    projectId.value = id || ''
    reload()
  },
)

onMounted(() => {
  store.loadProjects()
  load()
})
</script>
