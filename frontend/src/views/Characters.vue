<template>
  <div>
    <PageHeader
      title="人物"
      description="人物档案的增删改查与当前状态维护、人物关系管理（需要先选择当前项目）"
    >
      <template #actions>
        <el-select v-model="pid" filterable placeholder="选择项目" style="width: 260px" @change="onProjectChange">
          <el-option v-for="p in store.projects" :key="p._id" :label="p.name" :value="p._id" />
        </el-select>
        <el-button :loading="loading" :disabled="!pid" @click="loadAll">刷新</el-button>
        <el-button type="primary" :disabled="!pid" @click="openCreate">新增人物</el-button>
      </template>
    </PageHeader>

    <el-empty v-if="!pid" description="请先在右上角选择一个项目" />

    <template v-else>
      <el-tabs v-model="tab">
        <el-tab-pane label="人物档案" name="characters">
          <div class="nf-card">
            <div class="toolbar">
              <el-input v-model="search" placeholder="搜索姓名 / 身份" clearable style="width: 220px" @keyup.enter="reloadChars" />
              <el-select v-model="role" placeholder="角色定位" clearable style="width: 150px" @change="reloadChars">
                <el-option v-for="r in ['主角', '配角', '反派', '龙套']" :key="r" :label="r" :value="r" />
              </el-select>
              <el-button type="primary" @click="reloadChars">查询</el-button>
            </div>
            <el-table :data="characters" v-loading="loading">
              <el-table-column label="姓名" width="120" show-overflow-tooltip>
                <template #default="{ row }"><b>{{ row.name }}</b></template>
              </el-table-column>
              <el-table-column label="定位" width="90">
                <template #default="{ row }">{{ row.role || '—' }}</template>
              </el-table-column>
              <el-table-column label="性别/年龄" width="110">
                <template #default="{ row }">{{ row.gender || '—' }} / {{ row.age || '—' }}</template>
              </el-table-column>
              <el-table-column label="身份" min-width="140" show-overflow-tooltip>
                <template #default="{ row }">{{ row.identity || '—' }}</template>
              </el-table-column>
              <el-table-column label="当前状态" min-width="200" show-overflow-tooltip>
                <template #default="{ row }">
                  <div class="text-muted">
                    位置：{{ row.current_state?.location || '—' }} ｜ 状态：{{ row.current_state?.condition || '—' }}
                  </div>
                  <div>{{ row.current_state?.summary || '暂无数据' }}</div>
                </template>
              </el-table-column>
              <el-table-column label="重要度" width="90">
                <template #default="{ row }">{{ row.importance ?? '—' }}</template>
              </el-table-column>
              <el-table-column label="版本" width="70">
                <template #default="{ row }">v{{ row.version ?? 1 }}</template>
              </el-table-column>
              <el-table-column label="更新至" width="90">
                <template #default="{ row }">第{{ row.last_updated_chapter ?? 0 }}章</template>
              </el-table-column>
              <el-table-column label="生成模型" min-width="200">
                <template #default="{ row }"><ModelBadge :source="row" /></template>
              </el-table-column>
              <el-table-column label="操作" width="140" fixed="right">
                <template #default="{ row }">
                  <el-button size="small" type="primary" text @click="openEdit(row)">编辑</el-button>
                  <el-popconfirm title="确定删除该人物？" @confirm="removeChar(row)">
                    <template #reference><el-button size="small" type="danger" text>删除</el-button></template>
                  </el-popconfirm>
                </template>
              </el-table-column>
            </el-table>
            <EmptyHint v-if="!loading && !characters.length" text="暂无人物，点击右上角新增人物" />
            <Pager v-model:page="page" v-model:page-size="pageSize" :total="total" @change="loadChars" />
          </div>
        </el-tab-pane>

        <el-tab-pane label="人物关系" name="relations">
          <div class="nf-card">
            <div class="nf-card-title">
              <span>关系列表（{{ relations.length }}）</span>
              <el-button size="small" type="primary" @click="openRelCreate">新增关系</el-button>
            </div>
            <el-table :data="relations" v-loading="loading">
              <el-table-column label="起点人物" width="140" prop="from_name" />
              <el-table-column label="关系" width="140" prop="relation" />
              <el-table-column label="终点人物" width="140" prop="to_name" />
              <el-table-column label="描述" min-width="240" show-overflow-tooltip>
                <template #default="{ row }">{{ row.description || '—' }}</template>
              </el-table-column>
              <el-table-column label="起始章节" width="100">
                <template #default="{ row }">{{ row.since_chapter ?? 0 }}</template>
              </el-table-column>
              <el-table-column label="生成模型" min-width="200">
                <template #default="{ row }"><ModelBadge :source="row" /></template>
              </el-table-column>
              <el-table-column label="操作" width="140" fixed="right">
                <template #default="{ row }">
                  <el-button size="small" type="primary" text @click="openRelEdit(row)">编辑</el-button>
                  <el-popconfirm title="确定删除该关系？" @confirm="removeRel(row)">
                    <template #reference><el-button size="small" type="danger" text>删除</el-button></template>
                  </el-popconfirm>
                </template>
              </el-table-column>
            </el-table>
            <EmptyHint v-if="!loading && !relations.length" text="暂无人物关系" />
          </div>
        </el-tab-pane>
      </el-tabs>
    </template>

    <!-- 人物编辑 -->
    <el-dialog v-model="charVisible" :title="charForm._id ? '编辑人物' : '新增人物'" width="760px">
      <el-form label-width="100px">
        <el-row :gutter="12">
          <el-col :span="12"><el-form-item label="姓名" required><el-input v-model="charForm.name" /></el-form-item></el-col>
          <el-col :span="12">
            <el-form-item label="定位">
              <el-select v-model="charForm.role">
                <el-option v-for="r in ['主角', '配角', '反派', '龙套']" :key="r" :label="r" :value="r" />
              </el-select>
            </el-form-item>
          </el-col>
          <el-col :span="12"><el-form-item label="性别"><el-input v-model="charForm.gender" /></el-form-item></el-col>
          <el-col :span="12"><el-form-item label="年龄"><el-input v-model="charForm.age" /></el-form-item></el-col>
          <el-col :span="24"><el-form-item label="身份"><el-input v-model="charForm.identity" /></el-form-item></el-col>
          <el-col :span="24"><el-form-item label="外貌"><el-input v-model="charForm.appearance" type="textarea" :rows="2" /></el-form-item></el-col>
          <el-col :span="24"><el-form-item label="性格"><el-input v-model="charForm.personality" type="textarea" :rows="2" /></el-form-item></el-col>
          <el-col :span="24"><el-form-item label="动机"><el-input v-model="charForm.motivation" type="textarea" :rows="2" /></el-form-item></el-col>
          <el-col :span="12"><el-form-item label="语言风格"><el-input v-model="charForm.speech_style" /></el-form-item></el-col>
          <el-col :span="12">
            <el-form-item label="重要度"><el-input-number v-model="charForm.importance" :min="1" :max="10" /></el-form-item>
          </el-col>
          <el-col :span="24"><el-form-item label="能力"><el-input v-model="charForm.abilities" type="textarea" :rows="2" /></el-form-item></el-col>
          <el-col :span="24"><el-form-item label="弱点"><el-input v-model="charForm.flaws" type="textarea" :rows="2" /></el-form-item></el-col>
          <el-col :span="24"><el-form-item label="成长线"><el-input v-model="charForm.growth_arc" type="textarea" :rows="2" /></el-form-item></el-col>
        </el-row>
        <template v-if="charForm._id">
          <el-divider content-position="left">当前状态</el-divider>
          <el-row :gutter="12">
            <el-col :span="12"><el-form-item label="位置"><el-input v-model="charForm.cs_location" /></el-form-item></el-col>
            <el-col :span="12"><el-form-item label="状态"><el-input v-model="charForm.cs_condition" /></el-form-item></el-col>
            <el-col :span="24"><el-form-item label="目标"><el-input v-model="charForm.cs_goal" /></el-form-item></el-col>
            <el-col :span="24"><el-form-item label="状态摘要"><el-input v-model="charForm.cs_summary" type="textarea" :rows="2" /></el-form-item></el-col>
          </el-row>
        </template>
      </el-form>
      <template #footer>
        <el-button @click="charVisible = false">取消</el-button>
        <el-button type="primary" :loading="charSaving" @click="saveChar">保存</el-button>
      </template>
    </el-dialog>

    <!-- 关系编辑 -->
    <el-dialog v-model="relVisible" :title="relForm._id ? '编辑关系' : '新增关系'" width="560px">
      <el-form label-width="90px">
        <el-form-item label="起点人物" required><el-input v-model="relForm.from_name" placeholder="人物姓名" /></el-form-item>
        <el-form-item label="终点人物" required><el-input v-model="relForm.to_name" placeholder="人物姓名" /></el-form-item>
        <el-form-item label="关系"><el-input v-model="relForm.relation" placeholder="如：师徒、敌对" /></el-form-item>
        <el-form-item label="描述"><el-input v-model="relForm.description" type="textarea" :rows="2" /></el-form-item>
        <el-form-item label="起始章节"><el-input-number v-model="relForm.since_chapter" :min="0" /></el-form-item>
      </el-form>
      <template #footer>
        <el-button @click="relVisible = false">取消</el-button>
        <el-button type="primary" :loading="relSaving" @click="saveRel">保存</el-button>
      </template>
    </el-dialog>
  </div>
