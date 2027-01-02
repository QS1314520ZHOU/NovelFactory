<template>
  <div>
    <PageHeader
      title="短故事"
      description="番茄短故事：选题梗概生成完整短篇，审查修订后导出投稿包，人工投稿并回填状态"
    >
      <template #actions>
        <el-button @click="openCleanup">清理头条误建</el-button>
        <el-button type="primary" @click="openCreate">新建短故事</el-button>
        <el-button :loading="loading" @click="load()">刷新</el-button>
      </template>
    </PageHeader>

    <div class="notice-banner">
      <b>千字万金第五期</b>活动档位：<b>超短 8,000–24,900 字</b>，<b>中短 25,000–80,000 字</b>，默认优先超短篇。
      达到 <b>6,000 字只是签约申请条件，不保证签约</b>；保底须经编辑评估、非自动获得，
      最高档保底不是预期收入。参加活动须在 <b>2027-01-31 前完成签约</b>；首次投稿前请确认实际字数落入目标档位。<br />
      <b>投稿线 88 分</b>（与长篇 85 分区分）：总分 ≥88 且无致命/连续性/合规硬伤、关键维度达下限才进投稿包；低于 88 自动返工，86–88 贴线自动多润色一轮选优，仍不达淘汰。
    </div>

    <div class="nf-card">
      <div class="toolbar">
        <el-input
          v-model="search"
          placeholder="搜索标题 / 简介"
          clearable
          style="width: 220px"
          @keyup.enter="reload"
        />
        <el-select v-model="status" placeholder="生成状态" clearable style="width: 160px" @change="reload">
          <el-option
            v-for="s in STATUS_OPTIONS"
            :key="s"
            :label="labelOf(SHORT_STORY_STATUS_LABELS, s)"
            :value="s"
          />
        </el-select>
        <el-select
          v-model="genre"
          placeholder="题材"
          clearable
          filterable
          allow-create
          default-first-option
          style="width: 180px"
          @change="reload"
        >
          <el-option v-for="g in GENRES" :key="g" :label="g" :value="g" />
        </el-select>
        <el-button type="primary" @click="reload">查询</el-button>
        <el-button @click="resetFilters">重置</el-button>
      </div>

      <el-table :data="items" v-loading="loading" row-key="id" empty-text="暂无短故事，点击右上角新建，或从选题候选转入">
        <el-table-column label="标题" min-width="230">
          <template #default="{ row }">
            <el-link type="primary" @click="openDetail(row)">{{ row.title || '未命名短故事' }}</el-link>
            <div class="text-muted">{{ row.genre || '未定题材' }}<span v-if="(row.tags || []).length"> · {{ (row.tags || []).join('、') }}</span></div>
            <ModelBadge :source="row" />
            <div v-if="row.synopsis" class="text-muted ss-ellipsis">{{ row.synopsis }}</div>
          </template>
        </el-table-column>
        <el-table-column label="档位" width="170">
          <template #default="{ row }">
            <el-tag size="small" :type="tierBadge(row).type">{{ tierBadge(row).text }}</el-tag>
            <div class="text-muted">目标{{ labelOf(WORD_TIER_LABELS, row.target_tier) }} · {{ fmtNum(row.target_words) }}字</div>
          </template>
        </el-table-column>
        <el-table-column label="实际字数" width="150">
          <template #default="{ row }">
            <b>{{ row.actual_words != null ? fmtNum(row.actual_words) : '—' }}</b>
            <div v-if="wordsWarning(row)" class="ss-warn">{{ wordsWarning(row) }}</div>
          </template>
        </el-table-column>
        <el-table-column label="生成状态" width="205">
          <template #default="{ row }">
            <StatusTag :value="row.status" :labels="SHORT_STORY_STATUS_LABELS" />
            <el-tag
              v-if="isEliminated(row) && row.status !== 'eliminated' && row.status !== 'failed'"
              size="small"
              type="danger"
              style="margin-left: 4px"
            >
              已淘汰
            </el-tag>
            <el-tag v-if="row.elimination_recovery && row.status === 'ready'" size="small" type="success" style="margin-left: 4px">
              复核恢复
            </el-tag>
            <div v-if="qualityScoreOf(row) != null || reviewTotalOf(row) != null" class="text-muted ss-score-line">
              <span v-if="qualityScoreOf(row) != null">投稿质量 {{ qualityScoreOf(row) }} / 投稿线 {{ passScoreOf(row) }}</span>
              <el-tag size="small" :type="gatePassed(row) === true ? 'success' : gatePassed(row) === false ? 'danger' : 'info'">
                {{ gatePassed(row) === true ? '达标' : gatePassed(row) === false ? '未达标' : '待复核' }}
              </el-tag>
            </div>
            <div v-if="reviewTotalOf(row) != null" class="text-muted ss-score-line">
              严格审核 {{ reviewTotalOf(row) }}
            </div>
            <div
              v-if="row.status !== 'failed' && isEliminated(row) && blockingReasonOf(row)"
              class="ss-reason"
              :title="blockingReasonOf(row)"
            >
              {{ blockingReasonOf(row) }}
            </div>
            <div v-if="row.status === 'failed'" class="ss-reason" :title="failureReasonOf(row)">
              生成失败{{ failureReasonOf(row) ? '：' + failureReasonOf(row) : '' }}
            </div>
          </template>
        </el-table-column>
        <el-table-column label="投稿状态" width="110">
          <template #default="{ row }">
            <StatusTag :value="row.submission_status || 'not_submitted'" :labels="SUBMISSION_STATUS_LABELS" />
          </template>
        </el-table-column>
        <el-table-column label="更新时间" width="165">
          <template #default="{ row }">{{ fmtTime(row.updated_at || row.created_at) }}</template>
        </el-table-column>
        <el-table-column label="操作" width="290" fixed="right">
          <template #default="{ row }">
            <div class="ss-ops">
              <el-button size="small" type="primary" text @click="openDetail(row)">详情</el-button>
              <el-button
                v-if="isHotspotMiscreated(row)"
                size="small"
                type="warning"
                text
                title="新闻热点误建短故事，请迁移到头条模块写微头条/文章，不再续产"
                @click="openCleanup"
              >
                迁移到头条
              </el-button>
              <template v-else>
                <el-button
                  v-if="canRework(row)"
                  size="small"
                  type="warning"
                  text
                  :loading="reworkingId === idOf(row)"
                  @click="rework(row)"
                >
                  一键返工
                </el-button>
                <el-button
                  size="small"
                  :type="canRework(row) ? '' : 'success'"
                  text
                  :disabled="isActive(row.status) || reworkingId === idOf(row)"
                  :loading="generatingId === idOf(row)"
                  @click="generate(row)"
                >
                  {{ row.status === 'ready' || row.actual_words ? '重新生成' : '生成' }}
                </el-button>
              </template>
              <el-button size="small" text @click="openEdit(row)">编辑</el-button>
              <el-button size="small" type="danger" text @click="remove(row)">删除</el-button>
            </div>
          </template>
        </el-table-column>
      </el-table>
      <Pager v-model:page="page" v-model:page-size="pageSize" :total="total" @change="load()" />
    </div>

    <!-- 新建 / 编辑 -->
    <el-dialog
      v-model="formVisible"
      :title="editingId ? '编辑短故事' : '新建短故事'"
      width="min(640px, 94vw)"
      :close-on-click-modal="false"
    >
      <el-form label-width="110px">
        <el-form-item label="标题" required>
          <el-input v-model="form.title" placeholder="短故事标题（投稿包还会生成标题候选）" maxlength="80" show-word-limit />
        </el-form-item>
        <el-form-item label="简介">
          <el-input
            v-model="form.synopsis"
            type="textarea"
            :rows="3"
            placeholder="面向读者的简介：主角处境、核心冲突与看点"
            maxlength="500"
            show-word-limit
          />
        </el-form-item>
        <el-form-item label="梗概" required>
          <el-input
            v-model="form.premise"
            type="textarea"
            :rows="5"
            placeholder="故事梗概：起因、转折、高潮、结局走向，写得越具体生成越稳"
          />
        </el-form-item>
        <el-form-item label="题材" required>
          <el-select
            v-model="form.genre"
            filterable
            allow-create
            default-first-option
            placeholder="选择或输入题材"
            style="width: 100%"
          >
            <el-option v-for="g in GENRES" :key="g" :label="g" :value="g" />
          </el-select>
        </el-form-item>
        <el-form-item label="目标档位" required>
          <el-radio-group v-model="form.target_tier" @change="onTierChange">
            <el-radio-button value="ultra_short">超短 8,000–24,900字</el-radio-button>
            <el-radio-button value="mid_short">中短 25,000–80,000字</el-radio-button>
          </el-radio-group>
        </el-form-item>
        <el-form-item label="目标字数" required>
          <el-input-number
            v-model="form.target_words"
            :min="tierRange.min"
            :max="tierRange.max"
            :step="500"
            controls-position="right"
            style="width: 200px"
          />
          <span class="text-muted" style="margin-left: 10px">
            {{ labelOf(WORD_TIER_LABELS, form.target_tier) }}档区间 {{ fmtNum(tierRange.min) }}–{{ fmtNum(tierRange.max) }} 字
          </span>
          <div v-if="targetWordsError" class="ss-warn">{{ targetWordsError }}</div>
        </el-form-item>
        <el-form-item label="标签">
          <el-input v-model="form.tagsText" placeholder="多个标签用逗号分隔，如：复仇、爽文、HE" />
        </el-form-item>
        <el-form-item v-if="!editingId" label="选题候选">
          <el-select
            v-model="form.topic_candidate_id"
            filterable
            allow-create
            clearable
            default-first-option
            placeholder="可选：选择选题候选，或直接输入候选ID转入"
            style="width: 100%"
            :loading="candidatesLoading"
            @change="onCandidateChange"
          >
            <el-option
              v-for="c in candidates"
              :key="idOf(c)"
              :label="`${c.title || '未命名候选'}${c.genre ? ' · ' + c.genre : ''}`"
              :value="idOf(c)"
            />
          </el-select>
          <div class="text-muted">选中候选会自动带入标题、题材与梗概（不覆盖已填写内容），也可只填候选ID。</div>
        </el-form-item>
      </el-form>
      <el-alert
        type="warning"
        :closable="false"
        show-icon
        title="默认优先超短篇（8,000–24,900 字）。6,000 字只是签约申请条件、不保证签约；档位为千字万金第五期活动档位，保底须编辑评估、非自动获得，最高档不是预期收入；活动须 2027-01-31 前完成签约。投稿线 88 分（与长篇 85 分区分）：总分 ≥88 且无致命/连续性/合规硬伤、关键维度达下限才进投稿包，低于 88 自动返工，86–88 贴线多润色一轮，仍不达淘汰。开篇困境钩子是创作经验建议，非平台硬性规则。"
      />
      <template #footer>
        <el-button @click="formVisible = false">取消</el-button>
        <el-button v-if="!editingId" :loading="saving" @click="submitForm(false)">保存草稿</el-button>
        <el-button v-if="!editingId" type="primary" :loading="saving" @click="submitForm(true)">
          创建并生成
        </el-button>
        <el-button v-else type="primary" :loading="saving" @click="submitForm(false)">保存修改</el-button>
      </template>
    </el-dialog>

    <!-- 详情 -->
    <el-drawer
      v-model="drawerVisible"
      :title="detail?.title || currentRow?.title || '短故事详情'"
      :size="isMobile ? '94%' : '76%'"
      @close="onDrawerClose"
    >
      <div v-loading="detailLoading">
        <template v-if="detail">
          <div class="toolbar ss-actions">
            <StatusTag :value="detail.status" :labels="SHORT_STORY_STATUS_LABELS" />
            <el-tag v-if="qualityInfo.eliminated && detail.status !== 'eliminated' && detail.status !== 'failed'" size="small" type="danger">已淘汰</el-tag>
            <StatusTag :value="detail.submission_status || 'not_submitted'" :labels="SUBMISSION_STATUS_LABELS" />
            <el-tag size="small" :type="tierBadge(detail).type">{{ tierBadge(detail).text }}</el-tag>
            <span class="spacer-flex" />
            <el-button
              v-if="isHotspotMiscreated(detail)"
              size="small"
              type="warning"
              title="新闻热点误建短故事，请迁移到头条模块写微头条/文章，不再续产"
              @click="openCleanup"
            >
              迁移到头条
            </el-button>
            <template v-else>
              <el-button
                v-if="canRework(detail)"
                size="small"
                type="warning"
                :loading="reworkingId === idOf(detail)"
                @click="rework(detail)"
              >
                一键返工
              </el-button>
              <el-button
                size="small"
                :type="canRework(detail) ? '' : 'success'"
                :disabled="isActive(detail.status) || reworkingId === idOf(detail)"
                :loading="generatingId === idOf(detail)"
                @click="generate(detail)"
              >
                {{ detail.status === 'ready' || contentOf(detail) ? '重新生成' : '开始生成' }}
              </el-button>
            </template>
            <el-button
              size="small"
              type="primary"
              :disabled="!contentOf(detail)"
              :title="complianceBlocked ? '合规未通过，投稿包已阻断，不能复制正文' : ''"
              @click="copyBody"
            >
              复制正文
            </el-button>
            <el-button size="small" @click="openEdit(detail)">编辑</el-button>
            <el-button size="small" type="danger" plain @click="remove(detail)">删除</el-button>
          </div>

          <el-alert
            v-if="detail.status === 'failed'"
            type="error"
            :closable="false"
            show-icon
            class="ss-wrap-alert"
            style="margin-bottom: 12px"
            :title="`生成失败${failureReasonOf(detail) ? '：' + failureReasonOf(detail) : ''}。${canRework(detail) ? '可点击「一键返工」保留大纲与正文、按阻断原因返工重试，也可重新生成' : '可点击重新生成重试'}`"
          />
          <el-alert
            v-if="detail.elimination_recovery && detail.status === 'ready'"
            type="success"
            :closable="false"
            show-icon
            style="margin-bottom: 12px"
            :title="`已复核恢复可投稿：${detail.elimination_recovery.note || '投稿线调整后按已落库审查数据复核达标'}（未重新生成）`"
          />
          <el-alert
            v-if="qualityInfo.eliminated && detail.status !== 'failed'"
            type="error"
            :closable="false"
            show-icon
            class="ss-wrap-alert"
            style="margin-bottom: 12px"
            :title="`该短故事已被淘汰${qualityInfo.reason ? '：' + qualityInfo.reason : ''}。${canRework(detail) ? '可点击「一键返工」保留大纲与正文、按上述阻断原因返工（会消耗模型调用），无需修改梗概从头重新生成' : '可修改梗概后重新生成'}`"
          />
          <el-alert
            v-else-if="detailWordsAlert"
            type="warning"
            :closable="false"
            show-icon
            style="margin-bottom: 12px"
            :title="detailWordsAlert"
          />

          <div v-if="isActive(detail.status) || progressInfo" class="nf-card ss-progress">
            <div class="nf-card-title">
              <span>生成进度</span>
              <span class="text-muted">{{ progressInfo?.stageText || labelOf(SHORT_STORY_STATUS_LABELS, detail.status) }}</span>
            </div>
            <el-progress
              v-if="progressInfo?.percent != null"
              :percentage="progressInfo.percent"
              :status="detail.status === 'failed' ? 'exception' : undefined"
            />
            <el-progress v-else-if="isActive(detail.status)" :percentage="100" :indeterminate="true" :duration="2" />
            <div v-if="progressInfo?.message" class="text-muted mt-12">{{ progressInfo.message }}</div>
            <div v-if="isActive(detail.status)" class="text-muted mt-12">生成中自动刷新，完成后会提示；可关闭抽屉，列表状态会同步更新。</div>
          </div>

          <el-descriptions :column="descColumn" border size="small" style="margin-bottom: 12px">
            <el-descriptions-item label="题材">{{ detail.genre || '—' }}</el-descriptions-item>
            <el-descriptions-item label="标签">{{ (detail.tags || []).join('、') || '—' }}</el-descriptions-item>
            <el-descriptions-item label="目标">
              {{ labelOf(WORD_TIER_LABELS, detail.target_tier) }} · {{ fmtNum(detail.target_words) }}字
            </el-descriptions-item>
            <el-descriptions-item label="实际字数">
              {{ detail.actual_words != null ? fmtNum(detail.actual_words) + '字' : '尚未生成' }}
            </el-descriptions-item>
            <el-descriptions-item label="投稿质量分">
              <template v-if="qualityInfo.score != null || qualityInfo.reviewTotal != null">
                <template v-if="qualityInfo.score != null">
                  <b>{{ qualityInfo.score }}</b> 分
                </template>
                <el-tag size="small" :type="qualityInfo.gatePassed === true ? 'success' : qualityInfo.gatePassed === false ? 'danger' : 'info'" style="margin-left: 6px">
                  {{ qualityInfo.gatePassed === true ? '达标' : qualityInfo.gatePassed === false ? '未达标' : '待复核' }}
                </el-tag>
                <span class="text-muted"> · 投稿线 {{ qualityInfo.passScore }} 分</span>
                <span v-if="qualityInfo.grade" class="text-muted">（{{ qualityInfo.grade }}）</span>
                <div v-if="qualityInfo.reviewTotal != null" class="text-muted ss-score-line">
                  严格审核 {{ qualityInfo.reviewTotal }} 分
                </div>
              </template>
              <span v-else class="text-muted">未评估（投稿线 {{ qualityInfo.passScore }} 分）</span>
              <div v-if="qualityInfo.blockingReason" class="ss-blocking-detail">
                未达标原因：{{ qualityInfo.blockingReason }}
              </div>
            </el-descriptions-item>
            <el-descriptions-item label="淘汰状态">
              <el-tag v-if="detail.status === 'failed'" size="small" type="danger">生成失败</el-tag>
              <el-tag v-else-if="qualityInfo.eliminated" size="small" type="danger">已淘汰</el-tag>
              <el-tag v-else-if="detail.elimination_recovery" size="small" type="success">复核恢复可投稿</el-tag>
              <el-tag v-else size="small" type="success">未淘汰</el-tag>
              <span v-if="detail.elimination_recovery?.note" class="text-muted" style="margin-left: 8px">{{ detail.elimination_recovery.note }}</span>
            </el-descriptions-item>
            <el-descriptions-item v-if="metricsInfo" label="数据复盘" :span="descColumn">
              阅读量 {{ metricsInfo.reads != null ? fmtNum(metricsInfo.reads) : '—' }} ·
              {{ metricsInfo.signed === true ? '已签约' : metricsInfo.signed === false ? '未签约' : '签约未定' }} ·
              收益 {{ metricsInfo.revenue != null ? '¥' + fmtNum(metricsInfo.revenue, 2) : '—' }}
            </el-descriptions-item>
            <el-descriptions-item label="简介" :span="descColumn">{{ detail.synopsis || '暂无数据' }}</el-descriptions-item>
            <el-descriptions-item label="梗概" :span="descColumn">{{ detail.premise || '暂无数据' }}</el-descriptions-item>
            <el-descriptions-item label="正文模型" :span="descColumn">
              <ModelBadge :attribution="currentVersionAttribution" :source="detail" show-missing />
            </el-descriptions-item>
            <el-descriptions-item label="大纲模型" :span="descColumn">
              <ModelBadge :source="detail" :fields="['outline_attribution']" label="大纲" show-missing />
            </el-descriptions-item>
            <el-descriptions-item label="创建时间">{{ fmtTime(detail.created_at) }}</el-descriptions-item>
            <el-descriptions-item label="更新时间">{{ fmtTime(detail.updated_at) }}</el-descriptions-item>
          </el-descriptions>

          <div v-if="hasModelSummary(detail)" class="nf-card">
            <ModelSummary title="本篇模型构成" :source="detail" />
          </div>

          <el-alert
            type="info"
            :closable="false"
            show-icon
            style="margin-bottom: 12px"
            title="千字万金第五期活动档位：超短 8,000–24,900 字 / 中短 25,000–80,000 字，默认优先超短篇"
            description="6,000 字只是签约申请条件，不保证签约；保底须经编辑评估、非自动获得，最高档保底不是预期收入；参加活动须在 2027-01-31 前完成签约。投稿线 88 分（与长篇 85 分区分）：总分 ≥88 且无致命/连续性/合规硬伤、关键维度达下限才进投稿包，低于 88 自动返工，86–88 贴线多润色一轮，仍不达淘汰。"
          />

          <el-tabs v-model="detailTab" @tab-change="onTabChange">
            <el-tab-pane label="正文" name="content">
              <div class="toolbar ss-actions">
                <span class="text-muted">
                  {{ contentOf(detail) ? `当前版本 v${currentVersionNo ?? '—'} · ${fmtNum(detail.actual_words)}字` : '尚未生成正文' }}
                </span>
                <ModelBadge :attribution="currentVersionAttribution" :source="detail" show-missing />
                <span class="spacer-flex" />
                <el-button
                  size="small"
                  type="primary"
                  :disabled="!contentOf(detail)"
                  :title="complianceBlocked ? '合规未通过，投稿包已阻断，不能复制正文' : ''"
                  @click="copyBody"
                >
                  复制正文（含章节标题、段间空行）
                </el-button>
              </div>
              <div v-if="contentOf(detail)" class="nf-prose">{{ contentOf(detail) }}</div>
              <EmptyHint v-else text="暂无正文，点击「开始生成」后将依次产出设定卡、五段大纲、正文与审查结果" />
            </el-tab-pane>

            <el-tab-pane label="大纲与设定" name="outline">
              <div class="nf-card-title">
                <span>五段大纲</span>
                <ModelBadge :source="detail" :fields="['outline_attribution']" label="大纲" show-missing />
              </div>
              <div class="text-muted" style="margin-bottom: 10px">
                五段式：困境钩子 / 矛盾升级 / 秘密揭露重大选择 / 冲突爆发核心反转 / 情绪兑现收束。
                其中开篇困境钩子是创作经验建议，非平台硬性规则。
              </div>
              <div v-if="outlineSegments.length" class="ss-outline">
                <div v-for="(seg, i) in outlineSegments" :key="i" class="ss-segment">
                  <div class="ss-segment-head">
                    <el-tag size="small" type="primary">第{{ i + 1 }}段</el-tag>
                    <b>{{ seg.title }}</b>
                    <span v-if="seg.words" class="text-muted">约 {{ fmtNum(seg.words) }}字</span>
                  </div>
                  <div class="ss-segment-body">{{ seg.text || '暂无数据' }}</div>
                  <div v-if="seg.purpose" class="text-muted">目的：{{ seg.purpose }}</div>
                </div>
              </div>
              <EmptyHint v-else text="暂无大纲，生成后显示五段结构" />

              <div class="nf-card-title mt-12">
                <span>设定卡</span>
                <ModelBadge :source="detail" :fields="['setting_attribution', 'settings_attribution']" label="设定卡" />
              </div>
              <el-descriptions v-if="settingEntries.length" :column="1" border size="small">
                <el-descriptions-item v-for="e in settingEntries" :key="e.label" :label="e.label">
                  {{ e.value }}
                </el-descriptions-item>
              </el-descriptions>
              <EmptyHint v-else text="暂无设定卡" />
            </el-tab-pane>

            <el-tab-pane :label="`审查结果${reviewsList.length ? '（' + reviewsList.length + '）' : ''}`" name="reviews">
              <template v-if="reviewsList.length">
                <div v-for="(r, i) in reviewsList" :key="i" class="ss-review">
                  <div class="toolbar ss-actions">
                    <b>第 {{ r.round ?? reviewsList.length - i }} 轮审查</b>
                    <el-tag v-if="r.score != null" size="small" type="info">
                      严格审核总分 {{ r.score }} 分
                    </el-tag>
                    <el-tag v-if="r.submissionScore != null" size="small" type="info">
                      投稿质量分 {{ r.submissionScore }} 分
                    </el-tag>
                    <el-tag v-if="r.passed === true" size="small" type="success">本轮门禁通过</el-tag>
                    <el-tag v-else-if="r.passed === false" size="small" type="danger">本轮门禁未通过</el-tag>
                    <span class="text-muted">投稿线 {{ r.passScore }} 分</span>
                    <StatusTag v-if="r.passed != null" :value="r.passed" />
                    <span class="text-muted">{{ fmtTime(r.created_at) }}</span>
                  </div>
                  <div class="nf-model-badge-row" style="margin-bottom: 8px">
                    <ModelBadge :attribution="r.qualityAttribution" label="质量审查" show-missing />
                    <ModelBadge :attribution="r.originalityAttribution" label="原创性审查" show-missing />
                    <ModelBadge :attribution="r.complianceAttribution" label="合规审查" show-missing />
                  </div>
                  <div v-if="r.dimensions.length" class="ss-dimensions">
                    <el-tag
                      v-for="d in r.dimensions"
                      :key="d.key"
                      size="small"
                      :type="d.key && d.value < r.dimensionFloor ? 'danger' : 'info'"
                    >
                      {{ d.label }} {{ d.value }}{{ d.value < r.dimensionFloor ? `（低于下限 ${r.dimensionFloor}）` : '' }}
                    </el-tag>
                  </div>
                  <div v-if="r.passed === false && r.failureReasons.length" class="ss-failure-reasons">
                    <b>未通过原因：</b>
                    <ul>
                      <li v-for="(reason, j) in r.failureReasons" :key="j">{{ reason }}</li>
                    </ul>
                  </div>
                  <div v-if="r.summary" class="ss-review-summary">{{ r.summary }}</div>
                  <div v-if="r.issues.length" class="ss-issues">
                    <div v-for="(issue, j) in r.issues" :key="j" class="ss-issue">
                      <div class="toolbar ss-actions" style="margin-bottom: 4px">
                        <el-tag size="small" :type="severityType(issue.severity)">
                          {{ labelOf(SEVERITY_LABELS, issue.severity || 'unknown') }}
                        </el-tag>
                        <span v-if="issue.dimension" class="text-muted">{{ dimensionLabel(issue.dimension) }}</span>
                      </div>
                      <div>{{ issue.description || '暂无说明' }}</div>
                      <div v-if="issue.evidence" class="text-muted">依据：{{ issue.evidence }}</div>
                      <div v-if="issue.suggestion" class="text-muted">建议：{{ issue.suggestion }}</div>
                    </div>
                  </div>
                  <div v-else-if="r.passed === false" class="text-muted">本轮问题清单为空，未通过原因见上方</div>
                  <div v-else class="text-muted">本轮无问题清单</div>
                </div>
              </template>
              <EmptyHint v-else text="暂无审查结果，生成流程会自动审查并按问题清单修订" />
            </el-tab-pane>

            <el-tab-pane :label="`版本${versionsList.length ? '（' + versionsList.length + '）' : ''}`" name="versions">
              <div class="nf-table-scroll">
                <el-table v-if="versionsList.length" :data="versionsList" size="small" empty-text="暂无版本记录" max-height="420">
                  <el-table-column label="版本" width="90">
                    <template #default="{ row }">
                      v{{ row.version ?? row.version_number ?? '—' }}
                      <el-tag v-if="isCurrentVersion(row)" size="small" type="success" style="margin-left: 4px">当前</el-tag>
                    </template>
                  </el-table-column>
                  <el-table-column label="字数" width="110">
                    <template #default="{ row }">{{ fmtNum(row.actual_words ?? row.word_count ?? row.words) }}</template>
                  </el-table-column>
                  <el-table-column label="来源" min-width="130">
                    <template #default="{ row }">{{ labelOf(SOURCE_LABELS, row.source) }}</template>
                  </el-table-column>
                  <el-table-column label="写作模型" min-width="210">
                    <template #default="{ row }"><ModelBadge :source="row" show-missing /></template>
                  </el-table-column>
                  <el-table-column label="时间" width="165">
                    <template #default="{ row }">{{ fmtTime(row.created_at) }}</template>
                  </el-table-column>
                  <el-table-column label="操作" width="150">
                    <template #default="{ row }">
                      <el-button size="small" text type="primary" :disabled="!row.content" @click="previewVersion = row">
                        预览
                      </el-button>
                      <el-button size="small" text :disabled="!row.content" @click="copyVersionBody(row)">
                        复制
                      </el-button>
                    </template>
                  </el-table-column>
                </el-table>
              </div>
              <template v-if="previewVersion?.content">
                <div class="nf-card-title mt-12">
                  <span>v{{ previewVersion.version ?? previewVersion.version_number }} 预览
                    <ModelBadge :source="previewVersion" show-missing />
                  </span>
                  <el-button size="small" text @click="previewVersion = null">收起</el-button>
                </div>
                <div class="nf-prose">{{ previewVersion.content }}</div>
              </template>
            </el-tab-pane>

            <el-tab-pane label="投稿包" name="package">
              <div class="toolbar ss-actions">
                <span class="text-muted">标题候选、简介与正文一键复制到番茄后台；投稿后在下方回填状态</span>
                <span class="spacer-flex" />
                <el-button size="small" :loading="packageLoading" @click="loadPackage()">刷新投稿包</el-button>
              </div>
              <el-alert
                type="info"
                :closable="false"
                show-icon
                style="margin-bottom: 12px"
                :title="`投稿线 ${qualityInfo.passScore} 分（与长篇 85 分区分）：总分 ≥${qualityInfo.passScore} 且无致命/连续性/合规硬伤、关键维度达下限才进投稿包；低于 ${qualityInfo.passScore} 自动返工，返工耗尽淘汰`"
              />

              <template v-if="pkg">
                <el-alert
                  v-if="pkg.compliance_blocked"
                  type="error"
                  :closable="false"
                  show-icon
                  style="margin-bottom: 8px"
                  title="合规未通过，投稿包已阻断，不能复制正文；须改稿复审通过后重新生成"
                />
                <el-alert
                  v-for="(w, i) in packageWarnings"
                  :key="i"
                  type="warning"
                  :closable="false"
                  show-icon
                  style="margin-bottom: 8px"
                  :title="w"
                />
                <el-descriptions :column="descColumn" border size="small" style="margin-bottom: 12px">
                  <el-descriptions-item label="投稿包元数据模型" :span="descColumn">
                    <ModelBadge :source="pkg" :fields="['meta_attribution', 'model_attribution', 'publishing_attribution']" label="投稿包元数据" show-missing />
                  </el-descriptions-item>
                  <el-descriptions-item label="题材">{{ pkg.genre || detail.genre || '—' }}</el-descriptions-item>
                  <el-descriptions-item label="标签">{{ packageTags.join('、') || '—' }}</el-descriptions-item>
                  <el-descriptions-item label="实际字数">
                    {{ pkg.actual_words != null ? fmtNum(pkg.actual_words) + '字' : '—' }}
                  </el-descriptions-item>
                  <el-descriptions-item label="投稿档位">
                    {{ tierBadge(detail).text }}
                  </el-descriptions-item>
                  <el-descriptions-item label="简介" :span="descColumn">
                    {{ pkg.synopsis || detail.synopsis || '暂无数据' }}
                    <el-button
                      v-if="pkg.synopsis || detail.synopsis"
                      size="small"
                      text
                      type="primary"
                      @click="copyPlain(pkg.synopsis || detail.synopsis, '简介已复制')"
                    >
                      复制简介
                    </el-button>
                  </el-descriptions-item>
                </el-descriptions>

                <div class="nf-card-title">标题候选</div>
                <div v-if="packageTitles.length" class="ss-titles">
                  <div v-for="(t, i) in packageTitles" :key="i" class="ss-title-row">
                    <span>{{ t }}</span>
                    <el-button size="small" text type="primary" @click="copyPlain(t, '标题已复制')">复制</el-button>
                  </div>
                </div>
                <EmptyHint v-else text="暂无标题候选" />

                <el-alert v-if="pkg?.platform_precheck" :closable="false" style="margin:12px 0"
                  :type="pkg.platform_precheck.level === 'green' ? 'success' : pkg.platform_precheck.level === 'yellow' ? 'warning' : 'error'"
                  :title="`平台预检：${pkg.platform_precheck.label}（${pkg.platform_precheck.score}分）`"
                  :description="pkg.platform_precheck.advice + '。' + pkg.platform_precheck.disclaimer" />
                <div v-if="(pkg?.platform_precheck?.fixes || []).length" class="ss-checklist">
                  <div v-for="(f, i) in pkg.platform_precheck.fixes" :key="i" class="ss-check-row">
                    <span>优先级{{ f.priority }}：{{ f.detail }}。{{ f.action }}</span>
                  </div>
                </div>
                <div class="nf-card-title mt-12">投稿清单</div>
                <div v-if="packageChecklist.length" class="ss-checklist">
                  <div v-for="(c, i) in packageChecklist" :key="i" class="ss-check-row">
                    <el-icon v-if="c.done === true" color="#67c23a"><CircleCheck /></el-icon>
                    <el-icon v-else-if="c.done === false" color="#f56c6c"><CircleClose /></el-icon>
                    <el-icon v-else color="#909399"><Remove /></el-icon>
                    <span>{{ c.text }}</span>
                  </div>
                </div>
                <EmptyHint v-else text="暂无投稿清单" />

                <div class="nf-card-title mt-12">
                  <span>试读节点建议</span>
                  <el-button
                    v-if="trialNode?.excerpt"
                    size="small"
                    text
                    type="primary"
                    @click="copyPlain(trialNode.excerpt, '试读节选已复制')"
                  >
                    复制试读节选
                  </el-button>
                </div>
                <template v-if="trialNode">
                  <el-descriptions :column="descColumn" border size="small" style="margin-bottom: 8px">
                    <el-descriptions-item label="试读比例">
                      {{ trialNode.percent != null ? trialNode.percent + '%' : '—' }}
                    </el-descriptions-item>
                    <el-descriptions-item label="节点位置">
                      {{ trialNode.word_offset != null ? '约第 ' + fmtNum(trialNode.word_offset) + ' 字处' : '—' }}
                    </el-descriptions-item>
                    <el-descriptions-item v-if="trialNode.reason" label="建议理由" :span="descColumn">
                      {{ trialNode.reason }}
                    </el-descriptions-item>
                  </el-descriptions>
                  <div v-if="trialNode.excerpt" class="nf-prose">{{ trialNode.excerpt }}</div>
                  <div class="text-muted mt-12">试读节点为创作经验建议，可按平台后台实际设置调整。</div>
                </template>
                <EmptyHint v-else text="暂无试读节点建议" />

                <div class="nf-card-title mt-12">章节目录</div>
                <div v-if="chapterDirectory.length" class="ss-checklist">
                  <div v-for="c in chapterDirectory" :key="c.number" class="ss-check-row">
                    <span>{{ c.heading }}</span>
                    <span class="text-muted">约 {{ fmtNum(c.wordCount) }} 字</span>
                  </div>
                  <div class="text-muted">复制正文含「第N章 标题」行，粘贴到番茄后台可自动划分章节目录；标题行字数已计入投稿总字数。</div>
                </div>
                <EmptyHint v-else text="暂无章节目录，正文就绪后自动划分" />

                <div class="nf-card-title mt-12">
                  <span>投稿正文</span>
                  <el-button
                    size="small"
                    type="primary"
                    :disabled="!pkg.copy_text"
                    :title="pkg.compliance_blocked ? '合规未通过，投稿包已阻断，不能复制正文' : ''"
                    @click="copyBody"
                  >
                    复制正文（含章节标题、段间空行）
                  </el-button>
                </div>
                <div v-if="pkg.copy_text" class="nf-prose">{{ pkg.copy_text }}</div>
                <EmptyHint
                  v-else
                  :text="pkg.compliance_blocked ? '合规未通过，投稿包已阻断，不提供可复制正文' : '暂无可复制正文，生成完成后自动产出'"
                />
              </template>
              <EmptyHint v-else-if="!packageLoading" text="投稿包尚未生成，正文就绪后点击「刷新投稿包」" />

              <div class="nf-card-title mt-12">投稿状态与数据复盘回填</div>
              <el-form label-width="110px">
                <el-form-item label="当前状态">
                  <StatusTag :value="detail.submission_status || 'not_submitted'" :labels="SUBMISSION_STATUS_LABELS" />
                  <span v-if="detail.submission_note" class="text-muted" style="margin-left: 10px">
                    备注：{{ detail.submission_note }}
                  </span>
                </el-form-item>
                <el-form-item label="回填状态">
                  <el-select v-model="submissionForm.submission_status" style="width: 200px">
                    <el-option
                      v-for="s in SUBMISSION_OPTIONS"
                      :key="s"
                      :label="labelOf(SUBMISSION_STATUS_LABELS, s)"
                      :value="s"
                    />
                  </el-select>
                </el-form-item>
                <el-form-item label="备注">
                  <el-input
                    v-model="submissionForm.note"
                    placeholder="如：已投番茄短故事、编辑回复、签约时间等"
                    maxlength="300"
                    show-word-limit
                  />
                </el-form-item>
                <el-form-item label="阅读量">
                  <el-input-number
                    v-model="submissionForm.reads"
                    :min="0"
                    :step="100"
                    controls-position="right"
                    placeholder="投稿后阅读量"
                    style="width: 200px"
                  />
                </el-form-item>
                <el-form-item label="是否签约">
                  <el-select v-model="submissionForm.signed" clearable placeholder="未定" style="width: 200px">
                    <el-option label="已签约" value="yes" />
                    <el-option label="未签约" value="no" />
                  </el-select>
                </el-form-item>
                <el-form-item label="收益（元）">
                  <el-input-number
                    v-model="submissionForm.income"
                    :min="0"
                    :precision="2"
                    :step="10"
                    controls-position="right"
                    placeholder="实际收益，非保底预期"
                    style="width: 200px"
                  />
                </el-form-item>
                <el-form-item>
                  <el-button type="primary" :loading="submissionSaving" @click="saveSubmission">
                    保存投稿状态与复盘数据
                  </el-button>
                </el-form-item>
              </el-form>
              <div class="text-muted">
                提醒：6,000 字只是签约申请条件、不保证签约；档位为千字万金第五期活动档位，保底须编辑评估、非自动获得，
                最高档不是预期收入；活动须 2027-01-31 前完成签约。回填「已投稿」前请核对字数档位。
              </div>
            </el-tab-pane>
          </el-tabs>
        </template>
        <EmptyHint v-else-if="!detailLoading" text="详情加载失败，请关闭后重试" />
      </div>
    </el-drawer>
    <el-dialog v-model="cleanupVisible" title="清理头条误建短故事" width="min(720px, 94vw)">
      <p class="text-muted">新闻热点应写微头条/文章，不应写短故事。以下为热点误建的短故事存量稿（含已淘汰/失败、未投稿）。勾选后可一键迁移到头条模块（原稿归档不删，迁移后到头条模块查看），也可批量归档或删除；已投稿稿不在清单内。</p>
      <el-table :data="cleanupItems" v-loading="cleanupLoading" @selection-change="(rows: any[]) => cleanupSelected = rows" max-height="420" empty-text="没有头条误建的短故事">
        <el-table-column type="selection" width="45" />
        <el-table-column label="标题" min-width="240" prop="title" show-overflow-tooltip />
        <el-table-column label="状态" width="100">
          <template #default="{ row }">{{ labelOf(SHORT_STORY_STATUS_LABELS, row.status) }}</template>
        </el-table-column>
        <el-table-column label="来源" min-width="160" prop="reason" />
      </el-table>
      <template #footer>
        <el-button @click="cleanupVisible = false">取消</el-button>
        <el-button type="primary" :disabled="!cleanupSelected.length || cleaning" :loading="cleaning" @click="doCleanup('migrate_toutiao')">一键迁移到头条</el-button>
        <el-button :disabled="!cleanupSelected.length || cleaning" :loading="cleaning" @click="doCleanup('archive')">批量归档</el-button>
        <el-button type="danger" :disabled="!cleanupSelected.length || cleaning" :loading="cleaning" @click="doCleanup('delete')">批量删除</el-button>
      </template>
    </el-dialog>
  </div>
