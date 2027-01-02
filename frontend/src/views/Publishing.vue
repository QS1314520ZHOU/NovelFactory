<template>
  <div>
    <PageHeader
      title="发布管理"
      description="发布包生成、发布前检查、待发布队列与人工发布结果回填"
    >
      <template #actions>
        <el-button type="primary" :loading="preparing" @click="openPrepare">生成发布包</el-button>
        <el-button :loading="loading" @click="loadTab">刷新</el-button>
      </template>
    </PageHeader>

    <div class="notice-banner">
      <b>未获得番茄小说平台正式授权：</b>系统仅生成发布包并停留在待发布状态，自动发布一律被拒绝，
      需人工在官方作者后台发布后回填结果。
    </div>

    <el-tabs v-model="tab" @tab-change="loadTab">
      <el-tab-pane label="发布任务" name="jobs">
        <div class="nf-card">
          <div class="toolbar">
            <el-select v-model="jobFilter.project_id" placeholder="项目（空=全部）" clearable filterable style="width: 240px" @change="reloadJobs">
              <el-option v-for="p in store.projects" :key="p._id" :label="p.name" :value="p._id" />
            </el-select>
            <el-select v-model="jobFilter.status" placeholder="状态" clearable style="width: 180px" @change="reloadJobs">
              <el-option v-for="s in ['PUBLISH_PENDING', 'PUBLISHED', 'FAILED']" :key="s" :label="labelOf(STATUS_LABELS, s)" :value="s" />
            </el-select>
            <el-button type="primary" @click="reloadJobs">查询</el-button>
          </div>
          <el-table :data="jobs" v-loading="loading" empty-text="暂无发布任务，点击右上角生成发布包">
            <el-table-column label="任务" min-width="180" show-overflow-tooltip>
              <template #default="{ row }">
                <el-link type="primary" @click="openJob(row)">发布包任务</el-link>
                <div class="text-muted">{{ row.project_name || '未关联项目' }}</div>
              </template>
            </el-table-column>
            <el-table-column label="状态" width="160">
              <template #default="{ row }"><StatusTag :value="row.status" /></template>
            </el-table-column>
            <el-table-column label="章节数" width="90">
              <template #default="{ row }">{{ row.chapter_count ?? '—' }}</template>
            </el-table-column>
            <el-table-column label="元数据模型" min-width="200">
              <template #default="{ row }"><ModelBadge :source="row" :fields="['meta_attribution', 'model_attribution', 'publishing_attribution']" /></template>
            </el-table-column>
            <el-table-column label="创建时间" width="165">
              <template #default="{ row }">{{ fmtTime(row.created_at) }}</template>
            </el-table-column>
            <el-table-column label="操作" width="230" fixed="right">
              <template #default="{ row }">
                <el-button size="small" type="primary" text @click="openJob(row)">详情</el-button>
                <el-button size="small" text @click="openPackage(row)">发布包</el-button>
                <el-button size="small" text :loading="downloading === row._id" @click="download(row)">下载压缩包</el-button>
              </template>
            </el-table-column>
          </el-table>
          <Pager v-model:page="jobPage" v-model:page-size="jobPageSize" :total="jobTotal" @change="loadJobs" />
        </div>
      </el-tab-pane>

      <el-tab-pane label="发布预检" name="precheck">
        <div class="nf-card">
          <div class="toolbar">
            <el-select v-model="precheckProjectId" placeholder="选择项目" filterable style="width: 260px" @change="onPrecheckProjectChange">
              <el-option v-for="p in store.projects" :key="p._id" :label="p.name" :value="p._id" />
            </el-select>
            <el-select v-model="signingMode" style="width: 200px" aria-label="签约模式">
              <el-option label="半连载（满30万申请）" value="semi_serial" />
              <el-option label="完本签约（查完结闭环）" value="complete" />
              <el-option label="连载签约" value="serial" />
            </el-select>
            <el-select v-if="signingMode === 'complete'" v-model="precheckFinished"
              style="width: 190px" aria-label="本书是否已完结">
              <el-option label="是否完结：未确认" value="" />
              <el-option label="已完结（闭环）" value="true" />
              <el-option label="未完结" value="false" />
            </el-select>
            <el-button type="primary" :loading="prechecking" @click="doPrecheck">全书扫描预检</el-button>
            <el-button :loading="fixingTitles" :disabled="prechecking" @click="doFixTitles">一键改重复标题</el-button>
            <el-button @click="exportReport">导出扫描报告</el-button>
          </div>
          <!-- 存量去模板化批量润色：默认全书全改（含已发布，落新版本待后台替换） -->
          <section class="detemplate-box">
            <div class="section-head">
              <div>
                <h3>存量去模板化批量润色</h3>
                <p>先诊断分类、只改不合格章，改后六维/原创/合规独立复审选优，不如原稿保留。建议先跑前3章样章验证真提升再全书；就绪度是文本风险指标（非官方评分），只当参考。</p>
              </div>
              <el-tag v-if="detemplateTask?.paused" type="info" effect="plain">已暂停</el-tag>
              <el-tag v-else-if="detemplateRunning" type="warning" effect="plain">润色进行中</el-tag>
            </div>
            <div class="detemplate-form">
              <label class="field">
                <span>润色范围</span>
                <el-select v-model="detemplateScope">
                  <el-option label="全书全改（含已发布章）" value="all" />
                  <el-option label="前3章样章验证（先验真提升再全书）" value="first3" />
                  <el-option label="开篇前三章专项打磨（钩子/目标/章末悬念）" value="opening3" />
                  <el-option label="前10章" value="first10" />
                  <el-option label="全部未发布章" value="unpublished" />
                </el-select>
              </label>
              <label class="field">
                <span>润色轮次</span>
                <el-select v-model="detemplateRounds">
                  <el-option label="最多1轮" :value="1" />
                  <el-option label="最多2轮（未绿自动第二轮）" :value="2" />
                  <el-option label="最多3轮" :value="3" />
                </el-select>
              </label>
              <label class="field">
                <span>润色模型（默认快模型）</span>
                <el-select v-model="detemplateModelId" clearable
                  placeholder="自动优先快模型（Flash类）">
                  <el-option v-for="m in detemplateModels" :key="m._id"
                    :label="`${m.name || m.model_name}（${m.model_name}）`"
                    :value="m._id" />
                </el-select>
              </label>
              <label class="field">
                <span>费用上限（元，0=只受全局上限）</span>
                <el-input-number v-model="detemplateCostCap" :min="0" :step="10"
                  aria-label="费用上限（元，0表示只受全局上限）" />
              </label>
              <div class="detemplate-actions">
                <el-button :loading="detemplateEstimating" @click="estimateDetemplate">费用预估</el-button>
                <el-button type="primary" :loading="detemplateStarting"
                  :disabled="detemplateRunning && !detemplateTask?.paused"
                  @click="startDetemplate">{{ detemplateTask?.paused ? '按当前设置续跑' : '开始全书润色' }}</el-button>
                <el-button v-if="detemplateRunning && !detemplateTask?.paused"
                  @click="pauseDetemplate">暂停</el-button>
                <el-button v-if="detemplateTask?.paused" type="success"
                  @click="resumeDetemplate">续跑</el-button>
              </div>
            </div>
            <p class="field-note">费用上限填 0 表示本次不另设上限（仍受全局上限约束，全局默认100元）；填正数则花费达到该金额后停止。</p>
            <div v-if="detemplateEstimate" class="estimate-strip">
              <span><b>{{ detemplateEstimate.chapter_count }}</b> 章</span>
              <span>已发布 <b>{{ detemplateEstimate.published_count }}</b> 章需后台替换</span>
              <span>约 <b>{{ detemplateEstimate.estimated_calls }}</b> 次模型调用</span>
              <span v-if="detemplateEstimate.priced">约 <b>{{ detemplateEstimate.estimated_cost }} 元</b></span>
              <span v-else>模型未配单价，估不出金额</span>
              <span v-if="detemplateEstimate.model_name">
                模型 <b>{{ detemplateEstimate.model_name }}</b>（{{ detemplateEstimate.model_source }}）
              </span>
              <span v-if="detemplateEstimate.avg_chapter_seconds">
                单章约 <b>{{ fmtDuration(detemplateEstimate.avg_chapter_seconds) }}</b>
                · {{ detemplateEstimate.concurrency }}路并发预计 {{ fmtDuration(detemplateEstimate.eta_seconds) }}
              </span>
              <span v-else>暂无该模型历史耗时，跑几章后显示预计剩余</span>
            </div>
            <template v-if="detemplateTask">
              <div class="task-strip">
                <el-progress :percentage="detemplatePercent"
                  :format="() => `${detemplatePercent.toFixed(1)}%`"
                  :status="detemplateTask.status === 'APPROVED' ? 'success' : detemplateTask.status === 'FAILED' ? 'exception' : undefined" />
                <div class="task-meta">
                  <span>{{ detemplateTask.paused ? '已暂停（断点保留）' : labelOf(STATUS_LABELS, detemplateTask.status) }}</span>
                  <span v-if="detemplateDetail">
                    第{{ detemplateDetail.round }}/{{ detemplateDetail.max_rounds }}轮 ·
                    已完成 {{ detemplateDetail.done_in_round }}/{{ detemplateDetail.total_in_round }}章 ·
                    已花费 {{ detemplateDetail.spent }}元
                  </span>
                  <span v-if="detemplateTask.paused" class="current-chapter">
                    已暂停，断点保留；选好模型点续跑即从断点继续
                  </span>
                  <span v-else-if="(detemplateDetail?.active_chapters || []).length" class="current-chapter">
                    并发润色中（{{ detemplateDetail.concurrency || 1 }}路）：
                    {{ detemplateDetail.active_chapters.map((a: any) => `第${a.chapter_number}章`).join('、') }}
                  </span>
                  <span v-else-if="detemplateDetail?.current_chapter_number" class="current-chapter">
                    正在润色第{{ detemplateDetail.current_chapter_number }}章
                    · 本章已用 {{ fmtDuration(currentElapsedSeconds) }}
                  </span>
                  <span v-if="detemplateDetail?.remaining_in_round != null">
                    本轮还剩 {{ detemplateDetail.remaining_in_round }}章
                  </span>
                  <span v-if="detemplateDetail?.avg_chapter_seconds">
                    平均每章 {{ fmtDuration(detemplateDetail.avg_chapter_seconds) }}
                    <template v-if="detemplateDetail.eta_seconds">· 本轮预计还需 {{ fmtDuration(detemplateDetail.eta_seconds) }}</template>
                  </span>
                  <span v-if="detemplateTask.checkpoint?.before">
                    就绪度 {{ detemplateTask.checkpoint.before.score }}分
                    <template v-if="detemplateTask.result?.after">
                      → {{ detemplateTask.result.after.score }}分（{{ detemplateTask.result.after.label }}）
                    </template>
                  </span>
                </div>
              </div>
              <el-alert v-if="detemplateTask.result" :closable="false" class="result-alert"
                :type="detemplateTask.result.reached_green ? 'success' : 'warning'"
                :title="`润色完成：改了${detemplateTask.result.polished_count}章，失败跳过${detemplateTask.result.failed_count}章，就绪度 ${detemplateTask.result.before?.score}→${detemplateTask.result.after?.score}分`"
                :description="detemplateTask.result.note
                  + ((detemplateTask.result.needs_platform_replace || []).length
                    ? `。已发布章需去番茄后台替换：第${detemplateTask.result.needs_platform_replace.join('、')}章`
                    : '')" />
              <details v-if="detemplateTask.result?.sample_validation || (detemplateTask.result?.per_chapter_effect || []).length || detemplateTask.result?.opening_validation" class="evidence-fold">
                <summary>样章验证与逐章效果（文本风险指标，非官方评分）</summary>
                <p v-if="detemplateTask.result.sample_validation">
                  样章第{{ (detemplateTask.result.sample_validation.sample_chapters || []).join('、') }}章：
                  接受{{ detemplateTask.result.sample_validation.accepted_count ?? detemplateTask.result.polished_count }}章、
                  保留原稿{{ detemplateTask.result.kept_original_count || 0 }}章，
                  {{ detemplateTask.result.sample_validation.recommend_full_book ? '有真提升，可考虑全书跑' : '未见真提升，先别全书跑' }}
                </p>
                <p v-if="detemplateTask.result.opening_validation">
                  开篇专项 {{ detemplateTask.result.opening_validation.before_opening_score }}→{{ detemplateTask.result.opening_validation.after_opening_score }}分，
                  剩余：{{ (detemplateTask.result.opening_validation.remaining_fixes || []).join('；') || '无' }}
                </p>
                <p v-for="e in (detemplateTask.result.per_chapter_effect || [])" :key="`${e.chapter_number}-${e.round}`">
                  第{{ e.chapter_number }}章：{{ e.ok ? '已正式采用新稿' : e.pending_semantic_review ? '待语义复审（未覆盖原稿）' : e.kept_original ? '保留原稿' : '失败跳过' }}
                  <template v-if="e.effect">· 诊断{{ (e.effect.diagnosed_categories || []).join('、') || '无' }}，
                  语义已解决{{ (e.effect.resolved_categories || []).join('、') || '无' }}，
                  信号已消失未语义验证{{ (e.effect.signal_removed_categories || []).join('、') || '无' }}，
                  未解决{{ (e.effect.unresolved_categories || []).join('、') || '无' }}，
                  无法验证{{ (e.effect.unverifiable_categories || []).join('、') || '无' }}，
                  综合分{{ e.effect.before_composite }}→{{ e.effect.after_composite }}（仅护栏）</template>
                  <template v-if="e.error">· {{ e.error }}</template>
                </p>
              </details>
            </template>
          </section>

          <!-- 润色改动章清单：哪些章改过、怎么重新上传、替换进度 -->
          <section v-if="changedReport?.total_changed" class="detemplate-box changed-box">
            <div class="section-head">
              <div>
                <h3>润色改动章清单（共 {{ changedReport.total_changed }} 章）</h3>
                <p>按效果分级：明显改善才值得去后台替换；无变化默认不导出；变差章标红、建议不替换，可一键回滚原版。导出后到番茄作家后台逐章粘贴同章号 txt 正文，替换完勾选「已替换」记进度。</p>
              </div>
              <el-tag type="success" effect="plain">
                已替换 {{ changedReport.replaced_count }}/{{ changedReport.total_changed }}
              </el-tag>
            </div>
            <div class="grade-strip">
              <el-tag type="success">明显改善 {{ changedReport.grade_counts?.improved || 0 }} 章</el-tag>
              <el-tag type="info">无变化 {{ changedReport.grade_counts?.unchanged || 0 }} 章</el-tag>
              <el-tag type="danger">变差 {{ changedReport.grade_counts?.worse || 0 }} 章</el-tag>
              <el-tag v-if="changedReport.grade_counts?.unknown" type="warning">
                效果未知 {{ changedReport.grade_counts.unknown }} 章</el-tag>
            </div>
            <el-progress :percentage="changedPercent" :stroke-width="10"
              :format="() => `${changedReport.replaced_count}/${changedReport.total_changed} 已替换`" />
            <div class="changed-actions">
              <el-button type="primary" @click="downloadChanged(false)">
                导出明显改善章发布包（{{ changedReport.exportable_count || 0 }} 章）</el-button>
              <el-button @click="downloadChanged(true)">只导出未替换的明显改善章</el-button>
              <el-checkbox v-model="includeUnchanged">
                导出时包含无变化章（{{ (changedReport.grade_counts?.unchanged || 0)
                  + (changedReport.grade_counts?.unknown || 0) }} 章）</el-checkbox>
              <el-button @click="loadChangedChapters">刷新清单</el-button>
            </div>
            <el-table :data="changedReport.chapters" size="small" max-height="560"
              :row-class-name="changedRowClass">
              <el-table-column label="已替换" width="76">
                <template #default="{ row }">
                  <el-checkbox :model-value="row.replaced"
                    :aria-label="`第${row.chapter_number}章已在后台替换`"
                    @change="(v: any) => toggleReplaced(row, !!v)" />
                </template>
              </el-table-column>
              <el-table-column label="章节" min-width="220">
                <template #default="{ row }">
                  第{{ row.chapter_number }}章《{{ row.title }}》
                </template>
              </el-table-column>
              <el-table-column label="润色版" width="90">
                <template #default="{ row }">v{{ row.version_number }}</template>
              </el-table-column>
              <el-table-column label="效果分级" min-width="210">
                <template #default="{ row }">
                  <el-tag :type="gradeTagType(row)" size="small">
                    {{ row.effect_grade_label || '效果未知' }}</el-tag>
                  <span class="effect-text">{{ changedEffectText(row) }}</span>
                  <span v-if="row.effect_grade === 'worse' && !row.rolled_back"
                    class="worse-advice">建议不替换</span>
                  <el-tag v-if="row.rolled_back" type="info" size="small">已回滚原版</el-tag>
                </template>
              </el-table-column>
              <el-table-column label="后台替换" width="130">
                <template #default="{ row }">
                  <el-tag v-if="row.rolled_back && !row.needs_platform_replace" type="info" size="small">无需替换</el-tag>
                  <el-tag v-else-if="row.replaced" type="success" size="small">已替换</el-tag>
                  <el-tag v-else-if="row.effect_grade === 'worse'" type="danger" size="small">不建议替换</el-tag>
                  <el-tag v-else-if="row.needs_platform_replace" type="warning" size="small">需去后台替换</el-tag>
                  <el-tag v-else type="info" size="small">未标记已发布</el-tag>
                </template>
              </el-table-column>
              <el-table-column label="操作" width="230">
                <template #default="{ row }">
                  <el-button v-if="!row.rolled_back" size="small"
                    @click="copyPolished(row)">复制润色正文</el-button>
                  <el-button v-if="row.can_rollback_original" size="small"
                    type="danger" plain @click="rollbackOriginal(row)">
                    一键回滚原版 v{{ row.original_version }}</el-button>
                </template>
              </el-table-column>
            </el-table>
            <p class="field-note">{{ changedReport.note }}</p>
          </section>

          <!-- 签约前清单：模式/字数/封面简介/重复标题/已替换进度 -->
          <section v-if="signingChecklist" class="detemplate-box signing-box">
            <div class="section-head">
              <div>
                <h3>签约前清单 · {{ signingChecklist.mode_label }}</h3>
                <p>{{ signingChecklist.advice }}</p>
              </div>
              <el-tag :type="signingChecklist.ready ? 'success' : 'warning'">
                {{ signingChecklist.ready ? '可尝试申请' : `还差 ${signingChecklist.blockers.length} 项` }}
              </el-tag>
            </div>
            <div class="check-grid">
              <div v-for="item in signingChecklist.items" :key="item.key" class="check-card"
                :class="item.ok ? 'is-ok' : 'is-warn'">
                <span class="check-dot" />
                <div>
                  <div class="check-title">
                    <span>{{ item.label }}</span>
                    <el-tag size="small" :type="item.ok ? 'success' : 'warning'">
                      {{ item.ok ? '通过' : '未过' }}</el-tag>
                  </div>
                  <p>{{ item.detail }}</p>
                </div>
              </div>
            </div>
            <div class="changed-actions">
              <el-button type="primary" plain :loading="metaGenerating"
                @click="generateMetaCandidates">
                生成书名/简介候选+封面提示词</el-button>
              <el-button @click="loadSigningChecklist">刷新清单</el-button>
            </div>
            <template v-if="signingChecklist.meta_candidates">
              <p class="field-note">书名候选（点复制）：</p>
              <div class="grade-strip">
                <el-tag v-for="t in signingChecklist.meta_candidates.title_candidates"
                  :key="t" class="copy-tag" @click="copyCandidate(t)">《{{ t }}》</el-tag>
              </div>
              <p class="field-note">简介候选：</p>
              <p v-for="(d, i) in signingChecklist.meta_candidates.description_candidates"
                :key="i" class="candidate-desc" @click="copyCandidate(d)">
                {{ i + 1 }}. {{ d }}（点复制）</p>
              <p class="field-note">封面提示词（点复制，粘贴生图工具）：</p>
              <p class="candidate-desc"
                @click="copyCandidate(signingChecklist.meta_candidates.cover_prompt)">
                {{ signingChecklist.meta_candidates.cover_prompt }}</p>
            </template>
          </section>

          <template v-if="precheck">
            <!-- 就绪度大卡：结论一眼可见，非绿绝不显示「预检通过」 -->
            <section v-if="readiness" class="readiness-hero" :class="`is-${readiness.level}`">
              <div class="score-ring" :aria-label="`签约就绪度${readiness.score}分`">
                <svg viewBox="0 0 84 84" role="img">
                  <circle class="ring-track" cx="42" cy="42" r="34" />
                  <circle class="ring-value" cx="42" cy="42" r="34"
                    :stroke-dasharray="scoreRing.dash" />
                </svg>
                <div class="score-center">
                  <strong>{{ readiness.score }}</strong>
                  <span>文本风险指标</span>
                </div>
              </div>
              <div class="readiness-main">
                <div class="readiness-title-row">
                  <h3>签约就绪度（文本风险指标，非官方评分）· {{ readinessLamp }}</h3>
                  <el-tag :type="readiness.level === 'green' ? 'success' : readiness.level === 'yellow' ? 'warning' : 'danger'">
                    {{ readiness.label }}
                  </el-tag>
                  <el-tag :type="hardIssueCount ? 'danger' : 'success'">
                    硬伤 {{ hardIssueCount }} 处{{ hardIssueCount ? '（分数不含硬伤扣分）' : '' }}
                  </el-tag>
                </div>
                <p class="readiness-conclusion">{{ precheckConclusion.title }}</p>
                <p class="scan-meta">{{ scanMetaText }}</p>
                <p class="readiness-advice">{{ readiness.advice }}</p>
                <details class="disclaimer">
                  <summary>预检说明</summary>
                  <p>{{ readiness.disclaimer }}</p>
                </details>
              </div>
            </section>
            <el-alert v-else :closable="false" type="error" :title="precheckConclusion.title" />

            <!-- 硬伤清单置顶：英文句/重复事件/人物复活逐条列，不埋检查卡片 -->
            <section class="precheck-section hard-issues-section"
              :class="hardIssueCount ? 'has-hard' : 'no-hard'">
              <div class="section-head compact">
                <h3>硬伤清单（{{ hardIssueCount }}处）</h3>
                <span>{{ scanMetaText }}</span>
              </div>
              <p v-if="precheck.character_scan?.status === 'not_checked'"
                class="hard-issue-note is-warn">
                {{ precheck.character_scan.note }}
              </p>
              <p v-if="!hardIssues.length" class="hard-issue-note">
                已按新门禁扫描全部有正文章节，未见英文整句、重复事件、人物被捕复活等硬伤。
              </p>
              <div v-else class="hard-issue-list">
                <article v-for="(issue, i) in hardIssues" :key="i" class="hard-issue-row">
                  <span class="chapter-chip">
                    {{ (issue.chapters?.length ? issue.chapters : [issue.chapter_number])
                      .map((n: any) => `第${n}章`).join('、') }}
                  </span>
                  <el-tag size="small" type="danger">{{ issue.type }}</el-tag>
                  <div class="hard-issue-body">
                    <p class="hard-issue-evidence">{{ issue.evidence }}</p>
                    <p v-if="issue.suggestion" class="hard-issue-suggestion">
                      处理：{{ issue.suggestion }}
                    </p>
                  </div>
                </article>
              </div>
            </section>

            <div v-if="readiness" class="metric-grid">
              <div v-for="m in readinessMetrics" :key="m.label" class="metric-card" :class="`is-${m.level}`">
                <span class="metric-label">{{ m.label }}</span>
                <strong>{{ m.value }}</strong>
                <span class="metric-hint">{{ m.hint }}</span>
              </div>
            </div>
            <div v-if="(readiness?.score_breakdown || []).length" class="breakdown-strip">
              <span class="breakdown-title">扣分明细</span>
              <el-tag v-for="b in readiness.score_breakdown" :key="b.key" effect="plain"
                :type="b.deduct >= 10 ? 'danger' : b.deduct >= 4 ? 'warning' : 'success'">
                {{ b.label }} -{{ b.deduct }}/{{ b.max_deduct }}
              </el-tag>
            </div>
            <div v-if="(detemplateTask?.result?.score_delta_breakdown || []).length" class="breakdown-strip">
              <span class="breakdown-title">润色分数变化</span>
              <el-tag v-for="b in detemplateTask.result.score_delta_breakdown" :key="b.key" effect="plain"
                :type="b.score_delta > 0 ? 'success' : b.score_delta < 0 ? 'danger' : 'info'">
                {{ b.label }} {{ b.score_delta > 0 ? '+' : '' }}{{ b.score_delta }}
              </el-tag>
            </div>
            <div v-if="(readiness?.worst_chapters || []).length" class="worst-strip">
              <span>AI味最重</span>
              <el-tag v-for="w in readiness.worst_chapters" :key="w.chapter_number"
                type="warning" effect="plain">
                第{{ w.chapter_number }}章 · 风险{{ w.risk_score }}
              </el-tag>
              <el-button size="small" type="primary" plain
                :loading="detemplateStarting"
                :disabled="detemplateRunning && !detemplateTask?.paused"
                @click="startWorstPolish">
                定向润色这{{ readiness.worst_chapters.length }}章</el-button>
            </div>

            <section v-if="(readiness?.book_diagnosis?.items || []).length" class="precheck-section">
              <div class="section-head compact">
                <h3>全书质量诊断（A–H）</h3>
                <span>确定性文本风险指标，非语义判定、非官方评分</span>
              </div>
              <p class="readiness-advice">{{ readiness.book_diagnosis.ai_flavor_note }}；外部原创性：{{ readiness.book_diagnosis.external_originality?.status }}——{{ readiness.book_diagnosis.external_originality?.note }}</p>
              <p v-if="readiness.opening_benchmark" class="readiness-advice">
                同题材开篇基准：{{ readiness.opening_benchmark.note }}
                <template v-if="(readiness.opening_benchmark.gaps || []).length">差距：{{ readiness.opening_benchmark.gaps.join('；') }}</template>
              </p>
              <details v-if="(readiness.semantic_diagnosis || []).length" class="evidence-fold">
                <summary>语义诊断逐章证据（{{ readiness.semantic_diagnosis.length }}章）</summary>
                <p v-for="d in readiness.semantic_diagnosis" :key="d.chapter_number">
                  第{{ d.chapter_number }}章：{{ d.findings.map((f: any) => `${f.category}「${f.evidence}」${f.interpretation}`).join('；') }}
                </p>
              </details>
              <div class="fix-grid">
                <article v-for="d in readiness.book_diagnosis.items" :key="d.key" class="fix-card">
                  <div class="fix-head">
                    <el-tag size="small" :type="d.grade === '较好' ? 'success' : d.grade === '中等' ? 'warning' : d.grade === '无法充分判断' ? 'info' : 'danger'">{{ d.grade }}</el-tag>
                    <h4>{{ d.label }}</h4>
                  </div>
                  <p class="fix-action">{{ d.suggestion }}</p>
                  <p v-if="(d.chapters || []).length">涉及章节：{{ d.chapters.join('、') }}</p>
                  <details class="evidence-fold">
                    <summary>证据、来源与局限</summary>
                    <p>{{ d.evidence }}</p>
                    <p>数据来源：{{ d.data_source }}；方法：{{ d.method }}；局限：{{ d.limitations }}；判断充分性：{{ d.sufficiency }}；需模型复审：{{ d.needs_model ? '是' : '否' }}；需人工：{{ d.needs_human ? '是' : '否' }}</p>
                    <p>{{ d.impact }}；自动可改：{{ d.auto_fixable }}；须人工：{{ d.manual_needed }}</p>
                  </details>
                </article>
              </div>
            </section>

            <section v-if="(readiness?.fixes || []).length" class="precheck-section">
              <div class="section-head compact">
                <h3>修改清单</h3>
                <span>{{ readiness.fixes.length }} 项 · 按优先级</span>
              </div>
              <div class="fix-grid">
                <article v-for="(f, i) in readiness.fixes" :key="i" class="fix-card">
                  <div class="fix-head">
                    <el-tag size="small" :type="f.priority === 1 ? 'danger' : 'warning'">
                      优先级{{ f.priority }}
                    </el-tag>
                    <h4>{{ fixTitle(f) }}</h4>
                  </div>
                  <p class="fix-action">{{ f.action }}</p>
                  <details class="evidence-fold">
                    <summary>查看证据</summary>
                    <p>{{ f.detail }}</p>
                  </details>
                </article>
              </div>
            </section>

            <section class="precheck-section">
              <div class="section-head compact">
                <h3>硬伤检查</h3>
                <span>{{ hardCheckItems.filter((i: any) => i.ok).length }}/{{ hardCheckItems.length }} 通过</span>
              </div>
              <div class="check-grid">
                <div v-for="item in hardCheckItems" :key="item.key" class="check-card"
                  :class="item.ok ? 'is-ok' : item.level === 'warning' ? 'is-warn' : 'is-bad'">
                  <span class="check-dot" />
                  <div>
                    <div class="check-title">
                      <span>{{ item.label }}</span>
                      <el-tag size="small" :type="item.ok ? 'success' : item.level === 'warning' ? 'warning' : 'danger'">
                        {{ item.ok ? '通过' : item.level === 'warning' ? '警告' : '不通过' }}
                      </el-tag>
                    </div>
                    <p>{{ item.detail }}</p>
                  </div>
                </div>
              </div>
            </section>

            <section v-if="renameRows.length" class="precheck-section">
              <div class="section-head compact"><h3>重复标题改名建议</h3><span>保留最早章</span></div>
              <div class="rename-list">
                <div v-for="row in renameRows" :key="row.chapter_id" class="rename-row">
                  <span class="chapter-chip">第{{ row.chapter_number }}章</span>
                  <div class="rename-titles">
                    <span>{{ row.old_title }}</span>
                    <span class="rename-arrow">→</span>
                    <strong>{{ row.suggested_title }}</strong>
                  </div>
                  <span v-if="row.published" class="muted">已发布，去番茄后台改</span>
                  <el-button v-else size="small" type="primary" text
                    :loading="renamingId === row.chapter_id" :disabled="!!renamingId"
                    @click="doRename(row)">按建议改名</el-button>
                </div>
              </div>
            </section>

            <section v-if="(precheck.repair_suggestions || []).length" class="precheck-section">
              <div class="section-head compact"><h3>修复提示</h3><span>{{ precheck.repair_suggestions.length }} 处</span></div>
              <div class="fix-grid">
                <article v-for="(row, i) in precheck.repair_suggestions" :key="i" class="fix-card">
                  <div class="fix-head">
                    <span class="chapter-chip">第{{ row.chapter_number }}章</span>
                    <h4>{{ row.kind === 'plot_repeat' ? '情节重复' : '待修复' }}</h4>
                  </div>
                  <p class="fix-action">{{ row.action }}</p>
                  <details class="evidence-fold">
                    <summary>查看证据</summary>
                    <p>{{ row.detail }}</p>
                  </details>
                </article>
              </div>
            </section>
          </template>
          <EmptyHint v-else text="选项目后点全书扫描：签约就绪度、AI味/模板化、开篇钩子、重复标题、情节重复一次查清；红灯别浪费签约机会" />
        </div>
      </el-tab-pane>

      <el-tab-pane label="发布记录" name="records">
        <div class="nf-card">
          <div class="toolbar">
            <el-tag
              v-for="(n, s) in recordStatusCounts"
              :key="s"
              :type="stateTag(String(s))"
              effect="plain"
              class="nf-filter-tag"
              :class="{ 'is-selected': recordFilter.status === String(s) }"
              @click="toggleRecordStatus(String(s))"
            >
              {{ labelOf(STATUS_LABELS, String(s)) }} ({{ n }})
            </el-tag>
            <el-select v-model="recordFilter.project_id" placeholder="项目（空=全部）" clearable filterable style="width: 240px" @change="reloadRecords">
              <el-option v-for="p in store.projects" :key="p._id" :label="p.name" :value="p._id" />
            </el-select>
            <el-select v-model="recordFilter.status" placeholder="状态" clearable style="width: 180px" @change="reloadRecords">
              <el-option v-for="s in ['PUBLISH_PENDING', 'PUBLISHED', 'FAILED']" :key="s" :label="labelOf(STATUS_LABELS, s)" :value="s" />
            </el-select>
            <el-button type="primary" @click="reloadRecords">查询</el-button>
          </div>
          <el-table :data="records" v-loading="loading" empty-text="暂无发布记录">
            <el-table-column label="章节" min-width="170" show-overflow-tooltip>
              <template #default="{ row }">
                第{{ row.chapter_number ?? '—' }}章
                <div class="text-muted">{{ row.project_name || '未关联项目' }}</div>
              </template>
            </el-table-column>
            <el-table-column label="所属卷" width="170" show-overflow-tooltip>
              <template #default="{ row }">{{ row.volume_display_name || '未分卷' }}</template>
            </el-table-column>
            <el-table-column label="状态" width="170">
              <template #default="{ row }"><StatusTag :value="row.status" /></template>
            </el-table-column>
            <el-table-column label="标题" min-width="170" show-overflow-tooltip>
              <template #default="{ row }">{{ row.title || row.chapter_title || '—' }}</template>
            </el-table-column>
            <el-table-column label="发布 URL" min-width="180" show-overflow-tooltip>
              <template #default="{ row }">
                <a v-if="recordUrl(row)" :href="recordUrl(row)" target="_blank" rel="noopener noreferrer" style="color: #409eff">{{ recordUrl(row) }}</a>
                <span v-else class="text-muted">—</span>
              </template>
            </el-table-column>
            <el-table-column label="失败原因" min-width="200" show-overflow-tooltip>
              <template #default="{ row }">{{ row.failure_reason || '—' }}</template>
            </el-table-column>
            <el-table-column label="元数据模型" min-width="200">
              <template #default="{ row }"><ModelBadge :source="row" :fields="['meta_attribution', 'model_attribution', 'publishing_attribution']" /></template>
            </el-table-column>
            <el-table-column label="更新时间" width="165">
              <template #default="{ row }">{{ fmtTime(row.updated_at || row.created_at) }}</template>
            </el-table-column>
            <el-table-column label="操作" width="270" fixed="right">
              <template #default="{ row }">
                <el-button size="small" type="primary" text @click="copyChapter(row)">复制正文</el-button>
              <el-button size="small" type="success" text @click="openMarkPublished(row)">回填已发布</el-button>
                <el-button size="small" type="warning" text @click="openMarkFailed(row)">记录失败</el-button>
              </template>
            </el-table-column>
          </el-table>
          <Pager v-model:page="recPage" v-model:page-size="recPageSize" :total="recTotal" @change="loadRecords" />
        </div>
      </el-tab-pane>
    </el-tabs>

    <!-- 准备发布包 -->
    <el-dialog v-model="prepareVisible" title="生成发布包" width="min(520px, 94vw)">
      <el-form label-width="100px">
        <el-form-item label="选择项目" required>
          <el-select v-model="prepareProjectId" filterable>
            <el-option v-for="p in store.projects" :key="p._id" :label="p.name" :value="p._id" />
          </el-select>
        </el-form-item>
      </el-form>
      <div class="text-muted">将对已归档章节执行发布前检查并生成发布包，记录保持待发布状态。</div>
      <template #footer>
        <el-button @click="prepareVisible = false">取消</el-button>
        <el-button type="primary" :loading="preparing" @click="doPrepare">生成</el-button>
      </template>
    </el-dialog>

    <!-- 任务详情 -->
    <el-dialog v-model="jobVisible" title="发布任务详情" width="min(860px, 94vw)">
      <div v-loading="jobLoading">
        <template v-if="jobDetail">
          <el-descriptions :column="2" border size="small">
            <el-descriptions-item label="状态"><StatusTag :value="jobDetail.status" /></el-descriptions-item>
            <el-descriptions-item label="章节数">{{ (jobDetail.records || []).length }}</el-descriptions-item>
            <el-descriptions-item label="包路径" :span="2">{{ jobDetail.package_path || '尚未生成' }}</el-descriptions-item>
            <el-descriptions-item label="元数据模型" :span="2">
              <ModelBadge :source="jobDetail" :fields="['meta_attribution', 'model_attribution', 'publishing_attribution']" show-missing />
            </el-descriptions-item>
            <el-descriptions-item label="创建时间">{{ fmtTime(jobDetail.created_at) }}</el-descriptions-item>
            <el-descriptions-item label="更新时间">{{ fmtTime(jobDetail.updated_at) }}</el-descriptions-item>
          </el-descriptions>
          <div class="nf-card-title mt-12">章节发布记录（按卷分组）</div>
          <template v-for="g in jobRecordGroups" :key="g.name">
            <div class="nf-card-title mt-12">
              <span>{{ g.name }}</span>
              <el-button size="small" text type="primary" @click="copyVolumeName(g)">复制卷名</el-button>
            </div>
            <el-table :data="g.records" size="small" max-height="320">
              <el-table-column label="章" width="70" prop="chapter_number" />
              <el-table-column label="状态" width="160">
                <template #default="{ row }"><StatusTag :value="row.status" /></template>
              </el-table-column>
              <el-table-column label="标题" min-width="180" show-overflow-tooltip>
                <template #default="{ row }">{{ row.title || row.chapter_title || '—' }}</template>
              </el-table-column>
              <el-table-column label="URL" min-width="180" show-overflow-tooltip>
                <template #default="{ row }">
                  <a v-if="recordUrl(row)" :href="recordUrl(row)" target="_blank" rel="noopener noreferrer" style="color: #409eff">{{ recordUrl(row) }}</a>
                  <span v-else>—</span>
                </template>
              </el-table-column>
            </el-table>
          </template>
          <EmptyHint v-if="!jobRecordGroups.length" text="暂无发布记录" />
        </template>
      </div>
    </el-dialog>

    <!-- 发布包 -->
    <el-dialog v-model="pkgVisible" title="发布包内容" width="min(900px, 94vw)">
      <div v-loading="pkgLoading">
        <template v-if="pkg">
          <div class="notice-banner">{{ pkg.note || '自动发布不可用，需人工在官方作者后台发布。' }}</div>
          <el-descriptions :column="2" border size="small" style="margin-bottom: 12px">
            <el-descriptions-item label="元数据生成模型" :span="2">
              <ModelBadge :source="pkg" :fields="['meta_attribution', 'model_attribution', 'publishing_attribution']" show-missing />
            </el-descriptions-item>
            <el-descriptions-item label="元数据">
              <JsonBlock :value="omitAttribution(pkg.meta || {})" />
            </el-descriptions-item>
            <el-descriptions-item label="检查结果">
              <JsonBlock :value="pkg.checks || {}" />
            </el-descriptions-item>
          </el-descriptions>
          <div class="nf-card-title">分卷（番茄后台按卷建卷）</div>
          <el-table :data="pkg.manifest?.volumes || pkg.meta?.volumes || []" size="small">
            <el-table-column label="卷" min-width="200">
              <template #default="{ row }">{{ row.display_name || '未分卷' }}</template>
            </el-table-column>
            <el-table-column label="章范围" width="160">
              <template #default="{ row }">{{ row.start_chapter ? `第${row.start_chapter}-${row.end_chapter || '…'}章` : '范围待补' }}</template>
            </el-table-column>
            <el-table-column label="本包章节" min-width="160">
              <template #default="{ row }">{{ (row.chapter_numbers || []).join('、') || '—' }}</template>
            </el-table-column>
            <el-table-column label="操作" width="110">
              <template #default="{ row }">
                <el-button size="small" text type="primary" @click="copyVolumeName({ name: row.display_name, title: row.title, number: row.number })">复制卷名</el-button>
              </template>
            </el-table-column>
          </el-table>
          <div class="nf-card-title mt-12">发布清单</div>
          <JsonBlock :value="omitAttribution(pkg.manifest || {})" />
          <template v-if="(pkg.manifest?.chapters || pkg.chapters || []).some((c: any) => c.model_attribution)">
            <div class="nf-card-title mt-12">各章写作模型</div>
            <el-table :data="pkg.manifest?.chapters || pkg.chapters || []" size="small" max-height="240">
              <el-table-column label="章" width="80">
                <template #default="{ row }">第{{ row.chapter_number ?? '—' }}章</template>
              </el-table-column>
              <el-table-column label="标题" min-width="180" show-overflow-tooltip>
                <template #default="{ row }">{{ row.title || '—' }}</template>
              </el-table-column>
              <el-table-column label="写作模型" min-width="210">
                <template #default="{ row }"><ModelBadge :source="row" show-missing /></template>
              </el-table-column>
            </el-table>
          </template>
          <div class="nf-card-title mt-12">文件列表（{{ (pkg.files || []).length }}）</div>
          <el-table :data="pkg.files || []" size="small" max-height="220">
            <el-table-column label="路径" prop="path" min-width="300" />
            <el-table-column label="大小(字节)" width="130" prop="size" />
          </el-table>
          <div class="nf-card-title mt-12">publish_info.md</div>
          <div class="nf-prose">{{ pkg.publish_info || '暂无内容' }}</div>
        </template>
      </div>
    </el-dialog>

    <!-- 回填已发布 -->
    <el-dialog v-model="markPubVisible" title="回填已发布结果" width="min(560px, 94vw)">
      <el-form label-width="110px">
        <el-form-item label="发布结果">
          <el-input v-model="markPubForm.result" placeholder="如：已发布、部分发布" />
        </el-form-item>
        <el-form-item label="发布 URL">
          <el-input v-model="markPubForm.url" placeholder="官方作品页链接（可留空）" />
        </el-form-item>
      </el-form>
      <template #footer>
        <el-button @click="markPubVisible = false">取消</el-button>
        <el-button type="primary" :loading="marking" @click="doMarkPublished">提交</el-button>
      </template>
    </el-dialog>

    <!-- 记录失败 -->
    <el-dialog v-model="markFailVisible" title="记录发布失败" width="min(560px, 94vw)">
      <el-form label-width="110px">
        <el-form-item label="失败原因" required>
          <el-input v-model="markFailForm.failure_reason" type="textarea" :rows="4" />
        </el-form-item>
      </el-form>
      <template #footer>
        <el-button @click="markFailVisible = false">取消</el-button>
        <el-button type="primary" :loading="marking" @click="doMarkFailed">提交</el-button>
      </template>
    </el-dialog>

  </div>
