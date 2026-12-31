<template>
  <div>
    <PageHeader
      title="运营分析"
      description="仅展示合法导入的真实运营数据与真实模型成本；没有数据的指标显示“未知（暂无真实数据）”"
    >
      <template #actions>
        <el-select v-model="projectId" filterable placeholder="选择项目（空=全部）" style="width: 260px" @change="loadAll">
          <el-option v-for="p in store.projects" :key="p._id" :label="p.name" :value="p._id" />
        </el-select>
        <el-button type="primary" @click="importVisible = true" :disabled="!projectId">导入 CSV</el-button>
        <el-button :loading="loading" @click="loadAll">刷新</el-button>
      </template>
    </PageHeader>

    <div v-if="overview?.data_note" class="notice-banner">{{ overview.data_note }}</div>

    <div v-loading="loading">
      <AnchorNav :items="[{ id: 'nf-sec-kpi', label: '核心指标' }, { id: 'nf-sec-trend', label: '趋势' }, { id: 'nf-sec-roi', label: '投入产出' }, { id: 'nf-sec-advice', label: '运营建议' }, { id: 'nf-sec-data', label: '数据列表' }]" />
    <div class="nf-card" v-if="overview" id="nf-sec-kpi">
        <div class="nf-card-title">
          <span>核心指标</span>
          <el-tag size="small">指标数据条数 {{ overview.metric_count ?? 0 }}</el-tag>
        </div>
        <div class="nf-metrics">
          <div class="nf-metric">
            <div class="nf-metric-label">最新阅读量</div>
            <div class="nf-metric-value" style="font-size: 20px">{{ orUnknown(overview.kpis?.reads_latest) }}</div>
            <div class="nf-metric-sub">序列 {{ (overview.kpis?.reads_trend || []).length }} 条</div>
          </div>
          <div class="nf-metric">
            <div class="nf-metric-label">最新留存</div>
            <div class="nf-metric-value" style="font-size: 20px">{{ orUnknown(overview.kpis?.retention_latest) }}</div>
            <div class="nf-metric-sub">序列 {{ (overview.kpis?.retention_series || []).length }} 条</div>
          </div>
          <div class="nf-metric">
            <div class="nf-metric-label">累计收益</div>
            <div class="nf-metric-value" style="font-size: 20px">{{ orUnknown(overview.kpis?.revenue_total) }}</div>
            <div class="nf-metric-sub">序列 {{ (overview.kpis?.revenue_series || []).length }} 条</div>
          </div>
          <div class="nf-metric">
            <div class="nf-metric-label">最新收藏</div>
            <div class="nf-metric-value" style="font-size: 20px">{{ orUnknown(overview.kpis?.favorites_latest) }}</div>
            <div class="nf-metric-sub">来自导入数据</div>
          </div>
          <div class="nf-metric">
            <div class="nf-metric-label">模型成本</div>
            <div class="nf-metric-value" style="font-size: 20px">{{ fmtCost(overview.kpis?.cost_total) }}</div>
            <div class="nf-metric-sub">真实调用日志</div>
          </div>
          <div class="nf-metric">
            <div class="nf-metric-label">未知指标</div>
            <div class="nf-metric-value" style="font-size: 15px">
              {{ (overview.kpis?.unknown || []).length ? overview.kpis.unknown.join('、') : '无' }}
            </div>
            <div class="nf-metric-sub">未导入数据即为未知（暂无真实数据）</div>
          </div>
        </div>
      </div>

      <div class="nf-card" v-if="overview && !(overview.kpis?.reads_trend || []).length && !(overview.kpis?.retention_series || []).length && !(overview.kpis?.revenue_series || []).length" id="nf-sec-trend">
        <div class="nf-card-title">趋势</div>
        <EmptyHint text="暂无阅读量、留存、收益趋势数据：导入运营 CSV 后显示" />
      </div>
      <div class="nf-grid-3" v-else-if="overview">
        <div class="nf-card" id="nf-sec-trend">
          <div class="nf-card-title">阅读量趋势</div>
          <EChart v-if="(overview.kpis?.reads_trend || []).length" :option="readsOption" height="260px" />
          <EmptyHint v-else text="未知（暂无真实数据）" />
        </div>
        <div class="nf-card">
          <div class="nf-card-title">留存趋势</div>
          <EChart v-if="(overview.kpis?.retention_series || []).length" :option="retentionOption" height="260px" />
          <EmptyHint v-else text="未知（暂无真实数据）" />
        </div>
        <div class="nf-card">
          <div class="nf-card-title">收益趋势</div>
          <EChart v-if="(overview.kpis?.revenue_series || []).length" :option="revenueOption" height="260px" />
          <EmptyHint v-else text="未知（暂无真实数据）" />
        </div>
      </div>

      <div class="nf-grid-2" v-if="overview">
        <div class="nf-card" id="nf-sec-roi">
          <div class="nf-card-title">按项目投入产出</div>
          <el-table :data="overview.kpis?.roi_by_project || []" size="small" empty-text="暂无数据" max-height="420">
            <el-table-column label="项目" min-width="160" show-overflow-tooltip>
              <template #default="{ row }">{{ row.project_name || '未关联项目' }}</template>
            </el-table-column>
            <el-table-column label="成本" width="110">
              <template #default="{ row }">{{ fmtCost(row.cost) }}</template>
            </el-table-column>
            <el-table-column label="收益" width="110">
              <template #default="{ row }">{{ row.revenue != null ? row.revenue : '未知（暂无真实数据）' }}</template>
            </el-table-column>
            <el-table-column label="利润" width="120">
              <template #default="{ row }">{{ row.profit != null ? row.profit : '未知' }}</template>
            </el-table-column>
            <el-table-column label="投入产出比" width="120">
              <template #default="{ row }">{{ row.roi != null ? row.roi : '未知' }}</template>
            </el-table-column>
          </el-table>
        </div>

        <div class="nf-card">
          <div class="nf-card-title">读者反馈（最近 {{ (overview.kpis?.feedback || []).length }} 条）</div>
          <el-table :data="overview.kpis?.feedback || []" size="small" max-height="280" empty-text="暂无反馈数据">
            <el-table-column label="日期" width="120" prop="date" />
            <el-table-column label="内容" min-width="320" show-overflow-tooltip>
              <template #default="{ row }">{{ row.content || '—' }}</template>
            </el-table-column>
            <el-table-column label="来源" width="140">
              <template #default="{ row }">{{ labelOf(SOURCE_LABELS, row.source) }}</template>
            </el-table-column>
          </el-table>
        </div>
      </div>

      <!-- 运营建议 -->
      <div class="nf-card" id="nf-sec-advice">
        <div class="nf-card-title">
          <span>运营建议</span>
          <div style="display: flex; gap: 8px">
            <el-button size="small" type="primary" :loading="adviceLoading" :disabled="!projectId" @click="generateAdvice">
              生成运营建议
            </el-button>
            <el-button size="small" :loading="adviceLoading" :disabled="!projectId" @click="loadAdvice">刷新建议</el-button>
          </div>
        </div>
        <template v-if="advice">
          <el-descriptions :column="2" border size="small">
            <el-descriptions-item label="生成时间">{{ fmtTime(advice.created_at) }}</el-descriptions-item>
            <el-descriptions-item label="基于指标条数">{{ advice.based_on_metrics ?? '未知' }}</el-descriptions-item>
            <el-descriptions-item label="摘要" :span="2">{{ advice.advice?.summary || '暂无数据' }}</el-descriptions-item>
          </el-descriptions>

          <div class="nf-card-title mt-12">发现</div>
          <el-table :data="advice.advice?.findings || []" size="small" empty-text="暂无发现" max-height="420">
            <el-table-column label="指标" width="160" prop="metric" />
            <el-table-column label="观察" min-width="260" show-overflow-tooltip>
              <template #default="{ row }">{{ row.observation || '—' }}</template>
            </el-table-column>
            <el-table-column label="证据" min-width="280" show-overflow-tooltip>
              <template #default="{ row }">{{ row.evidence || '—' }}</template>
            </el-table-column>
          </el-table>

          <div class="nf-card-title mt-12">建议</div>
          <el-table :data="advice.advice?.suggestions || []" size="small" empty-text="暂无建议" max-height="420">
            <el-table-column label="方向" width="110" prop="area" />
            <el-table-column label="优先级" width="90">
              <template #default="{ row }">
                <el-tag size="small" :type="row.priority === '高' ? 'danger' : row.priority === '中' ? 'warning' : 'info'">
                  {{ labelOf(PRIORITY_LABELS, row.priority) }}
                </el-tag>
              </template>
            </el-table-column>
            <el-table-column label="建议" min-width="300" show-overflow-tooltip>
              <template #default="{ row }">{{ row.advice || '—' }}</template>
            </el-table-column>
            <el-table-column label="理由" min-width="260" show-overflow-tooltip>
              <template #default="{ row }">{{ row.reason || '—' }}</template>
            </el-table-column>
          </el-table>
        </template>
        <EmptyHint v-else-if="!adviceLoading" text="暂无运营建议，点击“生成运营建议”（需要真实导入数据，会调用模型）" />
      </div>

      <!-- 数据列表 -->
      <div class="nf-card" id="nf-sec-data">
        <div class="nf-card-title">
          <span>运营数据列表</span>
          <el-select v-model="metricType" placeholder="指标类型" clearable style="width: 190px" @change="reloadMetrics">
            <el-option v-for="t in metricTypes" :key="t" :label="labelOf(METRIC_LABELS, t)" :value="t" />
          </el-select>
        </div>
        <el-table :data="metrics" v-loading="loading" empty-text="暂无运营数据，点击右上角导入 CSV">
          <el-table-column label="日期" width="120" prop="date" />
          <el-table-column label="指标" width="150"><template #default="{ row }">{{ labelOf(METRIC_LABELS, row.metric_type) }}</template></el-table-column>
          <el-table-column label="数值" width="130" prop="value" />
          <el-table-column label="章节" width="90">
            <template #default="{ row }">{{ row.extra?.chapter_number ?? '—' }}</template>
          </el-table-column>
          <el-table-column label="来源" width="150">
            <template #default="{ row }">{{ labelOf(SOURCE_LABELS, row.source) }}</template>
          </el-table-column>
          <el-table-column label="备注" min-width="220" show-overflow-tooltip>
            <template #default="{ row }">{{ row.extra?.note || '—' }}</template>
          </el-table-column>
          <el-table-column label="导入时间" width="165">
            <template #default="{ row }">{{ fmtTime(row.imported_at || row.created_at) }}</template>
          </el-table-column>
        </el-table>
        <Pager v-model:page="metricPage" v-model:page-size="metricPageSize" :total="metricTotal" @change="loadMetrics" />
      </div>
    </div>

    <!-- 导入 -->
    <el-dialog v-model="importVisible" title="导入运营指标 CSV" width="min(760px, 94vw)">
      <el-form label-width="90px">
        <el-form-item label="来源">
          <el-input v-model="importForm.source" placeholder="如：番茄作家后台导出" />
        </el-form-item>
        <el-form-item label="CSV 内容">
          <el-input v-model="importForm.csv_text" type="textarea" :rows="12" />
        </el-form-item>
      </el-form>
      <div class="text-muted">
        列：<code>date,metric_type,value,chapter_number,note</code>，也支持中文表头 <code>日期,指标,数值</code>；
        指标可选：{{ metricTypes.map((t) => labelOf(METRIC_LABELS, t)).join(' / ') }}（中文表头也可）<br />
        示例：<br />
        <code>date,metric_type,value,chapter_number,note</code><br />
        <code>2026-01-01,reads,1200,,首日阅读</code><br />
        <code>2026-01-01,retention,0.42,,次日留存</code><br />
        <code>2026-01-02,revenue,36.5,,分成收益</code><br />
        <code>2026-01-03,chapter_reads,800,12,第12章阅读</code>
      </div>
      <template #footer>
        <el-button @click="importVisible = false">取消</el-button>
        <el-button type="primary" :loading="importing" @click="doImport">导入</el-button>
      </template>
    </el-dialog>
  </div>