</template>

<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, reactive, ref } from 'vue'
import { ElMessage, ElMessageBox } from 'element-plus'
import { del, get, post, put } from '../api'
import { fmtNum, fmtTime, itemsOf, normalizeParagraphs } from '../format'
import {
  labelOf,
  SCORE_LABELS,
  SEVERITY_LABELS,
  SHORT_STORY_STATUS_LABELS,
  SOURCE_LABELS,
  STAGE_LABELS,
  SUBMISSION_STATUS_LABELS,
  WORD_TIER_LABELS,
} from '../labels'
import { copyText } from '../clipboard'
import PageHeader from '../components/PageHeader.vue'
import Pager from '../components/Pager.vue'
import StatusTag from '../components/StatusTag.vue'
import EmptyHint from '../components/EmptyHint.vue'
import ModelBadge from '../components/ModelBadge.vue'
import ModelSummary from '../components/ModelSummary.vue'
import { hasModelSummary, pickAttribution } from '../modelAttribution'

const STATUS_OPTIONS = ['draft', 'queued', 'generating', 'reviewing', 'revising', 'ready', 'failed', 'eliminated']
const SUBMISSION_OPTIONS = ['not_submitted', 'submitted', 'signed', 'rejected']
const ACTIVE_STATUSES = ['queued', 'generating', 'reviewing', 'revising']
const GENRES = [
  '女性成长', '年代言情', '脑洞', '玄幻', '仙侠', '宫斗', '宅斗', '古代言情', '现代言情',
  '都市言情', '甜宠', '虐恋', '复仇爽文', '重生', '穿越', '悬疑', '惊悚', '科幻', '奇幻',
  '武侠', '历史', '军事', '末世', '系统', '职场', '家庭伦理', '青春校园', '现实题材', '其他',
]
const TIERS: Record<string, { min: number; max: number; def: number }> = {
  ultra_short: { min: 8000, max: 24900, def: 12000 },
  mid_short: { min: 25000, max: 80000, def: 40000 },
}
const SEGMENT_FALLBACK = ['困境钩子', '矛盾升级', '秘密揭露重大选择', '冲突爆发核心反转', '情绪兑现收束']
const SETTING_LABELS: Record<string, string> = {
  protagonist: '主角', heroine: '女主', hero: '男主', antagonist: '对手/反派', villain: '反派',
  characters: '人物', character: '人物', relationships: '人物关系', relationship: '人物关系',
  core_conflict: '核心冲突', conflict: '核心冲突', hook: '困境钩子', opening_hook: '困境钩子',
  world: '世界观', worldview: '世界观', background: '背景', setting: '背景设定', era: '时代背景',
  theme: '主题', tone: '基调', style: '风格', ending: '结局', twist: '反转', climax: '高潮',
  selling_points: '卖点', highlights: '看点', target_audience: '目标读者', audience: '目标读者',
  premise: '梗概', synopsis: '简介', genre: '题材', tags: '标签', title: '标题',
  motivation: '主角动机', goal: '主角目标', stakes: '代价/赌注', secret: '秘密/底牌',
  golden_finger: '金手指', cheat: '金手指', system: '系统设定', rules: '规则',
  timeline: '时间线', location: '主要场景', scenes: '关键场景', emotional_arc: '情感线',
  arc: '成长弧光', foreshadowing: '伏笔', payoff: '爽点/回收', taboos: '禁忌/避雷',
}
const DIMENSION_LABELS: Record<string, string> = {
  ...SCORE_LABELS,
  opening: '困境钩子', hook: '困境钩子', ending: '情绪兑现收束', pacing: '节奏',
  word_count: '字数', compliance: '合规', originality: '原创性', title: '标题',
  synopsis: '简介', logic: '逻辑', timeline: '时间线', continuity: '前后连贯性',
  character_consistency: '人物一致性', repetition: '重复', typo: '错别字',
  paragraph: '段落格式', emotion: '情绪张力', conflict: '冲突清晰度',
  unlock: '30%解锁点', reversal: '反转合理性', water: '重复注水', tier: '字数档位',
}

