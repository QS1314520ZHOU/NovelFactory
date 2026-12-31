<template>
  <div>
    <PageHeader
      title="故事圣经"
      description="世界背景、力量体系、规则/地点/组织/历史、总编策划与未决冲突（需要先选择当前项目）"
    >
      <template #actions>
        <el-select
          v-model="pid"
          filterable
          placeholder="选择项目"
          style="width: 260px"
          @change="load"
        >
          <el-option v-for="p in store.projects" :key="p._id" :label="p.name" :value="p._id" />
        </el-select>
        <el-button :loading="loading" :disabled="!pid" @click="load">刷新</el-button>
        <el-button type="primary" :disabled="!pid" @click="save" :loading="saving">保存修改</el-button>
        <el-button type="success" :disabled="!pid" :loading="generating" @click="generate">智能生成圣经</el-button>
      </template>
    </PageHeader>

    <el-empty v-if="!pid" description="请先在右上角选择一个项目" />

    <template v-else v-loading="loading">
      <AnchorNav :items="[{ id: 'nf-sec-plan', label: '总编策划' }, { id: 'nf-sec-text', label: '文本区块' }, { id: 'nf-sec-rules', label: '规则与地点' }, { id: 'nf-sec-orgs', label: '组织与历史' }, { id: 'nf-sec-conflicts', label: '未决冲突' }, { id: 'nf-sec-facts', label: '事实' }]" />
    <div class="nf-card" id="nf-sec-plan">
        <div class="nf-card-title">
          <span>总编策划（只读，由策划任务写入）</span>
          <span class="nf-model-badge-row">
            <ModelBadge :source="bible" :fields="['plan_attribution', 'model_attribution']" label="策划" />
            <ModelBadge v-if="plan && !bible?.plan_attribution && !bible?.model_attribution" :source="plan" label="策划" />
            <el-tag size="small">第 {{ bible?.version ?? 0 }} 版</el-tag>
          </span>
        </div>
        <el-descriptions v-if="plan" :column="2" border size="small">
          <el-descriptions-item label="核心定位">{{ plan.core_positioning || '暂无数据' }}</el-descriptions-item>
          <el-descriptions-item label="核心冲突">{{ plan.core_conflict || '暂无数据' }}</el-descriptions-item>
          <el-descriptions-item label="故事走向">{{ plan.story_direction || '暂无数据' }}</el-descriptions-item>
          <el-descriptions-item label="开篇钩子">{{ plan.opening_hook || '暂无数据' }}</el-descriptions-item>
          <el-descriptions-item label="节奏策略">{{ plan.pacing_strategy || '暂无数据' }}</el-descriptions-item>
          <el-descriptions-item label="目标章数">{{ plan.target_chapters ?? '暂无数据' }}</el-descriptions-item>
          <el-descriptions-item label="风格指南">{{ plan.style_guide || '暂无数据' }}</el-descriptions-item>
          <el-descriptions-item label="总体大纲">{{ plan.total_outline || '暂无数据' }}</el-descriptions-item>
          <el-descriptions-item label="主线" :span="2">
            <JsonBlock v-if="plan.main_arc && Object.keys(plan.main_arc).length" :value="plan.main_arc" />
            <span v-else class="text-muted">暂无数据</span>
          </el-descriptions-item>
          <el-descriptions-item label="支线" :span="2">
            <JsonBlock v-if="(plan.sub_arcs || []).length" :value="plan.sub_arcs" />
            <span v-else class="text-muted">暂无数据</span>
          </el-descriptions-item>
          <el-descriptions-item label="卷规划" :span="2">
            <JsonBlock v-if="plan.volume_plan && Object.keys(plan.volume_plan).length" :value="plan.volume_plan" />
            <span v-else class="text-muted">暂无数据</span>
          </el-descriptions-item>
        </el-descriptions>
        <EmptyHint v-else text="暂无策划内容（可先执行项目详情页的“自动策划”）" />
      </div>

      <div class="nf-card" id="nf-sec-text">
        <div class="nf-card-title">
          <span>文本区块（可编辑）</span>
          <span class="nf-model-badge-row">
            <ModelBadge :source="bible" :fields="['bible_attribution', 'world_attribution']" label="世界观" />
            <ModelBadge :source="bible" :fields="['characters_attribution']" label="人物" />
          </span>
        </div>
        <el-form label-width="110px">
          <el-form-item label="世界背景">
            <el-input v-model="form.world_background" type="textarea" :rows="5" placeholder="填写世界背景" />
          </el-form-item>
          <el-form-item label="力量体系">
            <el-input v-model="form.power_system" type="textarea" :rows="3" placeholder="填写力量体系" />
          </el-form-item>
          <el-form-item label="社会结构">
            <el-input v-model="form.society" type="textarea" :rows="3" placeholder="填写社会结构" />
          </el-form-item>
          <el-form-item label="风格指南">
            <el-input v-model="form.style_guide" type="textarea" :rows="3" placeholder="填写风格指南" />
          </el-form-item>
        </el-form>
      </div>

      <div class="nf-grid-2">
        <div class="nf-card" id="nf-sec-rules">
          <div class="nf-card-title">
            <span>规则</span>
            <el-button size="small" @click="addRow('rules')">加行</el-button>
          </div>
          <el-table :data="form.rules" size="small" empty-text="暂无规则，点“加行”新增" max-height="420">
            <el-table-column label="#" type="index" width="50" />
            <el-table-column label="内容">
              <template #default="{ row, $index }">
                <el-input v-model="form.rules[$index]" type="textarea" :autosize="{ minRows: 1, maxRows: 6 }" />
              </template>
            </el-table-column>
            <el-table-column label="操作" width="70">
              <template #default="{ $index }">
                <el-button size="small" type="danger" text @click="form.rules.splice($index, 1)">删除</el-button>
              </template>
            </el-table-column>
          </el-table>
        </div>

        <div class="nf-card">
          <div class="nf-card-title">
            <span>地点</span>
            <el-button size="small" @click="addRow('locations')">加行</el-button>
          </div>
          <el-table :data="form.locations" size="small" empty-text="暂无地点，点“加行”新增" max-height="420">
            <el-table-column label="#" type="index" width="50" />
            <el-table-column label="内容">
              <template #default="{ row, $index }">
                <el-input v-model="form.locations[$index]" type="textarea" :autosize="{ minRows: 1, maxRows: 6 }" />
              </template>
            </el-table-column>
            <el-table-column label="操作" width="70">
              <template #default="{ $index }">
                <el-button size="small" type="danger" text @click="form.locations.splice($index, 1)">删除</el-button>
              </template>
            </el-table-column>
          </el-table>
        </div>
      </div>

      <div class="nf-grid-2">
        <div class="nf-card" id="nf-sec-orgs">
          <div class="nf-card-title">
            <span>组织</span>
            <el-button size="small" @click="addRow('organizations')">加行</el-button>
          </div>
          <el-table :data="form.organizations" size="small" empty-text="暂无组织，点“加行”新增" max-height="420">
            <el-table-column label="#" type="index" width="50" />
            <el-table-column label="内容">
              <template #default="{ row, $index }">
                <el-input v-model="form.organizations[$index]" type="textarea" :autosize="{ minRows: 1, maxRows: 6 }" />
              </template>
            </el-table-column>
            <el-table-column label="操作" width="70">
              <template #default="{ $index }">
                <el-button size="small" type="danger" text @click="form.organizations.splice($index, 1)">删除</el-button>
              </template>
            </el-table-column>
          </el-table>
        </div>

        <div class="nf-card">
          <div class="nf-card-title">
            <span>历史</span>
            <el-button size="small" @click="addRow('history')">加行</el-button>
          </div>
          <el-table :data="form.history" size="small" empty-text="暂无历史，点“加行”新增" max-height="420">
            <el-table-column label="#" type="index" width="50" />
            <el-table-column label="内容">
              <template #default="{ row, $index }">
                <el-input v-model="form.history[$index]" type="textarea" :autosize="{ minRows: 1, maxRows: 6 }" />
              </template>
            </el-table-column>
            <el-table-column label="操作" width="70">
              <template #default="{ $index }">
                <el-button size="small" type="danger" text @click="form.history.splice($index, 1)">删除</el-button>
              </template>
            </el-table-column>
          </el-table>
        </div>
      </div>

      <div class="nf-card" id="nf-sec-conflicts">
        <div class="nf-card-title">
          <span>未决冲突</span>
          <el-button size="small" @click="addRow('unresolved_conflicts')">加行</el-button>
        </div>
        <el-table :data="form.unresolved_conflicts" size="small" empty-text="暂无未决冲突" max-height="420">
          <el-table-column label="#" type="index" width="50" />
          <el-table-column label="内容">
            <template #default="{ row, $index }">
              <el-input v-model="form.unresolved_conflicts[$index]" type="textarea" :autosize="{ minRows: 1, maxRows: 6 }" />
            </template>
          </el-table-column>
          <el-table-column label="操作" width="70">
            <template #default="{ $index }">
              <el-button size="small" type="danger" text @click="form.unresolved_conflicts.splice($index, 1)">删除</el-button>
            </template>
          </el-table-column>
        </el-table>
      </div>

      <div class="nf-card" id="nf-sec-facts">
        <div class="nf-card-title">事实（只读）</div>
        <JsonBlock v-if="(bible?.facts || []).length" :value="bible.facts" />
        <EmptyHint v-else text="暂无事实记录" />
      </div>
      <div class="nf-sticky-save">
        <el-button :loading="loading" :disabled="!pid" @click="load">刷新</el-button>
        <el-button type="primary" :disabled="!pid" :loading="saving" @click="save">保存修改</el-button>
      </div>
    </template>
  </div>
