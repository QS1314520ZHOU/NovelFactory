<template>
  <div>
    <PageHeader
      title="成本管理"
      description="模型调用成本汇总、按天/模型/项目分布与调用明细（失败调用拿不到真实用量时按提示长度估算并标注「估算」）"
    >
      <template #actions>
        <el-select v-model="projectId" placeholder="项目（空=全部）" clearable filterable style="width: 240px" @change="loadAll">
          <el-option v-for="p in store.projects" :key="p._id" :label="p.name" :value="p._id" />
        </el-select>
        <el-select v-model="days" style="width: 140px" @change="loadAll">
          <el-option v-for="d in [7, 14, 30, 60]" :key="d" :label="`近 ${d} 天`" :value="d" />
        </el-select>
        <el-button :loading="loading" @click="loadAll">刷新</el-button>
      </template>
    </PageHeader>

    <div v-loading="loading">
      <div class="nf-card" v-if="summary">
        <div class="nf-card-title">
          <span>汇总（近 {{ summary.range_days }} 天）</span>
          <span class="text-muted">{{ summary.pricing_note }}</span>
        </div>
        <div class="nf-metrics">
          <div class="nf-metric">
            <div class="nf-metric-label">总成本</div>
            <div class="nf-metric-value">{{ fmtCost(summary.totals?.cost) }}</div>
            <div class="nf-metric-sub">调用 {{ fmtNum(summary.totals?.calls) }} 次</div>
          </div>
          <div class="nf-metric">
            <div class="nf-metric-label">成功 / 失败调用</div>
            <div class="nf-metric-value" style="font-size: 20px">
              {{ fmtNum(summary.totals?.success_calls) }} / {{ fmtNum(summary.totals?.failed_calls) }}
            </div>
            <div class="nf-metric-sub">平均延迟 {{ fmtNum(summary.totals?.avg_latency_ms) }} 毫秒 · 估算 {{ fmtNum(summary.totals?.estimated_calls) }} 次</div>
          </div>
          <div class="nf-metric">
            <div class="nf-metric-label">总词元量</div>
            <div class="nf-metric-value" style="font-size: 20px">{{ fmtNum(summary.totals?.total_tokens) }}</div>
            <div class="nf-metric-sub">输入 {{ fmtNum(summary.totals?.prompt_tokens) }} / 输出 {{ fmtNum(summary.totals?.completion_tokens) }}</div>
          </div>
        </div>
      </div>

      <div class="nf-card" v-if="summary">
        <ModelSummary
          title="按模型汇总"
          subtitle="调用次数 / 词元 / 费用 / 平均耗时 / 失败率"
          :summary="summary.model_summary || summary.by_model"
          show-empty
        />
      </div>

      <div class="nf-grid-3" v-if="summary">
        <div class="nf-card">
          <div class="nf-card-title">每日成本</div>
          <EChart :option="dayOption" height="260px" />
        </div>
        <div class="nf-card">
          <div class="nf-card-title">按模型占比</div>
          <EChart :option="modelOption" height="260px" />
        </div>
        <div class="nf-card">
          <div class="nf-card-title">按项目成本</div>
          <EChart :option="projectOption" height="260px" />
        </div>
      </div>

      <div class="nf-grid-2" v-if="summary">
        <div class="nf-card">
          <div class="nf-card-title">按智能体</div>
          <el-table :data="summary.by_agent || []" size="small">
            <el-table-column label="智能体" min-width="160"><template #default="{ row }">{{ labelOf(AGENT_LABELS, row.agent) }}</template></el-table-column>
            <el-table-column label="调用" width="90" prop="calls" />
            <el-table-column label="词元量" width="120">
              <template #default="{ row }">{{ fmtNum(row.total_tokens) }}</template>
            </el-table-column>
            <el-table-column label="成本" width="120">
              <template #default="{ row }">{{ fmtCost(row.cost) }}</template>
            </el-table-column>
          </el-table>
          <EmptyHint v-if="!(summary.by_agent || []).length" text="暂无数据" />
        </div>
        <div class="nf-card">
          <div class="nf-card-title">按任务类型</div>
          <el-table :data="summary.by_task_type || []" size="small">
            <el-table-column label="任务类型" min-width="160"><template #default="{ row }">{{ labelOf(TASK_TYPE_LABELS, row.task_type) }}</template></el-table-column>
            <el-table-column label="调用" width="90" prop="calls" />
            <el-table-column label="词元量" width="120">
              <template #default="{ row }">{{ fmtNum(row.total_tokens) }}</template>
            </el-table-column>
            <el-table-column label="成本" width="120">
              <template #default="{ row }">{{ fmtCost(row.cost) }}</template>
            </el-table-column>
          </el-table>
          <EmptyHint v-if="!(summary.by_task_type || []).length" text="暂无数据" />
        </div>
      </div>

      <div class="nf-card">
        <div class="nf-card-title">
          <span>调用明细</span>
          <span class="text-muted">点击任务 ID 可跳转任务中心</span>
        </div>
        <div class="toolbar">
          <el-select v-model="usageFilter.task_type" placeholder="任务类型" clearable style="width: 190px" @change="reloadUsage">
            <el-option v-for="t in usageFacets.task_types" :key="t" :label="labelOf(TASK_TYPE_LABELS, t)" :value="t" />
          </el-select>
          <el-select v-model="usageFilter.agent" placeholder="智能体" clearable style="width: 180px" @change="reloadUsage">
            <el-option v-for="a in usageFacets.agents" :key="a" :label="labelOf(AGENT_LABELS, a)" :value="a" />
          </el-select>
          <el-select v-model="usageFilter.success" placeholder="成功与否" clearable style="width: 140px" @change="reloadUsage">
            <el-option label="成功" value="true" />
            <el-option label="失败" value="false" />
          </el-select>
          <el-input v-model="usageFilter.task_id" placeholder="任务 ID" clearable style="width: 240px" @keyup.enter="reloadUsage" />
          <el-button type="primary" @click="reloadUsage">查询</el-button>
        </div>
        <el-table :data="usageItems" size="small">
          <el-table-column label="时间" width="165">
            <template #default="{ row }">{{ fmtTime(row.created_at) }}</template>
          </el-table-column>
          <el-table-column label="任务类型" width="150">
            <template #default="{ row }">{{ labelOf(TASK_TYPE_LABELS, row.task_type) }}</template>
          </el-table-column>
          <el-table-column label="智能体" width="150" show-overflow-tooltip>
            <template #default="{ row }">{{ labelOf(AGENT_LABELS, row.agent) }}</template>
          </el-table-column>
          <el-table-column label="模型" min-width="210">
            <template #default="{ row }"><ModelBadge :source="row" label="" show-missing /></template>
          </el-table-column>
          <el-table-column label="词元量" width="130">
            <template #default="{ row }">
              {{ fmtNum(row.total_tokens) }}
              <el-tag v-if="row.estimated" size="small" type="warning" style="margin-left: 4px">估算</el-tag>
            </template>
          </el-table-column>
          <el-table-column label="成本" width="120">
            <template #default="{ row }">
              {{ fmtCost(row.cost) }}<span v-if="row.estimated" class="text-muted">（估算）</span>
            </template>
          </el-table-column>
          <el-table-column label="耗时" width="90">
            <template #default="{ row }">{{ row.latency_ms ? fmtNum(row.latency_ms) + ' 毫秒' : '—' }}</template>
          </el-table-column>
          <el-table-column label="成功" width="80">
            <template #default="{ row }"><StatusTag :value="row.success" /></template>
          </el-table-column>
          <el-table-column label="回退自" width="150" show-overflow-tooltip>
            <template #default="{ row }">{{ row.fallback_from_name || '—' }}</template>
          </el-table-column>
          <el-table-column label="尝试" width="70">
            <template #default="{ row }">{{ row.attempt ?? '—' }}</template>
          </el-table-column>
          <el-table-column label="错误" min-width="200" show-overflow-tooltip>
            <template #default="{ row }">{{ row.error || '—' }}</template>
          </el-table-column>
          <el-table-column label="任务" width="140" fixed="right">
            <template #default="{ row }">
              <el-link v-if="row.task_id" type="primary" @click="$router.push({ path: '/tasks', query: { task_id: row.task_id } })">
                查看任务
              </el-link>
              <span v-else class="text-muted">—</span>
            </template>
          </el-table-column>
        </el-table>
        <EmptyHint v-if="!loading && !usageItems.length" text="暂无调用明细" />
        <Pager v-model:page="usagePage" v-model:page-size="usagePageSize" :total="usageTotal" @change="loadUsage" />
      </div>
    </div>
  </div>