</template>

<script setup lang="ts">
import { computed, onMounted, onUnmounted, reactive, ref, watch } from 'vue'
import { ElMessage, ElMessageBox } from 'element-plus'
import { get, post, downloadBlob } from '../api'
import { fmtTime, itemsOf, publishText } from '../format'
import { labelOf, STATUS_LABELS } from '../labels'
import { copyText } from '../clipboard'
import store from '../store'
import PageHeader from '../components/PageHeader.vue'
import Pager from '../components/Pager.vue'
import StatusTag from '../components/StatusTag.vue'
import EmptyHint from '../components/EmptyHint.vue'
import JsonBlock from '../components/JsonBlock.vue'
import ModelBadge from '../components/ModelBadge.vue'
import { omitAttribution } from '../modelAttribution'

const loading = ref(false)
const tab = ref('jobs')

const jobs = ref<any[]>([])
const jobPage = ref(1)
const jobPageSize = ref(10)
const jobTotal = ref(0)
const jobFilter = reactive({ project_id: '', status: '' })

const records = ref<any[]>([])
const recPage = ref(1)
const recPageSize = ref(15)
const recTotal = ref(0)
const recordStatusCounts = ref<Record<string, number>>({})
const recordFilter = reactive({ project_id: '', status: '' })

const preparing = ref(false)
const prepareVisible = ref(false)
const prepareProjectId = ref('')

