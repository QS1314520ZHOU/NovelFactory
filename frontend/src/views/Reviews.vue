<template>
  <div>
    <PageHeader
      title="质量审查"
      description="多维度审稿记录检索：总分达标且无致命/确定性硬伤/单维度过低才通过；严重问题在总分达标时为建议并留痕"
    >
      <template #actions>
        <el-button :loading="loading" @click="load">刷新</el-button>
      </template>
    </PageHeader>

    <div class="nf-card">
      <div class="toolbar">
        <el-select v-model="projectId" placeholder="项目（空=全部）" clearable filterable style="width: 240px" @change="reload">
          <el-option v-for="p in store.projects" :key="p._id" :label="p.name" :value="p._id" />
        </el-select>
        <el-select v-model="passed" placeholder="是否通过" clearable style="width: 140px" @change="reload">
          <el-option label="通过" value="true" />
          <el-option label="未通过" value="false" />
        </el-select>
        <el-select v-model="severity" placeholder="问题严重度" clearable style="width: 150px" @change="reload">
          <el-option v-for="s in ['critical', 'major', 'minor']" :key="s" :label="labelOf(SEVERITY_LABELS, s)" :value="s" />
        </el-select>
        <el-button type="primary" @click="reload">查询</el-button>
        <el-button @click="reset">重置</el-button>
      </div>

      <el-table :data="items" v-loading="loading" empty-text="暂无审稿记录">
        <el-table-column label="章节" min-width="200" show-overflow-tooltip>
          <template #default="{ row }">
            <el-link type="primary" @click="openDetail(row)">{{ row.chapter_title || row.chapter_id || '—' }}</el-link>
            <div class="text-muted">轮次 {{ row.round ?? '—' }} · 版本 v{{ row.version_number ?? '—' }}</div>
          </template>
        </el-table-column>
        <el-table-column label="总分" width="90">
          <template #default="{ row }"><b>{{ row.total ?? '—' }}</b></template>
        </el-table-column>
        <el-table-column label="是否通过" width="110">
          <template #default="{ row }"><StatusTag :value="row.passed" /></template>
        </el-table-column>
        <el-table-column label="问题数（致命/严重/轻微）" width="210">
          <template #default="{ row }">
            <el-tag size="small" type="danger">致命 {{ row.issue_counts?.critical ?? 0 }}</el-tag>
            <el-tag size="small" type="warning" style="margin-left: 4px">严重 {{ row.issue_counts?.major ?? 0 }}</el-tag>
            <el-tag size="small" style="margin-left: 4px">轻微 {{ row.issue_counts?.minor ?? 0 }}</el-tag>
          </template>
        </el-table-column>
        <el-table-column label="摘要" min-width="260" show-overflow-tooltip>
          <template #default="{ row }">{{ row.summary || '暂无数据' }}</template>
        </el-table-column>
        <el-table-column label="审查模型" min-width="210">
          <template #default="{ row }"><ModelBadge :source="row" show-missing /></template>
        </el-table-column>
        <el-table-column label="创建时间" width="165">
          <template #default="{ row }">{{ fmtTime(row.created_at) }}</template>
        </el-table-column>
        <el-table-column label="操作" width="90" fixed="right">
          <template #default="{ row }">
            <el-button size="small" type="primary" text @click="openDetail(row)">详情</el-button>
          </template>
        </el-table-column>
      </el-table>
      <Pager v-model:page="page" v-model:page-size="pageSize" :total="total" @change="load" />
    </div>

    <el-dialog v-model="detailVisible" title="审稿详情" width="min(820px, 94vw)">
      <div v-loading="detailLoading">
        <template v-if="detail">
          <el-descriptions :column="2" border size="small">
            <el-descriptions-item label="总分">{{ detail.total ?? '—' }}</el-descriptions-item>
            <el-descriptions-item label="是否通过"><StatusTag :value="detail.passed" /></el-descriptions-item>
            <el-descriptions-item label="硬性未通过">
              <el-tag v-if="detail.hard_rule_failed" size="small" type="danger">是（致命/确定性硬伤/单维度过低）</el-tag>
              <span v-else>否</span>
            </el-descriptions-item>
            <el-descriptions-item label="轮次">{{ detail.round ?? '—' }}</el-descriptions-item>
            <el-descriptions-item label="版本">v{{ detail.version_number ?? '—' }}</el-descriptions-item>
            <el-descriptions-item label="章节">{{ detail.chapter_title || detail.chapter_id || '—' }}</el-descriptions-item>
            <el-descriptions-item label="创建时间">{{ fmtTime(detail.created_at) }}</el-descriptions-item>
            <el-descriptions-item label="审查模型" :span="2"><ModelBadge :source="detail" show-missing /></el-descriptions-item>
            <el-descriptions-item label="摘要" :span="2">{{ detail.summary || '暂无数据' }}</el-descriptions-item>
          </el-descriptions>

          <div class="nf-card-title mt-12">六维评分</div>
          <div style="display: flex; gap: 18px; flex-wrap: wrap">
            <div v-for="(v, k) in detail.scores || {}" :key="k" style="min-width: 200px">
              <div class="text-muted">{{ labelOf(SCORE_LABELS, k) }}</div>
              <el-progress :percentage="Math.min(100, Number(v) || 0)" :stroke-width="14" />
            </div>
          </div>
          <EmptyHint v-if="!Object.keys(detail.scores || {}).length" text="暂无评分数据" />

          <div class="nf-card-title mt-12">问题清单（{{ (detail.issues || []).length }}）</div>
          <div v-for="(it, i) in detail.issues || []" :key="i" class="nf-diff-block" :class="severityClass(it.severity)">
            <el-tag size="small" :type="severityTag(it.severity)">{{ labelOf(SEVERITY_LABELS, it.severity || 'unknown') }}</el-tag>
            <b v-if="it.type || it.issue_type" style="margin-left: 6px">{{ it.type || it.issue_type }}</b>
            <el-tag v-if="it.downgraded" size="small" type="info" style="margin-left: 6px">达标降级建议</el-tag>
            <div v-if="it.evidence" style="margin-top: 6px"><b>证据：</b>{{ it.evidence }}</div>
            <div v-if="it.location"><b>位置：</b>{{ it.location }}</div>
            <div v-if="it.suggestion"><b>建议：</b>{{ it.suggestion }}</div>
            <div v-if="it.description && !it.evidence"><b>描述：</b>{{ it.description }}</div>
          </div>
          <EmptyHint v-if="!(detail.issues || []).length" text="无问题记录" />
        </template>
      </div>
    </el-dialog>
  </div>
