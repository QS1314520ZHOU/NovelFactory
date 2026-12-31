<template>
  <div v-loading="loading">
    <PageHeader title="海外创作" description="KDP / Webnovel / Dreame：榜单研究、套路映射、本地化再创作、英文生成与发布包（人工发布）">
      <template #actions>
        <el-button :loading="collecting" @click="doCollect">立即采集榜单</el-button>
        <el-button type="primary" @click="openNewWork">新建海外作品</el-button>
      </template>
    </PageHeader>

    <div class="notice-banner">{{ data?.note || '仅采集公开榜单元数据，robots 合规；发布与收款人工办理。' }}</div>

        <AnchorNav :items="[{ id: 'nf-sec-heat', label: '题材热度' }, { id: 'nf-sec-entries', label: '榜单趋势' }, { id: 'nf-sec-mapping', label: '套路映射' }, { id: 'nf-sec-works', label: '海外作品' }, { id: 'nf-sec-perf', label: '数据复盘' }]" />
    <div class="nf-grid-2">
    <div class="nf-card" id="nf-sec-heat">
        <div class="nf-card-title">题材热度排行（套路）</div>
        <el-table :data="data?.trope_heat || []" size="small" empty-text="暂无热度数据，点立即采集榜单" max-height="420">
          <el-table-column label="套路" min-width="130">
            <template #default="{ row }">{{ row.name_cn }}<span class="text-muted"> {{ row.name_en }}</span></template>
          </el-table-column>
          <el-table-column label="热度" width="80" prop="heat" />
          <el-table-column label="条目" width="70" prop="count" />
          <el-table-column label="涨跌" width="80">
            <template #default="{ row }">{{ row.avg_rank_delta == null ? '—' : (row.avg_rank_delta > 0 ? '↑' : '↓') + Math.abs(row.avg_rank_delta) }}</template>
          </el-table-column>
          <el-table-column label="头部作品" min-width="160" prop="top_title" show-overflow-tooltip />
        </el-table>
      </div>

      <div class="nf-card">
        <div class="nf-card-title">来源健康</div>
        <el-table :data="data?.sources || []" size="small" max-height="320">
          <el-table-column label="来源" min-width="150" prop="name" />
          <el-table-column label="平台" width="90" prop="platform" />
          <el-table-column label="状态" width="80">
            <template #default="{ row }">
              <el-tag size="small" :type="row.health_status === '正常' ? 'success' : row.health_status === '异常' ? 'danger' : 'info'">{{ row.health_status || '未采集' }}</el-tag>
            </template>
          </el-table-column>
          <el-table-column label="条数" width="60" prop="last_entry_count" />
          <el-table-column label="异常原因" min-width="220">
            <template #default="{ row }">
              <span class="source-error">{{ row.last_error || '—' }}</span>
            </template>
          </el-table-column>
          <el-table-column label="启用" width="70">
            <template #default="{ row }">
              <el-switch :model-value="row.enabled" @change="(v: any) => toggleSource(row, v)" />
            </template>
          </el-table-column>
        </el-table>
        <div class="text-muted" style="margin-top:8px">采集失败会留痕显示异常，不编造榜单条目。</div>
      </div>
    </div>

    <div class="nf-card" id="nf-sec-entries">
      <div class="nf-card-title">海外榜单趋势</div>
      <el-table :data="data?.entries || []" size="small" max-height="400" empty-text="暂无榜单条目">
        <el-table-column label="热度分" width="90" prop="heat_score" />
        <el-table-column label="书名" min-width="240" prop="title" show-overflow-tooltip />
        <el-table-column label="平台" width="100" prop="platform" />
        <el-table-column label="排名" width="90">
          <template #default="{ row }">第{{ row.rank }}名<span v-if="row.rank_delta">（{{ row.rank_delta > 0 ? '↑' : '↓' }}{{ Math.abs(row.rank_delta) }}）</span></template>
        </el-table-column>
        <el-table-column label="套路归类" min-width="130">
          <template #default="{ row }">{{ tropeName(row.trope_key) }}</template>
        </el-table-column>
      </el-table>
    </div>

    <div class="nf-grid-2">
      <div class="nf-card" id="nf-sec-mapping">
        <div class="nf-card-title">国内题材 → 海外套路映射</div>
        <div v-for="m in data?.mapping || []" :key="m.domestic" class="map-row">
          <b>{{ m.domestic }}</b>
          <div class="toolbar">
            <el-tag v-for="t in m.tropes" :key="t.trope_key" size="small" type="success">
              {{ t.name_cn }}（榜单证据 {{ t.evidence_count }} 条）
            </el-tag>
          </div>
          <div class="text-muted">{{ m.rationale }}</div>
        </div>
      </div>

      <div class="nf-card">
        <div class="nf-card-title">套路库</div>
        <el-table :data="data?.tropes || []" size="small" max-height="460">
          <el-table-column label="套路" min-width="150">
            <template #default="{ row }">{{ row.name_cn }}<div class="text-muted">{{ row.name_en }}</div></template>
          </el-table-column>
          <el-table-column label="平台" min-width="130">
            <template #default="{ row }">{{ (row.platforms || []).join(' / ') }}</template>
          </el-table-column>
          <el-table-column label="读者期待" min-width="220" prop="expectation" show-overflow-tooltip />
          <el-table-column label="操作" width="90">
            <template #default="{ row }">
              <el-button size="small" @click="openWork(row)">用此套路</el-button>
            </template>
          </el-table-column>
        </el-table>
      </div>
    </div>

    <div class="nf-card" id="nf-sec-works">
      <div class="nf-card-title">海外作品</div>
      <div v-for="w in data?.works || []" :key="w.id" class="work-row">
        <div class="work-head">
          <b class="work-title-cn">{{ w.title_cn || `${w.trope_name_cn}（中文暂定）` }}</b>
          <el-tag size="small">{{ w.platform }}</el-tag>
          <el-tag size="small" type="info">{{ w.trope_name_cn }}</el-tag>
          <el-tag size="small" type="success">{{ w.status_cn || '大纲完成' }}</el-tag>
        </div>
        <div class="work-title-en">
          英文书名：{{ (w.outline?.title_candidates || [])[0] || '尚未生成' }}
          <span v-if="w.outline_attribution?.model_name"> · 大纲模型 {{ w.outline_attribution.model_name }}</span>
        </div>
        <div class="work-meta">
          已写 {{ w.chapter_count }}/{{ w.target_chapters || '—' }} 章 · 共 {{ w.word_count }} 词 ·
          每章目标 {{ w.chapter_words || '—' }} 词 · 内容分级 {{ ratingLabel(w.rating) }}
        </div>

        <div v-if="w.summary_cn" class="summary-cn">
          <span class="summary-label">中文梗概</span>{{ w.summary_cn }}
        </div>
        <div v-else class="summary-missing">
          <span>这本还没有中文梗概，英文简介在下方；点按钮后系统会根据大纲生成中文说明。</span>
          <el-button size="small" type="primary" plain :loading="summarizing === w.id" @click="doSummaryCn(w)">
            生成中文梗概
          </el-button>
        </div>

        <ol class="work-progress" aria-label="海外作品生成进度">
          <li v-for="(step, index) in w.progress || []" :key="step.key" :class="step.state">
            <span class="progress-dot">{{ step.state === 'done' ? '✓' : index + 1 }}</span>
            <span>{{ step.label }}</span>
          </li>
        </ol>
        <div class="next-step"><b>下一步：</b>{{ w.next_step || '继续生成章节，或打开发布包检查。' }}</div>

        <div v-if="w.outline?.blurb" class="blurb-block">
          <div class="blurb-label">英文简介（发布时给海外读者看）</div>
          <div class="blurb-en" :class="{ expanded: expandedBlurbs[w.id] }">{{ w.outline.blurb }}</div>
          <el-button link type="primary" size="small" @click="expandedBlurbs[w.id] = !expandedBlurbs[w.id]">
            {{ expandedBlurbs[w.id] ? '收起英文简介' : '展开英文简介' }}
          </el-button>
        </div>

        <div v-if="(w.chapter_summaries || []).length" class="chapter-block">
          <div class="blurb-label">已生成章节（点开看英文正文和中文摘要）</div>
          <div class="chapter-list">
            <button
              v-for="chapter in w.chapter_summaries"
              :key="chapter.number"
              type="button"
              class="chapter-chip"
              @click="openChapter(w, chapter)"
            >
              <span>第 {{ chapter.number }} 章</span>
              <small>{{ chapter.summary_cn || '暂无中文摘要' }}</small>
            </button>
          </div>
        </div>

        <div class="toolbar">
          <el-button
            size="small"
            type="primary"
            :disabled="w.chapter_count >= (w.target_chapters || 0)"
            :loading="generating === w.id"
            @click="doChapter(w)"
          >
            {{ w.chapter_count >= (w.target_chapters || 0) ? '章节已写满' : `生成第 ${(w.chapter_count || 0) + 1} 章英文正文` }}
          </el-button>
          <el-button size="small" @click="openPackage(w)">查看发布包</el-button>
          <el-button size="small" @click="openPerf(w)">发布后回填数据</el-button>
          <el-button v-if="w.summary_cn" size="small" plain :loading="summarizing === w.id" @click="doSummaryCn(w)">
            更新中文梗概
          </el-button>
          <el-button size="small" type="danger" plain @click="doDelete(w)">删除</el-button>
        </div>
        <div class="button-help">发布包用于人工复制到平台后台；回填数据用于发布后记录阅读、销量和收益。</div>
      </div>
      <EmptyHint v-if="!loading && !(data?.works || []).length" text="暂无海外作品，选套路新建（原创或改编现有中文项目）" />
    </div>

    <div class="nf-card" id="nf-sec-perf">
      <div class="nf-card-title">数据复盘（按套路）</div>
      <el-table :data="data?.performance_by_trope || []" size="small" empty-text="暂无复盘数据，发布后人工回填" max-height="420">
        <el-table-column label="套路" min-width="140" prop="name_cn" />
        <el-table-column label="作品" width="80" prop="works" />
        <el-table-column label="销量" width="100" prop="sales" />
        <el-table-column label="阅读" width="100" prop="reads" />
        <el-table-column label="收益 USD" width="120" prop="revenue_usd" />
      </el-table>
    </div>

    <el-dialog v-model="workVisible" title="新建海外作品（本地化再创作，非直译）" width="min(620px, 94vw)">
      <el-form label-width="110px">
        <el-form-item label="套路" required>
          <el-select v-model="workForm.trope_key" style="width:100%">
            <el-option v-for="t in data?.tropes || []" :key="t.key" :label="`${t.name_cn} · ${t.name_en}`" :value="t.key" />
          </el-select>
        </el-form-item>
        <el-form-item label="目标平台">
          <el-radio-group v-model="workForm.platform">
            <el-radio v-for="p in data?.platforms || []" :key="p" :value="p">{{ p }}</el-radio>
          </el-radio-group>
        </el-form-item>
        <el-form-item label="来源">
          <el-radio-group v-model="workForm.source_type">
            <el-radio value="original">原创英文大纲</el-radio>
            <el-radio value="adapt_project">改编中文项目</el-radio>
            <el-radio value="adapt_short">改编短故事</el-radio>
          </el-radio-group>
        </el-form-item>
        <el-form-item v-if="workForm.source_type !== 'original'" label="来源ID" required>
          <el-input v-model="workForm.source_id" placeholder="填项目/短故事 ID，只借故事引擎不直译正文" />
        </el-form-item>
        <el-form-item label="故事引擎">
          <el-input v-model="workForm.premise_cn" type="textarea" :rows="3" placeholder="中文梗概即可，系统按欧美套路再创作：西式人名、场景、钩子全换" />
        </el-form-item>
        <el-form-item label="内容分级">
          <el-select v-model="workForm.rating">
            <el-option v-for="(label, key) in data?.ratings || {}" :key="key" :label="label" :value="key" />
          </el-select>
        </el-form-item>
        <el-form-item label="目标章数">
          <el-input-number v-model="workForm.target_chapters" :min="1" :max="500" />
        </el-form-item>
        <el-form-item label="每章词数">
          <el-input-number v-model="workForm.chapter_words" :min="500" :max="5000" :step="100" />
        </el-form-item>
      </el-form>
      <template #footer>
        <el-button @click="workVisible = false">取消</el-button>
        <el-button type="primary" :loading="working" @click="doWork">生成英文大纲</el-button>
      </template>
    </el-dialog>

    <el-dialog v-model="pkgVisible" title="发布包（人工发布）" width="min(760px, 94vw)">
      <div v-if="pkg">
        <p><b>书名候选：</b>{{ (pkg.title_candidates || []).join(' / ') }}</p>
        <p><b>副标题：</b>{{ pkg.subtitle }}</p>
        <p><b>简介 Blurb：</b>{{ pkg.blurb }}</p>
        <p><b>7 个关键词：</b>{{ (pkg.keywords || []).join(', ') }}</p>
        <p><b>分类建议：</b>{{ (pkg.categories || []).join('；') }}</p>
        <p><b>封面规格：</b>{{ pkg.cover_spec }}</p>
        <p><b>定价与 KU：</b>{{ pkg.pricing_notes }}</p>
        <p><b>AI 披露：</b>{{ pkg.ai_disclosure }}</p>
        <p v-if="(pkg.blocked_chapters || []).length" class="blocked">
          合规硬拦截章节：{{ pkg.blocked_chapters.join('、') }}，须删改后才能发布
        </p>
        <div class="nf-card-title">平台差异</div>
        <p v-for="(v, k) in pkg.platform_differences" :key="k"><b>{{ k }}：</b>{{ v }}</p>
        <div class="nf-card-title">发布清单</div>
        <p v-for="c in pkg.checklist" :key="c">· {{ c }}</p>
        <div class="toolbar">
          <el-button size="small" :disabled="!pkg.manuscript" @click="copyText(pkg.manuscript || '', '英文正文已复制')">复制英文正文</el-button>
          <el-button size="small" :disabled="!pkg.blurb" @click="copyText(pkg.blurb || '', '简介已复制')">复制简介</el-button>
          <el-button size="small" :disabled="!(pkg.keywords || []).length" @click="copyText((pkg.keywords || []).join(', '), '关键词已复制')">复制关键词</el-button>
          <el-button size="small" :disabled="!pkg.ai_disclosure" @click="copyText(pkg.ai_disclosure || '', 'AI披露已复制')">复制AI披露</el-button>
        </div>
      </div>
    </el-dialog>

    <el-dialog v-model="chapterVisible" :title="chapterDetailTitle" width="min(820px, 96vw)">
      <div v-loading="chapterLoading" class="chapter-detail">
        <template v-if="chapterDetail">
          <div class="summary-cn">
            <span class="summary-label">中文摘要</span>
            {{ chapterDetail.summary_cn || '本章还没有中文摘要，可在作品卡片点“生成中文梗概”补齐。' }}
          </div>
          <div class="work-meta">
            {{ chapterDetail.word_count || 0 }} 词
            <span v-if="chapterDetail.quality?.total_score != null"> · 质量分 {{ chapterDetail.quality.total_score }}</span>
            <span v-if="chapterDetail.attribution?.model_name"> · 正文模型 {{ chapterDetail.attribution.model_name }}</span>
            <span v-if="chapterDetail.compliance?.blocked" class="blocked"> · 合规硬拦截，不能发布</span>
          </div>
          <div class="blurb-label">英文正文</div>
          <div class="chapter-text">{{ chapterDetail.text }}</div>
          <div class="toolbar">
            <el-button size="small" @click="copyText(chapterDetail.text || '', '英文正文已复制')">复制本章英文正文</el-button>
          </div>
        </template>
      </div>
    </el-dialog>

    <el-dialog v-model="perfVisible" title="回填复盘数据" width="min(480px, 94vw)">
      <el-form label-width="90px">
        <el-form-item label="日期" required><el-date-picker v-model="perfForm.date" type="date" value-format="YYYY-MM-DD" placeholder="选择日期" style="width: 100%" /></el-form-item>
        <el-form-item label="销量"><el-input-number v-model="perfForm.sales" :min="0" /></el-form-item>
        <el-form-item label="阅读"><el-input-number v-model="perfForm.reads" :min="0" /></el-form-item>
        <el-form-item label="收益USD"><el-input-number v-model="perfForm.revenue_usd" :min="0" :precision="2" /></el-form-item>
      </el-form>
      <template #footer>
        <el-button @click="perfVisible = false">取消</el-button>
        <el-button type="primary" :loading="working" @click="doPerf">保存</el-button>
      </template>
    </el-dialog>
  </div>