</template>

<script setup lang="ts">
import { computed, onMounted, reactive, ref, watch } from 'vue'
import { ElMessage } from 'element-plus'
import { get, post } from '../api'
import { fmtCost, fmtTime, itemsOf, orUnknown } from '../format'
import { labelOf, METRIC_LABELS, PRIORITY_LABELS, SOURCE_LABELS } from '../labels'
import store from '../store'
import PageHeader from '../components/PageHeader.vue'
import AnchorNav from '../components/AnchorNav.vue'
import Pager from '../components/Pager.vue'
import EmptyHint from '../components/EmptyHint.vue'
import EChart from '../components/EChart.vue'

const metricTypes = ['reads', 'retention', 'revenue', 'reader_feedback', 'favorites', 'chapter_reads', 'other']

const loading = ref(false)
const projectId = ref('')
const overview = ref<any>(null)

const metrics = ref<any[]>([])
const metricPage = ref(1)
const metricPageSize = ref(20)
const metricTotal = ref(0)
const metricType = ref('')

const importVisible = ref(false)
const importing = ref(false)
const importForm = reactive({ csv_text: '', source: '手工CSV导入' })

const adviceLoading = ref(false)
const advice = ref<any>(null)

function lineOption(title: string, series: any[], color: string) {
  return {
    tooltip: { trigger: 'axis' },
    grid: { left: 55, right: 16, top: 30, bottom: 40 },
    xAxis: { type: 'category', data: series.map((s) => s.date) },
    yAxis: { type: 'value' },
    series: [{ name: title, type: 'line', smooth: true, color, data: series.map((s) => s.value) }],
  }
}

