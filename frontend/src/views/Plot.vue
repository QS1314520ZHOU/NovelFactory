<template>
  <div>
    <PageHeader
      title="剧情"
      description="剧情主线/支线、章节计划、伏笔、剧情事件与长期记忆（需要先选择当前项目）"
    >
      <template #actions>
        <el-select v-model="pid" filterable placeholder="选择项目" style="width: 260px" @change="loadAll">
          <el-option v-for="p in store.projects" :key="p._id" :label="p.name" :value="p._id" />
        </el-select>
        <el-button :loading="loading" :disabled="!pid" @click="loadAll">刷新</el-button>
      </template>
    </PageHeader>

    <el-empty v-if="!pid" description="请先在右上角选择一个项目" />

    <template v-else>
      <el-tabs v-model="tab" @tab-change="onTab">
        <!-- 剧情弧 -->
        <el-tab-pane label="剧情弧" name="arcs">
          <div class="nf-card">
            <div class="nf-card-title">
              <span>主线 / 支线</span>
              <el-button size="small" type="primary" @click="openArc()">新增剧情线</el-button>
            </div>
            <el-table :data="arcs" v-loading="loading" empty-text="暂无剧情线" max-height="420">
              <el-table-column label="类型" width="90">
                <template #default="{ row }">
                  <el-tag size="small" :type="row.arc_type === 'main' ? 'danger' : 'info'">{{ labelOf(ARC_TYPE_LABELS, row.arc_type) }}</el-tag>
                </template>
              </el-table-column>
              <el-table-column label="标题" min-width="170" show-overflow-tooltip>
                <template #default="{ row }"><b>{{ row.title }}</b></template>
              </el-table-column>
              <el-table-column label="描述" min-width="220" show-overflow-tooltip>
                <template #default="{ row }">{{ row.description || '—' }}</template>
              </el-table-column>
              <el-table-column label="状态" width="120">
                <template #default="{ row }"><StatusTag :value="row.status" /></template>
              </el-table-column>
              <el-table-column label="进度" width="120">
                <template #default="{ row }">
                  <el-progress :percentage="Math.min(100, Number(row.progress) || 0)" :stroke-width="10" />
                </template>
              </el-table-column>
              <el-table-column label="优先级" width="80">
                <template #default="{ row }">{{ row.priority ?? '—' }}</template>
              </el-table-column>
              <el-table-column label="章节范围" width="140" show-overflow-tooltip>
                <template #default="{ row }">
                  {{ row.start_chapter ?? '—' }} ~ {{ row.planned_end_chapter ?? '—' }}
                </template>
              </el-table-column>
              <el-table-column label="生成模型" min-width="200">
                <template #default="{ row }"><ModelBadge :source="row" /></template>
              </el-table-column>
              <el-table-column label="操作" width="140" fixed="right">
                <template #default="{ row }">
                  <el-button size="small" type="primary" text @click="openArc(row)">编辑</el-button>
                  <el-popconfirm title="确定删除该剧情线？" @confirm="removeArc(row)">
                    <template #reference><el-button size="small" type="danger" text>删除</el-button></template>
                  </el-popconfirm>
                </template>
              </el-table-column>
            </el-table>
          </div>
        </el-tab-pane>

        <!-- 章节计划 -->
        <el-tab-pane label="章节计划" name="plans">
          <div class="nf-card">
            <div class="nf-card-title">
              <span>章节计划</span>
              <div style="display: flex; gap: 8px; align-items: center">
                <label style="display: inline-flex; align-items: center; gap: 6px; white-space: nowrap">
                  <span>起始章（可空）</span>
                  <el-input-number v-model="genForm.start_chapter" :min="1"
                    aria-label="起始章（可空）" style="width: 140px" />
                </label>
                <label style="display: inline-flex; align-items: center; gap: 6px; white-space: nowrap">
                  <span>生成章数</span>
                  <el-input-number v-model="genForm.count" :min="1" :max="20"
                    aria-label="生成章数" style="width: 120px" />
                </label>
                <el-button size="small" type="success" :loading="generating" @click="generatePlans">生成计划</el-button>
              </div>
            </div>
            <el-table :data="plans" v-loading="loading" empty-text="暂无章节计划，可点右上角生成" max-height="420">
              <el-table-column label="章" width="70" prop="chapter_number" />
              <el-table-column label="标题" min-width="160" show-overflow-tooltip>
                <template #default="{ row }">{{ row.title || '—' }}</template>
              </el-table-column>
              <el-table-column label="目标" min-width="180" show-overflow-tooltip>
                <template #default="{ row }">{{ row.goal || '—' }}</template>
              </el-table-column>
              <el-table-column label="摘要" min-width="220" show-overflow-tooltip>
                <template #default="{ row }">{{ row.summary || '—' }}</template>
              </el-table-column>
              <el-table-column label="结尾钩子" min-width="160" show-overflow-tooltip>
                <template #default="{ row }">{{ row.ending_hook || '—' }}</template>
              </el-table-column>
              <el-table-column label="状态" width="110">
                <template #default="{ row }"><StatusTag :value="row.status" /></template>
              </el-table-column>
              <el-table-column label="生成模型" min-width="200">
                <template #default="{ row }"><ModelBadge :source="row" /></template>
              </el-table-column>
              <el-table-column label="操作" width="90" fixed="right">
                <template #default="{ row }">
                  <el-button size="small" type="primary" text @click="openPlan(row)">编辑</el-button>
                </template>
              </el-table-column>
            </el-table>
            <Pager v-model:page="planPage" v-model:page-size="planPageSize" :total="planTotal" @change="loadPlans" />
          </div>
        </el-tab-pane>

        <!-- 伏笔 -->
        <el-tab-pane label="伏笔" name="foreshadows">
          <div class="nf-card">
            <div class="nf-card-title">
              <span>伏笔管理</span>
              <div style="display: flex; gap: 8px; align-items: center">
                <el-select v-model="fsStatus" placeholder="状态筛选" clearable style="width: 150px" @change="loadForeshadows">
                  <el-option v-for="s in ['open', 'planted', 'resolved']" :key="s" :label="labelOf(STATUS_LABELS, s)" :value="s" />
                </el-select>
                <el-button size="small" type="primary" @click="openFs()">新增伏笔</el-button>
              </div>
            </div>
            <el-table :data="foreshadows" v-loading="loading" empty-text="暂无伏笔" max-height="420">
              <el-table-column label="标题" min-width="180" show-overflow-tooltip>
                <template #default="{ row }"><b>{{ row.title }}</b></template>
              </el-table-column>
              <el-table-column label="描述" min-width="240" show-overflow-tooltip>
                <template #default="{ row }">{{ row.description || '—' }}</template>
              </el-table-column>
              <el-table-column label="埋设章" width="90">
                <template #default="{ row }">{{ row.planted_chapter ?? '—' }}</template>
              </el-table-column>
              <el-table-column label="计划回收章" width="110">
                <template #default="{ row }">{{ row.planned_payoff_chapter ?? '—' }}</template>
              </el-table-column>
              <el-table-column label="回收章" width="90">
                <template #default="{ row }">{{ row.resolved_chapter ?? '—' }}</template>
              </el-table-column>
              <el-table-column label="状态" width="120">
                <template #default="{ row }"><StatusTag :value="row.status" /></template>
              </el-table-column>
              <el-table-column label="生成模型" min-width="200">
                <template #default="{ row }"><ModelBadge :source="row" /></template>
              </el-table-column>
              <el-table-column label="操作" width="140" fixed="right">
                <template #default="{ row }">
                  <el-button size="small" type="primary" text @click="openFs(row)">编辑</el-button>
                  <el-popconfirm title="确定删除该伏笔？" @confirm="removeFs(row)">
                    <template #reference><el-button size="small" type="danger" text>删除</el-button></template>
                  </el-popconfirm>
                </template>
              </el-table-column>
            </el-table>
          </div>
        </el-tab-pane>

        <!-- 剧情事件 -->
        <el-tab-pane label="剧情事件" name="events">
          <div class="nf-card">
            <div class="nf-card-title">剧情事件（按章节排序）</div>
            <el-table :data="events" v-loading="loading" empty-text="暂无剧情事件" max-height="420">
              <el-table-column label="章" width="70" prop="chapter_number" />
              <el-table-column label="事件" min-width="240" show-overflow-tooltip>
                <template #default="{ row }">{{ row.title || row.event || row.summary || JSON.stringify(row) }}</template>
              </el-table-column>
              <el-table-column label="类型" width="130">
                <template #default="{ row }">{{ row.type || row.event_type || '—' }}</template>
              </el-table-column>
              <el-table-column label="详情" min-width="260" show-overflow-tooltip>
                <template #default="{ row }">{{ row.description || row.detail || '—' }}</template>
              </el-table-column>
              <el-table-column label="生成模型" min-width="200">
                <template #default="{ row }"><ModelBadge :source="row" /></template>
              </el-table-column>
            </el-table>
            <Pager v-model:page="eventPage" v-model:page-size="eventPageSize" :total="eventTotal" @change="loadEvents" />
          </div>
        </el-tab-pane>

        <!-- 记忆 -->
        <el-tab-pane label="记忆" name="memories">
          <div class="nf-card">
            <div class="nf-card-title">长期记忆</div>
            <el-table :data="memories" v-loading="loading" empty-text="暂无记忆记录" max-height="420">
              <el-table-column label="章" width="70" prop="chapter_number" />
              <el-table-column label="版本" width="70">
                <template #default="{ row }">v{{ row.version ?? 1 }}</template>
              </el-table-column>
              <el-table-column label="摘要" min-width="260" show-overflow-tooltip>
                <template #default="{ row }">{{ row.summary || '暂无数据' }}</template>
              </el-table-column>
              <el-table-column label="事实" width="120">
                <template #default="{ row }">
                  <el-tag size="small">{{ (row.facts || []).length }} 条</el-tag>
                </template>
              </el-table-column>
              <el-table-column label="人物变更" width="110">
                <template #default="{ row }">
                  <el-tag size="small" type="warning">{{ (row.character_changes || []).length }} 条</el-tag>
                </template>
              </el-table-column>
              <el-table-column label="时间线" width="100">
                <template #default="{ row }">
                  <el-tag size="small" type="info">{{ (row.timeline || []).length }} 条</el-tag>
                </template>
              </el-table-column>
              <el-table-column label="伏笔变更" width="110">
                <template #default="{ row }">
                  <el-tag size="small" type="success">{{ (row.foreshadow_changes || []).length }} 条</el-tag>
                </template>
              </el-table-column>
              <el-table-column label="生成模型" min-width="200">
                <template #default="{ row }"><ModelBadge :source="row" /></template>
              </el-table-column>
              <el-table-column label="查看" width="90">
                <template #default="{ row }">
                  <el-button size="small" type="primary" text @click="openMemory(row)">详情</el-button>
                </template>
              </el-table-column>
            </el-table>
            <Pager v-model:page="memPage" v-model:page-size="memPageSize" :total="memTotal" @change="loadMemories" />
          </div>
        </el-tab-pane>
      </el-tabs>
    </template>

    <!-- 剧情线编辑 -->
    <el-dialog v-model="arcVisible" :title="arcForm._id ? '编辑剧情线' : '新增剧情线'" width="min(640px, 94vw)">
      <el-form label-width="110px">
        <el-form-item label="类型">
          <el-radio-group v-model="arcForm.arc_type">
            <el-radio value="main">主线</el-radio>
            <el-radio value="sub">支线</el-radio>
          </el-radio-group>
        </el-form-item>
        <el-form-item label="标题" required><el-input v-model="arcForm.title" /></el-form-item>
        <el-form-item label="描述"><el-input v-model="arcForm.description" type="textarea" :rows="3" /></el-form-item>
        <el-form-item label="状态">
          <el-select v-model="arcForm.status">
            <el-option v-for="s in ['active', 'paused', 'completed']" :key="s" :label="labelOf(STATUS_LABELS, s)" :value="s" />
          </el-select>
        </el-form-item>
        <el-form-item label="优先级"><el-input-number v-model="arcForm.priority" :min="1" :max="10" /></el-form-item>
        <el-form-item label="计划结束章"><el-input-number v-model="arcForm.planned_end_chapter" :min="1" /></el-form-item>
        <el-form-item label="章节范围">
          <el-input v-model="arcForm.chapters" placeholder="如：1-50, 88-120" />
        </el-form-item>
      </el-form>
      <template #footer>
        <el-button @click="arcVisible = false">取消</el-button>
        <el-button type="primary" :loading="arcSaving" @click="saveArc">保存</el-button>
      </template>
    </el-dialog>

    <!-- 章节计划编辑 -->
    <el-dialog v-model="planVisible" title="编辑章节计划" width="min(720px, 94vw)">
      <el-form label-width="100px">
        <el-form-item label="标题"><el-input v-model="planForm.title" /></el-form-item>
        <el-form-item label="目标"><el-input v-model="planForm.goal" type="textarea" :rows="2" /></el-form-item>
        <el-form-item label="摘要"><el-input v-model="planForm.summary" type="textarea" :rows="3" /></el-form-item>
        <el-form-item label="结尾钩子"><el-input v-model="planForm.ending_hook" /></el-form-item>
        <el-form-item label="状态">
          <el-select v-model="planForm.status">
            <el-option v-for="s in ['planned', 'written', 'revised']" :key="s" :label="labelOf(STATUS_LABELS, s)" :value="s" />
          </el-select>
        </el-form-item>
        <el-form-item label="场景">
          <el-input v-model="planForm.scenes_text" type="textarea" :rows="3" placeholder="每行一个场景" />
        </el-form-item>
        <el-form-item label="关键事件">
          <el-input v-model="planForm.key_events_text" type="textarea" :rows="3" placeholder="每行一个事件" />
        </el-form-item>
        <el-form-item label="人物聚焦">
          <el-input v-model="planForm.character_focus_text" type="textarea" :rows="2" placeholder="每行一个人物名" />
        </el-form-item>
      </el-form>
      <template #footer>
        <el-button @click="planVisible = false">取消</el-button>
        <el-button type="primary" :loading="planSaving" @click="savePlan">保存</el-button>
      </template>
    </el-dialog>

    <!-- 伏笔编辑 -->
    <el-dialog v-model="fsVisible" :title="fsForm._id ? '编辑伏笔' : '新增伏笔'" width="min(560px, 94vw)">
      <el-form label-width="120px">
        <el-form-item label="标题" required><el-input v-model="fsForm.title" /></el-form-item>
        <el-form-item label="描述"><el-input v-model="fsForm.description" type="textarea" :rows="3" /></el-form-item>
        <el-form-item v-if="!fsForm._id" label="埋设章节"><el-input-number v-model="fsForm.planted_chapter" :min="1" /></el-form-item>
        <el-form-item label="计划回收章"><el-input-number v-model="fsForm.planned_payoff_chapter" :min="1" /></el-form-item>
        <el-form-item v-if="fsForm._id" label="状态">
          <el-select v-model="fsForm.status">
            <el-option v-for="s in ['open', 'planted', 'resolved']" :key="s" :label="labelOf(STATUS_LABELS, s)" :value="s" />
          </el-select>
        </el-form-item>
        <el-form-item v-if="fsForm._id" label="回收章节"><el-input-number v-model="fsForm.resolved_chapter" :min="1" /></el-form-item>
      </el-form>
      <template #footer>
        <el-button @click="fsVisible = false">取消</el-button>
        <el-button type="primary" :loading="fsSaving" @click="saveFs">保存</el-button>
      </template>
    </el-dialog>

    <!-- 记忆详情 -->
    <el-dialog v-model="memVisible" title="记忆详情" width="min(820px, 94vw)">
      <template v-if="memCurrent">
        <div class="nf-card-title">
          <span>摘要</span>
          <ModelBadge :source="memCurrent" />
        </div>
        <div class="nf-prose" style="max-height: 160px">{{ memCurrent.summary || '暂无数据' }}</div>
        <div class="nf-card-title mt-12">事实（{{ (memCurrent.facts || []).length }}）</div>
        <JsonBlock :value="memCurrent.facts || []" />
        <div class="nf-card-title mt-12">人物变更</div>
        <JsonBlock :value="memCurrent.character_changes || []" />
        <div class="nf-card-title mt-12">时间线</div>
        <JsonBlock :value="memCurrent.timeline || []" />
        <div class="nf-card-title mt-12">伏笔变更</div>
        <JsonBlock :value="memCurrent.foreshadow_changes || []" />
      </template>
    </el-dialog>
  </div>