const cleanupVisible = ref(false)
const cleanupLoading = ref(false)
const cleanupItems = ref<any[]>([])
const cleanupSelected = ref<any[]>([])
const cleaning = ref(false)
async function openCleanup() {
  if (cleanupLoading.value) return
  cleanupVisible.value = true
  cleanupLoading.value = true
  try {
    const r: any = await get('/api/short-stories/auto-created-toutiao')
    cleanupItems.value = r?.items || []
    cleanupSelected.value = []
  } catch (e) { /* 拦截器已提示 */ } finally { cleanupLoading.value = false }
}
async function doCleanup(action: string) {
  if (cleaning.value || !cleanupSelected.value.length) return
  const n = cleanupSelected.value.length
  try {
    const confirmText = action === 'migrate_toutiao'
      ? `确认把选中的 ${n} 篇热点误建短故事迁移到头条模块？迁移后在头条模块生成微头条/文章，原稿归档不删除，请到头条模块查看。`
      : `确认${action === 'delete' ? '删除' : '归档'}选中的 ${n} 篇热点误建短故事？`
    await ElMessageBox.confirm(
      confirmText,
      action === 'migrate_toutiao' ? '迁移到头条' : '批量清理',
      { type: 'warning', confirmButtonText: action === 'migrate_toutiao' ? '确认迁移' : '确认清理', cancelButtonText: '取消' })
  } catch { return }
  cleaning.value = true
  try {
    const r: any = await post('/api/short-stories/auto-created-toutiao/cleanup', {
      story_ids: cleanupSelected.value.map((x: any) => x.id), action, confirm: true })
    ElMessage.success(action === 'migrate_toutiao'
      ? `已迁移 ${(r?.done || []).length} 篇到头条模块，原稿已归档，请到头条模块查看`
      : `已清理 ${(r?.done || []).length} 篇`)
    cleanupVisible.value = false
    cleanupSelected.value = []
    await load()
  } catch (e) { /* 拦截器已提示 */ } finally { cleaning.value = false }
}
const loading = ref(false)
const items = ref<any[]>([])
const total = ref(0)
const page = ref(1)
const pageSize = ref(12)
const search = ref('')
const status = ref('')
const genre = ref('')