</template>

<script setup lang="ts">
import { onMounted, reactive, ref } from 'vue'
import { ElMessage, ElMessageBox } from 'element-plus'
import { del, get, post, put } from '../api'
import { copyText } from '../clipboard'
import PageHeader from '../components/PageHeader.vue'
import AnchorNav from '../components/AnchorNav.vue'
import EmptyHint from '../components/EmptyHint.vue'

const loading = ref(false)
const collecting = ref(false)
const working = ref(false)
const generating = ref('')
const summarizing = ref('')
const workVisible = ref(false)
const pkgVisible = ref(false)
const perfVisible = ref(false)
const chapterVisible = ref(false)
const chapterLoading = ref(false)
const data = ref<any>(null)
const pkg = ref<any>(null)
const chapterDetail = ref<any>(null)
const chapterDetailTitle = ref('章节详情')
const expandedBlurbs = reactive<Record<string, boolean>>({})
const perfWorkId = ref('')
const workForm = reactive({
  trope_key: 'fated_mates_werewolf', platform: 'Dreame',
  source_type: 'original', source_id: '', premise_cn: '',
  rating: 'steamy', target_chapters: 60, chapter_words: 1500,
})
const perfForm = reactive({ date: '', sales: 0, reads: 0, revenue_usd: 0 })

