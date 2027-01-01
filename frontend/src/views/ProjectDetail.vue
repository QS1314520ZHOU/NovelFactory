<template>
  <div v-loading="loading">
    <PageHeader
      :title="project ? `项目详情 · ${project.name}` : '项目详情'"
      :description="project ? `ID ${project._id} · 题材 ${project.genre || '未设置'} · 状态 ${labelOf(STATUS_LABELS, project.status, '未知')}` : '加载中…'"
    >
      <template #actions>
        <el-button @click="loadAll">刷新</el-button>
        <el-button @click="editVisible = true" :disabled="!project">编辑项目</el-button>
        <el-button @click="previewVisible = true" :disabled="!project">上下文预览</el-button>
        <el-button @click="doExport" :loading="exporting" :disabled="!project">导出数据</el-button>
        <el-button type="primary" @click="autoPlan" :loading="planning" :disabled="!project">自动策划</el-button>
        <el-button type="success" @click="produceVisible = true" :disabled="!project">生产章节</el-button>
      </template>
    </PageHeader>

    <div class="notice-banner" v-if="pollOn">
      已开启任务轮询：页面每 3 秒自动刷新一次概览（存在进行中任务时）。
      <el-switch v-model="pollOn" active-text="自动刷新" style="margin-left: 8px" />
    </div>

    <template v-if="overview">
      <div class="nf-metrics" style="margin-bottom: 16px">
        <div class="nf-metric">
          <div class="nf-metric-label">章节数</div>
          <div class="nf-metric-value">{{ overview.chapter_count ?? 0 }}</div>
          <div class="nf-metric-sub">总字数 {{ fmtNum(overview.total_words) }}</div>
        </div>
        <div class="nf-metric">
          <div class="nf-metric-label">成本</div>
          <div class="nf-metric-value">{{ fmtCost(overview.cost?.cost) }}</div>
          <div class="nf-metric-sub">Tokens {{ fmtNum(overview.cost?.tokens) }} · 调用 {{ fmtNum(overview.cost?.calls) }}</div>
        </div>
        <div class="nf-metric">
          <div class="nf-metric-label">质量均分</div>
          <div class="nf-metric-value">{{ overview.quality?.avg_score ?? '暂无数据' }}</div>
          <div class="nf-metric-sub">审查次数 {{ overview.quality?.review_count ?? 0 }}</div>
        </div>
        <div class="nf-metric">
          <div class="nf-metric-label">人物 / 记忆</div>
          <div class="nf-metric-value">{{ overview.counts?.characters ?? 0 }} / {{ overview.counts?.memories ?? 0 }}</div>
          <div class="nf-metric-sub">未回收伏笔 {{ overview.counts?.foreshadows_open ?? 0 }}</div>
        </div>
        <div class="nf-metric">
          <div class="nf-metric-label">待发布 / 隔离</div>
          <div class="nf-metric-value">{{ overview.counts?.pending_publish ?? 0 }} / {{ overview.counts?.quarantined ?? 0 }}</div>
          <div class="nf-metric-sub">审查记录 {{ overview.counts?.reviews ?? 0 }}</div>
        </div>
      </div>



      <div class="nf-card" style="margin-bottom: 16px">
        <div class="nf-card-title">
          <span>分数趋势守卫</span>
          <el-tag size="small" :type="guardTagType">{{ scoreGuard?.status_cn || '加载中' }}</el-tag>
        </div>
        <template v-if="guardPoints.length">
          <div class="nf-grid-2 guard-layout">
            <EChart :option="guardOption" height="260px" />
            <div class="guard-panel">
              <div class="guard-metrics">
                <div class="guard-metric">
                  <div class="guard-metric-label">近{{ scoreGuard.trend.recent_window }}章均分</div>
                  <div class="guard-metric-value">{{ scoreGuard.trend.recent_avg ?? '—' }}</div>
                </div>
                <div class="guard-metric">
                  <div class="guard-metric-label">此前均分</div>
                  <div class="guard-metric-value">{{ scoreGuard.trend.prior_avg ?? '—' }}</div>
                  <div v-if="scoreGuard.trend.prior_avg != null" class="guard-metric-sub"
                       :class="{ 'is-drop': scoreGuard.trend.mean_drop > 0 }">
                    {{ scoreGuard.trend.mean_drop > 0 ? '下降' : '变化' }} {{ scoreGuard.trend.mean_drop }} 分
                  </div>
                </div>
                <div class="guard-metric">
                  <div class="guard-metric-label">连降章数</div>
                  <div class="guard-metric-value">{{ scoreGuard.trend.decline_run }}<span class="guard-metric-unit">章</span></div>
                </div>
                <div class="guard-metric">
                  <div class="guard-metric-label">守卫状态</div>
                  <div class="guard-metric-value guard-metric-status">
                    <span class="guard-chip" :class="`is-${guardTagType}`">{{ scoreGuard?.status_cn || '加载中' }}</span>
                  </div>
                </div>
              </div>

              <template v-if="guardEvent">
                <div class="guard-section">
                  <div class="guard-section-title">
                    触发原因
                    <span class="guard-level">策略等级 {{ guardEvent.level }}</span>
                  </div>
                  <div class="guard-tags">
                    <span v-for="t in guardEvent.triggers || []" :key="t.label" class="guard-chip is-warning">
                      {{ t.label }}
                    </span>
                  </div>
                </div>

                <div class="guard-section">
                  <div class="guard-section-title">诊断结论</div>
                  <p v-if="guardEvent.diagnosis?.conclusion" class="guard-conclusion">
                    {{ guardEvent.diagnosis.conclusion }}
                  </p>
                  <ul v-if="guardEvent.diagnosis?.causes?.length" class="guard-causes">
                    <li v-for="row in guardEvent.diagnosis.causes" :key="row.label">
                      <span class="guard-chip guard-chip-small"
                            :class="row.level === '主要可能' ? 'is-danger' : row.level === '可能' ? 'is-warning' : 'is-info'">
                        {{ row.level }}
                      </span>
                      <span class="guard-cause-label">{{ row.label }}</span>
                      <span class="guard-cause-evidence">{{ row.conclusion }}</span>
                    </li>
                  </ul>
                </div>

                <div class="guard-section">
                  <div class="guard-section-title">已应用策略</div>
                  <div class="guard-tags">
                    <span v-for="a in guardEvent.strategy?.actions || []" :key="a.label" class="guard-chip is-success">
                      {{ a.label }}
                    </span>
                  </div>
                </div>

                <dl class="guard-rows">
                  <div>
                    <dt>应用章节</dt>
                    <dd>
                      {{ guardEvent.strategy?.applied_chapters?.length
                        ? guardEvent.strategy.applied_chapters.map((n: number) => `第${n}章`).join('、')
                        : '下一章生产时自动应用' }}
                      <span v-if="guardEvent.strategy?.anchor" class="guard-row-sub">
                        风格锚点：第{{ guardEvent.strategy.anchor.chapter_number }}章（{{ guardEvent.strategy.anchor.total }} 分）
                      </span>
                    </dd>
                  </div>
                  <div>
                    <dt>观察结果</dt>
                    <dd>{{ guardObservationText }}</dd>
                  </div>
                </dl>
              </template>
              <p v-else class="guard-normal">
                分数走势正常，未触发守卫。
              </p>
            </div>
          </div>
        </template>
        <EmptyHint v-else text="暂无章节分数数据，归档章节后显示趋势" />
      </div>

      <div v-if="hasModelSummary(project) || hasModelSummary(overview) || projectAttributions.length" class="nf-card" style="margin-bottom: 16px">
        <ModelSummary title="本项目模型构成" :source="hasModelSummary(project) ? project : overview" />
        <div v-if="projectAttributions.length" class="nf-model-badge-row" :style="hasModelSummary(project) || hasModelSummary(overview) ? 'margin-top: 10px' : ''">
          <span class="text-muted">内容生成模型</span>
          <ModelBadge
            v-for="a in projectAttributions"
            :key="a.label"
            :attribution="a.attribution"
            :label="a.label"
          />
        </div>
      </div>

      <div class="nf-card" style="margin-bottom: 16px">
        <div class="nf-card-title">自动续写（默认关闭，有界）</div>
        <el-form label-width="160px" size="default">
          <el-form-item label="自动续写下一章">
            <el-switch v-model="autoForm.auto_continue" active-text="开启" inactive-text="关闭" />
            <span class="text-muted" style="margin-left: 8px">章节完成后自动排下一章；失败/隔离/达上限/达目标章数/费用达上限自动停止</span>
          </el-form-item>
          <el-form-item label="本轮上限（章）">
            <el-input-number v-model="autoForm.auto_continue_max_chapters" :min="1" :max="1000" />
            <span class="text-muted" style="margin-left: 8px">必填，1-1000；重新开启时计数清零</span>
          </el-form-item>
          <el-form-item label="当前状态">
            <el-tag size="small" :type="project?.auto_continue ? 'success' : 'info'">
              {{ project?.auto_continue ? '已开启' : '已关闭' }}
            </el-tag>
            <span style="margin-left: 8px">
              本轮已自动排队 {{ project?.auto_continue_count ?? 0 }} / {{ project?.auto_continue_max_chapters ?? autoForm.auto_continue_max_chapters }} 章
            </span>
            <span v-if="project?.auto_continue_stop_reason" class="text-muted" style="margin-left: 8px">
              停止原因：{{ project.auto_continue_stop_reason }}
            </span>
          </el-form-item>
          <el-form-item>
            <el-button type="primary" :loading="autoSaving" @click="saveAutoContinue">保存自动续写设置</el-button>
          </el-form-item>
        </el-form>
      </div>

      <div class="nf-card" style="margin-bottom: 16px">
        <div class="nf-card-title">
          <span>分卷管理（番茄后台按卷建卷、填卷名）</span>
          <span>
            <el-button size="small" :loading="volumeSyncing" @click="syncVolumes">从大纲同步分卷</el-button>
            <el-button size="small" @click="addVolume">新增一卷</el-button>
          </span>
        </div>
        <el-table :data="volumeRows" size="small" max-height="420">
          <el-table-column label="卷号" width="100">
            <template #default="{ row }"><el-input-number v-model="row.number" :min="1" :max="200" controls-position="right" style="width: 86px" /></template>
          </el-table-column>
          <el-table-column label="卷名（可空）" min-width="180">
            <template #default="{ row }"><el-input v-model="row.title" maxlength="60" placeholder="如：外门账房" /></template>
          </el-table-column>
          <el-table-column label="起始章" width="120">
            <template #default="{ row }"><el-input-number v-model="row.start_chapter" :min="1" controls-position="right" style="width: 104px" placeholder="待补" /></template>
          </el-table-column>
          <el-table-column label="结束章" width="120">
            <template #default="{ row }"><el-input-number v-model="row.end_chapter" :min="1" controls-position="right" style="width: 104px" placeholder="未完" /></template>
          </el-table-column>
          <el-table-column label="简介" min-width="200">
            <template #default="{ row }"><el-input v-model="row.summary" maxlength="500" placeholder="可选" /></template>
          </el-table-column>
          <el-table-column label="操作" width="170" fixed="right">
            <template #default="{ row, $index }">
              <el-button size="small" text type="primary" @click="copyVolumeName(row)">复制卷名</el-button>
              <el-button size="small" text type="danger" :disabled="volumeRows.length <= 1" @click="volumeRows.splice($index, 1)">删除</el-button>
            </template>
          </el-table-column>
        </el-table>
        <div class="text-muted" style="margin: 8px 0">
          章范围不能重叠；结束章留空表示本卷未完（后面不能再有卷）。保存后章节自动按章号归卷；
          人工保存过的分卷不会被大纲同步覆盖。{{ project?.volumes_manual ? '当前为人工分卷。' : '当前为默认/大纲分卷。' }}
        </div>
        <el-button type="primary" :loading="volumeSaving" @click="saveVolumes">保存分卷</el-button>
      </div>

      <div class="nf-grid-2">
        <div class="nf-card">
          <div class="nf-card-title">章节状态分布</div>
          <el-table :data="chapterStatusRows" size="small" empty-text="暂无章节">
            <el-table-column label="状态" width="180">
              <template #default="{ row }"><StatusTag :value="row.status" /></template>
            </el-table-column>
            <el-table-column label="数量" prop="count" />
          </el-table>
        </div>
        <div class="nf-card">
          <div class="nf-card-title">任务状态分布</div>
          <el-table :data="taskStatusRows" size="small" empty-text="暂无任务">
            <el-table-column label="状态" width="180">
              <template #default="{ row }"><StatusTag :value="row.status" /></template>
            </el-table-column>
            <el-table-column label="数量" prop="count" />
          </el-table>
        </div>
      </div>

      <div class="nf-grid-2">
        <div class="nf-card">
          <div class="nf-card-title">
            <span>最近章节</span>
            <el-button size="small" type="primary" text @click="$router.push('/chapters')">章节管理 →</el-button>
          </div>
          <el-table :data="overview.recent_chapters || []" size="small" @row-click="(r: any) => $router.push('/chapters')" style="cursor: pointer" empty-text="暂无章节">
            <el-table-column label="章节" min-width="170" show-overflow-tooltip>
              <template #default="{ row }">
                {{ row.volume_display_name ? row.volume_display_name + ' · ' : '' }}第{{ row.chapter_number }}章 · {{ row.title || '未命名' }}
                <div><ModelBadge :source="row" /></div>
              </template>
            </el-table-column>
            <el-table-column label="状态" width="140">
              <template #default="{ row }"><StatusTag :value="row.status" /></template>
            </el-table-column>
            <el-table-column label="字数" width="90">
              <template #default="{ row }">{{ fmtNum(row.word_count) }}</template>
            </el-table-column>
            <el-table-column label="操作" width="120">
              <template #default="{ row }">
                <el-button
                  v-if="row.status === 'FAILED'"
                  size="small"
                  type="danger"
                  text
                  :loading="retryingKey === row._id"
                  @click.stop="retryChapter(row)"
                >重试</el-button>
                <span v-else class="text-muted">—</span>
              </template>
            </el-table-column>
          </el-table>
        </div>

        <div class="nf-card">
          <div class="nf-card-title">
            <span>最近任务（操作记录）</span>
            <el-button size="small" type="primary" text @click="$router.push('/tasks')">任务中心 →</el-button>
          </div>
          <el-table :data="overview.recent_tasks || []" size="small" @row-click="(r: any) => $router.push('/tasks')" style="cursor: pointer" empty-text="暂无任务">
            <el-table-column label="任务" min-width="130" show-overflow-tooltip>
              <template #default="{ row }">{{ labelOf(TASK_TYPE_LABELS, row.task_type) }}</template>
            </el-table-column>
            <el-table-column label="状态" width="140">
              <template #default="{ row }"><StatusTag :value="row.status" /></template>
            </el-table-column>
            <el-table-column label="创建时间" width="160">
              <template #default="{ row }">{{ fmtTime(row.created_at) }}</template>
            </el-table-column>
            <el-table-column label="操作" width="100">
              <template #default="{ row }">
                <el-button
                  v-if="row.status === 'FAILED'"
                  size="small"
                  type="primary"
                  text
                  :loading="retryingKey === row._id"
                  @click.stop="retryTask(row)"
                >重试</el-button>
                <span v-else class="text-muted">—</span>
              </template>
            </el-table-column>
          </el-table>
        </div>
      </div>
    </template>

    <EmptyHint v-if="!loading && !overview" text="暂无项目概览数据" />

    <!-- 编辑项目 -->
    <el-dialog v-model="editVisible" title="编辑项目" width="min(680px, 94vw)">
      <el-form v-if="project" :model="editForm" label-width="110px">
        <el-form-item label="项目名称"><el-input v-model="editForm.name" maxlength="60" /></el-form-item>
        <el-form-item label="题材"><el-input v-model="editForm.genre" /></el-form-item>
        <el-form-item label="简介"><el-input v-model="editForm.description" type="textarea" :rows="3" /></el-form-item>
        <el-form-item label="目标读者"><el-input v-model="editForm.target_audience" /></el-form-item>
        <el-form-item label="风格指南"><el-input v-model="editForm.style_guide" type="textarea" :rows="2" /></el-form-item>
        <el-form-item label="总体大纲"><el-input v-model="editForm.total_outline" type="textarea" :rows="4" /></el-form-item>
        <el-form-item label="核心定位"><el-input v-model="editForm.core_positioning" /></el-form-item>
        <el-form-item label="核心冲突"><el-input v-model="editForm.core_conflict" /></el-form-item>
        <el-form-item label="开篇卖点"><el-input v-model="editForm.opening_hook" /></el-form-item>
        <el-form-item label="目标章数"><el-input-number v-model="editForm.target_chapters" :min="1" /></el-form-item>
        <el-form-item label="成本上限"><el-input-number v-model="editForm.cost_limit" :min="0" /><span class="text-muted" style="margin-left: 8px">0 只受全局上限约束</span></el-form-item>
        <el-form-item label="项目状态">
          <el-select v-model="editForm.status" clearable placeholder="选择状态">
            <el-option v-for="s in ['draft', 'planning', 'writing', 'archived', 'published']" :key="s" :label="labelOf(STATUS_LABELS, s)" :value="s" />
          </el-select>
        </el-form-item>
      </el-form>
      <template #footer>
        <el-button @click="editVisible = false">取消</el-button>
        <el-button type="primary" :loading="saving" @click="save">保存</el-button>
      </template>
    </el-dialog>

    <!-- 生产章节 -->
    <el-dialog v-model="produceVisible" title="生产章节（创建写作任务）" width="min(480px, 94vw)">
      <el-form label-width="110px">
        <el-form-item label="章节编号">
          <el-input-number v-model="produceForm.chapter_number" :min="0" :max="100000" placeholder="留空/0 表示自动顺延" />
          <div class="text-muted">0 或留空表示从下一个未完成章节自动开始</div>
        </el-form-item>
        <el-form-item label="数量"><el-input-number v-model="produceForm.count" :min="1" :max="20" /></el-form-item>
        <el-form-item label="优先级"><el-input-number v-model="produceForm.priority" :min="1" :max="10" /></el-form-item>
      </el-form>
      <template #footer>
        <el-button @click="produceVisible = false">取消</el-button>
        <el-button type="primary" :loading="producing" @click="produce">提交</el-button>
      </template>
    </el-dialog>

    <!-- 上下文预览 -->
    <el-dialog v-model="previewVisible" title="章节上下文预览" width="min(820px, 94vw)">
      <div class="toolbar">
        <span>章节编号</span>
        <el-input-number v-model="previewChapter" :min="1" />
        <el-button type="primary" :loading="previewLoading" @click="loadPreview">预览</el-button>
      </div>
      <JsonBlock v-if="previewData" :value="previewData" />
      <EmptyHint v-else text="输入章节编号后点击预览" />
    </el-dialog>

    <!-- 导出结果 -->
    <el-dialog v-model="exportVisible" title="导出结果" width="min(760px, 94vw)">
      <template v-if="exportRes">
        <el-descriptions :column="1" border size="small">
          <el-descriptions-item label="导出目录">{{ exportRes.dir || '—' }}</el-descriptions-item>
          <el-descriptions-item label="压缩包路径">{{ exportRes.zip_path || '—' }}</el-descriptions-item>
          <el-descriptions-item label="导出时间">{{ exportRes.manifest?.exported_at || '—' }}</el-descriptions-item>
          <el-descriptions-item label="项目名称">{{ exportRes.manifest?.project_name || '—' }}</el-descriptions-item>
        </el-descriptions>
        <div class="nf-card-title mt-12">清单统计</div>
        <el-table :data="exportCountRows" size="small" max-height="320">
          <el-table-column label="条目" width="220"><template #default="{ row }">{{ labelOf(FIELD_LABELS, row.key) }}</template></el-table-column>
          <el-table-column label="数量" prop="value" />
        </el-table>
      </template>
    </el-dialog>
  </div>