const isMobile = ref(typeof window !== 'undefined' && window.innerWidth <= 768)
const descColumn = computed(() => (isMobile.value ? 1 : 2))
function onResize() {
  isMobile.value = window.innerWidth <= 768
}

function idOf(row: any): string {
  return String(row?.id ?? row?._id ?? '')
}
function isActive(s: any): boolean {
  return ACTIVE_STATUSES.includes(String(s || ''))
}

/** 档位徽标：以目标档为准，实际超档单独标「超档」，不改成另一档标签 */
function tierBadge(row: any): { text: string; type: 'success' | 'warning' | 'danger' | 'info' | 'primary' } {
  const wt = row?.word_tier
  const targetLabel = labelOf(WORD_TIER_LABELS, row?.target_tier)
  const words = Number(row?.actual_words)
  if (!row?.actual_words || isNaN(words)) {
    return { text: `目标${targetLabel}`, type: 'info' }
  }
  const overTier = wt && typeof wt === 'object'
    ? Boolean(wt.over_tier)
    : Boolean(TIERS[String(row?.target_tier || '')] && words > TIERS[String(row.target_tier)].max)
  if (overTier) return { text: `${targetLabel}·超档`, type: 'danger' }
  if (words < 6000) return { text: `${targetLabel}·字数不足`, type: 'danger' }
  const range = TIERS[String(row?.target_tier || '')]
  if (range && words < range.min) return { text: `${targetLabel}·未达下限`, type: 'warning' }
  return { text: targetLabel, type: 'success' }
}

