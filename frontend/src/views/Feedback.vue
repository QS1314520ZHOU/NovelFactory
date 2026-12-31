<template>
  <div v-loading="loading">
    <PageHeader title="数据闭环" description="真实读者数据回填 → 审稿校准 → 反哺选题权重与阈值建议（阈值须你确认才生效）">
      <template #actions>
        <el-button @click="importVisible = true">批量导入</el-button>
        <el-button type="primary" @click="openSnapshot">回填真实数据</el-button>
        <el-button :loading="loading" @click="loadAll">刷新</el-button>
      </template>
    </PageHeader>

    <div class="notice-banner">
      只用你回填的真实数据校准；样本不足时明示样本量、不下结论。题材权重有界 0.8–1.25、小样本收缩，调整留痕可回滚。
    </div>

        <AnchorNav :items="[{ id: 'nf-sec-sample', label: '样本与校准' }, { id: 'nf-sec-genres', label: '题材与阈值' }, { id: 'nf-sec-models', label: '模型与标题' }, { id: 'nf-sec-records', label: '已回填记录' }, { id: 'nf-sec-adjust', label: '调整记录' }]" />
    <div class="nf-card" v-if="data" id="nf-sec-sample">

      <div class="nf-card-title">样本与校准结论</div>
      <div class="nf-metrics">
        <div class="nf-metric">
          <div class="nf-metric-label">已回填作品</div>
          <div class="nf-metric-value">{{ data.sample?.works ?? 0 }}</div>
          <div class="nf-metric-sub">长篇 {{ data.sample?.by_type?.novel ?? 0 }} · 短故事 {{ data.sample?.by_type?.short_story ?? 0 }} · 头条 {{ data.sample?.by_type?.toutiao ?? 0 }} · 海外 {{ data.sample?.by_type?.overseas ?? 0 }}</div>
        </div>
        <div class="nf-metric">
          <div class="nf-metric-label">审稿分 × 完读率相关</div>
          <div class="nf-metric-value">{{ fmtCorr(data.correlation?.score_vs_completion) }}</div>
          <div class="nf-metric-sub">样本 {{ data.sample?.with_completion ?? 0 }} 篇</div>
        </div>
        <div class="nf-metric">
          <div class="nf-metric-label">审稿分 × 追读相关</div>
          <div class="nf-metric-value">{{ fmtCorr(data.correlation?.score_vs_follow) }}</div>
          <div class="nf-metric-sub">样本 {{ data.sample?.with_follow ?? 0 }} 篇</div>
        </div>
        <div class="nf-metric">
          <div class="nf-metric-label">审稿分 × 收益相关</div>
          <div class="nf-metric-value">{{ fmtCorr(data.correlation?.score_vs_revenue) }}</div>
          <div class="nf-metric-sub">样本 {{ data.sample?.with_revenue ?? 0 }} 篇</div>
        </div>
      </div>
      <div class="text-muted" style="margin-top:8px">{{ data.correlation?.note }}</div>
      <div class="band-bars" v-if="(data.score_bands || []).some((b: any) => b.count > 0)">
        <div v-for="b in data.score_bands || []" :key="b.band" class="band-row">
          <span class="band-label">{{ b.band }} 分</span>
          <div class="band-track">
            <div class="band-fill" :style="{ width: pct(b.avg_completion_rate) }"></div>
          </div>
          <span class="text-muted">{{ b.count }} 篇 · 完读 {{ fmtRate(b.avg_completion_rate) }} · 签约 {{ fmtRate(b.sign_rate) }}<span v-if="!b.conclusive">（样本少）</span></span>
        </div>
      </div>
      <EmptyHint v-else text="暂无分数段数据：回填 5 篇以上后显示各分数段完读与签约率" style="margin-top:12px" />
    </div>

    <div class="nf-grid-2" v-if="data">
      <div class="nf-card" id="nf-sec-genres">
        <div class="nf-card-title">题材真实排行与权重</div>
        <EmptyHint v-if="!(data.genres || []).length" text="暂无真实数据，先回填已发布作品的阅读/完读/收益" />
        <el-table v-else :data="data.genres || []" size="small" max-height="380" empty-text="暂无真实数据，先回填已发布作品的阅读/完读/收益">
          <el-table-column label="题材" min-width="120" prop="genre" />
          <el-table-column label="作品" width="70" prop="count" />
          <el-table-column label="平均完读" width="100">
            <template #default="{ row }">{{ fmtRate(row.avg_completion_rate) }}</template>
          </el-table-column>
          <el-table-column label="总收益" width="100" prop="total_revenue" />
          <el-table-column label="选题权重" width="100">
            <template #default="{ row }">
              <el-tag size="small" :type="row.weight > 1 ? 'success' : row.weight < 1 ? 'warning' : 'info'">×{{ row.weight }}</el-tag>
            </template>
          </el-table-column>
        </el-table>
        <div class="toolbar" style="margin-top:8px">
          <el-button size="small" :loading="refreshing" @click="refreshWeights">按真实数据重算权重</el-button>
          <span class="text-muted">新选题候选分自动叠加权重，原始分保留可查</span>
        </div>
      </div>

      <div class="nf-card">
        <div class="nf-card-title">阈值建议（确认才生效）</div>
        <div v-for="s in data.threshold_suggestions || []" :key="s.setting_key" class="suggest-row">
          <div class="work-head">
            <b>{{ s.label }}</b>
            <el-tag size="small">现行 {{ s.current }} 分</el-tag>
            <el-tag v-if="s.suggested != null && s.suggested !== s.current" size="small" type="warning">建议 {{ s.suggested }} 分</el-tag>
            <span class="text-muted">样本 {{ s.sample }} 篇</span>
          </div>
          <div class="text-muted" v-if="s.sample > 0">{{ s.reason }}</div>
          <el-button v-if="s.conclusive && s.suggested != null && s.suggested !== s.current"
                     size="small" type="primary" :disabled="!!actingKey" :loading="actingKey === 'threshold:' + s.setting_key" @click="confirmThreshold(s)">
            确认调整为 {{ s.suggested }} 分
          </el-button>
        </div>
        <div class="nf-card-title" style="margin-top:16px">维度预测力（对完读）</div>
        <EmptyHint v-if="!(data.dimensions || []).length" text="暂无维度与完读的配对数据" />
        <el-table v-else :data="data.dimensions || []" size="small" empty-text="暂无维度与完读的配对数据" max-height="420">
          <el-table-column label="维度" min-width="140">
            <template #default="{ row }">{{ dimLabel(row.dimension) }}</template>
          </el-table-column>
          <el-table-column label="相关" width="90">
            <template #default="{ row }">{{ fmtCorr(row.correlation) }}</template>
          </el-table-column>
          <el-table-column label="样本" width="80" prop="sample" />
        </el-table>
      </div>
    </div>

    <div class="nf-grid-2" v-if="data">
      <div class="nf-card" id="nf-sec-models">
        <div class="nf-card-title">模型产出比</div>
        <EmptyHint v-if="!(data.models || []).length" text="暂无带模型归属的真实数据" />
        <el-table v-else :data="data.models || []" size="small" max-height="340" empty-text="暂无带模型归属的真实数据">
          <el-table-column label="模型" min-width="150" prop="model_name" show-overflow-tooltip />
          <el-table-column label="作品" width="70" prop="works" />
          <el-table-column label="成本" width="90" prop="total_cost" />
          <el-table-column label="收益" width="90" prop="total_revenue" />
          <el-table-column label="产出比" width="90">
            <template #default="{ row }">{{ row.roi == null ? '—' : row.roi }}</template>
          </el-table-column>
          <el-table-column label="签约/发布率" width="110">
            <template #default="{ row }">{{ fmtRate(row.publishable_rate) }}</template>
          </el-table-column>
        </el-table>
      </div>

      <div class="nf-card">
        <div class="nf-card-title">标题表现</div>
        <div class="text-muted" v-if="!data.titles?.conclusive">
          样本 {{ data.titles?.sample ?? 0 }} 篇（需 5 篇以上才下结论），以下仅展示原始统计。
        </div>
        <el-table :data="titleRows" size="small" max-height="420">
          <el-table-column label="分组" min-width="150" prop="label" />
          <el-table-column label="篇数" width="80" prop="count" />
          <el-table-column label="平均阅读" width="110" prop="avg_reads" />
          <el-table-column label="平均完读" width="110">
            <template #default="{ row }">{{ fmtRate(row.avg_completion_rate) }}</template>
          </el-table-column>
        </el-table>
        <div v-if="(data.titles?.top_titles || []).length" style="margin-top:8px">
          <div class="text-muted">阅读最高：</div>
          <div v-for="t in data.titles.top_titles" :key="t.title" class="text-muted">
            《{{ t.title }}》阅读 {{ t.reads }} · 完读 {{ fmtRate(t.completion_rate) }}
          </div>
        </div>
      </div>
    </div>

    <div class="nf-card" v-if="data" id="nf-sec-records">
      <div class="nf-card-title">已回填记录（最新快照）</div>
      <EmptyHint v-if="!(data.records || []).length" text="暂无回填记录，发布后把阅读/完读/签约/收益填进来" />
        <el-table v-else :data="data.records || []" size="small" max-height="420" empty-text="暂无回填记录，发布后把阅读/完读/签约/收益填进来">
        <el-table-column label="类型" width="90">
          <template #default="{ row }">{{ typeLabel(row.work_type) }}</template>
        </el-table-column>
        <el-table-column label="作品" min-width="200" prop="title" show-overflow-tooltip />
        <el-table-column label="题材" min-width="110" prop="genre" />
        <el-table-column label="审稿分" width="90" prop="review_score" />
        <el-table-column label="阅读" width="110" prop="reads" />
        <el-table-column label="完读" width="90">
          <template #default="{ row }">{{ fmtRate(row.completion_rate) }}</template>
        </el-table-column>
        <el-table-column label="签约" width="100">
          <template #default="{ row }">{{ signedLabel(row.signed_status) }}</template>
        </el-table-column>
        <el-table-column label="收益" width="110" prop="revenue" />
        <el-table-column label="来源" min-width="130" prop="source" />
      </el-table>
    </div>

    <div class="nf-card" v-if="data" id="nf-sec-adjust">
      <div class="nf-card-title">权重与阈值调整记录</div>
      <EmptyHint v-if="!(data.adjustments || []).length" text="暂无调整记录" />
        <el-table v-else :data="data.adjustments || []" size="small" max-height="320" empty-text="暂无调整记录">
        <el-table-column label="时间" min-width="160">
          <template #default="{ row }">{{ fmtTime(row.created_at) }}</template>
        </el-table-column>
        <el-table-column label="类型" width="110">
          <template #default="{ row }">{{ adjLabel(row.kind) }}</template>
        </el-table-column>
        <el-table-column label="说明" min-width="260" prop="note" show-overflow-tooltip />
        <el-table-column label="操作" width="100">
          <template #default="{ row }">
            <el-button v-if="row.kind !== 'rollback'" size="small" :disabled="!!actingKey" :loading="actingKey === 'rollback:' + row.id" @click="rollback(row)">回滚</el-button>
          </template>
        </el-table-column>
      </el-table>
    </div>

    <el-dialog v-model="snapshotVisible" title="回填真实数据" width="min(620px, 94vw)">
      <el-form label-width="110px">
        <el-form-item label="作品">
          <el-select v-model="snapWorkKey" filterable style="width:100%" placeholder="选择已发布作品" @change="onPickWork">
            <el-option v-for="w in works" :key="w.work_type + w.work_id"
                       :label="`【${typeLabel(w.work_type)}】${w.title}`"
                       :value="w.work_type + '|' + w.work_id" />
          </el-select>
        </el-form-item>
        <el-form-item label="数据日期">
          <el-date-picker v-model="snap.date" type="date" value-format="YYYY-MM-DD" style="width:100%" />
        </el-form-item>
        <el-form-item label="阅读量">
          <el-input-number v-model="snap.reads" :min="0" style="width:100%" />
        </el-form-item>
        <el-form-item label="完读率 %">
          <el-input-number v-model="snap.completion_pct" :min="0" :max="100" style="width:100%" />
        </el-form-item>
        <el-form-item label="追读/留存 %">
          <el-input-number v-model="snap.follow_pct" :min="0" :max="100" style="width:100%" />
        </el-form-item>
        <el-form-item label="签约状态">
          <el-select v-model="snap.signed_status" style="width:100%">
            <el-option label="未知" value="" />
            <el-option label="已签约" value="signed" />
            <el-option label="拒稿" value="rejected" />
            <el-option label="已投稿" value="submitted" />
            <el-option label="已发布" value="published" />
            <el-option label="未投稿" value="not_submitted" />
          </el-select>
        </el-form-item>
        <el-form-item label="收益">
          <el-input-number v-model="snap.revenue" :min="0" style="width:100%" />
        </el-form-item>
        <el-form-item label="备注">
          <el-input v-model="snap.note" placeholder="可选" />
        </el-form-item>
      </el-form>
      <template #footer>
        <el-button @click="snapshotVisible = false">取消</el-button>
        <el-button type="primary" :loading="saving" @click="saveSnapshot">保存回填</el-button>
      </template>
    </el-dialog>

    <el-dialog v-model="importVisible" title="批量导入真实数据" width="min(760px, 94vw)">
      <div class="text-muted" style="margin-bottom:8px">
        粘贴 CSV 或表格（制表符分隔均可），表头中英文都行，如：类型,标题,题材,阅读量,完读率,签约状态,收益。
        先预览确认，不会静默覆盖已有记录。
      </div>
      <el-input v-model="importText" type="textarea" :rows="8"
                placeholder="类型,标题,题材,阅读量,完读率,签约状态,收益&#10;短故事,诡案档案,悬疑推理,120000,62%,已签约,1800" />
      <div class="toolbar" style="margin-top:8px">
        <el-button :loading="previewing" @click="doPreview">预览解析</el-button>
        <el-checkbox v-model="confirmOverwrite" v-if="preview">允许覆盖已有同日记录（{{ preview.will_update_count }} 条）</el-checkbox>
      </div>
      <div v-if="preview" style="margin-top:10px">
        <div class="text-muted">解析 {{ preview.total }} 行<span v-if="preview.errors?.length">，{{ preview.errors.length }} 行有误</span></div>
        <div v-for="e in preview.errors || []" :key="e" class="import-error">{{ e }}</div>
        <el-table :data="preview.rows || []" size="small" max-height="300">
          <el-table-column label="类型" width="90">
            <template #default="{ row }">{{ typeLabel(row.work_type) }}</template>
          </el-table-column>
          <el-table-column label="标题" min-width="180" prop="title" show-overflow-tooltip />
          <el-table-column label="阅读" width="100" prop="reads" />
          <el-table-column label="完读" width="90">
            <template #default="{ row }">{{ fmtRate(row.completion_rate) }}</template>
          </el-table-column>
          <el-table-column label="收益" width="100" prop="revenue" />
          <el-table-column label="状态" width="110">
            <template #default="{ row }">
              <el-tag size="small" :type="row.will_update ? 'warning' : 'success'">
                {{ row.will_update ? '将更新已有' : '新增' }}
              </el-tag>
            </template>
          </el-table-column>
        </el-table>
      </div>
      <template #footer>
        <el-button @click="importVisible = false">取消</el-button>
        <el-button type="primary" :disabled="!preview?.total" :loading="importing" @click="doImport">
          确认导入 {{ preview?.total || 0 }} 行
        </el-button>
      </template>
    </el-dialog>
  </div>