</template>

<script setup lang="ts">
import { computed, onMounted, reactive, ref, watch } from 'vue'
import { ElMessage } from 'element-plus'
import { get, post, put } from '../api'
import store from '../store'
import PageHeader from '../components/PageHeader.vue'
import AnchorNav from '../components/AnchorNav.vue'
import EmptyHint from '../components/EmptyHint.vue'
import JsonBlock from '../components/JsonBlock.vue'
import ModelBadge from '../components/ModelBadge.vue'

const loading = ref(false)
const saving = ref(false)
const generating = ref(false)
const bible = ref<any>(null)
const pid = ref('')

const form = reactive<{
  world_background: string
  power_system: string
  society: string
  style_guide: string
  rules: any[]
  locations: any[]
  organizations: any[]
  history: any[]
  unresolved_conflicts: any[]
}>({
  world_background: '',
  power_system: '',
  society: '',
  style_guide: '',
  rules: [],
  locations: [],
  organizations: [],
  history: [],
  unresolved_conflicts: [],
})

const plan = computed(() => bible.value?.plan || null)

/** 列表项可能是字符串或对象；对象转成 JSON 文本以便表格编辑，保存时再解析回去 */
function toEditable(list: any): any[] {
  if (!Array.isArray(list)) return []
  return list.map((it) => (typeof it === 'string' ? it : JSON.stringify(it)))
}