function wordsWarning(row: any): string {
  const words = Number(row?.actual_words)
  if (!row?.actual_words || isNaN(words)) return ''
  if (words < 6000) return '未达6,000字签约申请条件'
  const range = TIERS[String(row?.target_tier || '')]
  if (range && (words < range.min || words > range.max)) {
    return `不在目标${labelOf(WORD_TIER_LABELS, row.target_tier)}档区间`
  }
  return ''
}

async function load(silent = false): Promise<boolean> {
  if (!silent) {
    loading.value = true
    pollPaused = false // 手动刷新恢复轮询
  }
  try {
    const data: any = await get(
      '/api/short-stories',
      {
        page: page.value,
        page_size: pageSize.value,
        status: status.value || undefined,
        genre: genre.value || undefined,
        search: search.value || undefined,
      },
      silent ? { silent: true } : undefined,
    )
    items.value = itemsOf(data)
    total.value = data?.total ?? items.value.length
    return true
  } catch (e) {
    /* 拦截器已提示；轮询 silent 不弹窗 */
    return false
  } finally {
    if (!silent) loading.value = false
    ensurePolling()
  }
}

function reload() {
  page.value = 1
  load()
}
function resetFilters() {
  search.value = ''
  status.value = ''
  genre.value = ''
  reload()
}

/* ---------------- 新建 / 编辑 ---------------- */
const formVisible = ref(false)
const saving = ref(false)
const editingId = ref('')
const candidates = ref<any[]>([])
const candidatesLoading = ref(false)
const form = reactive({
  title: '',
  synopsis: '',
  premise: '',
  genre: '',
  target_tier: 'ultra_short',
  target_words: TIERS.ultra_short.def,
  tagsText: '',
  topic_candidate_id: '',
})
const tierRange = computed(() => TIERS[form.target_tier] || TIERS.ultra_short)
const targetWordsError = computed(() => {
  const w = Number(form.target_words)
  if (!w || isNaN(w)) return '请填写目标字数'
  if (w < tierRange.value.min || w > tierRange.value.max) {
    return `目标字数须在${labelOf(WORD_TIER_LABELS, form.target_tier)}档 ${fmtNum(tierRange.value.min)}–${fmtNum(tierRange.value.max)} 字之间`
  }
  return ''
})

function onTierChange(tier: string) {
  const range = TIERS[tier] || TIERS.ultra_short
  if (!form.target_words || form.target_words < range.min || form.target_words > range.max) {
    form.target_words = range.def
  }
}

function resetForm() {
  form.title = ''
  form.synopsis = ''
  form.premise = ''
  form.genre = ''
  form.target_tier = 'ultra_short'
  form.target_words = TIERS.ultra_short.def
  form.tagsText = ''
  form.topic_candidate_id = ''
}

async function loadCandidates() {
  candidatesLoading.value = true
  try {
    const data: any = await get('/api/topics', { page: 1, page_size: 50 }, { silent: true })
    // 新闻热点候选只进头条模块，不出现在短故事新建下拉里
    candidates.value = itemsOf(data).filter((c: any) => !isHotspotCandidate(c))
  } catch (e) {
    candidates.value = [] // 候选拉取失败不阻断新建，可手填候选ID
  } finally {
    candidatesLoading.value = false
  }
}

function onCandidateChange(id: string) {
  const c = candidates.value.find((x) => idOf(x) === String(id || ''))
  if (!c) return
  if (!form.title) form.title = c.title || ''
  if (!form.genre) form.genre = c.genre || ''
  if (!form.premise) {
    form.premise = [c.premise, c.core_conflict, c.hook].filter(Boolean).join('\n')
  }
  if (!form.synopsis) form.synopsis = c.hook || c.premise || ''
  ElMessage.success('已带入选题候选内容，可继续修改')
}

function openCreate() {
  editingId.value = ''
  resetForm()
  formVisible.value = true
  loadCandidates()
}

async function openEdit(row: any) {
  let src = row
  if (!row?.premise && idOf(row)) {
    try {
      src = (await get(`/api/short-stories/${idOf(row)}`, undefined, { silent: true })) || row
    } catch (e) {
      src = row
    }
  }
  editingId.value = idOf(src) || idOf(row)
  form.title = src?.title || ''
  form.synopsis = src?.synopsis || ''
  form.premise = src?.premise || ''
  form.genre = src?.genre || ''
  form.target_tier = TIERS[String(src?.target_tier)] ? String(src.target_tier) : 'ultra_short'
  form.target_words = Number(src?.target_words) || tierRange.value.def
  form.tagsText = (src?.tags || []).join('，')
  form.topic_candidate_id = src?.topic_candidate_id || ''
  formVisible.value = true
}

async function submitForm(generateAfter: boolean) {
  if (!form.title.trim()) return ElMessage.warning('请填写标题')
  if (!form.genre.trim()) return ElMessage.warning('请选择或输入题材')
  if (!form.premise.trim() && !form.synopsis.trim()) return ElMessage.warning('请填写梗概或简介')
  if (targetWordsError.value) return ElMessage.warning(targetWordsError.value)
  const body: any = {
    title: form.title.trim(),
    synopsis: form.synopsis.trim(),
    premise: form.premise.trim(),
    genre: form.genre.trim(),
    target_tier: form.target_tier,
    target_words: Number(form.target_words),
    tags: form.tagsText.split(/[,，、\s]+/).map((t) => t.trim()).filter(Boolean),
  }
  if (!editingId.value && form.topic_candidate_id) body.topic_candidate_id = form.topic_candidate_id
  saving.value = true
  try {
    let created: any = null
    if (editingId.value) {
      await put(`/api/short-stories/${editingId.value}`, body)
      ElMessage.success('已保存')
      if (detail.value && idOf(detail.value) === editingId.value) await fetchDetail(editingId.value, true)
    } else {
      created = await post('/api/short-stories', body)
      ElMessage.success(generateAfter ? '已创建，开始生成' : '草稿已保存')
    }
    formVisible.value = false
    await load()
    const newId = idOf(created) || idOf(created?.story) || idOf(created?.short_story)
    if (!editingId.value && newId) {
      await openDetail({ id: newId, title: body.title })
      if (generateAfter) await generate(detail.value || { id: newId }, true)
    } else if (generateAfter && !newId) {
      ElMessage.warning('已创建，但未拿到短故事编号，请在列表中点击生成')
    }
  } catch (e) {
    /* 拦截器已提示 */
  } finally {
    saving.value = false
  }
}

/* ---------------- 详情 ---------------- */
const drawerVisible = ref(false)
const detailLoading = ref(false)
const detail = ref<any>(null)
const currentRow = ref<any>(null)
const detailTab = ref('content')
const previewVersion = ref<any>(null)
const pkg = ref<any>(null)
const packageLoading = ref(false)
const generatingId = ref('')
const reworkingId = ref('')
const submissionSaving = ref(false)
const submissionForm = reactive<{
  submission_status: string
  note: string
  reads: number | null
  signed: string
  income: number | null
}>({ submission_status: 'not_submitted', note: '', reads: null, signed: '', income: null })
/** 上次与后端同步的投稿表单快照；轮询刷新时不覆盖用户正在填写的内容 */
const submissionSynced = ref(JSON.stringify(submissionForm))