</template>

<script setup lang="ts">
import { computed, onMounted, reactive, ref } from 'vue'
import { ElMessage, ElMessageBox } from 'element-plus'
import { get, post } from '../api'
import PageHeader from '../components/PageHeader.vue'
import EmptyHint from '../components/EmptyHint.vue'
import AnchorNav from '../components/AnchorNav.vue'

const loading = ref(false)
const saving = ref(false)
const refreshing = ref(false)
const previewing = ref(false)
const importing = ref(false)
const data = ref<any>(null)
const works = ref<any[]>([])
const snapshotVisible = ref(false)
const importVisible = ref(false)
const snapWorkKey = ref('')
const snap = reactive<any>({
  work_type: '', work_id: '', title: '', genre: '', platform: '',
  date: new Date().toISOString().slice(0, 10), reads: null,
  completion_pct: null, follow_pct: null, signed_status: '',
  revenue: null, note: '',
})
const actingKey = ref('')
const importText = ref('')
const preview = ref<any>(null)
const confirmOverwrite = ref(false)

const TYPE_LABELS: Record<string, string> = {
  novel: '长篇', short_story: '短故事', toutiao: '头条', overseas: '海外',
}
const SIGNED_LABELS: Record<string, string> = {
  signed: '已签约', rejected: '拒稿', submitted: '已投稿',
  published: '已发布', not_submitted: '未投稿', unknown: '未知',
}
const DIM_LABELS: Record<string, string> = {
  plot_advance: '情节推进', character: '人物表现', language: '语言自然度',
  scene_detail: '场景细节', readability: '阅读吸引力', coherence: '前后连贯性',
}
const typeLabel = (t: string) => TYPE_LABELS[t] || t || '—'
const signedLabel = (s: string) => SIGNED_LABELS[s] || '未知'
const dimLabel = (d: string) => DIM_LABELS[d] || d
const adjLabel = (k: string) =>
  ({ genre_weights: '题材权重', threshold: '阈值调整', rollback: '回滚' } as any)[k] || k