</template>

<script setup lang="ts">
import { computed, onMounted, reactive, ref } from 'vue'
import { get } from '../api'
import { fmtCost, fmtNum, fmtTime, itemsOf } from '../format'
import { labelOf, AGENT_LABELS, TASK_TYPE_LABELS } from '../labels'
import store from '../store'
import PageHeader from '../components/PageHeader.vue'
import Pager from '../components/Pager.vue'
import StatusTag from '../components/StatusTag.vue'
import EmptyHint from '../components/EmptyHint.vue'
import EChart from '../components/EChart.vue'
import ModelBadge from '../components/ModelBadge.vue'
import ModelSummary from '../components/ModelSummary.vue'

const loading = ref(false)
const projectId = ref('')
const days = ref(30)
const summary = ref<any>(null)

const usageItems = ref<any[]>([])
const usagePage = ref(1)
const usagePageSize = ref(20)
const usageTotal = ref(0)
const usageFacets = ref<{ task_types: string[]; agents: string[] }>({ task_types: [], agents: [] })
const usageFilter = reactive({ task_type: '', agent: '', success: '', task_id: '' })

const dayOption = computed(() => {
  const byDay = summary.value?.by_day || []
  return {
    tooltip: { trigger: 'axis' },
    grid: { left: 60, right: 16, top: 30, bottom: 40 },
    xAxis: { type: 'category', data: byDay.map((d: any) => d.date) },
    yAxis: { type: 'value', name: '元' },
    series: [
      { name: '成本', type: 'line', smooth: true, areaStyle: { opacity: 0.25 }, color: ['#409eff'], data: byDay.map((d: any) => d.cost) },
      { name: '调用次数', type: 'bar', color: ['#a0cfff'], data: byDay.map((d: any) => d.calls), barWidth: 14 },
    ],
  }
})