const jobVisible = ref(false)
const jobLoading = ref(false)
const jobDetail = ref<any>(null)

const pkgVisible = ref(false)
const pkgLoading = ref(false)
const pkg = ref<any>(null)

const downloading = ref('')

const markPubVisible = ref(false)
const markFailVisible = ref(false)
const marking = ref(false)
const markTarget = ref<any>(null)
const markPubForm = reactive({ result: '', url: '' })
const markFailForm = reactive({ failure_reason: '' })

const precheckProjectId = ref('')
const precheck = ref<any>(null)
const prechecking = ref(false)
const precheckFinished = ref('')
const signingMode = ref('semi_serial')
const fixingTitles = ref(false)
const renameRows = computed(() => (precheck.value?.duplicate_title_groups || [])
  .flatMap((g: any) => g.rename_suggestions || []))
// 签约项置顶（旧数据排最后会被表格滚动藏住，前端再兜底排一次）
const sortedPrecheckItems = computed(() => {
  const items = [...(precheck.value?.items || [])]
  return items.sort((a: any, b: any) =>
    (a.key === 'signing_readiness' ? 0 : 1) - (b.key === 'signing_readiness' ? 0 : 1))
})
// 总标题以签约就绪度为准：非绿绝不显示「预检通过」（后端 conclusion 优先，旧数据前端推导）
const precheckConclusion = computed(() => {
  const p = precheck.value || {}
  if (p.conclusion?.title) return p.conclusion
  const r = p.signing_readiness || {}
  const hardPassed = p.hard_passed ?? !(p.items || []).some(
    (i: any) => !i.ok && i.level === 'error')
  const lamp = r.level === 'green' ? '绿灯' : r.level === 'yellow' ? '黄灯' : '红灯'
  if (!hardPassed) {
    return { level: 'red', title: `预检未通过：有硬伤不合格项，签约就绪度${lamp}（${r.score ?? 0}分，${r.label || '未就绪'}）` }
  }
  if (r.level === 'yellow') {
    return { level: 'yellow', title: `硬伤检查通过，但签约就绪度黄灯（${r.score}分，${r.label}）：改完再申请，别浪费签约机会` }
  }
  if (r.level !== 'green') {
    return { level: 'red', title: `硬伤检查通过，但签约就绪度红灯（${r.score ?? 0}分，${r.label || '未就绪'}）：别申请，先按修改清单整改` }
  }
  return { level: 'green', title: `硬伤检查通过，文本风险指标绿灯（${r.score}分，${r.label}；非官方评分，不保证过审）` }
})
const readiness = computed(() => precheck.value?.signing_readiness || null)
// 硬伤清单与扫描信息：确认跑的是新规则（扫描时间/章数/规则版本）
const hardIssues = computed<any[]>(() => precheck.value?.hard_issues || [])
const hardIssueCount = computed(() =>
  precheck.value?.hard_issue_count ?? hardIssues.value.length)
