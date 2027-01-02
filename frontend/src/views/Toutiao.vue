<template>
  <div v-loading="loading">
    <PageHeader title="头条创作" description="热榜采集、领域热度、热点选题与文章/微头条发布包（人工发布）">
      <template #actions>
        <el-button :loading="collecting" @click="doCollect">立即采集</el-button>
        <el-button :loading="topicing" @click="doTopics">热点转选题</el-button>
        <el-button type="primary" @click="openNewWork">新建发布包</el-button>
      </template>
    </PageHeader>

    <div class="notice-banner">{{ data?.note || '仅采集公开榜单元数据，robots 合规；发布包人工发布。' }}</div>

        <AnchorNav :items="[{ id: 'nf-sec-focus', label: '关注领域' }, { id: 'nf-sec-heat', label: '领域热度' }, { id: 'nf-sec-entries', label: '热点趋势' }, { id: 'nf-sec-candidates', label: '选题候选' }, { id: 'nf-sec-works', label: '创作发布包' }]" />
    <div class="nf-card" id="nf-sec-focus">
    <div class="nf-card-title">关注领域（热度权重加倍）</div>
      <el-checkbox-group v-model="focus" @change="saveFocus">
        <el-checkbox v-for="d in data?.all_domains || []" :key="d" :value="d">{{ d }}</el-checkbox>
      </el-checkbox-group>
    </div>

    <div class="nf-grid-2">
      <div class="nf-card" id="nf-sec-heat">
        <div class="nf-card-title">领域热度排行</div>
        <el-table :data="data?.domains || []" size="small" empty-text="暂无热度数据，点立即采集" max-height="420">
          <el-table-column label="领域" width="90">
            <template #default="{ row }">{{ row.domain }}<el-tag v-if="row.focused" size="small" type="success" style="margin-left:6px">关注</el-tag></template>
          </el-table-column>
          <el-table-column label="热度" width="90" prop="heat" />
          <el-table-column label="条目" width="70" prop="count" />
          <el-table-column label="最热事件" min-width="160" prop="top_title" show-overflow-tooltip />
        </el-table>
      </div>

      <div class="nf-card">
        <div class="nf-card-title">来源健康</div>
        <el-table :data="data?.sources || []" size="small" max-height="320">
          <el-table-column label="来源" min-width="140" prop="name" />
          <el-table-column label="领域" width="70" prop="domain" />
          <el-table-column label="状态" width="80">
            <template #default="{ row }">
              <el-tag size="small" :type="row.health_status === '正常' ? 'success' : row.health_status === '异常' ? 'danger' : 'info'">{{ row.health_status || '未采集' }}</el-tag>
            </template>
          </el-table-column>
          <el-table-column label="条数" width="60" prop="last_entry_count" />
          <el-table-column label="异常原因" min-width="180" show-overflow-tooltip>
            <template #default="{ row }">{{ row.last_error || '—' }}</template>
          </el-table-column>
          <el-table-column label="启用" width="70">
            <template #default="{ row }">
              <el-switch :model-value="row.enabled" @change="(v: any) => toggleSource(row, v)" />
            </template>
          </el-table-column>
        </el-table>
      </div>
    </div>

    <div class="nf-card">
      <div class="nf-card-title">热点趋势</div>
      <el-table :data="data?.entries || []" size="small" max-height="420" empty-text="暂无热点条目，采集失败会留痕不编造">
        <el-table-column label="热度分" width="90" prop="heat_score" />
        <el-table-column label="事件" min-width="220" prop="title" show-overflow-tooltip />
        <el-table-column label="平台" width="80" prop="platform" />
        <el-table-column label="领域" width="80" prop="domain" />
        <el-table-column label="排名" width="80">
          <template #default="{ row }">第{{ row.rank }}名<span v-if="row.rank_delta">（{{ row.rank_delta > 0 ? '↑' : '↓' }}{{ Math.abs(row.rank_delta) }}）</span></template>
        </el-table-column>
        <el-table-column label="跨平台" width="90">
          <template #default="{ row }">{{ row.cross_platforms }} 个平台</template>
        </el-table-column>
        <el-table-column label="操作" width="150">
          <template #default="{ row }">
            <el-button size="small" @click="openWork(row, 'article')">写文章</el-button>
            <el-button size="small" @click="openWork(row, 'micro')">微头条</el-button>
          </template>
        </el-table-column>
      </el-table>
    </div>

    <div class="nf-grid-2">
      <div class="nf-card" id="nf-sec-candidates">
        <div class="nf-card-title">热点选题候选</div>
        <el-table :data="data?.candidates || []" size="small" max-height="360" empty-text="暂无候选，点热点转选题生成微头条观点/资讯解读两类选题">
          <el-table-column label="选题" min-width="200" prop="title" show-overflow-tooltip />
          <el-table-column label="分数" width="80" prop="total_score" />
          <el-table-column label="状态" width="90">
            <template #default="{ row }">{{ labelOf(STATUS_LABELS, row.status, row.status) }}</template>
          </el-table-column>
        </el-table>
      </div>

      <div class="nf-card">
        <div class="nf-card-title">创作发布包</div>
        <div v-for="w in data?.works || []" :key="w.id" class="work-row">
          <div class="work-head">
            <b>{{ w.title }}</b>
            <el-tag size="small" :type="w.status === 'ready' ? 'success' : 'danger'">
              {{ w.status === 'ready' ? '可发布' : '合规拦截' }}
            </el-tag>
            <span class="text-muted">{{ w.work_type === 'article' ? '头条文章' : '微头条' }} · {{ w.domain }}</span>
          </div>
          <template v-if="w.status === 'ready'">
            <div class="text-muted">先复制标题粘到后台标题栏，再复制正文粘到正文区（正文不带标题和结构标签）。</div>
            <div v-for="(t, i) in (w.package?.titles || [])" :key="i" class="toolbar">
              <b>{{ t }}</b>
              <el-button size="small" @click="copyText(t, '标题已复制')">复制这个标题</el-button>
            </div>
            <div class="toolbar">
              <el-button size="small" type="primary" :disabled="!w.package?.body" @click="copyText(w.package?.copy_body || w.package?.body || '', '正文已复制')">复制正文</el-button>
            </div>
            <div v-if="w.package?.body" class="nf-prose">{{ w.package.body }}</div>
            <div class="text-muted">{{ w.package?.source_note }}</div>
          </template>
          <div v-else class="text-muted">
            拦截原因：{{ (w.blocked_reasons || []).join('；') || (w.compliance?.hits || []).map((h: any) => h.label).join('；') || '内容不合格，未提供可复制正文' }}
          </div>
        </div>
        <EmptyHint v-if="!loading && !(data?.works || []).length" text="暂无发布包" />
      </div>
    </div>

    <el-dialog v-model="workVisible" title="新建头条发布包" width="min(560px, 94vw)">
      <el-form label-width="90px">
        <el-form-item label="标题" required><el-input v-model="workForm.title" maxlength="200" placeholder="必填，最多 200 字" /></el-form-item>
        <el-form-item label="热点事件"><el-input v-model="workForm.event_title" maxlength="500" /></el-form-item>
        <el-form-item label="领域">
          <el-select v-model="workForm.domain">
            <el-option v-for="d in data?.all_domains || []" :key="d" :label="d" :value="d" />
          </el-select>
        </el-form-item>
        <el-form-item label="来源链接"><el-input v-model="workForm.source_url" maxlength="4096" placeholder="填原文链接，自动抓取正文作事实来源" /></el-form-item>
        <el-form-item label="来源事实">
          <el-input v-model="workForm.facts" type="textarea" :rows="5" maxlength="8000"
            placeholder="粘贴来源原文关键段落：谁、何时、何地、发生了什么、关键数字。只有热点标题写不出具体文章，会被拦截。" />
        </el-form-item>
        <el-form-item label="类型">
          <el-radio-group v-model="workForm.work_type">
            <el-radio value="article">头条文章</el-radio>
            <el-radio value="micro">微头条</el-radio>
          </el-radio-group>
        </el-form-item>
      </el-form>
      <template #footer>
        <el-button @click="workVisible = false">取消</el-button>
        <el-button type="primary" :loading="working" @click="doWork">生成发布包</el-button>
      </template>
    </el-dialog>
  </div>
