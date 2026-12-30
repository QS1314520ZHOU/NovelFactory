<template>
  <div>
    <PageHeader
      title="合规审查"
      description="合规检查记录：违规项、预筛命中与人工处理结果（一票否决）"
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
            <div class="text-muted">第{{ row.chapter_number ?? '—' }}章</div>
          </template>
        </el-table-column>
        <el-table-column label="是否通过" width="110">
          <template #default="{ row }"><StatusTag :value="row.passed" /></template>
        </el-table-column>
        <el-table-column label="风险等级" width="120">
          <template #default="{ row }"><StatusTag :value="row.risk_level" /></template>
        </el-table-column>
        <el-table-column label="章节状态" width="150">
          <template #default="{ row }"><StatusTag :value="row.chapter_status" /></template>
        </el-table-column>
        <el-table-column label="违规数" width="90">
          <template #default="{ row }">
            <el-tag :type="(row.violations || []).length ? 'danger' : 'success'" size="small">
              {{ (row.violations || []).length }}
            </el-tag>
          </template>
        </el-table-column>
        <el-table-column label="摘要" min-width="240" show-overflow-tooltip>
          <template #default="{ row }">{{ row.summary || '暂无数据' }}</template>
        </el-table-column>
        <el-table-column label="审查模型" min-width="210">
          <template #default="{ row }"><ModelBadge :source="row" show-missing /></template>
        </el-table-column>
        <el-table-column label="处理结果" min-width="180" show-overflow-tooltip>
          <template #default="{ row }">
            <template v-if="row.resolution">
              <el-tag size="small" :type="row.resolution.action === 'release_requires_rewrite' ? 'warning' : 'info'">
                {{ labelOf(RESOLUTION_LABELS, row.resolution.action) }}
              </el-tag>
              <div class="text-muted">{{ row.resolution.note }}</div>
            </template>
            <span v-else class="text-muted">未处理</span>
          </template>
        </el-table-column>
        <el-table-column label="操作" width="150" fixed="right">
          <template #default="{ row }">
            <el-button size="small" type="primary" text @click="openDetail(row)">详情</el-button>
            <el-button size="small" type="warning" text @click="openResolve(row)">处理</el-button>
          </template>
        </el-table-column>
      </el-table>
      <EmptyHint v-if="!loading && !items.length" text="暂无合规检查记录" />
      <Pager v-model:page="page" v-model:page-size="pageSize" :total="total" @change="load" />
    </div>

    <!-- 详情 -->
    <el-dialog v-model="detailVisible" title="合规检查详情" width="880px">
      <div v-loading="detailLoading">
        <template v-if="detail">
          <el-descriptions :column="2" border size="small">
            <el-descriptions-item label="是否通过"><StatusTag :value="detail.passed" /></el-descriptions-item>
            <el-descriptions-item label="风险等级"><StatusTag :value="detail.risk_level" /></el-descriptions-item>
            <el-descriptions-item label="章节">第{{ detail.chapter_number ?? '—' }}章（{{ detail.chapter_id || '—' }}）</el-descriptions-item>
            <el-descriptions-item label="版本/轮次">v{{ detail.version_number ?? '—' }} / 第{{ detail.round ?? '—' }}轮</el-descriptions-item>
            <el-descriptions-item label="创建时间">{{ fmtTime(detail.created_at) }}</el-descriptions-item>
            <el-descriptions-item label="处理状态">
              {{ detail.resolution ? labelOf(RESOLUTION_LABELS, detail.resolution.action) : '未处理' }}
            </el-descriptions-item>
            <el-descriptions-item label="摘要" :span="2">{{ detail.summary || '暂无数据' }}</el-descriptions-item>
            <el-descriptions-item label="审查模型" :span="2"><ModelBadge :source="detail" show-missing /></el-descriptions-item>
          </el-descriptions>

          <div class="nf-card-title mt-12">违规项（{{ (detail.violations || []).length }}）</div>
          <el-table :data="detail.violations || []" size="small" max-height="300">
            <el-table-column label="类别" width="140" prop="category" />
            <el-table-column label="严重度" width="110">
              <template #default="{ row }">
                <el-tag size="small" :type="row.severity === 'critical' ? 'danger' : row.severity === 'major' ? 'warning' : 'info'">
                  {{ labelOf(SEVERITY_LABELS, row.severity || 'unknown') }}
                </el-tag>
              </template>
            </el-table-column>
            <el-table-column label="证据" min-width="240" show-overflow-tooltip>
              <template #default="{ row }">{{ row.evidence || '—' }}</template>
            </el-table-column>
            <el-table-column label="原因" min-width="220" show-overflow-tooltip>
              <template #default="{ row }">{{ row.reason || '—' }}</template>
            </el-table-column>
            <el-table-column label="建议" min-width="220" show-overflow-tooltip>
              <template #default="{ row }">{{ row.suggestion || '—' }}</template>
            </el-table-column>
          </el-table>
          <EmptyHint v-if="!(detail.violations || []).length" text="无违规记录" />

          <div class="nf-card-title mt-12">预筛命中（{{ (detail.prefilter_hits || []).length }}）</div>
          <el-table :data="detail.prefilter_hits || []" size="small" max-height="240">
            <el-table-column label="类别" width="150" prop="category" />
            <el-table-column label="严重度" width="110"><template #default="{ row }">{{ labelOf(SEVERITY_LABELS, row.severity) }}</template></el-table-column>
            <el-table-column label="命中说明" min-width="260" show-overflow-tooltip>
              <template #default="{ row }">{{ row.reason || '—' }}</template>
            </el-table-column>
            <el-table-column label="证据" min-width="260" show-overflow-tooltip>
              <template #default="{ row }">{{ row.evidence || '—' }}</template>
            </el-table-column>
          </el-table>
          <EmptyHint v-if="!(detail.prefilter_hits || []).length" text="无预筛命中" />

          <div class="nf-card-title mt-12">处理记录</div>
          <JsonBlock v-if="detail.resolution" :value="detail.resolution" />
          <div v-else class="text-muted">尚未处理</div>
        </template>
      </div>
    </el-dialog>

    <!-- 处理 -->
    <el-dialog v-model="resolveVisible" title="记录合规问题处理结果" width="640px">
      <el-form label-width="90px">
        <el-form-item label="处理动作" required>
          <el-radio-group v-model="resolveForm.action">
            <el-radio value="confirm_quarantine">确认隔离</el-radio>
            <el-radio value="release_requires_rewrite">改写后放行</el-radio>
            <el-radio value="note">仅记录</el-radio>
          </el-radio-group>
        </el-form-item>
        <el-form-item label="处理说明" required>
          <el-input v-model="resolveForm.resolution" type="textarea" :rows="4" placeholder="填写人工判断依据与后续处理" />
        </el-form-item>
      </el-form>
      <template #footer>
        <el-button @click="resolveVisible = false">取消</el-button>
        <el-button type="primary" :loading="resolving" @click="doResolve">提交</el-button>
      </template>
    </el-dialog>
  </div>