const modelOption = computed(() => {
  const byModel = summary.value?.by_model || []
  return {
    tooltip: { trigger: 'item', formatter: '{b}: {c} 元 ({d}%)' },
    legend: { bottom: 0, type: 'scroll', textStyle: { fontSize: 11 } },
    series: [
      {
        type: 'pie',
        radius: ['40%', '65%'],
        center: ['50%', '44%'],
        data: byModel.map((m: any) => ({ name: m.name || m.model_name || '未知模型', value: m.cost })),
        label: { formatter: '{b}\n{c} 元' },
      },
    ],
  }
})

const projectOption = computed(() => {
  const byProject = summary.value?.by_project || []
  return {
    tooltip: { trigger: 'axis', axisPointer: { type: 'shadow' } },
    grid: { left: 60, right: 16, top: 30, bottom: 60 },
    xAxis: { type: 'category', data: byProject.map((p: any) => p.project_name || p.project_id || '未关联项目'), axisLabel: { rotate: 25 } },
    yAxis: { type: 'value', name: '元' },
    series: [{ type: 'bar', data: byProject.map((p: any) => p.cost), color: ['#67c23a'], barWidth: 26 }],
  }
})

function reloadUsage() {
  usagePage.value = 1
  loadUsage()
}

async function loadSummary() {
  loading.value = true
  try {
    summary.value = await get('/api/costs/summary', { project_id: projectId.value, days: days.value })
  } catch (e) {
    /* 拦截器已提示 */
  } finally {
    loading.value = false
  }
}

async function loadUsage() {
  loading.value = true
  try {
    const data: any = await get('/api/costs/usage', {
      page: usagePage.value,
      page_size: usagePageSize.value,
      project_id: projectId.value,
      task_type: usageFilter.task_type,
      agent: usageFilter.agent,
      success: usageFilter.success,
      task_id: usageFilter.task_id,
    })
    usageItems.value = itemsOf(data)
    usageTotal.value = data?.total ?? usageItems.value.length
    if (data?.facets) usageFacets.value = data.facets
  } catch (e) {
    /* 拦截器已提示 */
  } finally {
    loading.value = false
  }
}

function loadAll() {
  loadSummary()
  loadUsage()
}

onMounted(() => {
  store.loadProjects()
  projectId.value = store.currentProjectId
  loadAll()
})
</script>
