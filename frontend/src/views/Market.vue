<template>
  <div>
    <PageHeader
      title="市场研究"
      description="公开来源管理、CSV 数据导入导出、合规公开页面采集、题材趋势与竞争分析、市场报告"
    >
      <template #actions>
        <el-button type="primary" @click="importVisible = true">导入 CSV</el-button>
        <el-button @click="doExport" :loading="exporting">导出 CSV</el-button>
        <el-button @click="collectVisible = true">合规采集公开页面</el-button>
        <el-button :loading="loading" @click="loadTab">刷新</el-button>
      </template>
    </PageHeader>

    <el-tabs v-model="tab" @tab-change="loadTab">
      <el-tab-pane label="数据条目" name="entries">
        <div class="nf-card">
          <div class="toolbar">
            <el-input v-model="search" placeholder="搜索书名 / 作者" clearable style="width: 220px" @keyup.enter="reloadEntries" />
            <el-select v-model="genre" placeholder="题材" clearable filterable style="width: 160px" @change="reloadEntries">
              <el-option v-for="g in facets.genres" :key="g" :label="g" :value="g" />
            </el-select>
            <el-select v-model="source" placeholder="来源" clearable filterable style="width: 180px" @change="reloadEntries">
              <el-option v-for="s in facets.sources" :key="s" :label="s" :value="s" />
            </el-select>
            <el-button type="primary" @click="reloadEntries">查询</el-button>
          </div>
          <el-table :data="entries" v-loading="loading">
            <el-table-column label="书名" prop="title" min-width="180" show-overflow-tooltip />
            <el-table-column label="作者" prop="author" width="120" show-overflow-tooltip>
              <template #default="{ row }">{{ row.author || '—' }}</template>
            </el-table-column>
            <el-table-column label="题材" width="110">
              <template #default="{ row }">{{ row.genre || '—' }}</template>
            </el-table-column>
            <el-table-column label="分类" width="100">
              <template #default="{ row }">{{ row.category || '—' }}</template>
            </el-table-column>
            <el-table-column label="排名" width="90">
              <template #default="{ row }">
                <div>{{ row.rank ?? '—' }}</div>
                <div class="text-muted">{{ row.ranking_name || '' }}</div>
              </template>
            </el-table-column>
            <el-table-column label="评分" width="80">
              <template #default="{ row }">{{ row.public_info?.score || '—' }}</template>
            </el-table-column>
            <el-table-column label="字数" width="90">
              <template #default="{ row }">{{ row.public_info?.word_count || '—' }}</template>
            </el-table-column>
            <el-table-column label="来源" width="140" show-overflow-tooltip>
              <template #default="{ row }">{{ row.source_name || '—' }}</template>
            </el-table-column>
            <el-table-column label="可信度" width="90">
              <template #default="{ row }">{{ row.credibility ?? '—' }}</template>
            </el-table-column>
            <el-table-column label="采集时间" width="165">
              <template #default="{ row }">{{ fmtTime(row.collected_at) }}</template>
            </el-table-column>
          </el-table>
          <EmptyHint v-if="!loading && !entries.length" text="暂无市场数据，可导入 CSV 或合规采集公开页面" />
          <Pager v-model:page="page" v-model:page-size="pageSize" :total="total" @change="loadEntries" />
        </div>
      </el-tab-pane>

      <el-tab-pane label="来源管理" name="sources">
        <div class="nf-card">
          <div class="nf-card-title">
            <span>数据来源（{{ sources.length }}）</span>
            <el-button size="small" type="primary" @click="openSource()">新增来源</el-button>
          </div>
          <el-table :data="sources" v-loading="loading">
            <el-table-column label="名称" prop="name" min-width="160" show-overflow-tooltip />
            <el-table-column label="URL" min-width="180" show-overflow-tooltip>
              <template #default="{ row }">{{ row.url || '—' }}</template>
            </el-table-column>
            <el-table-column label="访问方式" width="120">
              <template #default="{ row }">{{ row.access_type }}</template>
            </el-table-column>
            <el-table-column label="可信度" width="90">
              <template #default="{ row }">{{ row.trust_level }}</template>
            </el-table-column>
            <el-table-column label="启用" width="80">
              <template #default="{ row }">
                <el-tag :type="row.enabled ? 'success' : 'info'" size="small">{{ row.enabled ? '启用' : '停用' }}</el-tag>
              </template>
            </el-table-column>
            <el-table-column label="最近采集" width="165">
              <template #default="{ row }">{{ fmtTime(row.last_collected_at) }}</template>
            </el-table-column>
            <el-table-column label="备注" min-width="150" show-overflow-tooltip>
              <template #default="{ row }">{{ row.notes || '—' }}</template>
            </el-table-column>
            <el-table-column label="操作" width="140" fixed="right">
              <template #default="{ row }">
                <el-button size="small" type="primary" text @click="openSource(row)">编辑</el-button>
                <el-popconfirm title="确定删除该来源？" @confirm="removeSource(row)">
                  <template #reference><el-button size="small" type="danger" text>删除</el-button></template>
                </el-popconfirm>
              </template>
            </el-table-column>
          </el-table>
          <EmptyHint v-if="!loading && !sources.length" text="暂无来源" />
        </div>
      </el-tab-pane>

      <el-tab-pane label="分析" name="analysis">
        <div class="nf-card" v-if="analysis && analysis.has_data === false">
          <EmptyHint :text="analysis.message || '暂无市场数据，请先导入 CSV 或合规采集公开页面'" />
        </div>
        <template v-else-if="analysis">
          <div class="nf-metrics" style="margin-bottom: 16px">
            <div class="nf-metric">
              <div class="nf-metric-label">条目总数</div>
              <div class="nf-metric-value">{{ fmtNum(analysis.total_entries) }}</div>
              <div class="nf-metric-sub">去重书目 {{ fmtNum(analysis.distinct_titles) }}</div>
            </div>
            <div class="nf-metric">
              <div class="nf-metric-label">题材数</div>
              <div class="nf-metric-value">{{ fmtNum(analysis.genre_count) }}</div>
              <div class="nf-metric-sub">采集批次 {{ (analysis.batches || []).length }}</div>
            </div>
            <div class="nf-metric">
              <div class="nf-metric-label">同质化判断</div>
              <div class="nf-metric-value" style="font-size: 15px">
                {{ analysis.homogenization?.warning || '暂无数据' }}
              </div>
              <div class="nf-metric-sub">头部题材占比 {{ analysis.homogenization?.top_genre_share != null ? (analysis.homogenization.top_genre_share * 100).toFixed(1) + '%' : '未知' }}</div>
            </div>
          </div>

          <div class="nf-card">
            <div class="nf-card-title">各题材条目数</div>
            <EChart :option="genreChartOption" height="300px" />
          </div>

          <div class="nf-card">
            <div class="nf-card-title">题材明细（share / trend / heat / competition_level / avg_rank / avg_score）</div>
            <el-table :data="analysis.genres || []" size="small" max-height="420">
              <el-table-column label="题材" prop="genre" width="130" />
              <el-table-column label="条目数" prop="entries" width="90" />
              <el-table-column label="占比" width="90">
                <template #default="{ row }">{{ (row.share * 100).toFixed(1) }}%</template>
              </el-table-column>
              <el-table-column label="趋势" width="90">
                <template #default="{ row }">
                  <el-tag size="small" :type="row.trend === '上升' ? 'success' : row.trend === '下降' ? 'danger' : 'info'">{{ row.trend }}</el-tag>
                </template>
              </el-table-column>
              <el-table-column label="热度" prop="heat" width="90" />
              <el-table-column label="竞争" width="90">
                <template #default="{ row }">
                  <el-tag size="small" :type="row.competition_level === '高' ? 'danger' : row.competition_level === '中' ? 'warning' : 'success'">
                    {{ row.competition_level ?? '—' }}
                  </el-tag>
                </template>
              </el-table-column>
              <el-table-column label="平均排名" width="100">
                <template #default="{ row }">{{ row.avg_rank ?? '未知' }}</template>
              </el-table-column>
              <el-table-column label="平均评分" width="100">
                <template #default="{ row }">{{ row.avg_score ?? '未知' }}</template>
              </el-table-column>
              <el-table-column label="平均可信度" width="110">
                <template #default="{ row }">{{ row.avg_credibility ?? '未知' }}</template>
              </el-table-column>
            </el-table>
          </div>

          <div class="nf-card">
            <div class="nf-card-title">竞争分析（competition）</div>
            <el-table :data="analysis.competition || []" size="small">
              <el-table-column label="题材" prop="genre" width="140" />
              <el-table-column label="条目数" prop="entries" width="90" />
              <el-table-column label="占比" width="90">
                <template #default="{ row }">{{ (row.share * 100).toFixed(1) }}%</template>
              </el-table-column>
              <el-table-column label="平均排名" width="110">
                <template #default="{ row }">{{ row.avg_rank ?? '未知' }}</template>
              </el-table-column>
              <el-table-column label="竞争程度" width="110">
                <template #default="{ row }">
                  <el-tag size="small" :type="row.competition_level === '高' ? 'danger' : row.competition_level === '中' ? 'warning' : 'success'">
                    {{ row.competition_level }}
                  </el-tag>
                </template>
              </el-table-column>
            </el-table>
          </div>
        </template>
        <EmptyHint v-else-if="!loading" text="点击上方“刷新”加载分析数据" />
      </el-tab-pane>

      <el-tab-pane label="市场报告" name="reports">
        <div class="nf-card">
          <div class="nf-card-title">
            <span>报告列表</span>
            <el-button size="small" type="primary" :loading="generating" @click="generateVisible = true">生成报告</el-button>
          </div>
          <el-table :data="reports" v-loading="loading">
            <el-table-column label="标题" prop="title" min-width="220" show-overflow-tooltip />
            <el-table-column label="周期" width="150">
              <template #default="{ row }">{{ row.period || '—' }}</template>
            </el-table-column>
            <el-table-column label="置信度" width="90">
              <template #default="{ row }">{{ row.confidence ?? '未知' }}</template>
            </el-table-column>
            <el-table-column label="数据快照" width="120">
              <template #default="{ row }">{{ row.data_snapshot?.entry_count ?? '—' }} 条</template>
            </el-table-column>
            <el-table-column label="创建时间" width="165">
              <template #default="{ row }">{{ fmtTime(row.created_at) }}</template>
            </el-table-column>
            <el-table-column label="操作" width="150" fixed="right">
              <template #default="{ row }">
                <el-button size="small" type="primary" text @click="openReport(row._id)">查看</el-button>
                <el-popconfirm title="确定删除该报告？" @confirm="removeReport(row)">
                  <template #reference><el-button size="small" type="danger" text>删除</el-button></template>
                </el-popconfirm>
              </template>
            </el-table-column>
          </el-table>
          <EmptyHint v-if="!loading && !reports.length" text="暂无报告，点击右上角生成" />
          <Pager v-model:page="reportPage" v-model:page-size="reportPageSize" :total="reportTotal" @change="loadReports" />
        </div>
      </el-tab-pane>
    </el-tabs>

    <!-- 导入 -->
    <el-dialog v-model="importVisible" title="导入市场数据 CSV" width="760px">
      <el-form label-width="100px">
        <el-form-item label="来源名称">
          <el-input v-model="importForm.source_name" placeholder="如：番茄榜单（不存在会自动创建）" />
        </el-form-item>
        <el-form-item label="分类"><el-input v-model="importForm.category" placeholder="如：榜单" /></el-form-item>
        <el-form-item label="可信度"><el-input-number v-model="importForm.credibility" :min="0" :max="1" :step="0.1" /></el-form-item>
        <el-form-item label="CSV 内容">
          <el-input
            v-model="importForm.csv_text"
            type="textarea"
            :rows="12"
            placeholder="首行为表头，支持列：title,author,genre,category,rank,ranking_name,word_count,status,score,public_evaluation,collected_at"
          />
        </el-form-item>
      </el-form>
      <div class="text-muted">
        示例表头：<code>title,author,genre,category,rank,ranking_name,word_count,status,score,public_evaluation,collected_at</code><br />
        示例行：<code>诡秘之主,爱潜水的乌贼,玄幻,畅销榜,1,玄幻畅销榜,3000000,完本,9.6,设定宏大节奏稳健,2026-01-02</code>
      </div>
      <template #footer>
        <el-button @click="importVisible = false">取消</el-button>
        <el-button type="primary" :loading="importing" @click="doImport">导入</el-button>
      </template>
    </el-dialog>

    <!-- 导出 -->
    <el-dialog v-model="exportVisible" title="导出市场数据 CSV" width="820px">
      <template v-if="exportRes">
        <div class="text-muted" style="margin-bottom: 8px">
          共 {{ exportRes.rows }} 行，文件名：{{ exportRes.filename }}
        </div>
        <el-input v-model="exportRes.csv_text" type="textarea" :rows="14" readonly />
        <div style="margin-top: 10px; display: flex; gap: 8px">
          <el-button type="primary" @click="copyExport">复制 CSV</el-button>
          <el-button @click="downloadExport">下载文件</el-button>
        </div>
      </template>
    </el-dialog>

    <!-- 来源编辑 -->
    <el-dialog v-model="sourceVisible" :title="sourceForm._id ? '编辑来源' : '新增来源'" width="560px">
      <el-form label-width="90px">
        <el-form-item label="名称" required><el-input v-model="sourceForm.name" /></el-form-item>
        <el-form-item label="URL"><el-input v-model="sourceForm.url" placeholder="可留空" /></el-form-item>
        <el-form-item label="访问方式">
          <el-select v-model="sourceForm.access_type">
            <el-option label="manual_csv 手工CSV" value="manual_csv" />
            <el-option label="public_web 公开网页" value="public_web" />
            <el-option label="public_api 公开API" value="public_api" />
          </el-select>
        </el-form-item>
        <el-form-item label="可信度">
          <el-select v-model="sourceForm.trust_level">
            <el-option label="高" value="高" />
            <el-option label="中" value="中" />
            <el-option label="低" value="低" />
          </el-select>
        </el-form-item>
        <el-form-item label="备注"><el-input v-model="sourceForm.notes" type="textarea" :rows="2" /></el-form-item>
        <el-form-item label="启用"><el-switch v-model="sourceForm.enabled" /></el-form-item>
      </el-form>
      <template #footer>
        <el-button @click="sourceVisible = false">取消</el-button>
        <el-button type="primary" :loading="sourceSaving" @click="saveSource">保存</el-button>
      </template>
    </el-dialog>

    <!-- 合规采集 -->
    <el-dialog v-model="collectVisible" title="合规采集公开页面（遵守 robots.txt，不登录、不采个人信息）" width="640px">
      <el-form label-width="100px">
        <el-form-item label="页面 URL" required>
          <el-input v-model="collectForm.url" placeholder="http(s)://..." />
        </el-form-item>
        <el-form-item label="来源名称"><el-input v-model="collectForm.source_name" /></el-form-item>
        <el-form-item label="题材"><el-input v-model="collectForm.genre" placeholder="可留空" /></el-form-item>
        <el-form-item label="可信度"><el-input-number v-model="collectForm.credibility" :min="0" :max="1" :step="0.1" /></el-form-item>
      </el-form>
      <div class="text-muted">若后端返回 403，表示 robots.txt 禁止或检查失败，错误原因会直接弹出提示。</div>
      <template #footer>
        <el-button @click="collectVisible = false">取消</el-button>
        <el-button type="primary" :loading="collecting" @click="doCollect">采集</el-button>
      </template>
    </el-dialog>

    <!-- 生成报告 -->
    <el-dialog v-model="generateVisible" title="生成市场研究报告" width="520px">
      <el-form label-width="100px">
        <el-form-item label="时间范围(天)"><el-input-number v-model="reportForm.days" :min="1" :max="365" /></el-form-item>
        <el-form-item label="样本上限"><el-input-number v-model="reportForm.limit" :min="1" :max="200" /></el-form-item>
        <el-form-item label="报告标题"><el-input v-model="reportForm.title" placeholder="留空则由 Agent 自拟" /></el-form-item>
      </el-form>
      <template #footer>
        <el-button @click="generateVisible = false">取消</el-button>
        <el-button type="primary" :loading="generating" @click="generateReport">生成</el-button>
      </template>
    </el-dialog>

    <!-- 报告详情 -->
    <el-dialog v-model="reportVisible" title="市场报告详情" width="880px">
      <div v-if="report">
        <el-descriptions :column="2" border size="small">
          <el-descriptions-item label="标题" :span="2">{{ report.title || '—' }}</el-descriptions-item>
          <el-descriptions-item label="周期">{{ report.period || '—' }}</el-descriptions-item>
          <el-descriptions-item label="置信度">{{ report.confidence ?? '未知' }}</el-descriptions-item>
          <el-descriptions-item label="创建时间">{{ fmtTime(report.created_at) }}</el-descriptions-item>
          <el-descriptions-item label="数据条数">{{ report.data_snapshot?.entry_count ?? '未知' }}</el-descriptions-item>
          <el-descriptions-item label="来源" :span="2">{{ (report.sources || []).join('、') || '—' }}</el-descriptions-item>
        </el-descriptions>

        <div class="nf-card-title mt-12">摘要 summary</div>
        <div class="nf-prose" style="max-height: 200px">{{ report.summary || '暂无数据' }}</div>

        <div class="nf-card-title mt-12">热门题材 hot_genres</div>
        <div v-if="(report.hot_genres || []).length">
          <div v-for="(h, i) in report.hot_genres" :key="i" class="nf-diff-block nf-diff-equal">{{ itemText(h) }}</div>
        </div>
        <div v-else class="text-muted">暂无数据</div>

        <div class="nf-card-title mt-12">读者偏好 reader_preferences</div>
        <div v-if="(report.reader_preferences || []).length">
          <div v-for="(h, i) in report.reader_preferences" :key="i" class="nf-diff-block nf-diff-equal">{{ itemText(h) }}</div>
        </div>
        <div v-else class="text-muted">暂无数据</div>

        <div class="nf-card-title mt-12">竞争分析 competition_analysis</div>
        <JsonBlock v-if="report.competition_analysis && Object.keys(report.competition_analysis).length" :value="report.competition_analysis" />
        <div v-else class="text-muted">暂无数据</div>

        <div class="nf-card-title mt-12">同质化风险 homogenization_risks</div>
        <div v-if="(report.homogenization_risks || []).length">
          <div v-for="(h, i) in report.homogenization_risks" :key="i" class="nf-diff-block nf-diff-changed">{{ itemText(h) }}</div>
        </div>
        <div v-else class="text-muted">暂无数据</div>

        <div class="nf-card-title mt-12">选题建议 topic_suggestions</div>
        <div v-if="(report.topic_suggestions || []).length">
          <div v-for="(h, i) in report.topic_suggestions" :key="i" class="nf-diff-block nf-diff-added">{{ itemText(h) }}</div>
        </div>
        <div v-else class="text-muted">暂无数据</div>

        <div class="nf-card-title mt-12">原始报告数据 report</div>
        <JsonBlock v-if="report.report" :value="report.report" />
      </div>
    </el-dialog>
  </div>
