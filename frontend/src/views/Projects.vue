<template>
  <div>
    <PageHeader title="项目列表" description="小说项目的分页检索、新建、删除与进入详情">
      <template #actions>
        <el-button type="primary" @click="openCreate">新建项目</el-button>
        <el-button :loading="loading" @click="load">刷新</el-button>
      </template>
    </PageHeader>

    <div class="nf-card">
      <div class="toolbar">
        <el-input v-model="search" placeholder="搜索项目名称 / 描述" clearable style="width: 240px" @keyup.enter="reload" />
        <el-select v-model="status" placeholder="状态筛选" clearable style="width: 150px" @change="reload">
          <el-option v-for="s in statusOptions" :key="s" :label="labelOf(STATUS_LABELS, s)" :value="s" />
        </el-select>
        <el-input v-model="genre" placeholder="题材筛选" clearable style="width: 150px" @keyup.enter="reload" />
        <el-button type="primary" @click="reload">查询</el-button>
        <el-button @click="reset">重置</el-button>
      </div>

      <el-table :data="items" v-loading="loading" size="default">
        <el-table-column label="项目名称" min-width="200" show-overflow-tooltip>
          <template #default="{ row }">
            <el-link type="primary" @click.stop="$router.push(`/projects/${row._id}`)">{{ row.name }}</el-link>
            <div class="text-muted">{{ row._id }}</div>
          </template>
        </el-table-column>
        <el-table-column label="题材" width="120">
          <template #default="{ row }">{{ row.genre || '—' }}</template>
        </el-table-column>
        <el-table-column label="状态" width="120">
          <template #default="{ row }"><StatusTag :value="row.status" /></template>
        </el-table-column>
        <el-table-column label="章节数" width="90">
          <template #default="{ row }">{{ row.stats?.chapters ?? '—' }}</template>
        </el-table-column>
        <el-table-column label="已归档" width="90">
          <template #default="{ row }">{{ row.stats?.archived_chapters ?? '—' }}</template>
        </el-table-column>
        <el-table-column label="进行中任务" width="110">
          <template #default="{ row }">{{ row.stats?.active_tasks ?? '—' }}</template>
        </el-table-column>
        <el-table-column label="成本" width="110">
          <template #default="{ row }">{{ row.stats?.cost != null ? fmtCost(row.stats.cost) : '—' }}</template>
        </el-table-column>
        <el-table-column label="目标章数" width="100">
          <template #default="{ row }">{{ row.target_chapters ?? '—' }}</template>
        </el-table-column>
        <el-table-column label="更新时间" width="165">
          <template #default="{ row }">{{ fmtTime(row.updated_at) }}</template>
        </el-table-column>
        <el-table-column label="操作" width="150" fixed="right">
          <template #default="{ row }">
            <el-button size="small" type="primary" text @click="$router.push(`/projects/${row._id}`)">详情</el-button>
            <el-popconfirm title="确定删除该项目？（有章节或进行中任务时后端会拒绝）" @confirm="remove(row)">
              <template #reference>
                <el-button size="small" type="danger" text>删除</el-button>
              </template>
            </el-popconfirm>
          </template>
        </el-table-column>
      </el-table>
      <EmptyHint v-if="!loading && !items.length" text="暂无项目，点击右上角新建项目" />
      <Pager v-model:page="page" v-model:page-size="pageSize" :total="total" @change="load" />
    </div>

    <el-dialog v-model="createVisible" title="新建项目" width="640px">
      <el-form :model="form" label-width="110px">
        <el-form-item label="项目名称" required>
          <el-input v-model="form.name" maxlength="60" show-word-limit placeholder="唯一名称" />
        </el-form-item>
        <el-form-item label="题材">
          <el-input v-model="form.genre" placeholder="如：都市、玄幻、悬疑" />
        </el-form-item>
        <el-form-item label="简介">
          <el-input v-model="form.description" type="textarea" :rows="3" />
        </el-form-item>
        <el-form-item label="目标读者">
          <el-input v-model="form.target_audience" placeholder="如：18-35 岁男性读者" />
        </el-form-item>
        <el-form-item label="风格指南">
          <el-input v-model="form.style_guide" type="textarea" :rows="2" placeholder="文风、叙事视角等约束" />
        </el-form-item>
        <el-form-item label="目标章数">
          <el-input-number v-model="form.target_chapters" :min="1" :max="10000" />
        </el-form-item>
        <el-form-item label="成本上限">
          <el-input-number v-model="form.cost_limit" :min="0" :step="1" />
          <span class="text-muted" style="margin-left: 8px">0 表示不限制</span>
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
import { onMounted, reactive, ref } from 'vue'
import { useRouter } from 'vue-router'
import { ElMessage } from 'element-plus'
import { del, get, post } from '../api'
import { fmtCost, fmtTime, itemsOf } from '../format'
import { labelOf, STATUS_LABELS } from '../labels'
import store from '../store'
import PageHeader from '../components/PageHeader.vue'
import Pager from '../components/Pager.vue'
import StatusTag from '../components/StatusTag.vue'
import EmptyHint from '../components/EmptyHint.vue'

const router = useRouter()
const loading = ref(false)
const items = ref<any[]>([])
const total = ref(0)
const page = ref(1)
const pageSize = ref(12)
const search = ref('')
const status = ref('')
const genre = ref('')
const statusOptions = ['draft', 'planning', 'writing', 'archived', 'published']

const createVisible = ref(false)
const creating = ref(false)
const form = reactive({
  name: '',
  genre: '',
  description: '',
  target_audience: '',
  style_guide: '',
  target_chapters: 200,
  cost_limit: 0,
})

function reload() {
  page.value = 1
  load()
}

function reset() {
  search.value = ''
  status.value = ''
  genre.value = ''
  reload()
}

async function load() {
  loading.value = true
  try {
    const data: any = await get('/api/projects', {
      page: page.value,
      page_size: pageSize.value,
      search: search.value,
      status: status.value,
      genre: genre.value,
    })
    items.value = itemsOf(data)
    total.value = data?.total ?? items.value.length
  } catch (e) {
    /* 拦截器已提示 */
  } finally {
    loading.value = false
  }
}

function openCreate() {
  Object.assign(form, {
    name: '',
    genre: '',
    description: '',
    target_audience: '',
    style_guide: '',
    target_chapters: 200,
    cost_limit: 0,
  })
  createVisible.value = true
}

async function create() {
  if (!form.name.trim()) {
    ElMessage.warning('请填写项目名称')
    return
  }
  creating.value = true
  try {
    const res: any = await post('/api/projects', { ...form })
    ElMessage.success('项目已创建')
    createVisible.value = false
    store.loadProjects()
    load()
    if (res?._id) router.push(`/projects/${res._id}`)
  } catch (e) {
    /* 拦截器已提示 */
  } finally {
    creating.value = false
  }
}

async function remove(row: any) {
  try {
    const res: any = await del(`/api/projects/${row._id}`)
    ElMessage.success(res?.message || '项目已删除')
    store.loadProjects()
    load()
  } catch (e) {
    /* 拦截器已提示（409 会展示后端原因） */
  }
}

onMounted(load)
</script>
