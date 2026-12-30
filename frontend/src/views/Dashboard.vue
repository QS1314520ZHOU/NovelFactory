<template>
  <div>
    <PageHeader
      title="系统总览"
      description="全局指标、成本趋势、章节与任务状态、最近动态（数据全部来自后端真实统计）"
    >
      <template #actions>
        <el-button :loading="loading" @click="load">刷新</el-button>
      </template>
    </PageHeader>

    <div v-loading="loading">
      <div class="nf-card">
        <div class="nf-card-title">
          <span>系统健康</span>
          <el-button size="small" @click="loadHealth">重新检查</el-button>
        </div>
        <div class="nf-metrics">
          <div class="nf-metric">
            <div class="nf-metric-label">后端状态</div>
            <div class="nf-metric-value" style="font-size: 18px">
              {{ health?.status === 'ok' ? '正常' : health?.status === 'degraded' ? '降级' : '未知' }}
            </div>
            <div class="nf-metric-sub">版本 {{ health?.version || '未知' }}</div>
          </div>
          <div class="nf-metric">
            <div class="nf-metric-label">数据库</div>
            <div class="nf-metric-value" style="font-size: 18px">{{ health?.db?.ok ? '连接正常' : '异常/未知' }}</div>
            <div class="nf-metric-sub">{{ health?.db?.name || '未知' }}</div>
          </div>
          <div class="nf-metric">
            <div class="nf-metric-label">后台任务</div>
            <div class="nf-metric-value" style="font-size: 18px">
              {{ health?.worker?.running ? '运行中' : '未运行' }}
            </div>
            <div class="nf-metric-sub">最近心跳 {{ fmtTime(health?.worker?.last_tick_at) }}</div>
          </div>
          <div class="nf-metric">
            <div class="nf-metric-label">自动发布</div>
            <div class="nf-metric-value" style="font-size: 18px">
              {{ health?.auto_publish_available ? '可用' : '不可用' }}
            </div>
            <div class="nf-metric-sub">模式 {{ labelOf(PUBLISH_MODE_LABELS, health?.publish_mode, '未知') }}</div>
          </div>
        </div>
      </div>

      <div class="nf-card" v-if="data">
        <div class="nf-card-title">核心指标</div>
        <div class="nf-metrics">
          <div v-for="m in countCards" :key="m.label" class="nf-metric">
            <div class="nf-metric-label">{{ m.label }}</div>
            <div class="nf-metric-value">{{ m.value }}</div>
            <div class="nf-metric-sub">{{ m.sub }}</div>
          </div>
        </div>
      </div>

      <div class="nf-card" v-if="data">
        <div class="nf-card-title">成本</div>
        <div class="nf-metrics">
          <div class="nf-metric">
            <div class="nf-metric-label">累计成本</div>
            <div class="nf-metric-value">{{ fmtCost(data.cost?.total) }}</div>
            <div class="nf-metric-sub">成功调用 {{ fmtNum(data.cost?.calls) }} 次</div>
          </div>
          <div class="nf-metric">
            <div class="nf-metric-label">今日成本</div>
            <div class="nf-metric-value">{{ fmtCost(data.cost?.today_cost) }}</div>
            <div class="nf-metric-sub">今日调用 {{ fmtNum(data.cost?.today_calls) }} 次</div>
          </div>
          <div class="nf-metric">
            <div class="nf-metric-label">累计词元量</div>
            <div class="nf-metric-value">{{ fmtNum(data.cost?.tokens) }}</div>
            <div class="nf-metric-sub">今日 {{ fmtNum(data.cost?.today_tokens) }}</div>
          </div>
          <div class="nf-metric">
            <div class="nf-metric-label">失败调用</div>
            <div class="nf-metric-value">{{ fmtNum(data.cost?.failed_calls) }}</div>
            <div class="nf-metric-sub">来自模型调用日志</div>
          </div>
        </div>
      </div>

      <div class="nf-grid-3" v-if="data">
        <div class="nf-card">
          <div class="nf-card-title">近 14 天成本趋势</div>
          <EChart :option="costOption" height="260px" />
        </div>
        <div class="nf-card">
          <div class="nf-card-title">章节状态分布</div>
          <EChart :option="chapterOption" height="260px" />
        </div>
        <div class="nf-card">
          <div class="nf-card-title">任务状态分布</div>
          <EChart :option="taskOption" height="260px" />
        </div>
      </div>

      <div class="nf-card" v-if="data">
        <div class="nf-card-title">
          <span>项目卡片（最近更新 8 个）</span>
          <el-button size="small" type="primary" text @click="$router.push('/projects')">全部项目 →</el-button>
        </div>
        <el-table :data="data.projects || []" size="small" @row-click="(r: any) => $router.push(`/projects/${r.id}`)" style="cursor: pointer">
          <el-table-column label="项目" prop="name" min-width="180" show-overflow-tooltip />
          <el-table-column label="题材" prop="genre" width="110" show-overflow-tooltip>
            <template #default="{ row }">{{ row.genre || '—' }}</template>
          </el-table-column>
          <el-table-column label="状态" width="100">
            <template #default="{ row }"><StatusTag :value="row.status" /></template>
          </el-table-column>
          <el-table-column label="章节数" width="90" prop="chapters" />
          <el-table-column label="字数" width="110">
            <template #default="{ row }">{{ fmtNum(row.words) }}</template>
          </el-table-column>
          <el-table-column label="成本" width="120">
            <template #default="{ row }">{{ fmtCost(row.cost) }}</template>
          </el-table-column>
          <el-table-column label="更新时间" width="165">
            <template #default="{ row }">{{ fmtTime(row.updated_at) }}</template>
          </el-table-column>
        </el-table>
        <EmptyHint v-if="!(data.projects || []).length" text="暂无项目" />
      </div>

      <div class="nf-grid-3" v-if="data">
        <div class="nf-card">
          <div class="nf-card-title">模型状态</div>
          <el-table :data="data.models || []" size="small" max-height="260">
            <el-table-column label="名称" prop="name" min-width="110" show-overflow-tooltip />
            <el-table-column label="模型" prop="model_name" min-width="130" show-overflow-tooltip />
            <el-table-column label="启用" width="70">
              <template #default="{ row }">
                <el-tag :type="row.enabled ? 'success' : 'info'" size="small">{{ row.enabled ? '启用' : '停用' }}</el-tag>
              </template>
            </el-table-column>
            <el-table-column label="默认" width="70">
              <template #default="{ row }">{{ row.is_default ? '是' : '否' }}</template>
            </el-table-column>
            <el-table-column label="健康" width="90">
              <template #default="{ row }"><StatusTag :value="row.health_status" /></template>
            </el-table-column>
          </el-table>
          <EmptyHint v-if="!(data.models || []).length" text="暂无模型配置" />
        </div>

        <div class="nf-card">
          <div class="nf-card-title">最近任务</div>
          <el-table :data="data.recent_tasks || []" size="small" max-height="260">
            <el-table-column label="任务" min-width="130" show-overflow-tooltip>
              <template #default="{ row }">{{ labelOf(TASK_TYPE_LABELS, row.task_type) }}<br /><span class="text-muted">{{ row.project_name || row.project_id || '未关联项目' }}</span></template>
            </el-table-column>
            <el-table-column label="状态" width="130">
              <template #default="{ row }"><StatusTag :value="row.status" /></template>
            </el-table-column>
            <el-table-column label="创建时间" width="150">
              <template #default="{ row }">{{ fmtTime(row.created_at) }}</template>
            </el-table-column>
          </el-table>
          <EmptyHint v-if="!(data.recent_tasks || []).length" text="暂无任务" />
        </div>

        <div class="nf-card">
          <div class="nf-card-title">最近章节</div>
          <el-table :data="data.recent_chapters || []" size="small" max-height="260">
            <el-table-column label="章节" min-width="150" show-overflow-tooltip>
              <template #default="{ row }">{{ row.title || `第${row.chapter_number}章` }}<br /><span class="text-muted">{{ row.project_name }}</span></template>
            </el-table-column>
            <el-table-column label="状态" width="130">
              <template #default="{ row }"><StatusTag :value="row.status" /></template>
            </el-table-column>
            <el-table-column label="更新时间" width="150">
              <template #default="{ row }">{{ fmtTime(row.updated_at) }}</template>
            </el-table-column>
          </el-table>
          <EmptyHint v-if="!(data.recent_chapters || []).length" text="暂无章节" />
        </div>
      </div>

      <div class="nf-grid-2" v-if="data">
        <div class="nf-card">
          <div class="nf-card-title">
            <span>最近日志</span>
            <el-button size="small" type="primary" text @click="$router.push('/logs')">日志中心 →</el-button>
          </div>
          <el-table :data="data.recent_logs || []" size="small" max-height="300">
            <el-table-column label="级别" width="90">
              <template #default="{ row }"><StatusTag :value="row.level" /></template>
            </el-table-column>
            <el-table-column label="分类" width="110"><template #default="{ row }">{{ labelOf(LOG_CATEGORY_LABELS, row.category) }}</template></el-table-column>
            <el-table-column label="消息" prop="message" min-width="240" show-overflow-tooltip />
            <el-table-column label="时间" width="150">
              <template #default="{ row }">{{ fmtTime(row.created_at) }}</template>
            </el-table-column>
          </el-table>
          <EmptyHint v-if="!(data.recent_logs || []).length" text="暂无日志" />
        </div>

        <div class="nf-card">
          <div class="nf-card-title">快捷跳转</div>
          <div style="display: flex; flex-wrap: wrap; gap: 10px">
            <el-button v-for="q in quickLinks" :key="q.path" @click="$router.push(q.path)">
              {{ q.label }}
            </el-button>
          </div>
        </div>
      </div>
    </div>
  </div>