</template>

<script setup lang="ts">
import { onMounted, reactive, ref, watch } from 'vue'
import { ElMessage } from 'element-plus'
import { del, get, post, put } from '../api'
import { itemsOf } from '../format'
import { labelOf, ARC_TYPE_LABELS, STATUS_LABELS } from '../labels'
import store from '../store'
import PageHeader from '../components/PageHeader.vue'
import Pager from '../components/Pager.vue'
import StatusTag from '../components/StatusTag.vue'
import JsonBlock from '../components/JsonBlock.vue'
import ModelBadge from '../components/ModelBadge.vue'

const loading = ref(false)
const pid = ref('')
const tab = ref('arcs')

const arcs = ref<any[]>([])
const arcVisible = ref(false)
const arcSaving = ref(false)
const arcForm = reactive<any>({})

const plans = ref<any[]>([])
const planPage = ref(1)
const planPageSize = ref(20)
const planTotal = ref(0)
const genForm = reactive({ start_chapter: 1, count: 5 })
const generating = ref(false)
const planVisible = ref(false)
const planSaving = ref(false)
const planForm = reactive<any>({})

const foreshadows = ref<any[]>([])
const fsStatus = ref('')
const fsVisible = ref(false)
const fsSaving = ref(false)
const fsForm = reactive<any>({})