const readsOption = computed(() => lineOption('阅读量', overview.value?.kpis?.reads_trend || [], '#409eff'))
const retentionOption = computed(() => lineOption('留存', overview.value?.kpis?.retention_series || [], '#67c23a'))
const revenueOption = computed(() => lineOption('收益', overview.value?.kpis?.revenue_series || [], '#e6a23c'))

async function loadOverview() {
  loading.value = true
  try {
    overview.value = await get('/api/operations/overview', { project_id: projectId.value })
  } catch (e) {
    /* 拦截器已提示 */
  } finally {
    loading.value = false
  }
}

function reloadMetrics() {
  metricPage.value = 1
  loadMetrics()
}

async function loadMetrics() {
  try {
    const data: any = await get('/api/operations/metrics', {
      page: metricPage.value,
      page_size: metricPageSize.value,
      project_id: projectId.value,
      metric_type: metricType.value,
    })
    metrics.value = itemsOf(data)
    metricTotal.value = data?.total ?? metrics.value.length
  } catch (e) {
    /* 拦截器已提示 */
  }
}

async function loadAdvice() {
  adviceLoading.value = true
  try {
    advice.value = await get('/api/operations/advice', { project_id: projectId.value })
  } catch (e) {
    /* 拦截器已提示 */
  } finally {
    adviceLoading.value = false
  }
}