</template>

<script setup lang="ts">
import { onMounted, reactive, ref, watch } from 'vue'
import { ElMessage } from 'element-plus'
import { del, get, post, put } from '../api'
import { itemsOf } from '../format'
import store from '../store'
import PageHeader from '../components/PageHeader.vue'
import Pager from '../components/Pager.vue'
import EmptyHint from '../components/EmptyHint.vue'
import ModelBadge from '../components/ModelBadge.vue'

const loading = ref(false)
const pid = ref('')
const tab = ref('characters')

const characters = ref<any[]>([])
const total = ref(0)
const page = ref(1)
const pageSize = ref(20)
const search = ref('')
const role = ref('')

const relations = ref<any[]>([])

const charVisible = ref(false)
const charSaving = ref(false)
const charForm = reactive<any>({})

const relVisible = ref(false)
const relSaving = ref(false)
const relForm = reactive<any>({})

function reloadChars() {
  page.value = 1
  loadChars()
}

function onProjectChange() {
  reloadChars()
  loadRelations()
}

async function loadChars() {
  if (!pid.value) return
  loading.value = true
  try {
    const data: any = await get(`/api/projects/${pid.value}/characters`, {
      page: page.value,
      page_size: pageSize.value,
      search: search.value,
      role: role.value,
    })
    characters.value = itemsOf(data)
    total.value = data?.total ?? characters.value.length
  } catch (e) {
    /* 拦截器已提示 */
  } finally {
    loading.value = false
  }
}