const fmtRate = (v: any) => (v == null ? '—' : `${Math.round(v * 100)}%`)
const fmtCorr = (v: any) => (v == null ? '—' : v)
const pct = (v: any) => `${Math.round((v || 0) * 100)}%`
const fmtTime = (v: any) => (v ? String(v).replace('T', ' ').slice(0, 19) : '—')

const titleRows = computed(() => {
  const t = data.value?.titles
  if (!t) return []
  return [
    { label: '短标题（≤15字）', ...t.short_title_le15 },
    { label: '长标题（>15字）', ...t.long_title_gt15 },
    { label: '含问号/感叹号', ...t.with_question_or_exclaim },
    { label: '含数字', ...t.with_number },
  ]
})

async function loadAll() {
  loading.value = true
  try {
    const [overview, worksRes] = await Promise.all([
      get('/api/feedback/overview'), get('/api/feedback/works'),
    ])
    data.value = overview
    works.value = worksRes.works || []
  } catch (e) {
    /* 拦截器已提示，保留旧数据不白屏 */
  } finally {
    loading.value = false
  }
}

function openSnapshot() {
  snapWorkKey.value = ''
  Object.assign(snap, {
    work_type: '', work_id: '', title: '', genre: '', platform: '',
    date: new Date().toISOString().slice(0, 10), reads: null,
    completion_pct: null, follow_pct: null, signed_status: '',
    revenue: null, note: '',
  })
  snapshotVisible.value = true
}