const scanMetaText = computed(() => {
  const p = precheck.value || {}
  const scanned = p.scanned_chapter_count ?? p.chapter_count ?? 0
  const total = p.total_chapter_count ?? scanned
  const at = p.scanned_at ? new Date(p.scanned_at) : null
  const when = at && !Number.isNaN(at.getTime())
    ? at.toLocaleString('zh-CN', { hour12: false }) : '未记录'
  return `已扫描 ${scanned}/${total} 章（全部有正文，不限状态）`
    + ` · 扫描时间 ${when} · 规则版本 ${p.gate_version || '未记录'}`
})
const readinessLamp = computed(() => readiness.value?.level === 'green' ? '绿灯'
  : readiness.value?.level === 'yellow' ? '黄灯' : '红灯')
const scoreRing = computed(() => {
  const score = Math.max(0, Math.min(100, Number(readiness.value?.score || 0)))
  const c = 2 * Math.PI * 34
  return { dash: `${(score / 100) * c} ${c}` }
})
const readinessMetrics = computed(() => {
  const r = readiness.value || {}
  const fp = r.structure_fingerprint || {}
  const openingDups = (r.structure?.opening_duplicates || [])
    .reduce((n: number, g: any) => n + (g.chapters?.length || 0), 0)
  const pct = (v: any) => v == null ? '—' : `${Math.round(Number(v) * 100)}%`
  return [
    { label: 'AI味风险', value: r.ai_flavor ? `${r.ai_flavor.risk_score}分` : '—',
      hint: r.ai_flavor?.level === 'red' ? '风险高' : r.ai_flavor?.level === 'yellow' ? '中等' : '较低',
      level: r.ai_flavor?.level || 'green' },
    { label: '开篇专项', value: r.opening ? `${r.opening.score}分` : '—',
      hint: r.opening?.level === 'green' ? '钩子达标' : '需加强', level: r.opening?.level || 'green' },
    { label: '结构同构', value: pct(fp.same_structure_ratio),
      hint: fp.dominant_type ? `主骨架「${fp.dominant_type}」` : '未分类',
      level: (fp.same_structure_ratio || 0) >= 0.7 ? 'red' : (fp.same_structure_ratio || 0) >= 0.4 ? 'yellow' : 'green' },
    { label: '章首雷同', value: `${openingDups}章`,
      hint: openingDups ? '同句式开场' : '无明显雷同',
      level: openingDups >= 8 ? 'red' : openingDups >= 3 ? 'yellow' : 'green' },
  ]
})
const hardCheckItems = computed(() => sortedPrecheckItems.value
  .filter((i: any) => i.key !== 'signing_readiness'))