function tropeName(key: string) {
  const t = (data.value?.tropes || []).find((x: any) => x.key === key)
  return t ? t.name_cn : '未归类'
}
function ratingLabel(key: string) {
  return data.value?.ratings?.[key] || key
}
async function load() {
  loading.value = true
  try { data.value = await get('/api/overseas/overview') }
  catch { /* 拦截器已提示 */ } finally { loading.value = false }
}
async function doCollect() {
  if (collecting.value) return
  collecting.value = true
  try { await post('/api/overseas/collect'); ElMessage.success('采集完成'); await load() }
  catch { /* 拦截器已提示 */ } finally { collecting.value = false }
}
async function toggleSource(row: any, enabled: any) {
  try { await put(`/api/overseas/sources/${row.id}`, { enabled: !!enabled }); await load() }
  catch { /* 拦截器已提示 */ }
}
function resetWorkForm() {
  Object.assign(workForm, {
    trope_key: 'fated_mates_werewolf', platform: 'Dreame',
    source_type: 'original', source_id: '', premise_cn: '',
    rating: 'steamy', target_chapters: 60, chapter_words: 1500,
  })
}
function openNewWork() {
  resetWorkForm()
  workVisible.value = true
}
function openWork(row: any) {
  resetWorkForm()
  workForm.trope_key = row.key
  workVisible.value = true
}
async function doWork() {
  if (working.value) return
  if (!workForm.trope_key) { ElMessage.warning('请选择套路'); return }
  if (workForm.source_type !== 'original' && !workForm.source_id.trim()) {
    ElMessage.warning('改编来源需填写来源ID'); return
  }
  working.value = true
  try {
    await post('/api/overseas/works', { ...workForm })
    ElMessage.success('英文大纲已生成')
    workVisible.value = false
    await load()
  } catch { /* 拦截器已提示 */ } finally { working.value = false }
}
async function doChapter(w: any) {
  if (generating.value) return
  generating.value = w.id
  try {
    const ch: any = await post(`/api/overseas/works/${w.id}/chapters`,
      { chapter_number: (w.chapter_count || 0) + 1 })
    ElMessage.success(`第${ch.number}章已生成，质量分 ${ch.quality?.total_score}`)
    await load()
  } catch { /* 拦截器已提示 */ } finally { generating.value = '' }
}
async function doSummaryCn(w: any) {
  if (summarizing.value) return
  summarizing.value = w.id
  try {
    await post(`/api/overseas/works/${w.id}/summary-cn`)
    ElMessage.success('中文梗概已生成')
    await load()
  } catch { /* 拦截器已提示 */ } finally { summarizing.value = '' }
}
async function openChapter(w: any, chapter: any) {
  chapterVisible.value = true
  chapterLoading.value = true
  chapterDetail.value = null
  chapterDetailTitle.value = `第 ${chapter.number} 章 · ${chapter.title || ''}`
  try {
    const work: any = await get(`/api/overseas/works/${w.id}`)
    const found = (work.chapters || []).find(
      (item: any) => item.number === chapter.number)
    if (!found) {
      ElMessage.warning('没有找到这一章，请刷新后再试')
      chapterVisible.value = false
      return
    }
    const summary = (work.chapter_summaries || []).find(
      (item: any) => item.number === chapter.number)
    chapterDetail.value = {
      ...found,
      summary_cn: found.summary_cn || summary?.summary_cn || '',
    }
  } catch {
    chapterVisible.value = false
  } finally { chapterLoading.value = false }
}
async function openPackage(w: any) {
  try {
    pkg.value = await get(`/api/overseas/works/${w.id}/package`)
    pkgVisible.value = true
  } catch { /* 拦截器已提示 */ }
}
function openPerf(w: any) {
  perfWorkId.value = w.id
  Object.assign(perfForm, { date: new Date().toISOString().slice(0, 10), sales: 0, reads: 0, revenue_usd: 0 })
  perfVisible.value = true
}
async function doPerf() {
  if (working.value) return
  if (!perfForm.date) { ElMessage.warning('请选择日期'); return }
  working.value = true
  try {
    await post(`/api/overseas/works/${perfWorkId.value}/performance`, { ...perfForm })
    ElMessage.success('复盘数据已回填')
    perfVisible.value = false
    await load()
  } catch { /* 拦截器已提示 */ } finally { working.value = false }
}
async function doDelete(w: any) {
  try {
    await ElMessageBox.confirm('删除该海外作品？不影响中文项目与短故事。', '确认删除')
    await del(`/api/overseas/works/${w.id}`)
    ElMessage.success('已删除')
    await load()
  } catch { /* 取消或拦截器已提示 */ }
}
onMounted(load)
</script>