</template>

<script setup lang="ts">
import { computed, onMounted, reactive, ref } from 'vue'
import { ElMessage } from 'element-plus'
import { del, get, post, put } from '../api'
import { fmtNum, fmtTime, itemsOf } from '../format'
import PageHeader from '../components/PageHeader.vue'
import Pager from '../components/Pager.vue'
import EmptyHint from '../components/EmptyHint.vue'
import EChart from '../components/EChart.vue'
import JsonBlock from '../components/JsonBlock.vue'

const tab = ref('entries')
const loading = ref(false)

// ---- 数据条目 ----
const entries = ref<any[]>([])
const total = ref(0)
const page = ref(1)
const pageSize = ref(20)
const search = ref('')
const genre = ref('')
const source = ref('')
const facets = ref<{ genres: string[]; sources: string[] }>({ genres: [], sources: [] })

// ---- 来源 ----
const sources = ref<any[]>([])
const sourceVisible = ref(false)
const sourceSaving = ref(false)
const sourceForm = reactive<any>({})

// ---- 分析 ----
const analysis = ref<any>(null)

// ---- 报告 ----
const reports = ref<any[]>([])
const reportTotal = ref(0)
const reportPage = ref(1)
const reportPageSize = ref(10)
const generateVisible = ref(false)
const generating = ref(false)
const reportForm = reactive({ days: 90, limit: 80, title: '' })
const reportVisible = ref(false)
const report = ref<any>(null)