</template>

<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, reactive, ref, watch } from 'vue'
import { useRoute } from 'vue-router'
import { ElMessage } from 'element-plus'
import { get, post, put } from '../api'
import { retryFailedChapter } from '../retry'
import { fmtCost, fmtNum, fmtTime } from '../format'
import { labelOf, FIELD_LABELS, STATUS_LABELS, TASK_TYPE_LABELS } from '../labels'
import { copyText } from '../clipboard'
import store from '../store'
import PageHeader from '../components/PageHeader.vue'
import StatusTag from '../components/StatusTag.vue'
import EmptyHint from '../components/EmptyHint.vue'
import JsonBlock from '../components/JsonBlock.vue'
import ModelBadge from '../components/ModelBadge.vue'
import ModelSummary from '../components/ModelSummary.vue'
import EChart from '../components/EChart.vue'
import { hasAttributionField, hasModelSummary, pickAttribution } from '../modelAttribution'

const route = useRoute()
const projectAttributions = computed(() => {
  const defs: { label: string; fields: string[] }[] = [
    { label: '项目策划', fields: ['plan_attribution'] },
    { label: '世界观', fields: ['bible_attribution', 'world_attribution'] },
    { label: '人物', fields: ['characters_attribution', 'character_attribution'] },
    { label: '章节计划', fields: ['chapter_plans_attribution', 'chapter_plan_attribution'] },
  ]
  const out: { label: string; attribution: any }[] = []
  for (const d of defs) {
    const src = hasAttributionField(project.value, d.fields) ? project.value : overview.value
    const attribution = pickAttribution(src, d.fields)
    if (attribution) out.push({ label: d.label, attribution })
  }
  return out
})