async function loadRelations() {
  if (!pid.value) return
  loading.value = true
  try {
    const data: any = await get(`/api/projects/${pid.value}/relations`)
    relations.value = data?.items || []
  } catch (e) {
    /* 拦截器已提示 */
  } finally {
    loading.value = false
  }
}

function loadAll() {
  loadChars()
  loadRelations()
}

function openCreate() {
  Object.assign(charForm, {
    _id: undefined,
    name: '',
    role: '配角',
    gender: '',
    age: '',
    identity: '',
    appearance: '',
    personality: '',
    motivation: '',
    speech_style: '',
    abilities: '',
    flaws: '',
    growth_arc: '',
    importance: 5,
    cs_location: '',
    cs_condition: '正常',
    cs_goal: '',
    cs_summary: '',
  })
  charVisible.value = true
}

function openEdit(row: any) {
  Object.assign(charForm, {
    _id: row._id,
    name: row.name || '',
    role: row.role || '配角',
    gender: row.gender || '',
    age: row.age || '',
    identity: row.identity || '',
    appearance: row.appearance || '',
    personality: row.personality || '',
    motivation: row.motivation || '',
    speech_style: row.speech_style || '',
    abilities: row.abilities || '',
    flaws: row.flaws || '',
    growth_arc: row.growth_arc || '',
    importance: row.importance ?? 5,
    cs_location: row.current_state?.location || '',
    cs_condition: row.current_state?.condition || '',
    cs_goal: row.current_state?.goal || '',
    cs_summary: row.current_state?.summary || '',
  })
  charVisible.value = true
}

