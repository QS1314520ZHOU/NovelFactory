<template>
  <div>
    <PageHeader
      title="智能体"
      description="14 个智能体 的职责、运行统计与模型分配，以及 智能体运行记录"
    >
      <template #actions>
        <el-button :loading="loading" @click="loadAll">刷新</el-button>
      </template>
    </PageHeader>

    <el-tabs v-model="tab" @tab-change="onTab">
      <el-tab-pane label="智能体列表" name="agents">
        <div class="nf-card" v-loading="loading">
          <el-table :data="agents">
            <el-table-column label="智能体" min-width="150" show-overflow-tooltip>
              <template #default="{ row }">
                <b>{{ row.name }}</b>
                
              </template>
            </el-table-column>
            <el-table-column label="职责描述" min-width="300" show-overflow-tooltip>
              <template #default="{ row }">{{ row.description || '—' }}</template>
            </el-table-column>
            <el-table-column label="任务类型" min-width="200">
              <template #default="{ row }">
                <el-tag v-for="t in row.task_types || []" :key="t" size="small" style="margin: 2px 4px 2px 0">{{ labelOf(TASK_TYPE_LABELS, t) }}</el-tag>
                <span v-if="!(row.task_types || []).length" class="text-muted">—</span>
              </template>
            </el-table-column>
            <el-table-column label="运行次数" width="100">
              <template #default="{ row }">{{ fmtNum(row.runs) }}</template>
            </el-table-column>
            <el-table-column label="成本" width="110">
              <template #default="{ row }">{{ fmtCost(row.cost) }}</template>
            </el-table-column>
            <el-table-column label="词元量" width="110">
              <template #default="{ row }">{{ fmtNum(row.tokens) }}</template>
            </el-table-column>
            <el-table-column label="平均延迟" width="110">
              <template #default="{ row }">{{ row.avg_latency_ms ? fmtNum(row.avg_latency_ms) + ' 毫秒' : '暂无数据' }}</template>
            </el-table-column>
            <el-table-column label="分配模型" width="160" show-overflow-tooltip>
              <template #default="{ row }">{{ modelName(row.assigned_model_id) }}</template>
            </el-table-column>
          </el-table>
          <EmptyHint v-if="!loading && !agents.length" text="暂无智能体数据" />
        </div>
      </el-tab-pane>

      <el-tab-pane label="运行记录" name="runs">
        <div class="nf-card">
          <div class="toolbar">
            <el-select v-model="runFilter.project_id" placeholder="项目（空=全部）" clearable filterable style="width: 240px" @change="reloadRuns">
              <el-option v-for="p in store.projects" :key="p._id" :label="p.name" :value="p._id" />
            </el-select>
            <el-select v-model="runFilter.agent" placeholder="智能体" clearable filterable style="width: 180px" @change="reloadRuns">
              <el-option v-for="a in agents" :key="a.key" :label="a.name" :value="a.key" />
            </el-select>
            <el-select v-model="runFilter.status" placeholder="状态" clearable style="width: 150px" @change="reloadRuns">
              <el-option v-for="s in ['success', 'failed', 'error']" :key="s" :label="labelOf(STATUS_LABELS, s)" :value="s" />
            </el-select>
            <el-button type="primary" @click="reloadRuns">查询</el-button>
          </div>
          <el-table :data="runs" v-loading="loading">
            <el-table-column label="智能体" width="150">
              <template #default="{ row }">{{ labelOf(AGENT_LABELS, row.agent) }}</template>
            </el-table-column>
            <el-table-column label="状态" width="110">
              <template #default="{ row }"><StatusTag :value="row.status" /></template>
            </el-table-column>
            <el-table-column label="输入摘要" min-width="240" show-overflow-tooltip>
              <template #default="{ row }">{{ row.input_summary || '—' }}</template>
            </el-table-column>
            <el-table-column label="耗时" width="100">
              <template #default="{ row }">{{ row.latency_ms ? fmtNum(row.latency_ms) + ' 毫秒' : '—' }}</template>
            </el-table-column>
            <el-table-column label="成本" width="100">
              <template #default="{ row }">{{ row.cost != null ? fmtCost(row.cost) : '—' }}</template>
            </el-table-column>
            <el-table-column label="项目" width="160" show-overflow-tooltip>
              <template #default="{ row }">{{ row.project_id || '—' }}</template>
            </el-table-column>
            <el-table-column label="任务" width="160" show-overflow-tooltip>
              <template #default="{ row }">{{ row.task_id || '—' }}</template>
            </el-table-column>
            <el-table-column label="时间" width="165">
              <template #default="{ row }">{{ fmtTime(row.created_at) }}</template>
            </el-table-column>
          </el-table>
          <EmptyHint v-if="!loading && !runs.length" text="暂无运行记录" />
          <Pager v-model:page="runPage" v-model:page-size="runPageSize" :total="runTotal" @change="loadRuns" />
        </div>
      </el-tab-pane>
    </el-tabs>
  </div>
</template>

<script setup lang="ts">
import { onMounted, reactive, ref } from 'vue'
import { get } from '../api'
import { fmtCost, fmtNum, fmtTime, itemsOf } from '../format'
import { labelOf, AGENT_LABELS, STATUS_LABELS, TASK_TYPE_LABELS } from '../labels'
import store from '../store'
import PageHeader from '../components/PageHeader.vue'
import Pager from '../components/Pager.vue'
import StatusTag from '../components/StatusTag.vue'
import EmptyHint from '../components/EmptyHint.vue'

const loading = ref(false)
const tab = ref('agents')
const agents = ref<any[]>([])
const modelNames = ref<Record<string, string>>({})

const runs = ref<any[]>([])
const runPage = ref(1)
const runPageSize = ref(15)
const runTotal = ref(0)
const runFilter = reactive({ project_id: '', agent: '', status: '' })

function modelName(id: string): string {
  if (!id) return '跟随默认'
  return modelNames.value[id] || id
}

function onTab() {
  if (tab.value === 'runs') loadRuns()
}

function reloadRuns() {
  runPage.value = 1
  loadRuns()
}

async function loadAgents() {
  loading.value = true
  try {
    const data: any = await get('/api/agents')
    agents.value = data?.items || []
  } catch (e) {
    /* 拦截器已提示 */
  } finally {
    loading.value = false
  }
}

async function loadRuns() {
  loading.value = true
  try {
    const data: any = await get('/api/agents/runs', {
      page: runPage.value,
      page_size: runPageSize.value,
      project_id: runFilter.project_id,
      agent: runFilter.agent,
      status: runFilter.status,
    })
    runs.value = itemsOf(data)
    runTotal.value = data?.total ?? runs.value.length
  } catch (e) {
    /* 拦截器已提示 */
  } finally {
    loading.value = false
  }
}

async function loadModels() {
  try {
    const data: any = await get('/api/models')
    for (const m of data?.items || []) modelNames.value[m._id] = m.name
  } catch (e) {
    /* 拦截器已提示 */
  }
}

function loadAll() {
  loadAgents()
  if (tab.value === 'runs') loadRuns()
}

onMounted(() => {
  store.loadProjects()
  loadAgents()
  loadModels()
})
</script>