function onPickWork(key: string) {
  const [workType, workId] = key.split('|')
  const w = works.value.find((x) => x.work_type === workType && x.work_id === workId)
  if (!w) return
  Object.assign(snap, {
    work_type: w.work_type, work_id: w.work_id, title: w.title,
    genre: w.genre || '', platform: w.platform || '',
  })
}

async function saveSnapshot() {
  if (saving.value) return
  if (!snap.work_type || !snap.work_id) {
    ElMessage.warning('先选择作品')
    return
  }
  saving.value = true
  try {
    await post('/api/feedback/snapshots', {
      work_type: snap.work_type, work_id: snap.work_id, title: snap.title,
      genre: snap.genre, platform: snap.platform, date: snap.date,
      reads: snap.reads,
      completion_rate: snap.completion_pct == null ? null : snap.completion_pct / 100,
      follow_rate: snap.follow_pct == null ? null : snap.follow_pct / 100,
      signed_status: snap.signed_status, revenue: snap.revenue, note: snap.note,
    })
    ElMessage.success('真实数据已回填')
    snapshotVisible.value = false
    await loadAll()
  } catch (e) {
    /* 拦截器已提示 */
  } finally {
    saving.value = false
  }
}

async function doPreview() {
  if (previewing.value) return
  if (!importText.value.trim()) { ElMessage.warning('先粘贴要导入的数据'); return }
  previewing.value = true
  try {
    preview.value = await post('/api/feedback/import/preview', { text: importText.value })
  } catch (e) {
    /* 拦截器已提示 */
  } finally {
    previewing.value = false
  }
}