const events = ref<any[]>([])
const eventPage = ref(1)
const eventPageSize = ref(20)
const eventTotal = ref(0)

const memories = ref<any[]>([])
const memPage = ref(1)
const memPageSize = ref(20)
const memTotal = ref(0)
const memVisible = ref(false)
const memCurrent = ref<any>(null)

function onTab() {
  if (tab.value === 'arcs') loadArcs()
  else if (tab.value === 'plans') loadPlans()
  else if (tab.value === 'foreshadows') loadForeshadows()
  else if (tab.value === 'events') loadEvents()
  else if (tab.value === 'memories') loadMemories()
}

function loadAll() {
  if (!pid.value) return
  onTab()
}

async function loadArcs() {
  loading.value = true
  try {
    const data: any = await get(`/api/projects/${pid.value}/arcs`)
    arcs.value = data?.items || []
  } catch (e) {
    /* 拦截器已提示 */
  } finally {
    loading.value = false
  }
}

function openArc(row?: any) {
  Object.assign(
    arcForm,
    row
      ? {
          _id: row._id,
          arc_type: row.arc_type || 'sub',
          title: row.title || '',
          description: row.description || '',
          status: row.status || 'active',
          priority: row.priority ?? 5,
          chapters: row.chapters || '',
          planned_end_chapter: row.planned_end_chapter ?? null,
        }
      : { _id: undefined, arc_type: 'sub', title: '', description: '', status: 'active', priority: 5, chapters: '', planned_end_chapter: null },
  )
  arcVisible.value = true
}