</template>

<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'
import { get } from '../api'
import { fmtCost, fmtNum, fmtTime } from '../format'
import { labelOf, LOG_CATEGORY_LABELS, PUBLISH_MODE_LABELS, STATUS_LABELS, TASK_TYPE_LABELS } from '../labels'
import PageHeader from '../components/PageHeader.vue'
import EChart from '../components/EChart.vue'
import StatusTag from '../components/StatusTag.vue'
import EmptyHint from '../components/EmptyHint.vue'

const loading = ref(false)
const data = ref<any>(null)
const health = ref<any>(null)

const quickLinks = [
  { label: '项目列表', path: '/projects' },
  { label: '题材选题', path: '/topics' },
  { label: '任务中心', path: '/tasks' },
  { label: '章节管理', path: '/chapters' },
  { label: '发布管理', path: '/publishing' },
  { label: '成本管理', path: '/costs' },
  { label: '模型管理', path: '/models' },
  { label: '系统配置', path: '/settings' },
]

const countCards = computed(() => {
  const c = data.value?.counts || {}
  return [
    { label: '项目数', value: fmtNum(c.projects), sub: '全部小说项目' },
    { label: '章节数', value: fmtNum(c.chapters), sub: `已归档 ${fmtNum(c.archived_chapters)}` },
    { label: '已发布章节', value: fmtNum(c.published_chapters), sub: `待发布 ${fmtNum(c.pending_publish)}` },
    { label: '总字数', value: fmtNum(c.total_words), sub: '已归档/待发布/已发布章节' },
    { label: '隔离章节', value: fmtNum(c.quarantined), sub: '合规隔离' },
    { label: '失败任务', value: fmtNum(c.failed_tasks), sub: '失败状态' },
    { label: '人物数', value: fmtNum(c.characters), sub: '全部项目合计' },
    { label: '市场数据', value: fmtNum(c.market_entries), sub: `报告 ${fmtNum(c.market_reports)} 份` },
    { label: '选题候选', value: fmtNum(c.topic_candidates), sub: '累计生成' },
  ]
})

