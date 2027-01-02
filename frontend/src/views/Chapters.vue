<template>
  <div>
    <PageHeader
      title="章节"
      description="章节列表检索、正文查看、版本对比、审稿意见、原创性与合规记录"
    >
      <template #actions>
        <el-button :loading="loading" @click="load">刷新</el-button>
      </template>
    </PageHeader>

    <div class="nf-card">
      <div class="toolbar">
        <el-input v-model="search" placeholder="搜索标题 / 摘要" clearable style="width: 220px" @keyup.enter="reload" />
        <el-select v-model="projectId" placeholder="项目（空=全部）" clearable filterable style="width: 240px" @change="onProjectChange">
          <el-option v-for="p in store.projects" :key="p._id" :label="p.name" :value="p._id" />
        </el-select>
        <el-select v-model="volume" placeholder="分卷" clearable style="width: 200px" :disabled="!projectId" @change="reload">
          <el-option v-for="v in volumeOptions" :key="v.number" :label="v.display_name || `第${v.number}卷`" :value="v.number" />
        </el-select>
        <el-select v-model="status" placeholder="状态" clearable style="width: 180px" @change="reload">
          <el-option v-for="s in statuses" :key="s" :label="labelOf(STATUS_LABELS, s)" :value="s" />
        </el-select>
        <el-button type="primary" @click="reload">查询</el-button>
        <el-button @click="reset">重置</el-button>
      </div>

      <el-table :data="items" v-loading="loading" empty-text="暂无章节">
        <el-table-column label="章节" min-width="220">
          <template #default="{ row }">
            <el-link type="primary" @click="openChapter(row)">{{ row.title || `第${row.chapter_number}章` }}</el-link>
            <div class="text-muted">{{ row.volume_display_name || '未分卷' }} · 第{{ row.chapter_number }}章 · {{ row.project_name || '未关联项目' }}</div>
            <ModelBadge :source="row" />
          </template>
        </el-table-column>
        <el-table-column label="状态" width="150">
          <template #default="{ row }"><StatusTag :value="row.status" /></template>
        </el-table-column>
        <el-table-column label="字数" width="90">
          <template #default="{ row }">{{ fmtNum(row.word_count) }}</template>
        </el-table-column>
        <el-table-column label="版本数" width="90">
          <template #default="{ row }">{{ row.version_count ?? '—' }}</template>
        </el-table-column>
        <el-table-column label="摘要" min-width="260" show-overflow-tooltip>
          <template #default="{ row }">{{ row.summary || '暂无数据' }}</template>
        </el-table-column>
        <el-table-column label="更新时间" width="165">
          <template #default="{ row }">{{ fmtTime(row.updated_at) }}</template>
        </el-table-column>
        <el-table-column label="操作" width="170" fixed="right">
          <template #default="{ row }">
            <el-button size="small" type="primary" text @click="openChapter(row)">查看正文</el-button>
            <el-button
              v-if="row.status === 'FAILED'"
              size="small"
              type="danger"
              text
              :loading="retrying === row._id"
              @click="retryChapter(row)"
            >重试</el-button>
          </template>
        </el-table-column>
      </el-table>
      <Pager v-model:page="page" v-model:page-size="pageSize" :total="total" @change="load" />
    </div>

    <!-- 章节详情 -->
    <el-drawer v-model="drawerVisible" :title="current ? `第${current.chapter_number}章 · ${current.title || '未命名'}` : '章节详情'" size="min(72%, 94vw)">
      <div v-loading="detailLoading">
        <template v-if="detail">
          <el-alert v-if="detail.status === 'FAILED'" type="error" :closable="false" style="margin-bottom: 12px">
            <template #title>
              <span>本章生产失败（返工后仍未通过审查或任务异常），可重试并从最新稿继续审查</span>
              <el-button
                size="small"
                type="primary"
                :loading="retrying === detail._id"
                style="margin-left: 12px"
                @click="retryChapter(detail)"
              >重试本章</el-button>
            </template>
          </el-alert>
          <el-alert v-if="detail.auto_selected" type="warning" :closable="false" style="margin-bottom: 12px"
            :title="`返工上限自动选优通过：选 v${detail.auto_selected.version_number}（${detail.auto_selected.total} 分）归档待发布`"
            :description="(detail.publish_risk_flags || []).join('；') || '无遗留风险'" />
          <el-tabs v-model="detailTab">
            <el-tab-pane label="正文" name="content">
              <el-descriptions :column="2" border size="small" style="margin-bottom: 12px">
                <el-descriptions-item label="状态"><StatusTag :value="detail.status" /></el-descriptions-item>
                <el-descriptions-item label="所属卷">{{ detail.volume_display_name || '未分卷' }}</el-descriptions-item>
                <el-descriptions-item label="字数">{{ fmtNum(detail.word_count) }}</el-descriptions-item>
                <el-descriptions-item label="写作模型" :span="2">
                  <ModelBadge :attribution="currentVersionAttribution" :source="detail" show-missing />
                </el-descriptions-item>
                <el-descriptions-item label="摘要" :span="2">{{ detail.summary || '暂无数据' }}</el-descriptions-item>
                <el-descriptions-item label="归档路径" :span="2">{{ detail.archive_path || '暂无数据' }}</el-descriptions-item>
                <el-descriptions-item v-if="detail.auto_split" label="自动拆章" :span="2">
                  {{ detail.auto_split.reason || labelOf(STATUS_LABELS, detail.auto_split.status) }}
                </el-descriptions-item>
              </el-descriptions>
              <div class="toolbar">
                <el-button size="small" type="primary" @click="copyContent">复制正文（段间空行，可粘贴到番茄后台）</el-button>
              </div>
              <div class="nf-prose">{{ detail.content || '暂无正文内容' }}</div>

              <div class="nf-card-title mt-12">变更记录</div>
              <el-descriptions :column="1" border size="small">
                <el-descriptions-item label="人物变更">
                  <JsonBlock :value="detail.character_changes || []" />
                </el-descriptions-item>
                <el-descriptions-item label="时间线变更">
                  <JsonBlock :value="detail.timeline_changes || []" />
                </el-descriptions-item>
                <el-descriptions-item label="伏笔变更">
                  <JsonBlock :value="detail.foreshadow_changes || []" />
                </el-descriptions-item>
              </el-descriptions>

              <div class="nf-card-title mt-12">模型调用记录</div>
              <div v-if="(detail.model_records || []).length" class="nf-model-badge-row">
                <ModelBadge v-for="(rec, i) in detail.model_records" :key="i" :source="rec" show-missing />
              </div>
              <div v-else class="text-muted">暂无数据</div>
              <ModelSummary
                v-if="hasModelSummary(detail)"
                class="mt-12"
                title="本章模型构成"
                :source="detail"
              />
            </el-tab-pane>

            <el-tab-pane label="版本与对比" name="versions">
              <el-table :data="versions" size="small" empty-text="暂无版本" max-height="420">
                <el-table-column label="版本" width="80">
                  <template #default="{ row }">v{{ row.version_number }}</template>
                </el-table-column>
                <el-table-column label="标题" min-width="160" show-overflow-tooltip>
                  <template #default="{ row }">{{ row.title || '—' }}</template>
                </el-table-column>
                <el-table-column label="来源" width="130">
                  <template #default="{ row }">{{ labelOf(SOURCE_LABELS, row.source) }}</template>
                </el-table-column>
                <el-table-column label="写作模型" min-width="210">
                  <template #default="{ row }"><ModelBadge :source="row" show-missing /></template>
                </el-table-column>
                <el-table-column label="字数" width="90">
                  <template #default="{ row }">{{ fmtNum(row.word_count) }}</template>
                </el-table-column>
                <el-table-column label="创建时间" width="165">
                  <template #default="{ row }">{{ fmtTime(row.created_at) }}</template>
                </el-table-column>
              </el-table>

              <div class="nf-card-title mt-12">版本对比</div>
              <div class="toolbar">
                <span>从</span>
                <el-select v-model="fromVersion" style="width: 120px">
                  <el-option v-for="v in versions" :key="v.version_number" :label="`v${v.version_number}`" :value="v.version_number" />
                </el-select>
                <span>到</span>
                <el-select v-model="toVersion" style="width: 120px">
                  <el-option v-for="v in versions" :key="v.version_number" :label="`v${v.version_number}`" :value="v.version_number" />
                </el-select>
                <el-button type="primary" :loading="compareLoading" @click="doCompare">对比</el-button>
              </div>
              <div class="nf-model-badge-row" style="margin-bottom: 8px">
                <span class="text-muted">v{{ fromVersion }}</span>
                <ModelBadge :source="versionRow(fromVersion)" show-missing />
                <span class="text-muted">v{{ toVersion }}</span>
                <ModelBadge :source="versionRow(toVersion)" show-missing />
              </div>
              <template v-if="compare">
                <div class="text-muted" style="margin-bottom: 8px">
                  新增 {{ compare.stats?.added ?? 0 }} 段 ｜ 删除 {{ compare.stats?.removed ?? 0 }} 段 ｜
                  修改 {{ compare.stats?.changed ?? 0 }} 段 ｜ 未变 {{ compare.stats?.unchanged ?? 0 }} 段
                </div>
                <div
                  v-for="(d, i) in compare.diff || []"
                  :key="i"
                  class="nf-diff-block"
                  :class="`nf-diff-${d.type}`"
                >
                  <el-tag size="small" style="margin-bottom: 6px" :type="diffTag(d.type)">{{ diffLabel(d.type) }}</el-tag>
                  <div v-for="(p, j) in d.old || []" :key="'o' + j" class="nf-diff-removed" style="padding: 2px 6px; margin: 2px 0">
                    旧：{{ p }}
                  </div>
                  <div v-for="(p, j) in d.new || []" :key="'n' + j" class="nf-diff-added" style="padding: 2px 6px; margin: 2px 0">
                    新：{{ p }}
                  </div>
                </div>
              </template>
            </el-tab-pane>

            <el-tab-pane label="审稿意见" name="reviews">
              <div v-if="(detail.reviews || []).length">
                <div v-for="(r, ri) in sortedReviews" :key="r._id" class="nf-card">
                  <div class="nf-card-title">
                    <span>
                      <el-tag size="small" :type="ri === 0 ? 'success' : 'info'" style="margin-right: 6px">
                        {{ ri === 0 ? '最新' : '历史' }}
                      </el-tag>
                      轮次 {{ r.round ?? '—' }} · 版本 v{{ r.version_number ?? '—' }}
                      <ModelBadge :source="r" show-missing />
                    </span>
                    <span>
                      <StatusTag :value="r.passed" />
                      <span style="margin-left: 8px">总分 {{ r.total ?? '—' }}</span>
                    </span>
                  </div>
                  <div class="text-muted" style="margin-bottom: 8px">{{ r.summary || '暂无摘要' }}</div>
                  <div style="display: flex; gap: 16px; flex-wrap: wrap">
                    <div v-for="(v, k) in r.scores || {}" :key="k" style="min-width: 180px">
                      <div class="text-muted">{{ labelOf(SCORE_LABELS, k) }}</div>
                      <el-progress :percentage="Math.min(100, Number(v) || 0)" :stroke-width="12" />
                    </div>
                  </div>
                  <div class="nf-card-title mt-12">问题清单</div>
                  <div v-for="(it, i) in r.issues || []" :key="i" class="nf-diff-block" :class="severityClass(it.severity)">
                    <el-tag size="small" :type="severityTag(it.severity)">{{ labelOf(SEVERITY_LABELS, it.severity || 'unknown') }}</el-tag>
                    <b v-if="it.type || it.issue_type" style="margin-left: 6px">{{ it.type || it.issue_type }}</b>
                    <el-tag v-if="it.downgraded" size="small" type="info" style="margin-left: 6px">达标降级建议</el-tag>
                    <div class="mt-12" style="margin-top: 6px" v-if="it.evidence"><b>证据：</b>{{ it.evidence }}</div>
                    <div v-if="it.location"><b>位置：</b>{{ it.location }}</div>
                    <div v-if="it.suggestion"><b>建议：</b>{{ it.suggestion }}</div>
                    <div v-if="it.description && !it.evidence"><b>描述：</b>{{ it.description }}</div>
                  </div>
                  <EmptyHint v-if="!(r.issues || []).length" text="无问题记录" />
                </div>
              </div>
              <EmptyHint v-else text="暂无审稿记录" />
            </el-tab-pane>

            <el-tab-pane label="原创性" name="originality">
              <div v-if="(detail.originality_checks || []).length">
                <div v-for="c in detail.originality_checks" :key="c._id" class="nf-card">
                  <div class="nf-card-title">
                    <span>检查 {{ fmtTime(c.created_at) }} <ModelBadge :source="c" show-missing /></span>
                    <StatusTag :value="c.passed" />
                  </div>
                  <el-descriptions :column="2" border size="small">
                    <el-descriptions-item label="风险等级"><StatusTag :value="c.risk_level" /></el-descriptions-item>
                    <el-descriptions-item label="检查方式">{{ c.checker || '—' }}</el-descriptions-item>
                    <el-descriptions-item label="本项目其他章最高相似（库内）">
                      {{ c.internal_similarity?.max_score ?? '未知' }}
                    </el-descriptions-item>
                    <el-descriptions-item label="其他项目最高相似（库内）">
                      {{ c.cross_similarity?.max_score ?? '未知' }}
                    </el-descriptions-item>
                  </el-descriptions>
                  <JsonBlock :value="omitAttribution(c)" />
                </div>
              </div>
              <EmptyHint v-else text="暂无原创性检查记录" />
            </el-tab-pane>

            <el-tab-pane label="合规" name="compliance">
              <div v-if="(detail.compliance_checks || []).length">
                <div v-for="c in detail.compliance_checks" :key="c._id" class="nf-card">
                  <div class="nf-card-title">
                    <span>检查 {{ fmtTime(c.created_at) }} <ModelBadge :source="c" show-missing /></span>
                    <StatusTag :value="c.passed" />
                  </div>
                  <JsonBlock :value="omitAttribution(c)" />
                </div>
              </div>
              <EmptyHint v-else text="暂无合规检查记录" />
            </el-tab-pane>
          </el-tabs>
        </template>
      </div>
    </el-drawer>
  </div>