<style scoped>
.map-row, .work-row { padding: 14px 0; border-bottom: 1px solid var(--nf-border); }
.map-row:last-child, .work-row:last-child { border-bottom: none; }
.work-head { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; margin-bottom: 6px; }
.work-title-cn { font-size: 17px; line-height: 1.45; }
.work-title-en, .work-meta, .button-help { color: var(--el-text-color-secondary); line-height: 1.6; }
.work-title-en { overflow-wrap: anywhere; }
.summary-cn, .summary-missing {
  margin: 10px 0; padding: 10px 12px; border-radius: 6px;
  background: var(--el-fill-color-light); line-height: 1.7;
}
.summary-label { display: inline-block; margin-right: 8px; font-weight: 600; color: var(--el-color-primary); }
.summary-missing { display: flex; align-items: center; justify-content: space-between; gap: 12px; flex-wrap: wrap; }
.work-progress {
  display: grid; grid-template-columns: repeat(4, minmax(0, 1fr));
  gap: 8px; margin: 12px 0 8px; padding: 0; list-style: none;
}
.work-progress li {
  display: flex; align-items: center; gap: 7px; min-width: 0;
  color: var(--el-text-color-secondary);
}
.progress-dot {
  flex: 0 0 auto; width: 24px; height: 24px; border-radius: 50%;
  display: inline-flex; align-items: center; justify-content: center;
  border: 1px solid var(--nf-border); background: var(--el-fill-color-light);
  font-size: 12px;
}
.work-progress li.current { color: var(--el-color-primary); font-weight: 600; }
.work-progress li.current .progress-dot { border-color: var(--el-color-primary); }
.work-progress li.done { color: var(--el-color-success); }
.work-progress li.done .progress-dot { border-color: var(--el-color-success); }
.next-step { line-height: 1.65; }
.blurb-block, .chapter-block { margin-top: 12px; }
.blurb-label { margin-bottom: 5px; font-weight: 600; }
.blurb-en {
  color: var(--el-text-color-secondary); line-height: 1.65; overflow-wrap: anywhere;
  display: -webkit-box; -webkit-line-clamp: 2; -webkit-box-orient: vertical; overflow: hidden;
}
.blurb-en.expanded { display: block; overflow: visible; }
.chapter-list { display: flex; gap: 8px; flex-wrap: wrap; }
.chapter-chip {
  max-width: 320px; padding: 8px 10px; border: 1px solid var(--nf-border);
  border-radius: 6px; background: var(--el-bg-color); color: inherit;
  text-align: left; cursor: pointer; line-height: 1.45;
}
.chapter-chip:hover { border-color: var(--el-color-primary); }
.chapter-chip span, .chapter-chip small { display: block; }
.chapter-chip small {
  color: var(--el-text-color-secondary); white-space: nowrap;
  overflow: hidden; text-overflow: ellipsis;
}
.chapter-detail { min-height: 160px; }
.chapter-text {
  max-height: 58vh; overflow: auto; padding: 14px; border: 1px solid var(--nf-border);
  border-radius: 6px; line-height: 1.75; white-space: pre-wrap; overflow-wrap: anywhere;
}
.toolbar { display: flex; gap: 8px; margin: 10px 0 4px; flex-wrap: wrap; }
.blocked { color: var(--el-color-danger); }
.source-error { white-space: normal; word-break: break-word; line-height: 1.5; }
@media (max-width: 640px) {
  .work-progress { grid-template-columns: repeat(2, minmax(0, 1fr)); }
  .chapter-chip { width: 100%; max-width: none; }
  .summary-missing .el-button { width: 100%; }
}
</style>