</template>

<script setup lang="ts">
import { onMounted, ref, watch } from 'vue'
import { get } from '../api'
import { fmtTime, itemsOf } from '../format'
import { labelOf, SCORE_LABELS, SEVERITY_LABELS } from '../labels'
import store from '../store'
import PageHeader from '../components/PageHeader.vue'
import Pager from '../components/Pager.vue'
import StatusTag from '../components/StatusTag.vue'
import EmptyHint from '../components/EmptyHint.vue'
import ModelBadge from '../components/ModelBadge.vue'

const loading = ref(false)
const items = ref<any[]>([])
const total = ref(0)
const page = ref(1)
const pageSize = ref(12)
const projectId = ref('')
const passed = ref('')
const severity = ref('')

const detailVisible = ref(false)
const detailLoading = ref(false)
const detail = ref<any>(null)

function reload() {
  page.value = 1
  load()
}

function reset() {
  projectId.value = ''
  passed.value = ''
  severity.value = ''
  reload()
}

async function load() {
  loading.value = true
  try {
    const data: any = await get('/api/reviews', {
      page: page.value,
      page_size: pageSize.value,
      project_id: projectId.value,
      passed: passed.value,
      severity: severity.value,
    })
    items.value = itemsOf(data)
    total.value = data?.total ?? items.value.length
  } catch (e) {
    /* 拦截器已提示 */
  } finally {
    loading.value = false
  }
}

async function openDetail(row: any) {
  detailVisible.value = true
  detail.value = null
  detailLoading.value = true
  try {
    detail.value = await get(`/api/reviews/${row._id}`)
  } catch (e) {
    /* 拦截器已提示 */
  } finally {
    detailLoading.value = false
  }
}

function severityTag(s: string): 'primary' | 'success' | 'warning' | 'danger' | 'info' {
  return ({ critical: 'danger', major: 'warning', minor: 'info' } as any)[s] || 'info'
}

function severityClass(s: string): string {
  return ({ critical: 'nf-diff-removed', major: 'nf-diff-changed', minor: 'nf-diff-equal' } as any)[s] || 'nf-diff-equal'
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
  projectId.value = store.currentProjectId
  load()
})
</script>
