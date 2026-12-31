<template>
  <div>
    <PageHeader
      title="日志中心"
      description="系统日志检索与任务状态变更历史"
    >
      <template #actions>
        <el-button :loading="loading" @click="loadTab">刷新</el-button>
      </template>
    </PageHeader>

    <el-tabs v-model="tab" @tab-change="loadTab">
      <el-tab-pane label="系统日志" name="logs">
        <div class="nf-card">
          <div class="toolbar">
            <el-input v-model="logFilter.search" placeholder="搜索消息内容" clearable style="width: 240px" @keyup.enter="reloadLogs" />
            <el-select v-model="logFilter.category" placeholder="分类" clearable filterable style="width: 180px" @change="reloadLogs">
              <el-option v-for="c in facets.categories" :key="c" :label="labelOf(LOG_CATEGORY_LABELS, c)" :value="c" />
            </el-select>
            <el-select v-model="logFilter.level" placeholder="级别" clearable style="width: 140px" @change="reloadLogs">
              <el-option v-for="l in facets.levels" :key="l" :label="labelOf(LEVEL_LABELS, l)" :value="l" />
            </el-select>
            <el-select v-model="logFilter.project_id" placeholder="项目（空=全部）" clearable filterable style="width: 240px" @change="reloadLogs">
              <el-option v-for="p in store.projects" :key="p._id" :label="p.name" :value="p._id" />
            </el-select>
            <el-button type="primary" @click="reloadLogs">查询</el-button>
            <el-button @click="resetLogs">重置</el-button>
          </div>

          <el-table :data="logs" v-loading="loading" empty-text="暂无日志">
            <el-table-column label="时间" width="175">
              <template #default="{ row }">{{ fmtTime(row.created_at) }}</template>
            </el-table-column>
            <el-table-column label="级别" width="110">
              <template #default="{ row }"><StatusTag :value="row.level || 'INFO'" /></template>
            </el-table-column>
            <el-table-column label="分类" width="150">
              <template #default="{ row }">
                <el-tag size="small" effect="plain">{{ labelOf(LOG_CATEGORY_LABELS, row.category) }}</el-tag>
              </template>
            </el-table-column>
            <el-table-column label="消息" min-width="360" show-overflow-tooltip>
              <template #default="{ row }">{{ row.message }}</template>
            </el-table-column>
            <el-table-column label="项目" width="170" show-overflow-tooltip>
              <template #default="{ row }">{{ row.project_id || '—' }}</template>
            </el-table-column>
            <el-table-column label="任务" width="170" show-overflow-tooltip>
              <template #default="{ row }">{{ row.task_id || '—' }}</template>
            </el-table-column>
          </el-table>
          <Pager v-model:page="logPage" v-model:page-size="logPageSize" :total="logTotal" @change="loadLogs" />
        </div>
      </el-tab-pane>

      <el-tab-pane label="任务状态变更" name="transitions">
        <div class="nf-card">
          <div class="toolbar">
            <el-input v-model="trFilter.task_id" placeholder="任务 ID" clearable style="width: 260px" @keyup.enter="reloadTr" />
            <el-select v-model="trFilter.project_id" placeholder="项目（空=全部）" clearable filterable style="width: 240px" @change="reloadTr">
              <el-option v-for="p in store.projects" :key="p._id" :label="p.name" :value="p._id" />
            </el-select>
            <el-button type="primary" @click="reloadTr">查询</el-button>
            <el-button @click="resetTr">重置</el-button>
          </div>

          <el-table :data="transitions" v-loading="loading" empty-text="暂无状态变更记录">
            <el-table-column label="时间" width="175">
              <template #default="{ row }">{{ fmtTime(row.created_at) }}</template>
            </el-table-column>
            <el-table-column label="从状态" width="160">
              <template #default="{ row }"><StatusTag :value="row.from_status" /></template>
            </el-table-column>
            <el-table-column label="到状态" width="160">
              <template #default="{ row }"><StatusTag :value="row.to_status" /></template>
            </el-table-column>
            <el-table-column label="原因" min-width="300" show-overflow-tooltip>
              <template #default="{ row }">{{ row.reason || '—' }}</template>
            </el-table-column>
            <el-table-column label="项目" width="170" show-overflow-tooltip>
              <template #default="{ row }">{{ row.project_id || '—' }}</template>
            </el-table-column>
            <el-table-column label="任务" width="180" show-overflow-tooltip>
              <template #default="{ row }">
                <el-link v-if="row.task_id" type="primary" @click="$router.push({ path: '/tasks', query: { task_id: row.task_id } })">
                  {{ row.task_id }}
                </el-link>
                <span v-else class="text-muted">—</span>
              </template>
            </el-table-column>
          </el-table>
          <Pager v-model:page="trPage" v-model:page-size="trPageSize" :total="trTotal" @change="loadTr" />
        </div>
      </el-tab-pane>
    </el-tabs>
  </div>
</template>

<script setup lang="ts">
import { onMounted, reactive, ref, watch } from 'vue'
import { get } from '../api'
import { fmtTime, itemsOf } from '../format'
import { labelOf, LEVEL_LABELS, LOG_CATEGORY_LABELS } from '../labels'
import store from '../store'
import PageHeader from '../components/PageHeader.vue'
import Pager from '../components/Pager.vue'
import StatusTag from '../components/StatusTag.vue'

const loading = ref(false)
const tab = ref('logs')

const logs = ref<any[]>([])
const logPage = ref(1)
const logPageSize = ref(25)
const logTotal = ref(0)
const logFilter = reactive({ search: '', category: '', level: '', project_id: '' })
const facets = ref<{ categories: string[]; levels: string[] }>({ categories: [], levels: [] })

const transitions = ref<any[]>([])
const trPage = ref(1)
const trPageSize = ref(25)
const trTotal = ref(0)
const trFilter = reactive({ task_id: '', project_id: '' })

function loadTab() {
  if (tab.value === 'logs') loadLogs()
  else loadTr()
}

function reloadLogs() {
  logPage.value = 1
  loadLogs()
}

function resetLogs() {
  Object.assign(logFilter, { search: '', category: '', level: '', project_id: '' })
  reloadLogs()
}

async function loadLogs() {
  loading.value = true
  try {
    const data: any = await get('/api/logs', {
      page: logPage.value,
      page_size: logPageSize.value,
      ...logFilter,
    })
    logs.value = itemsOf(data)
    logTotal.value = data?.total ?? logs.value.length
    if (data?.facets) facets.value = data.facets
  } catch (e) {
    /* 拦截器已提示 */
  } finally {
    loading.value = false
  }
}

function reloadTr() {
  trPage.value = 1
  loadTr()
}

function resetTr() {
  Object.assign(trFilter, { task_id: '', project_id: '' })
  reloadTr()
}

async function loadTr() {
  loading.value = true
  try {
    const data: any = await get('/api/logs/transitions', {
      page: trPage.value,
      page_size: trPageSize.value,
      ...trFilter,
    })
    transitions.value = itemsOf(data)
    trTotal.value = data?.total ?? transitions.value.length
  } catch (e) {
    /* 拦截器已提示 */
  } finally {
    loading.value = false
  }
}

watch(
  () => store.currentProjectId,
  (id) => {
    logFilter.project_id = id || ''
    trFilter.project_id = id || ''
    reloadLogs()
    reloadTr()
  },
)

onMounted(() => {
  store.loadProjects()
  if (store.currentProjectId) {
    logFilter.project_id = store.currentProjectId
    trFilter.project_id = store.currentProjectId
  }
  loadLogs()
})
</script>