async function doImport() {
  if (importing.value || !preview.value?.rows?.length) return
  importing.value = true
  try {
    const res = await post('/api/feedback/import/confirm', {
      rows: preview.value.rows, confirm_overwrite: confirmOverwrite.value,
    })
    ElMessage.success(`导入完成：新增 ${res.inserted}，更新 ${res.updated}，跳过 ${res.skipped}`)
    importVisible.value = false
    preview.value = null
    await loadAll()
  } catch (e) {
    /* 拦截器已提示 */
  } finally {
    importing.value = false
  }
}

async function refreshWeights() {
  if (refreshing.value) return
  refreshing.value = true
  try {
    await post('/api/feedback/weights/refresh')
    ElMessage.success('题材权重已重算')
    await loadAll()
  } catch (e) {
    /* 拦截器已提示 */
  } finally {
    refreshing.value = false
  }
}

async function confirmThreshold(s: any) {
  if (actingKey.value) return
  try {
    await ElMessageBox.confirm(
      `${s.label}由 ${s.current} 分调整为 ${s.suggested} 分？依据：${s.reason}`,
      '确认调整阈值', { type: 'warning' })
  } catch (e) { return }
  actingKey.value = 'threshold:' + s.setting_key
  try {
    await post('/api/feedback/threshold/confirm', {
      setting_key: s.setting_key, value: s.suggested,
    })
    ElMessage.success('阈值已生效，可在调整记录回滚')
    await loadAll()
  } catch (e) { /* 拦截器已提示 */ } finally { actingKey.value = '' }
}