const FIX_TITLES: Record<string, string> = {
  ai_flavor: 'AI味 / 模板化', opening: '开篇钩子', structure: '章首章末雷同',
  same_structure: '全书结构同构', duplicate_title: '重复标题', plot_repeat: '情节重复',
  completeness: '完结完整度', innovation: '创新度', synopsis_style: '梗概式叙事', water: '注水/空洞',
}
function fixTitle(f: any) { return FIX_TITLES[f?.kind] || '待修改项' }
const renamingId = ref('')
// 去模板化批量润色
const detemplateScope = ref('all')
const detemplateRounds = ref(2)
const detemplateCostCap = ref(0)
const detemplateModelId = ref('')
const detemplateModels = ref<any[]>([])
const detemplateEstimate = ref<any>(null)
const detemplateEstimating = ref(false)
const detemplateStarting = ref(false)
const detemplateTask = ref<any>(null)
let detemplateTimer: any = null
const detemplateRunning = computed(() =>
  ['PENDING', 'RUNNING', 'REVIEWING', 'REVISING'].includes(detemplateTask.value?.status))
const detemplateDetail = computed(() => detemplateTask.value?.checkpoint?.progress_detail || null)
const detemplatePercent = computed(() => {
  const d = detemplateDetail.value
  if (d?.percent != null) return Math.min(100, Number(d.percent) || 0)
  if (d?.total_in_round) {
    return Math.round(900 * ((d.round - 1) + d.done_in_round / d.total_in_round)
      / Math.max(1, d.max_rounds)) / 10
  }
  return Math.min(100, Number(detemplateTask.value?.progress) || 0)
})
const nowTick = ref(Date.now())
let tickTimer: any = null
const currentElapsedSeconds = computed(() => {
  const d = detemplateDetail.value
  if (!d?.current_started_at) return Number(d?.current_elapsed_seconds) || 0
  return Math.max(0, Math.floor((nowTick.value - Date.parse(d.current_started_at)) / 1000))
})
function fmtDuration(sec: any) {
  const n = Math.max(0, Math.round(Number(sec) || 0))
  if (n < 60) return `${n}秒`
  const m = Math.floor(n / 60)
  return m < 60 ? `${m}分${n % 60}秒` : `${Math.floor(m / 60)}小时${m % 60}分`
}
function detemplatePayload() {
  return { scope: detemplateScope.value, max_rounds: detemplateRounds.value,
           cost_cap: detemplateCostCap.value || 0,
           model_id: detemplateModelId.value || null,
           signing_mode: signingMode.value }
}
async function loadDetemplateModels() {
  try {
    const data: any = await get('/api/models')
    detemplateModels.value = (data?.items || []).filter((m: any) => m.enabled !== false)
  } catch (e) { /* 拦截器已提示 */ }
}
async function estimateDetemplate() {
  if (!precheckProjectId.value) { ElMessage.warning('先选择项目'); return }
  detemplateEstimating.value = true
  try {
    detemplateEstimate.value = await post(
      `/api/publishing/projects/${precheckProjectId.value}/detemplate/estimate`,
      detemplatePayload())
  } catch (e) { /* 拦截器已提示 */ }
  finally { detemplateEstimating.value = false }
}
// 润色进度轮询守卫：silent 不弹窗、防重入（上一请求未回不发下一轮）、
// 连续失败达上限停轮询并提示一次、序号+项目双校验丢弃切项目后的旧响应
const DETEMPLATE_POLL_MAX_FAILURES = 5
let detemplateInFlight = false
let detemplateFailures = 0
let detemplateSeq = 0
function stopDetemplatePoll() {
  if (detemplateTimer) { clearInterval(detemplateTimer); detemplateTimer = null }
}
function startDetemplatePoll() {
  if (detemplateTimer) return
  detemplateTimer = setInterval(() => { void pollDetemplate() }, 3000)
}
async function pollDetemplate() {
  if (detemplateInFlight) return
  const ok = await loadDetemplateLatest({ silent: true })
  if (!ok) {
    detemplateFailures += 1
    if (detemplateFailures >= DETEMPLATE_POLL_MAX_FAILURES) {
      stopDetemplatePoll()
      ElMessage.warning('润色进度自动刷新连续失败，已停止轮询，请检查后端后刷新页面重试')
    }
    return
  }
  detemplateFailures = 0
  if (!detemplateRunning.value) {
    stopDetemplatePoll()
    doPrecheck(); loadChangedChapters()
  }
}
async function loadDetemplateLatest(opts: { silent?: boolean } = {}): Promise<boolean> {
  const pid = precheckProjectId.value
  if (!pid) return false
  const seq = ++detemplateSeq
  detemplateInFlight = true
  try {
    const data: any = await get(
      `/api/publishing/projects/${pid}/detemplate/latest`,
      undefined, { silent: !!opts.silent })
    if (seq !== detemplateSeq || pid !== precheckProjectId.value) return true
    detemplateTask.value = data
    if (detemplateRunning.value) startDetemplatePoll()
    return true
  } catch (e) {
    return false // 非 silent 时拦截器已提示；轮询 silent 靠失败上限收尾
  } finally {
    if (seq === detemplateSeq) detemplateInFlight = false
  }
}
function clearDetemplateState() {
  stopDetemplatePoll()
  detemplateSeq += 1 // 在途旧项目响应回来即丢弃
  detemplateInFlight = false
  detemplateFailures = 0
  detemplateTask.value = null
  detemplateEstimate.value = null
  changedReport.value = null
}
function onPrecheckProjectChange() {
  clearDetemplateState()
  precheck.value = null
  if (precheckProjectId.value) {
    loadDetemplateLatest()
    loadChangedChapters()
  }
}
async function startDetemplate() {
  if (!precheckProjectId.value) { ElMessage.warning('先选择项目'); return }
  if (!detemplateEstimate.value) await estimateDetemplate()
  const est = detemplateEstimate.value
  try {
    await ElMessageBox.confirm(
      `将润色${est?.chapter_count ?? ''}章（含已发布${est?.published_count ?? 0}章，落新版本、需去番茄后台替换），`
      + `最多${detemplateRounds.value}轮，未达绿灯自动针对性再润；`
      + (est?.priced ? `预估约${est.estimated_cost}元，` : '模型未配单价估不出金额，')
      + (detemplateCostCap.value ? `费用上限${detemplateCostCap.value}元。` : '未设费用上限。')
      + '进度可暂停续跑，单章失败跳过。确认开始？',
      '开始去模板化批量润色',
      { type: 'warning', confirmButtonText: '确认开始', cancelButtonText: '取消' })
  } catch (e) { return }
  detemplateStarting.value = true
  try {
    detemplateTask.value = await post(
      `/api/publishing/projects/${precheckProjectId.value}/detemplate/start`,
      detemplatePayload())
    ElMessage.success('去模板化批量润色已启动')
    loadDetemplateLatest()
  } catch (e) { /* 拦截器已提示 */ }
  finally { detemplateStarting.value = false }
}
async function startWorstPolish() {
  // AI味最重章定向润色：只带名单章，走同一质量闭环（诊断/复审选优）
  const worst = (readiness.value?.worst_chapters || [])
    .filter((w: any) => w.chapter_id)
  if (!precheckProjectId.value || !worst.length) {
    ElMessage.warning('先全书扫描预检，拿到AI味最重章名单'); return
  }
  try {
    await ElMessageBox.confirm(
      `只定向润色AI味最重的${worst.length}章（第`
      + worst.map((w: any) => w.chapter_number).join('、')
      + `章），最多${detemplateRounds.value}轮，诊断后只改不合格章、`
      + '复审不如原稿保留。确认开始？',
      '定向润色AI味最重章',
      { type: 'warning', confirmButtonText: '确认开始', cancelButtonText: '取消' })
  } catch (e) { return }
  detemplateStarting.value = true
  try {
    detemplateTask.value = await post(
      `/api/publishing/projects/${precheckProjectId.value}/detemplate/start`,
      { ...detemplatePayload(), scope: 'all',
        chapter_ids: worst.map((w: any) => w.chapter_id) })
    ElMessage.success('定向润色已启动，只改AI味最重章')
    loadDetemplateLatest()
  } catch (e) { /* 拦截器已提示 */ }
  finally { detemplateStarting.value = false }
}
async function pauseDetemplate() {
  if (!detemplateTask.value?._id) return
  try {
    await post(`/api/tasks/${detemplateTask.value._id}/pause`, {})
    ElMessage.success('已请求暂停，在途章完成后停在断点')
  } catch (e) { /* 拦截器已提示 */ }
  loadDetemplateLatest()
}
async function resumeDetemplate() {
  if (!precheckProjectId.value) return
  detemplateStarting.value = true
  try {
    // 专用续跑接口带当前设置：换的模型真正生效，僵尸租约回队列
    detemplateTask.value = await post(
      `/api/publishing/projects/${precheckProjectId.value}/detemplate/resume`,
      detemplatePayload())
    ElMessage.success('已续跑，将从断点继续（已应用当前模型）')
    loadDetemplateLatest()
  } catch (e) { /* 拦截器已提示 */ loadDetemplateLatest() }
  finally { detemplateStarting.value = false }
}
// 润色改动章清单与重新上传
const changedReport = ref<any>(null)
const includeUnchanged = ref(false)
const changedPercent = computed(() => {
  const t = changedReport.value?.total_changed || 0
  return t ? Math.round(1000 * (changedReport.value.replaced_count || 0) / t) / 10 : 0
})
async function loadChangedChapters() {
  if (!precheckProjectId.value) return
  try {
    changedReport.value = await get(
      `/api/publishing/projects/${precheckProjectId.value}/detemplate/changed`)
  } catch (e) { /* 拦截器已提示 */ }
}
function changedEffectText(row: any) {
  const e = row.effect || {}
  if (e.before_composite != null) return `复审综合 ${e.before_composite}→${e.after_composite}`
  if (row.ai_risk_before != null) return `AI味 ${row.ai_risk_before}→${row.ai_risk_after}`
  return '—'
}
function gradeTagType(row: any) {
  return row.effect_grade === 'improved' ? 'success'
    : row.effect_grade === 'worse' ? 'danger'
    : row.effect_grade === 'unknown' ? 'warning' : 'info'
}
function changedRowClass({ row }: any) {
  return row.effect_grade === 'worse' && !row.rolled_back ? 'row-worse' : ''
}
async function downloadChanged(onlyUnreplaced: boolean) {
  if (!precheckProjectId.value) return
  const params = new URLSearchParams()
  if (onlyUnreplaced) params.set('only_unreplaced', 'true')
  if (includeUnchanged.value) params.set('include_unchanged', 'true')
  const q = params.toString() ? `?${params}` : ''
  const ok = await downloadBlob(
    `/api/publishing/projects/${precheckProjectId.value}/detemplate/changed/download${q}`,
    undefined, 'detemplate-changed.zip')
  if (ok) ElMessage.success(includeUnchanged.value
    ? '发布包已下载（含无变化章，变差章不在包内），按章号去番茄后台逐章替换'
    : '明显改善章发布包已下载，解压后按章号去番茄后台逐章替换')
}
async function rollbackOriginal(row: any) {
  try {
    await ElMessageBox.confirm(
      `第${row.chapter_number}章润色后变差（${changedEffectText(row)}），`
      + `回滚到润色前原版 v${row.original_version}？历史版本不删，可再恢复。`,
      '一键回滚原版',
      { type: 'warning', confirmButtonText: '确认回滚', cancelButtonText: '取消' })
  } catch (e) { return }
  try {
    await post(
      `/api/publishing/chapters/${row.chapter_id}/detemplate/rollback-original`,
      {})
    ElMessage.success(`第${row.chapter_number}章已回滚原版 v${row.original_version}`)
    await loadChangedChapters()
  } catch (e) { /* 拦截器已提示 */ loadChangedChapters() }
}
async function copyPolished(row: any) {
  if (row.effect_grade === 'worse') {
    try {
      await ElMessageBox.confirm(
        `第${row.chapter_number}章润色后变差（${changedEffectText(row)}），`
        + '建议不替换到后台。仍要复制润色正文？',
        '变差章提醒',
        { type: 'warning', confirmButtonText: '仍要复制', cancelButtonText: '取消' })
    } catch (e) { return }
  }
  try {
    const data: any = await get(
      `/api/publishing/chapters/${row.chapter_id}/detemplate/publish-text`)
    await copyText(data.publish_text,
      `第${row.chapter_number}章润色正文已复制，去番茄后台打开该章粘贴替换`)
  } catch (e) { /* 拦截器已提示 */ }
}
async function toggleReplaced(row: any, replaced: boolean) {
  try {
    const r: any = await post(
      `/api/publishing/chapters/${row.chapter_id}/detemplate/mark-replaced`,
      { replaced })
    ElMessage.success(replaced
      ? `第${row.chapter_number}章已标记替换（${r.replaced_count}/${r.total_changed}）`
      : `第${row.chapter_number}章已取消替换标记`)
    await loadChangedChapters()
  } catch (e) { /* 拦截器已提示 */ loadChangedChapters() }
}
function recordUrl(row: any): string {
  return String(row?.external_url || row?.url || '')
}
// 签约前清单与书名/简介候选
const signingChecklist = ref<any>(null)
const metaGenerating = ref(false)
async function loadSigningChecklist() {
  if (!precheckProjectId.value) return
  try {
    const q = `?signing_mode=${signingMode.value}`
      + (precheckFinished.value ? `&is_finished=${precheckFinished.value}` : '')
    signingChecklist.value = await get(
      `/api/publishing/projects/${precheckProjectId.value}/signing-checklist${q}`)
  } catch (e) { /* 拦截器已提示 */ }
}
async function generateMetaCandidates() {
  if (!precheckProjectId.value) { ElMessage.warning('先选择项目'); return }
  metaGenerating.value = true
  try {
    await post(
      `/api/publishing/projects/${precheckProjectId.value}/meta-candidates`, {})
    ElMessage.success('书名/简介候选与封面提示词已生成，发布包也会带上')
    await loadSigningChecklist()
  } catch (e) { /* 拦截器已提示 */ }
  finally { metaGenerating.value = false }
}
async function copyCandidate(text: string) {
  if (text) await copyText(text, '已复制，去番茄后台粘贴')
}
async function doPrecheck() {
  if (!precheckProjectId.value) { ElMessage.warning('先选择项目'); return }
  if (prechecking.value) return
  prechecking.value = true
  try { const q = `?signing_mode=${signingMode.value}` + (precheckFinished.value ? `&is_finished=${precheckFinished.value}` : '')
    precheck.value = await get(`/api/publishing/projects/${precheckProjectId.value}/precheck${q}`)
    loadSigningChecklist() }
  catch (e) { /* 拦截器已提示 */ }
  finally { prechecking.value = false }
}
async function doFixTitles() {
  if (!precheckProjectId.value) { ElMessage.warning('先选择项目'); return }
  if (fixingTitles.value) return
  try {
    await ElMessageBox.confirm(
      '将按建议批量改名重复标题（保留最早章，已发布章节不会改）。确认继续？',
      '一键改重复标题', { type: 'warning', confirmButtonText: '确认改名', cancelButtonText: '取消' })
  } catch (e) { return }
  fixingTitles.value = true
  try {
    const r: any = await post(`/api/publishing/projects/${precheckProjectId.value}/fix-duplicate-titles`, {})
    ElMessage.success(`已自动改名 ${(r?.fixed || []).length} 章`)
    await doPrecheck()
  } catch (e) { /* 拦截器已提示 */ }
  finally { fixingTitles.value = false }
}
async function exportReport() {
  if (!precheckProjectId.value) { ElMessage.warning('先选择项目'); return }
  await downloadBlob(`/api/publishing/projects/${precheckProjectId.value}/precheck/report.md`, undefined, 'publish-precheck-report.md')
}
async function doRename(row: any) {
  if (renamingId.value) return
  try {
    await ElMessageBox.confirm(
      `第${row.chapter_number}章标题由「${row.old_title}」改为「${row.suggested_title}」？`,
      '确认改名', { type: 'warning', confirmButtonText: '确认改名', cancelButtonText: '取消' })
  } catch (e) { return }
  renamingId.value = String(row.chapter_id || '')
  try {
    await post(`/api/publishing/chapters/${row.chapter_id}/rename-title`, { title: row.suggested_title })
    ElMessage.success('已改名')
    await doPrecheck()
  } catch (e) { /* 拦截器已提示 */ }
  finally { renamingId.value = '' }
}