function contentOf(d: any): string {
  if (!d) return ''
  if (typeof d.content === 'string' && d.content) return d.content
  if (typeof d.current_version?.content === 'string') return d.current_version.content
  if (typeof d.current_content === 'string') return d.current_content
  const versions = Array.isArray(d.versions) ? d.versions : []
  const withContent = versions.filter((v: any) => typeof v?.content === 'string' && v.content)
  return withContent.length ? withContent[withContent.length - 1].content : ''
}

const currentVersionNo = computed(() => {
  const d = detail.value
  if (!d) return null
  return d.current_version?.version ?? d.current_version?.version_number ?? d.current_version_no ?? d.version ?? null
})

const detailWordsAlert = computed(() => {
  const d = detail.value
  if (!d?.actual_words) return ''
  const warning = wordsWarning(d)
  if (!warning) return ''
  return `${warning}（实际 ${fmtNum(d.actual_words)} 字，目标${labelOf(WORD_TIER_LABELS, d.target_tier)}档 ${fmtNum(TIERS[String(d.target_tier)]?.min)}–${fmtNum(TIERS[String(d.target_tier)]?.max)} 字）；6,000 字只是签约申请条件、不保证签约，活动须 2027-01-31 前完成签约`
})

/** 短故事投稿线（Qin 定版 88 分，86–88 贴线多润色一轮；与长篇 85 分区分）。
 * 只读后端现行配置投稿线，不读存量稿里旧投稿线，避免旧线误判达标。 */
const DEFAULT_PASS_SCORE = 88
function passScoreOf(row: any): number {
  const v = row?.pass_score ?? row?.submission_package?.pass_score
  return v != null && !isNaN(Number(v)) ? Number(v) : DEFAULT_PASS_SCORE
}

/** 新闻热点候选识别（与后端同口径）：只进头条，不进短故事/长篇 */
function isHotspotCandidate(c: any): boolean {
  if (!c || typeof c !== 'object') return false
  if (String(c.toutiao_type || '').trim()) return true
  if (String(c.toutiao_dedupe_key || '').trim()) return true
  if (c.routed_to === 'toutiao') return true
  const source = String(c.source || '')
  if (source.includes('头条') || source.includes('热点') || source.toLowerCase().includes('toutiao')) return true
  if (/^【(资讯解读|微头条观点|短故事素材|长篇题材)】/.test(String(c.title || '').trim())) return true
  return !!(c.evidence && String(c.evidence.event_title || '').trim())
}

/** 存量热点误建短故事：不再显示生成/一键返工，提示迁移到头条 */
function isHotspotMiscreated(row: any): boolean {
  if (!row) return false
  if (typeof row.is_hotspot_miscreated === 'boolean') return row.is_hotspot_miscreated
  if (/^【(资讯解读|微头条观点|短故事素材|长篇题材)】/.test(String(row.title || '').trim())) return true
  return isHotspotCandidate(row.topic_snapshot)
}

/** 合规是否阻断（投稿包/详情任一来源）：阻断时禁止复制正文 */
const complianceBlocked = computed(() =>
  !!(pkg.value?.compliance_blocked
    || detail.value?.compliance_blocked
    || detail.value?.submission_package?.compliance_blocked),
)

/** 投稿质量分归一：submission_quality 可为数字或对象，缺失不白屏 */
function qualityScoreOf(row: any): number | null {
  const raw = row?.submission_quality ?? row?.quality_score ?? row?.submission_score
  const v = typeof raw === 'object' && raw !== null
    ? raw.score ?? raw.total_score ?? raw.quality_score ?? raw.value
    : raw
  return v != null && !isNaN(Number(v)) ? Number(v) : null
}

function isEliminated(row: any): boolean {
  if (!row) return false
  if (row.status === 'eliminated' || row.eliminated === true || row.is_eliminated === true) return true
  const raw = row.submission_quality
  return !!(raw && typeof raw === 'object' && (raw.eliminated === true || raw.is_eliminated === true || raw.status === 'eliminated'))
}

/** 严格审核总分（后端 review_total）；缺失返回 null，不编造 */
function reviewTotalOf(row: any): number | null {
  const v = row?.review_total
  return v != null && v !== '' && !isNaN(Number(v)) ? Number(v) : null
}

/**
 * 是否真正达标：只认后端门禁结论（单分数过线不算达标）。
 * 后端未带门禁结论时返回 null 显示「待复核」，不按单分数标达标。
 */
function gatePassed(row: any): boolean | null {
  if (typeof row?.gate_passed === 'boolean') return row.gate_passed
  if (typeof row?.submission_package?.gate_passed === 'boolean') {
    return row.submission_package.gate_passed
  }
  return null
}

/** 阻断（未达标/淘汰）原因人话：优先后端 blocking_reason(s)，旧数据兜底淘汰原因 */
function blockingReasonOf(row: any): string {
  if (typeof row?.blocking_reason === 'string' && row.blocking_reason.trim()) return row.blocking_reason.trim()
  if (Array.isArray(row?.blocking_reasons)) {
    const joined = row.blocking_reasons.map((r: any) => String(r ?? '').trim()).filter(Boolean).join('；')
    if (joined) return joined
  }
  if (typeof row?.elimination_reason === 'string' && row.elimination_reason.trim()) return row.elimination_reason.trim()
  if (Array.isArray(row?.elimination_diagnosis)) {
    return row.elimination_diagnosis.map((r: any) => String(r ?? '').trim()).filter(Boolean).join('；')
  }
  return ''
}

/** 生成失败原因（与淘汰区分，不混称淘汰） */
function failureReasonOf(row: any): string {
  const v = row?.error || row?.last_error || ''
  return typeof v === 'string' ? v.trim() : String(v)
}

/**
 * 能否一键返工：淘汰/失败且后端 can_rework 为真；
 * 旧数据未带该字段时以已有正文字数兜底，后端明确为假则不显示。
 */
function canRework(row: any): boolean {
  if (!row || isActive(row.status) || isHotspotMiscreated(row)) return false
  if (row.status !== 'eliminated' && row.status !== 'failed' && !isEliminated(row)) return false
  if (typeof row.can_rework === 'boolean') return row.can_rework
  return Number(row.actual_words) > 0
}

const qualityInfo = computed(() => {
  const d = detail.value
  const raw = d?.submission_quality
  const obj = raw && typeof raw === 'object' ? raw : {}
  const blockingReason = blockingReasonOf(d)
  return {
    score: qualityScoreOf(d),
    reviewTotal: reviewTotalOf(d),
    gatePassed: gatePassed(d),
    blockingReason,
    passScore: passScoreOf(d),
    grade: obj.grade || obj.level || obj.rating || '',
    // 生成失败与淘汰分开说：失败行不再标淘汰
    eliminated: isEliminated(d) && d?.status !== 'failed',
    reason: blockingReason
      || [...(obj.elimination_reasons || []), ...(d?.elimination?.reasons || [])]
        .map((r: any) => r?.label).filter(Boolean)
        .filter((v: string, i: number, a: string[]) => a.indexOf(v) === i).join('；')
      || obj.reason || '',
  }
})

/** 数据复盘归一：metrics / submission_metrics / review_metrics 任一 */
function metricsOf(row: any): { reads: number | null; signed: boolean | null; revenue: number | null } | null {
  const raw = row?.metrics || row?.submission_metrics || row?.review_metrics
  if (!raw || typeof raw !== 'object') return null
  const num = (v: any) => (v != null && v !== '' && !isNaN(Number(v)) ? Number(v) : null)
  const signedRaw = raw.signed ?? raw.is_signed
  return {
    reads: num(raw.reads ?? raw.read_count ?? raw.views),
    signed: typeof signedRaw === 'boolean' ? signedRaw : null,
    revenue: num(raw.revenue ?? raw.income ?? raw.earnings),
  }
}
const metricsInfo = computed(() => metricsOf(detail.value))

const progressInfo = computed(() => {
  const d = detail.value
  if (!d) return null
  const raw = d.progress || d.task?.progress || d.task || null
  if (!isActive(d.status) && d.status !== 'failed') return null
  if (!raw && !isActive(d.status)) return null
  const stage = raw?.stage || raw?.current_stage || raw?.checkpoint?.stage || raw?.status || d.status
  let percent: number | null = null
  const p = raw?.percent ?? raw?.percentage ?? raw?.progress_percent ?? (typeof raw?.progress === 'number' ? raw.progress : null)
  if (p != null && !isNaN(Number(p))) {
    percent = Number(p) <= 1 ? Math.round(Number(p) * 100) : Math.min(100, Math.round(Number(p)))
  }
  if (d.status === 'ready') percent = 100
  return {
    stageText: stage ? labelOf(STAGE_LABELS, stage, labelOf(SHORT_STORY_STATUS_LABELS, stage)) : '',
    percent,
    message: raw?.message || raw?.detail || raw?.current_step || '',
  }
})

function textOf(v: any): string {
  if (v == null) return ''
  if (typeof v === 'string') return v
  if (Array.isArray(v)) return v.map(textOf).filter(Boolean).join('、')
  if (typeof v === 'object') {
    if (v.name || v.title || v.text) return String(v.name || v.title || v.text)
    return Object.entries(v)
      .filter(([, val]) => val != null && val !== '')
      .map(([k, val]) => `${SETTING_LABELS[k] || k}：${textOf(val)}`)
      .join('；')
  }
  return String(v)
}

const outlineSegments = computed(() => {
  const raw = detail.value?.outline
  if (!raw) return []
  let list: any[] = []
  if (Array.isArray(raw)) list = raw
  else if (Array.isArray(raw.segments)) list = raw.segments
  else if (Array.isArray(raw.parts)) list = raw.parts
  else if (Array.isArray(raw.items)) list = raw.items
  else if (typeof raw === 'string') list = raw.split(/\n{2,}/).filter(Boolean).map((t) => ({ text: t }))
  else if (typeof raw === 'object') {
    list = Object.entries(raw)
      .filter(([k, v]) => v != null && v !== '' && k !== 'model_attribution' && !k.endsWith('_attribution'))
      .map(([k, v]) => (typeof v === 'object' ? { title: SETTING_LABELS[k] || k, ...v } : { title: SETTING_LABELS[k] || k, text: v }))
  }
  return list.map((seg: any, i: number) => {
    if (typeof seg === 'string') return { title: SEGMENT_FALLBACK[i] || `第${i + 1}段`, text: seg, words: null, purpose: '' }
    return {
      title: seg?.title || seg?.name || seg?.heading || seg?.stage_label || SEGMENT_FALLBACK[i] || `第${i + 1}段`,
      text: textOf(seg?.summary ?? seg?.content ?? seg?.description ?? seg?.detail ?? seg?.text ?? ''),
      words: seg?.target_words ?? seg?.word_target ?? seg?.words ?? null,
      purpose: textOf(seg?.purpose ?? seg?.goal ?? ''),
    }
  })
})

const settingEntries = computed(() => {
  const raw = detail.value?.setting_card
  if (!raw || typeof raw !== 'object') return []
  const skip = new Set(['id', '_id', 'short_story_id', 'created_at', 'updated_at', 'version'])
  return Object.entries(raw)
    .filter(([k, v]) => !skip.has(k) && !k.endsWith('_attribution') && v != null && v !== '' && !(Array.isArray(v) && !v.length))
    .map(([k, v]) => ({ label: SETTING_LABELS[k] || k, value: textOf(v) }))
    .filter((e) => e.value)
})

