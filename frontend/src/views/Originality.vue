<template>
  <div>
    <PageHeader
      title="原创性审查"
      description="章节内 / 章节间 / 跨项目相似度检查记录与重复段落详情"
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
        <el-button type="primary" @click="reload">查询</el-button>
        <el-button @click="reset">重置</el-button>
      </div>

      <el-table :data="items" v-loading="loading">
        <el-table-column label="章节" min-width="200" show-overflow-tooltip>
          <template #default="{ row }">
            <el-link type="primary" @click="openDetail(row)">{{ row.chapter_title || row.chapter_id || '—' }}</el-link>
            <div class="text-muted">{{ fmtTime(row.created_at) }}</div>
          </template>
        </el-table-column>
        <el-table-column label="风险等级" width="130">
          <template #default="{ row }"><StatusTag :value="row.risk_level" /></template>
        </el-table-column>
        <el-table-column label="是否通过" width="110">
          <template #default="{ row }"><StatusTag :value="row.passed" /></template>
        </el-table-column>
        <el-table-column label="章节内最高相似" width="150">
          <template #default="{ row }">{{ row.internal_similarity?.max_score ?? '未知' }}</template>
        </el-table-column>
        <el-table-column label="跨章最高相似" width="150">
          <template #default="{ row }">{{ row.cross_similarity?.max_score ?? '未知' }}</template>
        </el-table-column>
        <el-table-column label="审查模型" min-width="210">
          <template #default="{ row }"><ModelBadge :source="row" show-missing /></template>
        </el-table-column>
        <el-table-column label="重复段落" width="110">
          <template #default="{ row }">{{ (row.duplicate_paragraphs || []).length }}</template>
        </el-table-column>
        <el-table-column label="操作" width="90" fixed="right">
          <template #default="{ row }">
            <el-button size="small" type="primary" text @click="openDetail(row)">详情</el-button>
          </template>
        </el-table-column>
      </el-table>
      <EmptyHint v-if="!loading && !items.length" text="暂无原创性检查记录" />
      <Pager v-model:page="page" v-model:page-size="pageSize" :total="total" @change="load" />
    </div>

    <el-dialog v-model="detailVisible" title="原创性检查详情" width="880px">
      <div v-loading="detailLoading">
        <template v-if="detail">
          <el-descriptions :column="2" border size="small">
            <el-descriptions-item label="风险等级"><StatusTag :value="detail.risk_level" /></el-descriptions-item>
            <el-descriptions-item label="是否通过"><StatusTag :value="detail.passed" /></el-descriptions-item>
            <el-descriptions-item label="章节内最高相似">{{ detail.internal_similarity?.max_score ?? '未知' }}</el-descriptions-item>
            <el-descriptions-item label="跨章最高相似">{{ detail.cross_similarity?.max_score ?? '未知' }}</el-descriptions-item>
            <el-descriptions-item label="创建时间">{{ fmtTime(detail.created_at) }}</el-descriptions-item>
            <el-descriptions-item label="备注">{{ detail.notes || '暂无数据' }}</el-descriptions-item>
            <el-descriptions-item label="审查模型" :span="2"><ModelBadge :source="detail" show-missing /></el-descriptions-item>
          </el-descriptions>

          <div class="nf-card-title mt-12">章节内最相似章节</div>
          <el-table :data="detail.internal_similarity?.top || []" size="small" max-height="240">
            <el-table-column label="相似度" width="110">
              <template #default="{ row }">{{ row.score ?? '—' }}</template>
            </el-table-column>
            <el-table-column label="章节" width="90">
              <template #default="{ row }">第{{ row.chapter_number ?? '—' }}章</template>
            </el-table-column>
            <el-table-column label="标题" min-width="200" show-overflow-tooltip>
              <template #default="{ row }">{{ row.title || '—' }}</template>
            </el-table-column>
          </el-table>
          <EmptyHint v-if="!(detail.internal_similarity?.top || []).length" text="暂无数据" />

          <div class="nf-card-title mt-12">跨项目最相似章节</div>
          <el-table :data="detail.cross_similarity?.top || []" size="small" max-height="240">
            <el-table-column label="相似度" width="110">
              <template #default="{ row }">{{ row.score ?? '—' }}</template>
            </el-table-column>
            <el-table-column label="章节" width="90">
              <template #default="{ row }">第{{ row.chapter_number ?? '—' }}章</template>
            </el-table-column>
            <el-table-column label="标题" min-width="200" show-overflow-tooltip>
              <template #default="{ row }">{{ row.title || '—' }}</template>
            </el-table-column>
          </el-table>
          <EmptyHint v-if="!(detail.cross_similarity?.top || []).length" text="暂无数据" />

          <div class="nf-card-title mt-12">重复段落（{{ (detail.duplicate_paragraphs || []).length }}）</div>
          <el-table :data="detail.duplicate_paragraphs || []" size="small" max-height="260">
            <el-table-column label="首次段落" width="110" prop="first_paragraph" />
            <el-table-column label="重复段落" width="110" prop="duplicate_paragraph" />
            <el-table-column label="相似度" width="100" prop="similarity" />
            <el-table-column label="证据" min-width="320" show-overflow-tooltip>
              <template #default="{ row }">{{ row.evidence || '—' }}</template>
            </el-table-column>
          </el-table>
          <EmptyHint v-if="!(detail.duplicate_paragraphs || []).length" text="无重复段落" />

          <div class="nf-card-title mt-12">问题清单（{{ (detail.issues || []).length }}）</div>
          <div v-for="(it, i) in detail.issues || []" :key="i" class="nf-diff-block nf-diff-removed">
            <template v-if="typeof it === 'string'">{{ it }}</template>
            <template v-else>
              <el-tag size="small" :type="it.severity === 'critical' ? 'danger' : it.severity === 'major' ? 'warning' : 'info'">
                {{ labelOf(SEVERITY_LABELS, it.severity || 'unknown') }}
              </el-tag>
              <b style="margin-left: 6px">{{ it.type || '问题' }}</b>
              <div style="margin-top: 6px" v-if="it.evidence"><b>证据：</b>{{ it.evidence }}</div>
              <div v-if="it.suggestion"><b>建议：</b>{{ it.suggestion }}</div>
            </template>
          </div>
          <EmptyHint v-if="!(detail.issues || []).length" text="无问题记录" />
        </template>
      </div>
    </el-dialog>
  </div>
</template>

<script setup lang="ts">
import { onMounted, ref } from 'vue'
import { get } from '../api'
import { fmtTime, itemsOf } from '../format'
import { labelOf, SEVERITY_LABELS } from '../labels'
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
  reload()
}

async function load() {
  loading.value = true
  try {
    const data: any = await get('/api/originality-checks', {
      page: page.value,
      page_size: pageSize.value,
      project_id: projectId.value,
      passed: passed.value,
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
    detail.value = await get(`/api/originality-checks/${row._id}`)
  } catch (e) {
    /* 拦截器已提示 */
  } finally {
    detailLoading.value = false
  }
}

onMounted(() => {
  store.loadProjects()
  projectId.value = store.currentProjectId
  load()
})
</script>