async function saveArc() {
  if (!arcForm.title?.trim()) {
    ElMessage.warning('请填写标题')
    return
  }
  arcSaving.value = true
  try {
    const body = {
      arc_type: arcForm.arc_type,
      title: arcForm.title,
      description: arcForm.description || '',
      status: arcForm.status,
      priority: arcForm.priority ?? 5,
      chapters: arcForm.chapters || '',
      planned_end_chapter: arcForm.planned_end_chapter ?? null,
    }
    if (arcForm._id) await put(`/api/arcs/${arcForm._id}`, body)
    else await post(`/api/projects/${pid.value}/arcs`, body)
    ElMessage.success('剧情线已保存')
    arcVisible.value = false
    loadArcs()
  } catch (e) {
    /* 拦截器已提示 */
  } finally {
    arcSaving.value = false
  }
}

async function removeArc(row: any) {
  try {
    await del(`/api/arcs/${row._id}`)
    ElMessage.success('剧情线已删除')
    loadArcs()
  } catch (e) {
    /* 拦截器已提示 */
  }
}

async function loadPlans() {
  loading.value = true
  try {
    const data: any = await get(`/api/projects/${pid.value}/chapter-plans`, {
      page: planPage.value,
      page_size: planPageSize.value,
    })
    plans.value = itemsOf(data)
    planTotal.value = data?.total ?? plans.value.length
  } catch (e) {
    /* 拦截器已提示 */
  } finally {
    loading.value = false
  }
}