// ---- 导入 / 导出 / 采集 ----
const importVisible = ref(false)
const importing = ref(false)
const importForm = reactive({ csv_text: '', source_name: '手工CSV导入', category: '榜单', credibility: 0.7 })
const exportVisible = ref(false)
const exporting = ref(false)
const exportRes = ref<any>(null)
const collectVisible = ref(false)
const collecting = ref(false)
const collectForm = reactive({ url: '', source_name: '公开页面', genre: '', credibility: 0.5 })

const genreChartOption = computed(() => {
  const genres = analysis.value?.genres || []
  return {
    tooltip: { trigger: 'axis', axisPointer: { type: 'shadow' } },
    grid: { left: 55, right: 16, top: 30, bottom: 60 },
    xAxis: { type: 'category', data: genres.map((g: any) => g.genre), axisLabel: { rotate: 30 } },
    yAxis: { type: 'value', name: '条目数' },
    series: [{ type: 'bar', data: genres.map((g: any) => g.entries), itemStyle: { color: '#409eff' }, barWidth: 26 }],
  }
})

function itemText(h: any): string {
  if (h == null) return ''
  if (typeof h === 'string') return h
  try {
    return JSON.stringify(h)
  } catch (e) {
    return String(h)
  }
}

function reloadEntries() {
  page.value = 1
  loadEntries()
}