async function generateAdvice() {
  if (!projectId.value) {
    ElMessage.warning('请先选择项目')
    return
  }
  adviceLoading.value = true
  try {
    await post('/api/operations/advice', { project_id: projectId.value })
    ElMessage.success('运营分析建议已生成')
    loadAdvice()
  } catch (e) {
    /* 拦截器已提示 */
  } finally {
    adviceLoading.value = false
  }
}

async function doImport() {
  if (!projectId.value) {
    ElMessage.warning('请先选择项目')
    return
  }
  if (!importForm.csv_text.trim()) {
    ElMessage.warning('请粘贴 CSV 内容')
    return
  }
  importing.value = true
  try {
    await post('/api/operations/metrics/import', {
      project_id: projectId.value,
      csv_text: importForm.csv_text,
      source: importForm.source,
    })
    ElMessage.success('运营数据导入完成')
    importVisible.value = false
    loadAll()
  } catch (e) {
    /* 拦截器已提示 */
  } finally {
    importing.value = false
  }
}

function loadAll() {
  loadOverview()
  loadMetrics()
  if (projectId.value) loadAdvice()
}

watch(
  () => store.currentProjectId,
  (id) => {
    projectId.value = id || ''
    loadAll()
  },
)

onMounted(() => {
  store.loadProjects()
  projectId.value = store.currentProjectId
  loadAll()
})
</script>

<style scoped>
code {
  background: #f1f5f9;
  padding: 1px 5px;
  border-radius: 4px;
}
</style>