async function generatePlans() {
  generating.value = true
  try {
    const body: any = { count: genForm.count }
    if (genForm.start_chapter) body.start_chapter = genForm.start_chapter
    await post(`/api/projects/${pid.value}/chapter-plans/generate`, body)
    ElMessage.success('章节计划已生成')
    loadPlans()
  } catch (e) {
    /* 拦截器已提示 */
  } finally {
    generating.value = false
  }
}

function lines(v: any): string {
  return Array.isArray(v) ? v.map((x) => (typeof x === 'string' ? x : JSON.stringify(x))).join('\n') : ''
}

function toList(s: string): string[] {
  return (s || '')
    .split('\n')
    .map((x) => x.trim())
    .filter(Boolean)
}

function openPlan(row: any) {
  Object.assign(planForm, {
    _id: row._id,
    title: row.title || '',
    goal: row.goal || '',
    summary: row.summary || '',
    ending_hook: row.ending_hook || '',
    status: row.status || 'planned',
    scenes_text: lines(row.scenes),
    key_events_text: lines(row.key_events),
    character_focus_text: lines(row.character_focus),
  })
  planVisible.value = true
}

async function savePlan() {
  planSaving.value = true
  try {
    await put(`/api/chapter-plans/${planForm._id}`, {
      title: planForm.title,
      goal: planForm.goal,
      summary: planForm.summary,
      ending_hook: planForm.ending_hook,
      status: planForm.status,
      scenes: toList(planForm.scenes_text),
      key_events: toList(planForm.key_events_text),
      character_focus: toList(planForm.character_focus_text),
    })
    ElMessage.success('章节计划已更新')
    planVisible.value = false
    loadPlans()
  } catch (e) {
    /* 拦截器已提示 */
  } finally {
    planSaving.value = false
  }
}