</template>

<script setup lang="ts">
import { computed, onMounted, ref, watch } from 'vue'
import { get } from '../api'
import { retryFailedChapter } from '../retry'
import { ElMessage } from 'element-plus'
import { fmtNum, fmtTime, itemsOf, publishText } from '../format'
import { labelOf, SCORE_LABELS, SEVERITY_LABELS, SOURCE_LABELS, STATUS_LABELS } from '../labels'
import { copyText } from '../clipboard'
import store from '../store'
import PageHeader from '../components/PageHeader.vue'
import Pager from '../components/Pager.vue'
import StatusTag from '../components/StatusTag.vue'
import EmptyHint from '../components/EmptyHint.vue'
import JsonBlock from '../components/JsonBlock.vue'
import ModelBadge from '../components/ModelBadge.vue'
import ModelSummary from '../components/ModelSummary.vue'
import { hasModelSummary, omitAttribution, pickAttribution } from '../modelAttribution'

const loading = ref(false)
const items = ref<any[]>([])
const total = ref(0)
const page = ref(1)
const pageSize = ref(12)
const search = ref('')
const projectId = ref('')
const status = ref('')
const volume = ref<any>('')
const volumeOptions = ref<any[]>([])
const statuses = ref<string[]>([
  'RUNNING',
  'REVIEWING',
  'REVISING',
  'APPROVED',
  'ARCHIVED',
  'PUBLISH_PENDING',
  'PUBLISHED',
  'FAILED',
  'QUARANTINED',
])