const projectId = computed(() => String(route.params.id || ''))

const loading = ref(false)
const project = ref<any>(null)
const overview = ref<any>(null)
const scoreGuard = ref<any>(null)

const editVisible = ref(false)
const saving = ref(false)
const editForm = reactive<any>({})

const autoForm = reactive<any>({ auto_continue: false, auto_continue_max_chapters: 10 })
const volumeRows = ref<any[]>([])
const volumeSaving = ref(false)
const volumeSyncing = ref(false)
const autoSaving = ref(false)
const produceVisible = ref(false)
const producing = ref(false)
const produceForm = reactive({ chapter_number: 0, count: 1, priority: 5 })

const previewVisible = ref(false)
const previewChapter = ref(1)
const previewLoading = ref(false)
const previewData = ref<any>(null)

const exporting = ref(false)
const exportVisible = ref(false)
const exportRes = ref<any>(null)

const planning = ref(false)
const pollOn = ref(true)
let timer: any = null
const retryingKey = ref('')

async function retryTask(row: any) {
  if (retryingKey.value) return
  retryingKey.value = row._id
  try {
    await post(`/api/tasks/${row._id}/retry`)
    ElMessage.success('已重试：任务将保留最新稿，从断点继续')
    await loadAll()
  } catch (e) {
    /* 拦截器已提示（409 会展示原因） */
  } finally {
    retryingKey.value = ''
  }
}