</template>

<script setup lang="ts">
import { onMounted, reactive, ref } from 'vue'
import { ElMessage } from 'element-plus'
import { get, post, put } from '../api'
import { copyText } from '../clipboard'
import { labelOf, STATUS_LABELS } from '../labels'
import PageHeader from '../components/PageHeader.vue'
import AnchorNav from '../components/AnchorNav.vue'
import EmptyHint from '../components/EmptyHint.vue'

const loading = ref(false)
const collecting = ref(false)
const topicing = ref(false)
const working = ref(false)
const workVisible = ref(false)
const data = ref<any>(null)
const focus = ref<string[]>([])
const workForm = reactive({ title: '', event_title: '', domain: '综合', work_type: 'article', source_url: '', facts: '' })

async function load() {
  loading.value = true
  try {
    data.value = await get('/api/toutiao/overview')
    focus.value = data.value?.focus_domains || []
  } catch { /* 拦截器已提示 */ } finally { loading.value = false }
}
async function doCollect() {
  if (collecting.value) return
  collecting.value = true
  try { await post('/api/toutiao/collect'); ElMessage.success('采集完成'); await load() }
  catch { /* 拦截器已提示 */ } finally { collecting.value = false }
}
async function doTopics() {
  if (topicing.value) return
  topicing.value = true
  try {
    const r: any = await post('/api/toutiao/topics', { top_n: 5 })
    ElMessage.success(`已生成 ${r?.created ?? 0} 个热点选题候选`)
    await load()
  } catch { /* 拦截器已提示 */ } finally { topicing.value = false }
}
async function saveFocus() {
  try { await put('/api/toutiao/focus', { domains: focus.value }); await load() }
  catch { /* 拦截器已提示 */ }
}
async function toggleSource(row: any, enabled: any) {
  try { await put(`/api/toutiao/sources/${row.id}`, { enabled: !!enabled }); await load() }
  catch { /* 拦截器已提示 */ }
}
function openNewWork() {
  Object.assign(workForm, { title: '', event_title: '', domain: '综合', work_type: 'article', source_url: '', facts: '' })
  workVisible.value = true
}
function openWork(row: any, type: string) {
  workForm.title = row.title
  workForm.event_title = row.title
  workForm.domain = row.domain || '综合'
  workForm.work_type = type
  workForm.source_url = row.source_url || ''
  workForm.facts = ''
  workVisible.value = true
}
async function doWork() {
  if (working.value) return
  if (!workForm.title.trim()) { ElMessage.warning('请填写标题'); return }
  working.value = true
  try {
    const w: any = await post('/api/toutiao/works', { ...workForm })
    if (w?.status === 'ready') ElMessage.success('发布包已生成')
    else ElMessage.warning('被拦截：' + ((w?.blocked_reasons || []).join('；') || '请补来源事实'))
    workVisible.value = false
    await load()
  } catch { /* 拦截器已提示 */ } finally { working.value = false }
}
onMounted(load)
</script>

<style scoped>
.work-row { padding: 10px 0; border-bottom: 1px solid var(--nf-border); }
.work-row:last-child { border-bottom: none; }
.work-head { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; margin-bottom: 6px; }
.toolbar { display: flex; gap: 8px; margin: 8px 0; flex-wrap: wrap; }
</style>