const drawerVisible = ref(false)
const detailLoading = ref(false)
const detailTab = ref('content')
const current = ref<any>(null)
const detail = ref<any>(null)
const versions = ref<any[]>([])
const fromVersion = ref(0)
const toVersion = ref(0)
const compareLoading = ref(false)
const compare = ref<any>(null)
const retrying = ref('')

// 审稿意见按时间倒序：返工/润色后的最新审查排最前，避免旧轮次分数被当成当前分
const sortedReviews = computed<any[]>(() =>
  [...(detail.value?.reviews || [])].sort((a, b) =>
    String(b.created_at || '').localeCompare(String(a.created_at || ''))))

function versionRow(n: number): any {
  return versions.value.find((v: any) => Number(v.version_number) === Number(n)) || null
}

/** 正文头写作模型：章节级归属优先，否则取最新版本归属（只在元数据区展示） */
const currentVersionAttribution = computed(() => {
  const own = pickAttribution(detail.value)
  if (own) return own
  const sorted = [...versions.value].sort(
    (a: any, b: any) => Number(b.version_number || 0) - Number(a.version_number || 0),
  )
  return sorted.length ? pickAttribution(sorted[0]) : null
})

async function retryChapter(row: any) {
  if (retrying.value) return
  retrying.value = row._id
  try {
    const res = await retryFailedChapter(row)
    if (res.ok) {
      ElMessage.success(res.message)
      await load()
      if (drawerVisible.value && current.value?._id === row._id) await openChapter(row)
    } else {
      ElMessage.warning(res.message)
    }
  } catch (e) {
    /* 拦截器已提示（409 会展示原因） */
  } finally {
    retrying.value = ''
  }
}