const jobRecordGroups = computed(() => {
  const groups: any[] = []
  for (const r of jobDetail.value?.records || []) {
    const name = r.volume_display_name || '未分卷'
    let g = groups.find((x) => x.name === name)
    if (!g) {
      g = { name, title: r.volume_title || '', number: r.volume_number, records: [] }
      groups.push(g)
    }
    g.records.push(r)
  }
  return groups
})

async function copyVolumeName(g: any) {
  const name = (g.title || '').trim() || (g.number ? `第${g.number}卷` : g.name || '')
  await copyText(name, `卷名「${name}」已复制，可粘贴到番茄后台建卷`)
}

async function copyChapter(row: any) {
  if (!row.chapter_id) return
  let text = ''
  try {
    const ch: any = await get(`/api/chapters/${row.chapter_id}`)
    const blocked = ch?.publish_blocked_reasons || []
    if (blocked.length) {
      ElMessage.error(`确定性门禁未通过，阻断复制发布文本：${blocked.join('；')}`)
      return
    }
    text = ch?.publish_text || publishText(ch?.chapter_number, ch?.title, ch?.content)
  } catch (e) {
    /* 拦截器已提示 */
    return
  }
  await copyText(text, '正文已复制，段落之间带空行，粘贴到番茄后台可保留段落')
}