async function loadForeshadows() {
  loading.value = true
  try {
    const data: any = await get(`/api/projects/${pid.value}/foreshadows`, { status: fsStatus.value })
    foreshadows.value = data?.items || []
  } catch (e) {
    /* 拦截器已提示 */
  } finally {
    loading.value = false
  }
}

function openFs(row?: any) {
  Object.assign(
    fsForm,
    row
      ? {
          _id: row._id,
          title: row.title || '',
          description: row.description || '',
          planted_chapter: row.planted_chapter ?? 1,
          planned_payoff_chapter: row.planned_payoff_chapter ?? null,
          status: row.status || 'open',
          resolved_chapter: row.resolved_chapter ?? null,
        }
      : { _id: undefined, title: '', description: '', planted_chapter: 1, planned_payoff_chapter: null, status: 'open', resolved_chapter: null },
  )
  fsVisible.value = true
}

async function saveFs() {
  if (!fsForm.title?.trim()) {
    ElMessage.warning('请填写伏笔标题')
    return
  }
  fsSaving.value = true
  try {
    if (fsForm._id) {
      await put(`/api/foreshadows/${fsForm._id}`, {
        title: fsForm.title,
        description: fsForm.description || '',
        planned_payoff_chapter: fsForm.planned_payoff_chapter ?? null,
        status: fsForm.status,
        resolved_chapter: fsForm.resolved_chapter ?? null,
      })
    } else {
      await post(`/api/projects/${pid.value}/foreshadows`, {
        title: fsForm.title,
        description: fsForm.description || '',
        planted_chapter: fsForm.planted_chapter ?? 1,
        planned_payoff_chapter: fsForm.planned_payoff_chapter ?? null,
        status: 'open',
      })
    }
    ElMessage.success('伏笔已保存')
    fsVisible.value = false
    loadForeshadows()
  } catch (e) {
    /* 拦截器已提示 */
  } finally {
    fsSaving.value = false
  }
}

async function removeFs(row: any) {
  try {
    await del(`/api/foreshadows/${row._id}`)
    ElMessage.success('伏笔已删除')
    loadForeshadows()
  } catch (e) {
    /* 拦截器已提示 */
  }
}

async function loadEvents() {
  loading.value = true
  try {
    const data: any = await get(`/api/projects/${pid.value}/events`, {
      page: eventPage.value,
      page_size: eventPageSize.value,
    })
    events.value = itemsOf(data)
    eventTotal.value = data?.total ?? events.value.length
  } catch (e) {
    /* 拦截器已提示 */
  } finally {
    loading.value = false
  }
}

async function loadMemories() {
  loading.value = true
  try {
    const data: any = await get(`/api/projects/${pid.value}/memories`, {
      page: memPage.value,
      page_size: memPageSize.value,
    })
    memories.value = itemsOf(data)
    memTotal.value = data?.total ?? memories.value.length
  } catch (e) {
    /* 拦截器已提示 */
  } finally {
    loading.value = false
  }
}

function openMemory(row: any) {
  memCurrent.value = row
  memVisible.value = true
}

watch(
  () => store.currentProjectId,
  (v) => {
    if (!pid.value && v) {
      pid.value = v
      loadAll()
    }
  },
  { immediate: true },
)

onMounted(() => {
  store.loadProjects()
  if (store.currentProjectId && !pid.value) pid.value = store.currentProjectId
  if (pid.value) loadAll()
})
</script>