function dimensionLabel(v: any): string {
  return DIMENSION_LABELS[String(v)] || String(v)
}
function severityType(s: any): 'danger' | 'warning' | 'info' {
  if (s === 'critical') return 'danger'
  if (s === 'major') return 'warning'
  return 'info'
}

const reviewsList = computed(() => {
  const raw = detail.value?.reviews
  const list = Array.isArray(raw) ? raw : raw ? [raw] : []
  const num = (v: any) => (v != null && v !== '' && !isNaN(Number(v)) ? Number(v) : null)
  return list.map((r: any) => {
    const metrics = r?.metrics || r?.submission_quality || {}
    const issuesRaw = r?.issues?.length
      ? r.issues
      : [
          ...(r?.quality?.issues || []),
          ...(r?.originality?.issues || []),
          ...(r?.compliance?.violations || []),
          ...(r?.deterministic_issues || []),
          ...(r?.problems || r?.findings || []),
        ]
    const dimsRaw = r?.dimensions || metrics?.dimensions || {}
    const passScore = qualityInfo.value.passScore
    const score = num(r?.total_score ?? r?.score ?? r?.overall_score ?? r?.quality?.total ?? metrics?.review_total)
    const submissionScore = num(r?.submission_score ?? metrics?.submission_score ?? metrics?.score)
    const passed = r?.passed ?? r?.is_passed ?? null
    let failureReasons = (Array.isArray(r?.failure_reasons) ? r.failure_reasons : [])
      .map((x: any) => textOf(x?.label ?? x))
      .filter(Boolean)
    if (passed === false && !failureReasons.length) {
      failureReasons = (metrics?.elimination_reasons || [])
        .map((x: any) => textOf(x?.label ?? x))
        .filter(Boolean)
      if (score != null && score < passScore) failureReasons.push(`严格审核总分 ${score} 低于投稿线 ${passScore}`)
      if (submissionScore != null && submissionScore < passScore) {
        failureReasons.push(`投稿质量分 ${submissionScore} 低于投稿线 ${passScore}`)
      }
      if (!failureReasons.length) failureReasons.push('本轮未通过严格审核，详见维度分与问题清单')
    }
    return {
      // 三路审查各自的模型归属（只展示，不进正文/投稿包）
      qualityAttribution:
        pickAttribution(r?.quality) || r?.model_attributions?.quality || pickAttribution(r, ['quality_attribution']),
      originalityAttribution:
        pickAttribution(r?.originality) || r?.model_attributions?.originality || pickAttribution(r, ['originality_attribution']),
      complianceAttribution:
        pickAttribution(r?.compliance) || r?.model_attributions?.compliance || pickAttribution(r, ['compliance_attribution']),
      round: r?.round ?? r?.revision_round ?? null,
      score,
      submissionScore,
      passScore,
      dimensionFloor: num(r?.dimension_floor ?? metrics?.dimension_floor) ?? 80,
      dimensions: Object.entries(dimsRaw)
        .filter(([, v]) => num(v) != null)
        .map(([key, v]) => ({ key, label: dimensionLabel(key), value: num(v) as number })),
      failureReasons,
      passed,
      summary: textOf(r?.summary ?? r?.quality?.summary ?? r?.comment ?? r?.overall_comment ?? ''),
      created_at: r?.created_at,
      issues: (Array.isArray(issuesRaw) ? issuesRaw : []).map((issue: any) =>
        typeof issue === 'string'
          ? { severity: 'unknown', dimension: '', description: issue, evidence: '', suggestion: '' }
          : {
              severity: issue?.severity || issue?.level || 'unknown',
              dimension: issue?.dimension || issue?.category || '',
              description: textOf(
                issue?.description ?? issue?.message ?? issue?.detail ?? issue?.problem ?? issue?.type ?? '',
              ),
              evidence: textOf(issue?.evidence ?? issue?.quote ?? ''),
              suggestion: textOf(issue?.suggestion ?? issue?.fix ?? issue?.recommendation ?? ''),
            },
      ),
    }
  })
})

const versionsList = computed(() => {
  const raw = detail.value?.versions
  const list = Array.isArray(raw) ? [...raw] : []
  return list.sort(
    (a: any, b: any) =>
      Number(b?.version ?? b?.version_number ?? 0) - Number(a?.version ?? a?.version_number ?? 0),
  )
})

/** 当前版本写作模型：版本归属优先，其次详情级归属（只在元数据区展示） */
const currentVersionAttribution = computed(() => {
  const cur = versionsList.value.find((v: any) => isCurrentVersion(v)) || versionsList.value[0]
  return pickAttribution(cur) || pickAttribution(detail.value)
})

function isCurrentVersion(row: any): boolean {
  const cur = currentVersionNo.value
  if (cur == null) return false
  return Number(row?.version ?? row?.version_number) === Number(cur)
}

/* 投稿包（详情内嵌或单独接口，防御式归一） */
const packageTitles = computed<string[]>(() => {
  const raw = pkg.value?.titles || pkg.value?.title_candidates || []
  return (Array.isArray(raw) ? raw : []).map((t: any) => (typeof t === 'string' ? t : t?.title || '')).filter(Boolean)
})
const packageTags = computed<string[]>(() => {
  const raw = pkg.value?.tags || detail.value?.tags || []
  return Array.isArray(raw) ? raw.map(String) : String(raw).split(/[,，、]/).filter(Boolean)
})
const packageWarnings = computed<string[]>(() => {
  const raw = pkg.value?.warnings || []
  return (Array.isArray(raw) ? raw : [raw]).map((w: any) => textOf(w?.message ?? w?.text ?? w)).filter(Boolean)
})
const packageChecklist = computed(() => {
  const raw = pkg.value?.checklist || []
  return (Array.isArray(raw) ? raw : []).map((c: any) => {
    if (typeof c === 'string') return { text: c, done: null as boolean | null }
    const doneRaw = c?.done ?? c?.passed ?? c?.ok ?? c?.checked
    return {
      text: textOf(c?.text ?? c?.label ?? c?.item ?? c?.name ?? ''),
      done: typeof doneRaw === 'boolean' ? doneRaw : c?.status === 'done' ? true : c?.status === 'failed' ? false : null,
    }
  }).filter((c: any) => c.text)
})

/** 章节目录清单：投稿包 chapters/chapter_directory 防御式归一 */
const chapterDirectory = computed(() => {
  const raw = pkg.value?.chapters || pkg.value?.chapter_directory || []
  return (Array.isArray(raw) ? raw : []).map((c: any, i: number) => ({
    number: Number(c?.number ?? i + 1),
    heading: textOf(c?.heading || (c?.title ? `第${c?.number ?? i + 1}章 ${c.title}` : '')),
    wordCount: Number(c?.word_count ?? c?.publish_words ?? 0),
  })).filter((c: any) => c.heading)
})

/** 试读节点建议：投稿包或详情任一来源，字段防御式归一 */
const trialNode = computed(() => {
  const raw = pkg.value?.trial_reading_node || pkg.value?.trial_reading || detail.value?.trial_reading_node || detail.value?.trial_reading
  if (!raw || typeof raw !== 'object') return null
  const num = (v: any) => (v != null && v !== '' && !isNaN(Number(v)) ? Number(v) : null)
  let percent = num(raw.percent ?? raw.ratio ?? raw.percentage)
  if (percent != null && percent <= 1) percent = Math.round(percent * 100)
  const node = {
    percent,
    word_offset: num(raw.word_offset ?? raw.offset ?? raw.word_count ?? raw.position),
    excerpt: textOf(raw.excerpt ?? raw.text ?? raw.preview ?? ''),
    reason: textOf(raw.reason ?? raw.rationale ?? raw.note ?? ''),
  }
  return node.percent != null || node.word_offset != null || node.excerpt || node.reason ? node : null
})

async function fetchDetail(id: string, silent = false): Promise<any> {
  const prevStatus = detail.value && idOf(detail.value) === id ? detail.value.status : null
  const data: any = await get(`/api/short-stories/${id}`, undefined, silent ? { silent: true } : undefined)
  const story = data?.story || data?.short_story || data
  if (story && typeof story === 'object') {
    detail.value = story
    if (story.submission_package) pkg.value = story.submission_package
    const formUntouched = JSON.stringify(submissionForm) === submissionSynced.value
    if (prevStatus === null || formUntouched) {
      const m = metricsOf(story)
      submissionForm.submission_status = story.submission_status || 'not_submitted'
      submissionForm.note = story.submission_note || ''
      submissionForm.reads = m?.reads ?? null
      submissionForm.signed = m?.signed === true ? 'yes' : m?.signed === false ? 'no' : ''
      submissionForm.income = m?.revenue ?? null
      submissionSynced.value = JSON.stringify(submissionForm)
    }
    if (prevStatus && isActive(prevStatus) && !isActive(story.status)) {
      if (story.status === 'ready') {
        ElMessage.success(`《${story.title || '短故事'}》生成完成，可查看正文与投稿包`)
        loadPackage(true)
      } else if (story.status === 'failed') {
        ElMessage.error(`《${story.title || '短故事'}》生成失败，可一键返工或重新生成`)
      } else if (story.status === 'eliminated') {
        ElMessage.warning(`《${story.title || '短故事'}》已被淘汰，可查看未达标原因后一键返工`)
      }
    }
  }
  return story
}

async function openDetail(row: any) {
  const id = idOf(row)
  if (!id) return
  currentRow.value = row
  detail.value = null
  pkg.value = null
  previewVersion.value = null
  detailTab.value = 'content'
  drawerVisible.value = true
  detailLoading.value = true
  try {
    await fetchDetail(id)
  } catch (e) {
    /* 拦截器已提示 */
  } finally {
    detailLoading.value = false
    ensurePolling()
  }
}

function onDrawerClose() {
  previewVersion.value = null
  ensurePolling()
}

function onTabChange(name: string | number) {
  if (name === 'package' && !pkg.value) loadPackage()
}

async function loadPackage(silent = false) {
  const id = idOf(detail.value) || idOf(currentRow.value)
  if (!id) return
  if (!silent) packageLoading.value = true
  try {
    const data: any = await get(
      `/api/short-stories/${id}/submission-package`,
      undefined,
      silent ? { silent: true } : undefined,
    )
    if (data) pkg.value = data?.submission_package || data
  } catch (e) {
    /* 非 silent 时拦截器已提示；未就绪不白屏 */
  } finally {
    if (!silent) packageLoading.value = false
  }
}

/* ---------------- 生成 / 一键返工 / 删除 / 投稿回填 ---------------- */
/** 已排队后同步列表与详情状态，生成与一键返工共用同一流程 */
async function afterQueued(id: string) {
  if (detail.value && idOf(detail.value) === id) detail.value = { ...detail.value, status: 'queued' }
  const listRow = items.value.find((x) => idOf(x) === id)
  if (listRow) listRow.status = 'queued'
  await load(true)
  if (drawerVisible.value && detail.value && idOf(detail.value) === id) {
    await fetchDetail(id, true).catch(() => undefined)
  }
}