const costOption = computed(() => {
  const trend = data.value?.cost_trend || []
  return {
    tooltip: { trigger: 'axis' },
    grid: { left: 55, right: 16, top: 30, bottom: 30 },
    xAxis: { type: 'category', data: trend.map((d: any) => d.date) },
    yAxis: { type: 'value', name: '成本(元)' },
    series: [
      { name: '每日成本', type: 'line', smooth: true, areaStyle: { opacity: 0.25 }, data: trend.map((d: any) => d.cost) },
      { name: '调用次数', type: 'bar', yAxisIndex: 0, data: trend.map((d: any) => d.calls), barWidth: 12 },
    ],
  }
})

const chapterOption = computed(() => {
  const cs = data.value?.chapter_status || {}
  const entries = Object.entries(cs)
  return {
    tooltip: { trigger: 'item' },
    legend: { bottom: 0, type: 'scroll', textStyle: { fontSize: 11 } },
    series: [
      {
        type: 'pie',
        radius: ['38%', '62%'],
        center: ['50%', '44%'],
        data: entries.map(([k, v]) => ({ name: labelOf(STATUS_LABELS, k), value: v })),
        label: { formatter: '{b}: {c}' },
      },
    ],
  }
})

const taskOption = computed(() => {
  const ts = data.value?.task_status || {}
  const entries = Object.entries(ts)
  return {
    tooltip: { trigger: 'axis' },
    grid: { left: 110, right: 20, top: 10, bottom: 24 },
    xAxis: { type: 'value' },
    yAxis: { type: 'category', data: entries.map(([k]) => labelOf(STATUS_LABELS, k)).reverse() },
    series: [{ type: 'bar', data: entries.map(([, v]) => v).reverse(), barWidth: 16, itemStyle: { color: '#409eff' } }],
  }
})

async function load() {
  loading.value = true
  try {
    data.value = await get('/api/dashboard/overview')
  } catch (e) {
    /* 拦截器已提示 */
  } finally {
    loading.value = false
  }
}

async function loadHealth() {
  try {
    health.value = await get('/api/health')
  } catch (e) {
    health.value = null
  }
}

onMounted(() => {
  load()
  loadHealth()
})
</script>