</template>

<script setup lang="ts">
import { onMounted, reactive, ref } from 'vue'
import { ElMessage } from 'element-plus'
import { get, post } from '../api'
import { fmtTime, itemsOf } from '../format'
import { labelOf, RESOLUTION_LABELS, SEVERITY_LABELS } from '../labels'
import store from '../store'
import PageHeader from '../components/PageHeader.vue'
import Pager from '../components/Pager.vue'
import StatusTag from '../components/StatusTag.vue'
import EmptyHint from '../components/EmptyHint.vue'
import JsonBlock from '../components/JsonBlock.vue'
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

const resolveVisible = ref(false)
const resolving = ref(false)
const resolveForm = reactive({ resolution: '', action: 'confirm_quarantine' })
const resolveTarget = ref<any>(null)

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
    const data: any = await get('/api/compliance-checks', {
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
    detail.value = await get(`/api/compliance-checks/${row._id}`)
  } catch (e) {
    /* 拦截器已提示 */
  } finally {
    detailLoading.value = false
  }
}

function openResolve(row: any) {
  resolveTarget.value = row
  resolveForm.resolution = ''
  resolveForm.action = 'confirm_quarantine'
  resolveVisible.value = true
}

async function doResolve() {
  if (!resolveForm.resolution.trim()) {
    ElMessage.warning('请填写处理说明')
    return
  }
  resolving.value = true
  try {
    await post(`/api/compliance-checks/${resolveTarget.value._id}/resolve`, { ...resolveForm })
    ElMessage.success('处理结果已记录')
    resolveVisible.value = false
    load()
  } catch (e) {
    /* 拦截器已提示 */
  } finally {
    resolving.value = false
  }
}

onMounted(() => {
  store.loadProjects()
  projectId.value = store.currentProjectId
  load()
})
</script>