async function retryChapter(row: any) {
  if (retryingKey.value) return
  retryingKey.value = row._id
  try {
    const res = await retryFailedChapter(row)
    if (res.ok) {
      ElMessage.success(res.message)
      await loadAll()
    } else {
      ElMessage.warning(res.message)
    }
  } catch (e) {
    /* 拦截器已提示（409 会展示原因） */
  } finally {
    retryingKey.value = ''
  }
}


const guardPoints = computed(() => scoreGuard.value?.trend?.points || [])
const guardEvent = computed(() =>
  scoreGuard.value?.active_event || scoreGuard.value?.recent_events?.[0] || null)
const guardTagType = computed(() => {
  const st = scoreGuard.value?.status
  return st === 'observing' ? 'warning' : st === 'normal' ? 'success' : 'info'
})
const guardObservationText = computed(() => {
  const ev = guardEvent.value
  if (!ev) return '—'
  const obs = ev.observation || {}
  const chapters = (obs.chapters || [])
    .map((c: any) => `第${c.chapter_number}章 ${c.total}分`).join('、')
  if (ev.status === 'resolved') return `已解除（观察 ${chapters}，均分 ${obs.avg ?? '—'}）`
  if (obs.result === 'escalated') return `未回升已升级策略，继续观察${obs.required}章`
  return chapters ? `观察中：${chapters}（共需${obs.required}章）` : `待观察${obs.required}章`
})
const guardOption = computed(() => {
  const pts = guardPoints.value
  const dim = (key: string, name: string) => ({
    name, type: 'line', smooth: true, symbolSize: 5,
    data: pts.map((p: any) => p.scores?.[key] ?? null),
  })
  return {
    tooltip: { trigger: 'axis' },
    legend: { top: 0, data: ['总分', '情节推进', '阅读吸引力', '前后连贯性'] },
    grid: { left: 40, right: 16, top: 36, bottom: 30 },
    xAxis: { type: 'category', data: pts.map((p: any) => `第${p.chapter_number}章`) },
    yAxis: { type: 'value', min: 50, max: 100, name: '分数' },
    series: [
      { name: '总分', type: 'line', smooth: true, symbolSize: 7,
        lineStyle: { width: 3 }, data: pts.map((p: any) => p.total) },
      dim('plot_advance', '情节推进'),
      dim('readability', '阅读吸引力'),
      dim('coherence', '前后连贯性'),
    ],
  }
})