async function loadEntries() {
  loading.value = true
  try {
    const data: any = await get('/api/market/entries', {
      page: page.value,
      page_size: pageSize.value,
      genre: genre.value,
      source: source.value,
      search: search.value,
    })
    entries.value = itemsOf(data)
    total.value = data?.total ?? entries.value.length
    if (data?.facets) facets.value = data.facets
  } catch (e) {
    /* 拦截器已提示 */
  } finally {
    loading.value = false
  }
}

async function loadSources() {
  loading.value = true
  try {
    const data: any = await get('/api/market/sources')
    sources.value = data?.items || []
  } catch (e) {
    /* 拦截器已提示 */
  } finally {
    loading.value = false
  }
}

async function loadAnalysis() {
  loading.value = true
  try {
    analysis.value = await get('/api/market/analysis')
  } catch (e) {
    /* 拦截器已提示 */
  } finally {
    loading.value = false
  }
}

async function loadReports() {
  loading.value = true
  try {
    const data: any = await get('/api/market/reports', { page: reportPage.value, page_size: reportPageSize.value })
    reports.value = itemsOf(data)
    reportTotal.value = data?.total ?? reports.value.length
  } catch (e) {
    /* 拦截器已提示 */
  } finally {
    loading.value = false
  }
}

function loadTab() {
  if (tab.value === 'entries') loadEntries()
  else if (tab.value === 'sources') loadSources()
  else if (tab.value === 'analysis') loadAnalysis()
  else if (tab.value === 'reports') loadReports()
}