async function generate(row: any, skipConfirm = false) {
  const id = idOf(row)
  if (!id || generatingId.value === id || reworkingId.value === id) return
  if (!skipConfirm && (row?.status === 'ready' || contentOf(row) || row?.actual_words)) {
    try {
      await ElMessageBox.confirm(
        '重新生成将产出新的设定卡、大纲与正文版本，当前版本仍保留在版本列表中。确认继续？',
        '重新生成',
        { type: 'warning', confirmButtonText: '重新生成', cancelButtonText: '取消' },
      )
    } catch (e) {
      return
    }
  }
  generatingId.value = id
  try {
    await post(`/api/short-stories/${id}/generate`)
    ElMessage.success('已排队生成，进度会自动刷新')
    await afterQueued(id)
  } catch (e) {
    /* 拦截器已提示 */
  } finally {
    generatingId.value = ''
    ensurePolling()
  }
}

/** 一键返工：保留大纲与正文，按阻断原因返工，不从头重新生成 */
async function rework(row: any) {
  const id = idOf(row)
  if (!id || reworkingId.value === id || generatingId.value === id || isActive(row?.status)) return
  const reason = blockingReasonOf(row) || (row?.status === 'failed' ? failureReasonOf(row) : '')
  try {
    await ElMessageBox.confirm(
      `一键返工将保留现有大纲与正文，按阻断原因返工${reason ? `（${reason}）` : ''}，不从头重新生成。返工会消耗模型调用，确认继续？`,
      '一键返工',
      { type: 'warning', confirmButtonText: '开始返工', cancelButtonText: '取消' },
    )
  } catch (e) {
    return
  }
  reworkingId.value = id
  try {
    await post(`/api/short-stories/${id}/rework`)
    ElMessage.success('已排队返工，进度会自动刷新')
    await afterQueued(id)
  } catch (e) {
    /* 拦截器已提示 */
  } finally {
    reworkingId.value = ''
    ensurePolling()
  }
}

async function remove(row: any) {
  const id = idOf(row)
  if (!id) return
  try {
    await ElMessageBox.confirm(
      `确认删除短故事《${row?.title || '未命名'}》？正文、版本与审查记录将一并删除。`,
      '删除短故事',
      { type: 'warning', confirmButtonText: '删除', cancelButtonText: '取消' },
    )
  } catch (e) {
    return
  }
  try {
    await del(`/api/short-stories/${id}`)
    ElMessage.success('已删除')
    if (detail.value && idOf(detail.value) === id) {
      drawerVisible.value = false
      detail.value = null
    }
    await load()
  } catch (e) {
    /* 拦截器已提示 */
  }
}

async function saveSubmission() {
  const id = idOf(detail.value)
  if (!id) return
  const words = Number(detail.value?.actual_words)
  if (
    (submissionForm.submission_status === 'submitted' || submissionForm.submission_status === 'signed') &&
    detail.value?.actual_words != null &&
    words < 6000
  ) {
    try {
      await ElMessageBox.confirm(
        `当前正文仅 ${fmtNum(words)} 字，未达到 6,000 字签约申请条件（达到也不保证签约）。仍要回填该状态吗？`,
        '字数不足提醒',
        { type: 'warning', confirmButtonText: '仍要保存', cancelButtonText: '取消' },
      )
    } catch (e) {
      return
    }
  }
  submissionSaving.value = true
  try {
    const metrics = {
      reads: submissionForm.reads,
      signed: submissionForm.signed === 'yes' ? true : submissionForm.signed === 'no' ? false : null,
      income: submissionForm.income,
    }
    await post(`/api/short-stories/${id}/submission-status`, {
      submission_status: submissionForm.submission_status,
      note: submissionForm.note.trim(),
      metrics,
    })
    ElMessage.success('投稿状态与复盘数据已保存')
    submissionForm.note = submissionForm.note.trim()
    submissionSynced.value = JSON.stringify(submissionForm)
    if (detail.value) {
      detail.value = {
        ...detail.value,
        submission_status: submissionForm.submission_status,
        submission_note: submissionForm.note,
        metrics: { ...metrics, revenue: metrics.income },
      }
    }
    await load(true)
  } catch (e) {
    /* 拦截器已提示 */
  } finally {
    submissionSaving.value = false
  }
}

/* ---------------- 复制 ---------------- */
async function copyPlain(text: any, okMsg = '已复制') {
  await copyText(text, okMsg)
}

async function copyVersionBody(row: any) {
  if (complianceBlocked.value) {
    return ElMessage.warning('合规未通过，投稿包已阻断，不能复制正文；须改稿复审通过后重新生成')
  }
  await copyPlain(normalizeParagraphs(row?.content), '该版本正文已复制（段间空行）')
}

async function copyBody() {
  // 合规阻断时禁止复制：只复制投稿包给出的可复制正文，
  // 投稿包为空时绝不回退复制详情正文绕过合规阻断
  if (complianceBlocked.value) {
    return ElMessage.warning('合规未通过，投稿包已阻断，不能复制正文；须改稿复审通过后重新生成')
  }
  if (!pkg.value?.copy_text) await loadPackage(true)
  if (pkg.value?.compliance_blocked) {
    return ElMessage.warning('合规未通过，投稿包已阻断，不能复制正文；须改稿复审通过后重新生成')
  }
  const text = pkg.value?.copy_text || ''
  if (!text) return ElMessage.warning('暂无可复制正文，请先生成完成并刷新投稿包')
  await copyPlain(text, '正文已复制，段落之间带空行，粘贴到番茄后台可保留段落')
}

/* ---------------- 生成中轮询（silent，不弹窗刷屏） ---------------- */
let pollTimer: ReturnType<typeof setInterval> | undefined
let polling = false
let pollFailures = 0
let pollPaused = false

function anyActive(): boolean {
  if (items.value.some((x) => isActive(x.status))) return true
  return drawerVisible.value && isActive(detail.value?.status)
}

function ensurePolling() {
  if (pollPaused) return
  if (anyActive() && !pollTimer) {
    pollTimer = setInterval(pollTick, 4000)
  } else if (!anyActive() && pollTimer) {
    clearInterval(pollTimer)
    pollTimer = undefined
  }
}

async function pollTick() {
  if (polling) return
  polling = true
  try {
    const prevListActive = items.value.filter((x) => isActive(x.status)).map((x) => idOf(x))
    const ok = await load(true)
    pollFailures = ok ? 0 : pollFailures + 1
    if (pollFailures >= 30) {
      // 后端长时间无响应则停轮询，避免无限静默请求；手动刷新可恢复
      if (pollTimer) clearInterval(pollTimer)
      pollTimer = undefined
      pollFailures = 0
      pollPaused = true
      ElMessage.warning('生成进度自动刷新已暂停（后端无响应），请稍后手动刷新')
      return
    }
    if (drawerVisible.value && detail.value && isActive(detail.value.status)) {
      await fetchDetail(idOf(detail.value), true).catch(() => undefined)
    } else if (prevListActive.length && !items.value.some((x) => isActive(x.status))) {
      const finished = items.value.find((x) => prevListActive.includes(idOf(x)))
      if (finished?.status === 'ready') ElMessage.success(`《${finished.title || '短故事'}》生成完成`)
      else if (finished?.status === 'failed') ElMessage.error(`《${finished.title || '短故事'}》生成失败，可一键返工或重新生成`)
      else if (finished?.status === 'eliminated') ElMessage.warning(`《${finished.title || '短故事'}》已被淘汰，可查看未达标原因后一键返工`)
    }
  } finally {
    polling = false
    ensurePolling()
  }
}

onMounted(() => {
  window.addEventListener('resize', onResize)
  load()
})
onBeforeUnmount(() => {
  window.removeEventListener('resize', onResize)
  if (pollTimer) clearInterval(pollTimer)
})
</script>

<style scoped>
.ss-ellipsis {
  max-width: 420px;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.ss-warn {
  color: #e6a23c;
  font-size: 13px;
  margin-top: 2px;
}
.ss-score-line {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 4px;
  margin-top: 4px;
  word-break: break-word;
}
.ss-reason {
  color: #c92a2a;
  font-size: 13px;
  line-height: 1.5;
  margin-top: 4px;
  max-width: 100%;
  display: -webkit-box;
  -webkit-line-clamp: 2;
  -webkit-box-orient: vertical;
  overflow: hidden;
  word-break: break-word;
  overflow-wrap: anywhere;
}
.ss-blocking-detail {
  color: #c92a2a;
  line-height: 1.6;
  margin-top: 4px;
  word-break: break-word;
  overflow-wrap: anywhere;
}
.ss-ops {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
}
.ss-ops .el-button {
  margin-left: 0;
  padding: 4px 6px;
}
.ss-wrap-alert :deep(.el-alert__title) {
  line-height: 1.6;
  word-break: break-word;
  overflow-wrap: anywhere;
}
.ss-actions {
  flex-wrap: wrap;
}
.spacer-flex {
  flex: 1;
}
.ss-progress {
  box-shadow: none;
}
.ss-outline {
  display: grid;
  grid-template-columns: 1fr;
  gap: 10px;
}
.ss-segment {
  border: 1px solid var(--nf-border);
  border-radius: 8px;
  padding: 12px 14px;
  background: #fbfcfe;
}
.ss-segment-head {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
  margin-bottom: 6px;
}
.ss-segment-body {
  white-space: pre-wrap;
  word-break: break-word;
  line-height: 1.8;
  font-size: 14px;
}
.ss-review {
  border: 1px solid var(--nf-border);
  border-radius: 8px;
  padding: 12px 14px;
  margin-bottom: 12px;
}
.ss-dimensions {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
  margin-bottom: 8px;
}
.ss-failure-reasons {
  color: #b91c1c;
  line-height: 1.7;
  margin-bottom: 8px;
  word-break: break-word;
}
.ss-failure-reasons ul {
  margin: 4px 0 0;
  padding-left: 20px;
}
.ss-review-summary {
  line-height: 1.8;
  margin-bottom: 8px;
  white-space: pre-wrap;
  word-break: break-word;
}
.ss-issue {
  border-left: 3px solid #f59e0b;
  background: #fffbf3;
  padding: 8px 12px;
  margin-bottom: 8px;
  line-height: 1.7;
  word-break: break-word;
}
.ss-titles,
.ss-checklist {
  display: grid;
  grid-template-columns: 1fr;
  gap: 8px;
}
.ss-title-row,
.ss-check-row {
  display: flex;
  align-items: center;
  gap: 8px;
  border: 1px solid var(--nf-border);
  border-radius: 8px;
  padding: 8px 12px;
  background: #fbfcfe;
  word-break: break-word;
}
.ss-title-row span {
  flex: 1;
  min-width: 0;
}
@media (max-width: 768px) {
  .ss-ellipsis {
    max-width: 70vw;
  }
  .ss-actions .el-button {
    min-height: 40px;
  }
  .ss-segment,
  .ss-review {
    padding: 10px 12px;
  }
}
</style>