const chapterStatusRows = computed(() =>
  Object.entries(overview.value?.chapter_status || {}).map(([status, count]) => ({ status, count })),
)
const taskStatusRows = computed(() =>
  Object.entries(overview.value?.task_status || {}).map(([status, count]) => ({ status, count })),
)
const exportCountRows = computed(() => {
  const counts = exportRes.value?.manifest?.counts || {}
  return Object.entries(counts).map(([key, value]) => ({ key, value }))
})

async function loadAll() {
  const id = projectId.value
  if (!id) return
  loading.value = true
  try {
    const [p, o, g] = await Promise.all([
      get(`/api/projects/${id}`),
      get(`/api/projects/${id}/overview`),
      get(`/api/projects/${id}/score-guard`),
    ])
    if (projectId.value !== id) return // 路由已切换，丢弃过期结果
    project.value = p
    overview.value = o
    scoreGuard.value = g
    Object.assign(editForm, {
      name: p?.name || '',
      genre: p?.genre || '',
      description: p?.description || '',
      target_audience: p?.target_audience || '',
      style_guide: p?.style_guide || '',
      total_outline: p?.total_outline || '',
      core_positioning: p?.core_positioning || '',
      core_conflict: p?.core_conflict || '',
      opening_hook: p?.opening_hook || '',
      target_chapters: p?.target_chapters ?? 200,
      cost_limit: p?.cost_limit ?? 0,
      status: p?.status || '',
    })
    volumeRows.value = (p?.volumes || []).map((v: any) => ({ ...v }))
    Object.assign(autoForm, {
      auto_continue: !!p?.auto_continue,
      auto_continue_max_chapters: p?.auto_continue_max_chapters ?? 10,
    })
  } catch (e) {
    /* 拦截器已提示 */
  } finally {
    loading.value = false
  }
}