function stateTag(s: string): 'primary' | 'success' | 'warning' | 'danger' | 'info' {
  return ({ PUBLISH_PENDING: 'warning', PUBLISHED: 'success', FAILED: 'danger' } as any)[s] || 'info'
}

function reloadJobs() {
  jobPage.value = 1
  loadJobs()
}

function reloadRecords() {
  recPage.value = 1
  loadRecords()
}

function toggleRecordStatus(s: string) {
  recordFilter.status = recordFilter.status === s ? '' : s
  reloadRecords()
}

function loadTab() {
  if (tab.value === 'jobs') loadJobs()
  else if (tab.value === 'precheck') {
    if (!precheckProjectId.value) precheckProjectId.value = store.currentProjectId
    loadDetemplateModels()
    if (precheckProjectId.value) { doPrecheck(); loadDetemplateLatest(); loadChangedChapters() }
  } else loadRecords()
}

async function loadJobs() {
  loading.value = true
  try {
    const data: any = await get('/api/publishing/jobs', {
      page: jobPage.value,
      page_size: jobPageSize.value,
      project_id: jobFilter.project_id,
      status: jobFilter.status,
    })
    jobs.value = itemsOf(data)
    jobTotal.value = data?.total ?? jobs.value.length
  } catch (e) {
    /* 拦截器已提示 */
  } finally {
    loading.value = false
  }
}

async function loadRecords() {
  loading.value = true
  try {
    const data: any = await get('/api/publishing/records', {
      page: recPage.value,
      page_size: recPageSize.value,
      project_id: recordFilter.project_id,
      status: recordFilter.status,
    })
    records.value = itemsOf(data)
    recTotal.value = data?.total ?? records.value.length
    recordStatusCounts.value = data?.status_counts || {}
  } catch (e) {
    /* 拦截器已提示 */
  } finally {
    loading.value = false
  }
}

function openPrepare() {
  prepareProjectId.value = store.currentProjectId
  prepareVisible.value = true
}

async function doPrepare() {
  if (preparing.value) return
  if (!prepareProjectId.value) {
    ElMessage.warning('请选择项目')
    return
  }
  preparing.value = true
  try {
    await post('/api/publishing/prepare', { project_id: prepareProjectId.value })
    ElMessage.success('发布包已生成，记录保持待发布状态')
    prepareVisible.value = false
    tab.value = 'jobs'
    loadJobs()
    loadRecords()
  } catch (e) {
    /* 拦截器已提示 */
  } finally {
    preparing.value = false
  }
}

async function openJob(row: any) {
  jobVisible.value = true
  jobDetail.value = null
  jobLoading.value = true
  try {
    jobDetail.value = await get(`/api/publishing/jobs/${row._id}`)
  } catch (e) {
    /* 拦截器已提示 */
  } finally {
    jobLoading.value = false
  }
}

async function openPackage(row: any) {
  pkgVisible.value = true
  pkg.value = null
  pkgLoading.value = true
  try {
    pkg.value = await get(`/api/publishing/jobs/${row._id}/package`)
  } catch (e) {
    /* 拦截器已提示 */
  } finally {
    pkgLoading.value = false
  }
}

async function download(row: any) {
  if (downloading.value) return
  downloading.value = row._id
  try {
    const ok = await downloadBlob(`/api/publishing/jobs/${row._id}/download`, undefined, `publish_${row._id}.zip`)
    if (ok) ElMessage.success('下载已开始')
  } finally {
    downloading.value = ''
  }
}

function openMarkPublished(row: any) {
  markTarget.value = row
  markPubForm.result = ''
  markPubForm.url = ''
  markPubVisible.value = true
}

async function doMarkPublished() {
  if (marking.value || !markTarget.value) return
  marking.value = true
  try {
    await post(`/api/publishing/records/${markTarget.value._id}/mark-published`, {
      result: markPubForm.result || null,
      url: markPubForm.url || null,
    })
    ElMessage.success('已回填发布结果')
    markPubVisible.value = false
    loadRecords()
  } catch (e) {
    /* 拦截器已提示 */
  } finally {
    marking.value = false
  }
}

function openMarkFailed(row: any) {
  markTarget.value = row
  markFailForm.failure_reason = ''
  markFailVisible.value = true
}

async function doMarkFailed() {
  if (!markFailForm.failure_reason.trim()) {
    ElMessage.warning('请填写失败原因')
    return
  }
  if (marking.value || !markTarget.value) return
  marking.value = true
  try {
    await post(`/api/publishing/records/${markTarget.value._id}/mark-failed`, {
      failure_reason: markFailForm.failure_reason,
    })
    ElMessage.success('已记录发布失败原因')
    markFailVisible.value = false
    loadRecords()
  } catch (e) {
    /* 拦截器已提示 */
  } finally {
    marking.value = false
  }
}


watch(
  () => store.currentProjectId,
  (id) => {
    jobFilter.project_id = id || ''
    recordFilter.project_id = id || ''
    if ((id || '') !== precheckProjectId.value) {
      // 切项目清润色/预检/改动清单状态并停旧轮询，防旧项目进度串显
      clearDetemplateState()
      precheckProjectId.value = id || ''
      precheck.value = null
      if (tab.value === 'precheck' && precheckProjectId.value) {
        loadDetemplateLatest()
        loadChangedChapters()
      }
    }
    reloadJobs()
    reloadRecords()
  },
)