async function rollback(row: any) {
  if (actingKey.value) return
  try {
    await ElMessageBox.confirm('回滚到这次调整之前？', '确认回滚', { type: 'warning' })
  } catch (e) { return }
  actingKey.value = 'rollback:' + row.id
  try {
    await post(`/api/feedback/adjustments/${row.id}/rollback`)
    ElMessage.success('已回滚')
    await loadAll()
  } catch (e) { /* 拦截器已提示 */ } finally { actingKey.value = '' }
}

onMounted(loadAll)
</script>

<style scoped>
.band-bars { margin-top: 14px; display: flex; flex-direction: column; gap: 8px; }
.band-row { display: flex; align-items: center; gap: 10px; flex-wrap: wrap; }
.band-label { width: 72px; font-weight: 600; }
.band-track {
  flex: 1; min-width: 120px; height: 12px; border-radius: 6px;
  background: var(--el-fill-color-light, #f0f2f5); overflow: hidden;
}
.band-fill { height: 100%; background: #1e6fd9; border-radius: 6px; }
.suggest-row { padding: 10px 0; border-bottom: 1px solid var(--el-border-color-lighter, #ebeef5); }
.suggest-row .el-button { margin-top: 8px; }
.import-error { color: var(--el-color-danger, #f56c6c); font-size: 13px; }
@media (max-width: 768px) {
  .band-label { width: 60px; }
}
</style>