async function save() {
  saving.value = true
  try {
    const res: any = await put(`/api/projects/${projectId.value}`, { ...editForm })
    ElMessage.success('项目已更新')
    editVisible.value = false
    project.value = res
    loadAll()
  } catch (e) {
    /* 拦截器已提示 */
  } finally {
    saving.value = false
  }
}

function addVolume() {
  const last = volumeRows.value[volumeRows.value.length - 1]
  volumeRows.value.push({
    number: (last?.number || 0) + 1,
    title: '',
    start_chapter: last?.end_chapter ? last.end_chapter + 1 : null,
    end_chapter: null,
    summary: '',
  })
}

async function copyVolumeName(row: any) {
  const name = (row.title || '').trim() || `第${row.number}卷`
  await copyText(name, `卷名「${name}」已复制，可粘贴到番茄后台建卷`)
}

async function saveVolumes() {
  volumeSaving.value = true
  try {
    const res: any = await put(`/api/projects/${projectId.value}/volumes`, {
      volumes: volumeRows.value.map((v: any) => ({
        number: v.number,
        title: v.title || '',
        start_chapter: v.start_chapter ?? null,
        end_chapter: v.end_chapter ?? null,
        summary: v.summary || '',
      })),
    })
    volumeRows.value = (res?.volumes || []).map((v: any) => ({ ...v }))
    ElMessage.success('分卷已保存，章节已按章号归卷')
    loadAll()
  } catch (e) {
    /* 拦截器已提示中文校验错误 */
  } finally {
    volumeSaving.value = false
  }
}