function reload() {
  page.value = 1
  load()
}

function reset() {
  search.value = ''
  projectId.value = ''
  status.value = ''
  volume.value = ''
  volumeOptions.value = []
  reload()
}

async function loadVolumeOptions() {
  volumeOptions.value = []
  if (!projectId.value) return
  try {
    const res: any = await get(`/api/projects/${projectId.value}/volumes`)
    volumeOptions.value = res?.volumes || []
  } catch (e) {
    /* 拦截器已提示 */
  }
}

function onProjectChange() {
  volume.value = ''
  loadVolumeOptions()
  reload()
}

async function load() {
  loading.value = true
  try {
    const data: any = await get('/api/chapters', {
      page: page.value,
      page_size: pageSize.value,
      search: search.value,
      project_id: projectId.value,
      status: status.value,
      volume: volume.value || 0,
    })
    items.value = itemsOf(data)
    total.value = data?.total ?? items.value.length
    if (data?.facets?.statuses) statuses.value = data.facets.statuses
  } catch (e) {
    /* 拦截器已提示 */
  } finally {
    loading.value = false
  }
}

async function openChapter(row: any) {
  current.value = row
  drawerVisible.value = true
  detailTab.value = 'content'
  detail.value = null
  versions.value = []
  compare.value = null
  detailLoading.value = true
  try {
    detail.value = await get(`/api/chapters/${row._id}`)
    versions.value = detail.value?.versions || []
    if (versions.value.length >= 2) {
      fromVersion.value = versions.value[versions.value.length - 2].version_number
      toVersion.value = versions.value[versions.value.length - 1].version_number
    }
  } catch (e) {
    /* 拦截器已提示 */
  } finally {
    detailLoading.value = false
  }
}