function fromEditable(list: any[]): any[] {
  return (list || []).map((it) => {
    if (typeof it !== 'string') return it
    const t = it.trim()
    if ((t.startsWith('{') && t.endsWith('}')) || (t.startsWith('[') && t.endsWith(']'))) {
      try {
        return JSON.parse(t)
      } catch (e) {
        return it
      }
    }
    return it
  })
}

function addRow(key: 'rules' | 'locations' | 'organizations' | 'history' | 'unresolved_conflicts') {
  form[key].push('')
}

async function load() {
  if (!pid.value) return
  loading.value = true
  try {
    const data: any = await get(`/api/projects/${pid.value}/bible`)
    bible.value = data
    form.world_background = data?.world_background || ''
    form.power_system = data?.power_system || ''
    form.society = data?.society || ''
    form.style_guide = data?.style_guide || ''
    form.rules = toEditable(data?.rules)
    form.locations = toEditable(data?.locations)
    form.organizations = toEditable(data?.organizations)
    form.history = toEditable(data?.history)
    form.unresolved_conflicts = toEditable(data?.unresolved_conflicts)
  } catch (e) {
    /* 拦截器已提示 */
  } finally {
    loading.value = false
  }
}

async function save() {
  if (!pid.value) return
  saving.value = true
  try {
    const res: any = await put(`/api/projects/${pid.value}/bible`, {
      world_background: form.world_background,
      power_system: form.power_system,
      society: form.society,
      style_guide: form.style_guide,
      rules: fromEditable(form.rules),
      locations: fromEditable(form.locations),
      organizations: fromEditable(form.organizations),
      history: fromEditable(form.history),
      unresolved_conflicts: fromEditable(form.unresolved_conflicts),
    })
    ElMessage.success('故事圣经已保存')
    bible.value = res
  } catch (e) {
    /* 拦截器已提示 */
  } finally {
    saving.value = false
  }
}

async function generate() {
  generating.value = true
  try {
    const res: any = await post(`/api/projects/${pid.value}/bible/generate`)
    ElMessage.success('故事圣经已生成')
    bible.value = res
    load()
  } catch (e) {
    /* 拦截器已提示（已有内容会 409） */
  } finally {
    generating.value = false
  }
}

watch(
  () => store.currentProjectId,
  (v) => {
    if (!pid.value) pid.value = v
  },
  { immediate: true },
)

onMounted(() => {
  store.loadProjects()
  if (!pid.value) pid.value = store.currentProjectId
  if (pid.value) load()
})
</script>