async function syncVolumes() {
  volumeSyncing.value = true
  try {
    const res: any = await post(`/api/projects/${projectId.value}/volumes/sync-from-plan`)
    ElMessage.success(res?.reason || '分卷同步完成')
    loadAll()
  } catch (e) {
    /* 拦截器已提示 */
  } finally {
    volumeSyncing.value = false
  }
}

async function saveAutoContinue() {
  autoSaving.value = true
  try {
    await put(`/api/projects/${projectId.value}`, {
      auto_continue: !!autoForm.auto_continue,
      auto_continue_max_chapters: autoForm.auto_continue_max_chapters,
    })
    ElMessage.success('自动续写设置已保存')
    loadAll()
  } catch (e) {
    /* 拦截器已提示 */
  } finally {
    autoSaving.value = false
  }
}

async function autoPlan() {
  planning.value = true
  try {
    await post(`/api/projects/${projectId.value}/auto-plan`)
    ElMessage.success('策划任务已提交')
    loadAll()
  } catch (e) {
    /* 拦截器已提示 */
  } finally {
    planning.value = false
  }
}

async function produce() {
  producing.value = true
  try {
    const body: any = { count: produceForm.count, priority: produceForm.priority }
    if (produceForm.chapter_number > 0) body.chapter_number = produceForm.chapter_number
    await post(`/api/projects/${projectId.value}/produce`, body)
    ElMessage.success('章节生产任务已提交')
    produceVisible.value = false
    loadAll()
  } catch (e) {
    /* 拦截器已提示 */
  } finally {
    producing.value = false
  }
}

async function loadPreview() {
  previewLoading.value = true
  try {
    previewData.value = await get(`/api/projects/${projectId.value}/context-preview`, {
      chapter_number: previewChapter.value,
    })
  } catch (e) {
    /* 拦截器已提示 */
  } finally {
    previewLoading.value = false
  }
}

async function doExport() {
  exporting.value = true
  try {
    exportRes.value = await get(`/api/projects/${projectId.value}/export`)
    exportVisible.value = true
  } catch (e) {
    /* 拦截器已提示 */
  } finally {
    exporting.value = false
  }
}

function hasActiveTasks(): boolean {
  const ts = overview.value?.task_status || {}
  return ['PENDING', 'RUNNING', 'REVIEWING', 'REVISING'].some((s) => Number(ts[s] || 0) > 0)
}

// 轮询守卫：silent 不弹窗、在途不重发、捕获项目 id 校验，
// 切项目后旧项目响应回来直接丢弃不串显
let pollInFlight = false
function startPoll() {
  stopPoll()
  timer = setInterval(async () => {
    if (!pollOn.value || !hasActiveTasks() || pollInFlight) return
    const pid = projectId.value
    pollInFlight = true
    try {
      const ov: any = await get(`/api/projects/${pid}/overview`, undefined, { silent: true })
      if (pid !== projectId.value) return
      overview.value = ov
      const sg: any = await get(`/api/projects/${pid}/score-guard`, undefined, { silent: true })
      if (pid !== projectId.value) return
      scoreGuard.value = sg
    } catch (e) {
      /* silent 轮询忽略错误，不弹窗 */
    } finally {
      pollInFlight = false
    }
  }, 3000)
}