async function copyContent() {
  if (!detail.value?.content) return
  const blocked = detail.value.publish_blocked_reasons || []
  if (blocked.length) {
    ElMessage.error(`确定性门禁未通过，阻断复制发布文本：${blocked.join('；')}`)
    return
  }
  const text = detail.value.publish_text || publishText(detail.value.chapter_number, detail.value.title, detail.value.content)
  await copyText(text, '正文已复制，段落之间带空行，粘贴到番茄后台可保留段落')
}

async function doCompare() {
  if (!current.value || !fromVersion.value || !toVersion.value) return
  compareLoading.value = true
  try {
    compare.value = await get(`/api/chapters/${current.value._id}/versions/compare`, {
      from_version: fromVersion.value,
      to_version: toVersion.value,
    })
  } catch (e) {
    /* 拦截器已提示 */
  } finally {
    compareLoading.value = false
  }
}

function diffLabel(t: string): string {
  return { equal: '未变化', added: '新增', removed: '删除', changed: '修改' }[t] || t
}

function diffTag(t: string): 'primary' | 'success' | 'warning' | 'danger' | 'info' {
  return ({ equal: 'info', added: 'success', removed: 'danger', changed: 'warning' } as any)[t] || 'info'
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
    onProjectChange()
  },
)

onMounted(() => {
  store.loadProjects()
  projectId.value = store.currentProjectId
  loadVolumeOptions()
  load()
})
</script>