onUnmounted(() => {
  detemplateSeq += 1
  stopDetemplatePoll()
  if (tickTimer) clearInterval(tickTimer)
})
onMounted(() => {
  tickTimer = setInterval(() => { nowTick.value = Date.now() }, 1000)
  store.loadProjects()
  if (store.currentProjectId) {
    jobFilter.project_id = store.currentProjectId
    recordFilter.project_id = store.currentProjectId
    precheckProjectId.value = store.currentProjectId
  }
  loadJobs()
  loadRecords()
})
</script>

<style scoped>
.section-head { display:flex; align-items:flex-start; justify-content:space-between; gap:12px; margin-bottom:14px; }
.section-head h3 { margin:0; font-size:15px; font-weight:600; }
.section-head p { margin:4px 0 0; color:#7b8497; font-size:13px; line-height:1.5; }
.section-head.compact { align-items:center; margin:0 0 12px; }
.section-head.compact span { color:#7b8497; font-size:13px; white-space:nowrap; }

/* 润色表单：标签齐全、控件对齐 */
.detemplate-box { border:1px solid var(--nf-border); border-radius:10px; padding:16px; margin:14px 0; background:#fbfcfe; }
.detemplate-form { display:grid; grid-template-columns:repeat(2,minmax(0,1fr)); gap:12px; align-items:end; }
.field { display:flex; flex-direction:column; gap:6px; min-width:0; }
.field > span { font-size:13px; color:#5b6478; font-weight:600; }
.field :deep(.el-select), .field :deep(.el-input-number) { width:100%; }
.detemplate-actions { grid-column:1/-1; display:flex; flex-wrap:wrap; gap:8px; }
.changed-box { border-color:#b7e4c7; background:#f6fef9; }
.changed-actions { display:flex; flex-wrap:wrap; align-items:center; gap:8px 14px; margin:12px 0; }
.grade-strip { display:flex; flex-wrap:wrap; gap:8px; margin-bottom:10px; }
.effect-text { margin-left:8px; color:#5b6478; }
.worse-advice { margin-left:8px; color:#dc2626; font-weight:600; }
.changed-box :deep(.row-worse) { background:#fef2f2; }
.changed-box :deep(.row-worse:hover > td) { background:#fee2e2 !important; }
.signing-box { border-color:#fde68a; background:#fffdf5; }
.copy-tag { cursor:pointer; }
.candidate-desc { margin:6px 0; font-size:13px; line-height:1.65; color:#3d465c; cursor:pointer; overflow-wrap:anywhere; }
.candidate-desc:hover { color:#1e6fd9; }
.detemplate-actions :deep(.el-button) { margin-left:0; }
.field-note { margin:10px 0 0; font-size:12px; color:#8a93a6; }
.estimate-strip { display:flex; flex-wrap:wrap; gap:8px 18px; margin-top:12px; padding:10px 12px; border-radius:8px; background:#eef5ff; color:#41506b; font-size:13px; }
.task-strip { margin-top:14px; }
.current-chapter { color:#b45309; font-weight:600; }
.task-meta { display:flex; flex-wrap:wrap; gap:6px 16px; margin-top:8px; color:#7b8497; font-size:13px; }
.result-alert { margin-top:12px; }

.breakdown-strip{display:flex;flex-wrap:wrap;gap:8px;align-items:center;margin:10px 0}
.breakdown-title{font-weight:600}
/* 就绪度大卡 */
.readiness-hero { display:flex; gap:20px; align-items:center; padding:20px; margin:14px 0 12px; border:1px solid var(--nf-border); border-left:4px solid #94a3b8; border-radius:12px; background:#fff; }
.readiness-hero.is-green { border-left-color:#22c55e; background:#f7fdf9; }
.readiness-hero.is-yellow { border-left-color:#f59e0b; background:#fffaf0; }
.readiness-hero.is-red { border-left-color:#ef4444; background:#fff7f7; }
.score-ring { position:relative; width:104px; height:104px; flex:0 0 104px; }
.score-ring svg { width:104px; height:104px; transform:rotate(-90deg); }
.score-ring circle { fill:none; stroke-width:9; }
.ring-track { stroke:#e8edf5; }
.ring-value { stroke:#94a3b8; stroke-linecap:round; }
.is-green .ring-value { stroke:#22c55e; }
.is-yellow .ring-value { stroke:#f59e0b; }
.is-red .ring-value { stroke:#ef4444; }
.score-center { position:absolute; inset:0; display:flex; flex-direction:column; align-items:center; justify-content:center; }
.score-center strong { font-size:28px; line-height:1; font-weight:700; }
.score-center span { margin-top:5px; font-size:12px; color:#7b8497; }
.readiness-main { min-width:0; flex:1; }
.readiness-title-row { display:flex; align-items:center; flex-wrap:wrap; gap:10px; }
.readiness-title-row h3 { margin:0; font-size:18px; font-weight:700; }
.readiness-conclusion { margin:10px 0 0; font-size:15px; line-height:1.6; font-weight:600; }
.readiness-advice { margin:6px 0 0; color:#5b6478; font-size:13px; line-height:1.6; }
.disclaimer { margin-top:8px; color:#8a93a6; font-size:12px; }
.disclaimer summary, .evidence-fold summary { cursor:pointer; width:fit-content; }
.disclaimer p { margin:6px 0 0; line-height:1.6; }

/* 指标小卡 */
.metric-grid { display:grid; grid-template-columns:repeat(4,minmax(0,1fr)); gap:12px; }
.metric-card { display:flex; flex-direction:column; gap:4px; padding:14px 16px; border:1px solid var(--nf-border); border-top:3px solid #94a3b8; border-radius:10px; background:#fff; min-width:0; }
.metric-card.is-green { border-top-color:#22c55e; }
.metric-card.is-yellow { border-top-color:#f59e0b; }
.metric-card.is-red { border-top-color:#ef4444; }
.metric-label { font-size:13px; color:#7b8497; }
.metric-card strong { font-size:24px; line-height:1.2; font-weight:700; overflow-wrap:anywhere; }
.metric-hint { font-size:12px; color:#8a93a6; overflow-wrap:anywhere; }
.worst-strip { display:flex; align-items:center; flex-wrap:wrap; gap:8px; margin-top:12px; font-size:13px; color:#5b6478; }

/* 修改清单与检查网格 */
.precheck-section { margin-top:20px; }
.scan-meta { margin:6px 0 0; color:#7b8497; font-size:12px; line-height:1.6; }
.hard-issues-section { padding:14px 16px; border:1px solid var(--nf-border); border-left:4px solid #22c55e; border-radius:12px; background:#f7fdf9; }
.hard-issues-section.has-hard { border-left-color:#ef4444; background:#fff7f7; }
.hard-issue-note { margin:8px 0 0; font-size:13px; line-height:1.6; color:#3d465c; }
.hard-issue-note.is-warn { color:#b45309; font-weight:600; }
.hard-issue-list { display:flex; flex-direction:column; gap:8px; margin-top:10px; }
.hard-issue-row { display:flex; align-items:flex-start; gap:9px; padding:10px 12px; border:1px solid #fecaca; border-radius:10px; background:#fff; min-width:0; }
.hard-issue-body { min-width:0; flex:1; }
.hard-issue-evidence { margin:0; font-size:13px; line-height:1.6; color:#3d465c; overflow-wrap:anywhere; }
.hard-issue-suggestion { margin:4px 0 0; font-size:12px; line-height:1.6; color:#7b8497; overflow-wrap:anywhere; }
.fix-grid { display:grid; grid-template-columns:repeat(2,minmax(0,1fr)); gap:12px; }
.fix-card { border:1px solid var(--nf-border); border-radius:10px; padding:14px 16px; background:#fff; min-width:0; }
.fix-head { display:flex; align-items:center; gap:9px; min-width:0; }
.fix-head h4 { margin:0; font-size:14px; font-weight:600; overflow-wrap:anywhere; }
.fix-action { margin:10px 0 0; font-size:13px; line-height:1.65; color:#3d465c; overflow-wrap:anywhere; }
.evidence-fold { margin-top:10px; padding-top:10px; border-top:1px dashed #e4e9f2; font-size:13px; color:#7b8497; }
.evidence-fold p { margin:8px 0 0; line-height:1.7; overflow-wrap:anywhere; }
.check-grid { display:grid; grid-template-columns:repeat(2,minmax(0,1fr)); gap:10px; }
.check-card { display:flex; gap:10px; padding:12px 14px; border:1px solid var(--nf-border); border-radius:10px; background:#fff; min-width:0; }
.check-dot { width:9px; height:9px; border-radius:50%; margin-top:6px; flex:0 0 9px; background:#94a3b8; }
.check-card.is-ok .check-dot { background:#22c55e; }
.check-card.is-warn .check-dot { background:#f59e0b; }
.check-card.is-bad .check-dot { background:#ef4444; }
.check-card > div { min-width:0; flex:1; }
.check-title { display:flex; align-items:center; justify-content:space-between; gap:10px; font-size:14px; font-weight:600; }
.check-card p { margin:5px 0 0; font-size:13px; line-height:1.55; color:#7b8497; overflow-wrap:anywhere; }
.rename-list { display:flex; flex-direction:column; gap:8px; }
.rename-row { display:flex; align-items:center; flex-wrap:wrap; gap:10px; padding:11px 14px; border:1px solid var(--nf-border); border-radius:10px; background:#fff; }
.chapter-chip { padding:3px 9px; border-radius:999px; background:#eef2f8; color:#526078; font-size:12px; font-weight:600; white-space:nowrap; }
.rename-titles { display:flex; align-items:center; flex-wrap:wrap; gap:8px; flex:1; min-width:220px; font-size:13px; overflow-wrap:anywhere; }
.rename-arrow { color:#9aa4b8; }

@media (max-width: 900px) {
  .metric-grid { grid-template-columns:repeat(2,minmax(0,1fr)); }
  .detemplate-form { grid-template-columns:1fr 1fr; }
  .field:last-of-type { grid-column:1/-1; }
}
@media (max-width: 640px) {
  .readiness-hero { flex-direction:column; align-items:flex-start; padding:16px; }
  .fix-grid, .check-grid, .detemplate-form { grid-template-columns:1fr; }
  .field:last-of-type { grid-column:auto; }
  .detemplate-actions :deep(.el-button) { flex:1 1 auto; }
  .rename-titles { min-width:0; flex-basis:100%; }
}
</style>