function openSource(row?: any) {
  Object.assign(sourceForm, row || {})
  if (!row) {
    Object.assign(sourceForm, {
      _id: undefined,
      name: '',
      url: '',
      access_type: 'manual_csv',
      trust_level: '中',
      notes: '',
      enabled: true,
    })
  }
  sourceVisible.value = true
}

async function saveSource() {
  if (!sourceForm.name?.trim()) {
    ElMessage.warning('请填写来源名称')
    return
  }
  sourceSaving.value = true
  try {
    const body = {
      name: sourceForm.name,
      url: sourceForm.url || '',
      access_type: sourceForm.access_type || 'manual_csv',
      trust_level: sourceForm.trust_level || '中',
      notes: sourceForm.notes || '',
      enabled: sourceForm.enabled !== false,
    }
    if (sourceForm._id) await put(`/api/market/sources/${sourceForm._id}`, body)
    else await post('/api/market/sources', body)
    ElMessage.success('来源已保存')
    sourceVisible.value = false
    loadSources()
  } catch (e) {
    /* 拦截器已提示 */
  } finally {
    sourceSaving.value = false
  }
}

async function removeSource(row: any) {
  try {
    await del(`/api/market/sources/${row._id}`)
    ElMessage.success('来源已删除')
    loadSources()
  } catch (e) {
    /* 拦截器已提示 */
  }
}