async function saveChar() {
  if (!charForm.name?.trim()) {
    ElMessage.warning('请填写人物姓名')
    return
  }
  charSaving.value = true
  try {
    const body: any = {
      name: charForm.name,
      role: charForm.role,
      gender: charForm.gender,
      age: charForm.age,
      identity: charForm.identity,
      appearance: charForm.appearance,
      personality: charForm.personality,
      motivation: charForm.motivation,
      speech_style: charForm.speech_style,
      abilities: charForm.abilities,
      flaws: charForm.flaws,
      growth_arc: charForm.growth_arc,
      importance: charForm.importance,
    }
    if (charForm._id) {
      body.current_state = {
        location: charForm.cs_location,
        condition: charForm.cs_condition,
        goal: charForm.cs_goal,
        summary: charForm.cs_summary,
      }
      await put(`/api/characters/${charForm._id}`, body)
    } else {
      await post(`/api/projects/${pid.value}/characters`, body)
    }
    ElMessage.success('人物已保存')
    charVisible.value = false
    loadChars()
  } catch (e) {
    /* 拦截器已提示 */
  } finally {
    charSaving.value = false
  }
}

async function removeChar(row: any) {
  try {
    await del(`/api/characters/${row._id}`)
    ElMessage.success('人物已删除')
    loadChars()
  } catch (e) {
    /* 拦截器已提示 */
  }
}

function openRelCreate() {
  Object.assign(relForm, { _id: undefined, from_name: '', to_name: '', relation: '', description: '', since_chapter: 0 })
  relVisible.value = true
}

function openRelEdit(row: any) {
  Object.assign(relForm, {
    _id: row._id,
    from_name: row.from_name || '',
    to_name: row.to_name || '',
    relation: row.relation || '',
    description: row.description || '',
    since_chapter: row.since_chapter || 0,
  })
  relVisible.value = true
}

async function saveRel() {
  if (!relForm.from_name?.trim() || !relForm.to_name?.trim()) {
    ElMessage.warning('请填写起点与终点人物')
    return
  }
  relSaving.value = true
  try {
    const body = {
      from_name: relForm.from_name,
      to_name: relForm.to_name,
      relation: relForm.relation || '',
      description: relForm.description || '',
      since_chapter: relForm.since_chapter || 0,
    }
    if (relForm._id) await put(`/api/relations/${relForm._id}`, body)
    else await post(`/api/projects/${pid.value}/relations`, body)
    ElMessage.success('关系已保存')
    relVisible.value = false
    loadRelations()
  } catch (e) {
    /* 拦截器已提示 */
  } finally {
    relSaving.value = false
  }
}

async function removeRel(row: any) {
  try {
    await del(`/api/relations/${row._id}`)
    ElMessage.success('关系已删除')
    loadRelations()
  } catch (e) {
    /* 拦截器已提示 */
  }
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