function stopPoll() {
  if (timer) {
    clearInterval(timer)
    timer = null
  }
}

watch(projectId, (id, prev) => {
  if (!id || id === prev) return
  // 路由切换项目：清空旧项目数据并重载，同步顶栏当前项目
  project.value = null
  overview.value = null
  scoreGuard.value = null
  previewData.value = null
  exportRes.value = null
  editVisible.value = false
  produceVisible.value = false
  previewVisible.value = false
  exportVisible.value = false
  if (store.currentProjectId !== id) store.setCurrentProject(id)
  loadAll()
})

onMounted(() => {
  if (projectId.value && store.currentProjectId !== projectId.value) {
    store.setCurrentProject(projectId.value)
  }
  loadAll()
  startPoll()
})

onBeforeUnmount(stopPoll)
</script>

<style scoped>
.guard-layout { align-items: start; }
.guard-panel { min-width: 0; display: flex; flex-direction: column; gap: 16px; }
.guard-metrics { display: grid; grid-template-columns: repeat(4, minmax(0, 1fr)); gap: 10px; }
.guard-metric {
  border: 1px solid var(--nf-border); border-radius: 6px;
  padding: 10px 12px; min-width: 0; background: #fbfcfe;
}
.guard-metric-label { font-size: 13px; color: #7b8497; white-space: nowrap; }
.guard-metric-value { font-size: 22px; font-weight: 700; color: #1f2937; margin-top: 4px; line-height: 1.2; }
.guard-metric-unit { font-size: 13px; font-weight: 400; color: #7b8497; margin-left: 2px; }
.guard-metric-sub { font-size: 13px; color: #7b8497; margin-top: 2px; }
.guard-metric-sub.is-drop { color: #c45656; }
.guard-metric-status { font-size: 14px; padding-top: 3px; }
.guard-section-title {
  font-size: 13px; font-weight: 600; color: #333a4d; margin-bottom: 8px;
  display: flex; align-items: center; gap: 8px;
}
.guard-level { font-size: 13px; font-weight: 400; color: #7b8497; }
.guard-tags { display: flex; flex-wrap: wrap; gap: 6px; }
.guard-chip {
  display: inline-block; border: 1px solid; border-radius: 4px;
  font-size: 13px; line-height: 1.5; padding: 3px 9px; overflow-wrap: anywhere;
}
.guard-chip-small { padding: 1px 7px; }
.guard-chip.is-warning { color: #9a6206; background: #fdf6ec; border-color: #f0d9ae; }
.guard-chip.is-success { color: #2f7d32; background: #f0f9eb; border-color: #c2e7b0; }
.guard-chip.is-danger { color: #b23a3a; background: #fef0f0; border-color: #f3c2c2; }
.guard-chip.is-info { color: #5b6478; background: #f4f6fa; border-color: #d8dee9; }
.guard-conclusion { margin: 0; font-size: 13px; line-height: 1.7; color: #333a4d; }
.guard-causes { list-style: none; margin: 10px 0 0; padding: 0; display: flex; flex-direction: column; gap: 8px; }
.guard-causes li { display: flex; align-items: baseline; gap: 8px; font-size: 13px; line-height: 1.6; min-width: 0; }
.guard-causes .guard-chip { flex: none; }
.guard-cause-label { flex: none; font-weight: 600; color: #333a4d; }
.guard-cause-evidence { color: #5b6478; min-width: 0; overflow-wrap: anywhere; }
.guard-rows { margin: 0; border-top: 1px solid var(--nf-border); }
.guard-rows > div {
  display: grid; grid-template-columns: 72px minmax(0, 1fr); gap: 12px;
  padding: 9px 0; border-bottom: 1px solid var(--nf-border);
  font-size: 13px; line-height: 1.6;
}
.guard-rows dt { color: #7b8497; }
.guard-rows dd { margin: 0; color: #333a4d; overflow-wrap: anywhere; }
.guard-row-sub { display: block; color: #7b8497; font-size: 13px; }
.guard-normal { margin: 0; font-size: 13px; color: #5b6478; }
@media (max-width: 640px) {
  .guard-metrics { grid-template-columns: repeat(2, minmax(0, 1fr)); }
  .guard-causes li { flex-wrap: wrap; }
  .guard-cause-evidence { flex-basis: 100%; }
}
</style>