async function doImport() {
  if (!importForm.csv_text.trim()) {
    ElMessage.warning('请粘贴 CSV 内容')
    return
  }
  importing.value = true
  try {
    await post('/api/market/entries/import', { ...importForm })
    ElMessage.success('导入完成')
    importVisible.value = false
    loadEntries()
  } catch (e) {
    /* 拦截器已提示 */
  } finally {
    importing.value = false
  }
}

async function doExport() {
  exporting.value = true
  try {
    exportRes.value = await get('/api/market/entries/export', { genre: genre.value, source: source.value })
    exportVisible.value = true
  } catch (e) {
    /* 拦截器已提示 */
  } finally {
    exporting.value = false
  }
}

async function copyExport() {
  try {
    await navigator.clipboard.writeText(exportRes.value?.csv_text || '')
    ElMessage.success('已复制')
  } catch (e) {
    ElMessage.warning('复制失败，请手动选择文本')
  }
}

function downloadExport() {
  const blob = new Blob([exportRes.value?.csv_text || ''], { type: 'text/csv;charset=utf-8' })
  const a = document.createElement('a')
  a.href = URL.createObjectURL(blob)
  a.download = exportRes.value?.filename || 'market_entries.csv'
  document.body.appendChild(a)
  a.click()
  a.remove()
}

async function doCollect() {
  if (!/^https?:\/\//.test(collectForm.url)) {
    ElMessage.warning('请输入 http/https 地址')
    return
  }
  collecting.value = true
  try {
    const res: any = await post('/api/market/collect', { ...collectForm })
    ElMessage.success(res?.robots ? `采集成功（${res.robots}）` : '公开页面采集成功')
    collectVisible.value = false
    loadEntries()
  } catch (e) {
    /* 拦截器已提示（403 会展示 detail） */
  } finally {
    collecting.value = false
  }
}

async function generateReport() {
  generating.value = true
  try {
    await post('/api/market/reports/generate', { ...reportForm })
    ElMessage.success('市场研究报告已生成')
    generateVisible.value = false
    tab.value = 'reports'
    loadReports()
  } catch (e) {
    /* 拦截器已提示 */
  } finally {
    generating.value = false
  }
}

async function openReport(id: string) {
  try {
    report.value = await get(`/api/market/reports/${id}`)
    reportVisible.value = true
  } catch (e) {
    /* 拦截器已提示 */
  }
}

async function removeReport(row: any) {
  try {
    await del(`/api/market/reports/${row._id}`)
    ElMessage.success('报告已删除')
    loadReports()
  } catch (e) {
    /* 拦截器已提示 */
  }
}

onMounted(loadEntries)
</script>

<style scoped>
code {
  background: #f1f5f9;
  padding: 1px 5px;
  border-radius: 4px;
}
</style>
