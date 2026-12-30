<template>
  <div>
    <PageHeader
      title="市场研究"
      description="主动采集公开榜单、分析题材趋势并生成选题候选；手工导入仅作补充"
    >
      <template #actions>
        <el-button type="primary" :loading="autoRunning" @click="runAuto">立即研究</el-button>
        <el-button @click="importVisible = true">手工导入</el-button>
        <el-button @click="doExport" :loading="exporting">导出 CSV</el-button>
        <el-button @click="collectVisible = true">单页采集</el-button>
        <el-button :loading="loading" @click="loadTab">刷新</el-button>
      </template>
    </PageHeader>

    <el-tabs v-model="tab" @tab-change="loadTab">
      <el-tab-pane label="自动研究" name="overview">
        <div class="nf-metrics" style="margin-bottom: 16px">
          <div class="nf-metric">
            <div class="nf-metric-label">自动研究</div>
            <div class="nf-metric-value">{{ autoStatus?.enabled ? '已开启' : '已关闭' }}</div>
            <div class="nf-metric-sub">每 {{ autoStatus?.interval_hours ?? 24 }} 小时主动采集公开榜单</div>
          </div>
          <div class="nf-metric">
            <div class="nf-metric-label">上次运行</div>
            <div class="nf-metric-value" style="font-size: 16px">{{ fmtTime(autoStatus?.last_run_at) }}</div>
            <div class="nf-metric-sub">
              {{ autoStatus?.latest_run ? `${labelOf(STATUS_LABELS, autoStatus.latest_run.status)} · 新增 ${autoStatus.latest_run.inserted ?? 0} 条` : '尚未运行，启动后将自动研究' }}
            </div>
          </div>
          <div class="nf-metric">
            <div class="nf-metric-label">下次运行</div>
            <div class="nf-metric-value" style="font-size: 16px">{{ autoStatus?.enabled ? fmtTime(autoStatus?.next_run_at) : '已关闭' }}</div>
            <div class="nf-metric-sub">{{ autoStatus?.running ? '正在采集与分析，请稍后刷新' : '也可点击右上角立即研究' }}</div>
          </div>
          <div class="nf-metric">
            <div class="nf-metric-label">启用来源</div>
            <div class="nf-metric-value">{{ enabledSourceCount }} / {{ (autoStatus?.sources || []).length }}</div>
            <div class="nf-metric-sub">官方榜单与第三方公开快照</div>
          </div>
        </div>

        <div class="nf-card">
          <div class="nf-card-title">
            <span>自动研究设置</span>
            <el-button size="small" type="primary" :loading="autoSaving" @click="saveAutoSettings">保存设置</el-button>
          </div>
          <el-form label-width="150px">
            <el-form-item label="主动自动研究">
              <el-switch v-model="autoForm.enabled" />
              <span class="text-muted" style="margin-left: 8px">关闭后不再周期采集，仍可手动立即研究</span>
            </el-form-item>
            <el-form-item label="研究间隔（小时）">
              <el-input-number v-model="autoForm.interval_hours" :min="1" :max="720" />
            </el-form-item>
            <el-form-item label="关注题材">
              <el-input v-model="autoForm.focus_keywords_text" placeholder="如：都市、玄幻、悬疑（逗号分隔，可留空）" style="max-width: 520px" />
              <div class="text-muted">命中关注题材的榜单条目会优先进入报告分析。</div>
            </el-form-item>
          </el-form>
          <div class="text-muted">{{ autoStatus?.compliance_note }}</div>
          <el-alert v-if="autoStatus?.latest_run?.error" type="warning" :closable="false" style="margin-top: 12px"
                    :title="autoStatus.latest_run.error" />
        </div>

        <div class="nf-card">
          <div class="nf-card-title">来源健康</div>
          <el-table :data="autoStatus?.sources || []" size="small" v-loading="loading">
            <el-table-column label="来源" min-width="210" show-overflow-tooltip>
              <template #default="{ row }">
                <div>{{ row.name }} <el-tag v-if="row.is_preset" size="small" type="info">预置</el-tag></div>
                <div class="text-muted">{{ row.ranking_name || row.url || '手工来源' }}</div>
              </template>
            </el-table-column>
            <el-table-column label="类型" width="120">
              <template #default="{ row }">{{ labelOf(SOURCE_KIND_LABELS, row.source_kind || 'manual') }}</template>
            </el-table-column>
            <el-table-column label="健康" width="100">
              <template #default="{ row }">
                <el-tag size="small" :type="row.health_status === '正常' ? 'success' : row.health_status === '异常' ? 'danger' : 'info'">
                  {{ labelOf(SOURCE_HEALTH_LABELS, row.health_status || '未采集') }}
                </el-tag>
              </template>
            </el-table-column>
            <el-table-column label="最近成功" width="165">
              <template #default="{ row }">{{ fmtTime(row.last_success_at || row.last_collected_at) }}</template>
            </el-table-column>
            <el-table-column label="最近条目" width="90">
              <template #default="{ row }">{{ row.last_entry_count ?? 0 }}</template>
            </el-table-column>
            <el-table-column label="最近错误" min-width="190" show-overflow-tooltip>
              <template #default="{ row }">{{ row.last_error || '—' }}</template>
            </el-table-column>
            <el-table-column label="启用" width="90">
              <template #default="{ row }">
                <el-switch :model-value="row.enabled !== false" @change="toggleSource(row, $event)" />
              </template>
            </el-table-column>
          </el-table>
        </div>

        <div class="nf-grid-2">
          <div class="nf-card">
            <div class="nf-card-title">
              <span>最新趋势</span>
              <el-button size="small" text type="primary" @click="tab = 'analysis'; loadAnalysis()">查看分析</el-button>
            </div>
            <el-table :data="(analysis?.genres || []).slice(0, 8)" size="small">
              <el-table-column label="题材" prop="genre" min-width="110" />
              <el-table-column label="条目" prop="entries" width="70" />
              <el-table-column label="趋势" width="90">
                <template #default="{ row }">{{ labelOf(TREND_LABELS, row.trend) }}</template>
              </el-table-column>
              <el-table-column label="热度" prop="heat" width="80" />
            </el-table>
            <EmptyHint v-if="!loading && !(analysis?.genres || []).length" text="暂无趋势数据，点击立即研究主动采集公开榜单" />
            <div v-if="(autoStatus?.rank_movements || []).length" class="text-muted" style="margin-top: 10px">
              排名变化：
              <span v-for="m in autoStatus.rank_movements.slice(0, 5)" :key="m.id">
                《{{ m.title }}》{{ m.rank_delta > 0 ? `上升${m.rank_delta}` : m.rank_delta < 0 ? `下降${-m.rank_delta}` : '持平' }}；
              </span>
            </div>
          </div>

          <div class="nf-card">
            <div class="nf-card-title">
              <span>最新市场报告</span>
              <el-button v-if="autoStatus?.latest_report" size="small" text type="primary"
                         @click="openReport(autoStatus.latest_report.id)">查看报告</el-button>
            </div>
            <template v-if="autoStatus?.latest_report">
              <div style="font-weight: 600">{{ autoStatus.latest_report.title }}</div>
              <div class="nf-model-badge-row" style="margin: 4px 0">
                <ModelBadge :source="autoStatus.latest_report" show-missing />
              </div>
              <div class="text-muted">{{ fmtTime(autoStatus.latest_report.created_at) }} · 置信度 {{ autoStatus.latest_report.confidence ?? '未知' }}</div>
              <div class="nf-prose" style="max-height: 180px; margin-top: 8px">{{ autoStatus.latest_report.summary || '暂无摘要' }}</div>
            </template>
            <EmptyHint v-else text="暂无报告，自动研究完成后生成" />
          </div>
        </div>

        <div class="nf-card">
          <div class="nf-card-title">
            <span>市场研究选题候选（未自动采用）</span>
            <router-link to="/topics"><el-button size="small" text type="primary">去选题池处理</el-button></router-link>
          </div>
          <el-table :data="autoStatus?.candidates || []" size="small">
            <el-table-column label="方向" prop="title" min-width="220" show-overflow-tooltip />
            <el-table-column label="题材" prop="genre" width="120" />
            <el-table-column label="总分" prop="total_score" width="80" />
            <el-table-column label="状态" width="90">
              <template #default="{ row }">{{ labelOf(STATUS_LABELS, row.status) }}</template>
            </el-table-column>
            <el-table-column label="依据榜单" min-width="180" show-overflow-tooltip>
              <template #default="{ row }">{{ (row.evidence?.rankings || []).join('、') || '市场报告' }}</template>
            </el-table-column>
            <el-table-column label="生成模型" min-width="200">
              <template #default="{ row }"><ModelBadge :source="row" show-missing /></template>
            </el-table-column>
            <el-table-column label="生成时间" width="165">
              <template #default="{ row }">{{ fmtTime(row.created_at) }}</template>
            </el-table-column>
          </el-table>
          <EmptyHint v-if="!loading && !(autoStatus?.candidates || []).length" text="暂无自动选题候选" />
        </div>
      </el-tab-pane>

      <el-tab-pane label="数据条目" name="entries">
        <div class="nf-card">
          <div class="toolbar">
            <el-input v-model="search" placeholder="搜索书名 / 作者" clearable style="width: 220px" @keyup.enter="reloadEntries" />
            <el-select v-model="genre" placeholder="题材" clearable filterable style="width: 160px" @change="reloadEntries">
              <el-option v-for="g in facets.genres" :key="g" :label="g" :value="g" />
            </el-select>
            <el-select v-model="source" placeholder="来源" clearable filterable style="width: 180px" @change="reloadEntries">
              <el-option v-for="s in facets.sources" :key="s" :label="s" :value="s" />
            </el-select>
            <el-button type="primary" @click="reloadEntries">查询</el-button>
          </div>
          <el-table :data="entries" v-loading="loading">
            <el-table-column label="书名" prop="title" min-width="180" show-overflow-tooltip />
            <el-table-column label="作者" prop="author" width="120" show-overflow-tooltip>
              <template #default="{ row }">{{ row.author || '—' }}</template>
            </el-table-column>
            <el-table-column label="题材" width="110">
              <template #default="{ row }">{{ row.genre || '—' }}</template>
            </el-table-column>
            <el-table-column label="分类" width="100">
              <template #default="{ row }">{{ row.category || '—' }}</template>
            </el-table-column>
            <el-table-column label="排名" width="90">
              <template #default="{ row }">
                <div>{{ row.rank ?? '—' }}</div>
                <div class="text-muted">{{ row.ranking_name || '' }}</div>
              </template>
            </el-table-column>
            <el-table-column label="评分" width="80">
              <template #default="{ row }">{{ row.public_info?.score || '—' }}</template>
            </el-table-column>
            <el-table-column label="字数" width="90">
              <template #default="{ row }">{{ row.public_info?.word_count || '—' }}</template>
            </el-table-column>
            <el-table-column label="来源" width="140" show-overflow-tooltip>
              <template #default="{ row }">{{ row.source_name || '—' }}</template>
            </el-table-column>
            <el-table-column label="可信度" width="90">
              <template #default="{ row }">{{ row.credibility ?? '—' }}</template>
            </el-table-column>
            <el-table-column label="采集时间" width="165">
              <template #default="{ row }">{{ fmtTime(row.collected_at) }}</template>
            </el-table-column>
          </el-table>
          <EmptyHint v-if="!loading && !entries.length" text="暂无市场数据，点击立即研究主动采集公开榜单" />
          <Pager v-model:page="page" v-model:page-size="pageSize" :total="total" @change="loadEntries" />
        </div>
      </el-tab-pane>

      <el-tab-pane label="来源管理" name="sources">
        <div class="nf-card">
          <div class="nf-card-title">
            <span>数据来源（{{ sources.length }}）</span>
            <el-button size="small" type="primary" @click="openSource()">新增来源</el-button>
          </div>
          <el-table :data="sources" v-loading="loading">
            <el-table-column label="名称" prop="name" min-width="160" show-overflow-tooltip />
            <el-table-column label="URL" min-width="180" show-overflow-tooltip>
              <template #default="{ row }">{{ row.url || '—' }}</template>
            </el-table-column>
            <el-table-column label="访问方式" width="120">
              <template #default="{ row }">{{ labelOf(ACCESS_TYPE_LABELS, row.access_type) }}</template>
            </el-table-column>
            <el-table-column label="类型" width="120">
              <template #default="{ row }">{{ labelOf(SOURCE_KIND_LABELS, row.source_kind || 'manual') }}</template>
            </el-table-column>
            <el-table-column label="可信度" width="90">
              <template #default="{ row }">{{ row.trust_level }}</template>
            </el-table-column>
            <el-table-column label="健康" width="100">
              <template #default="{ row }">
                <el-tag size="small" :type="row.health_status === '正常' ? 'success' : row.health_status === '异常' ? 'danger' : 'info'">
                  {{ labelOf(SOURCE_HEALTH_LABELS, row.health_status || '未采集') }}
                </el-tag>
              </template>
            </el-table-column>
            <el-table-column label="启用" width="80">
              <template #default="{ row }">
                <el-switch :model-value="row.enabled !== false" @change="toggleSource(row, $event)" />
              </template>
            </el-table-column>
            <el-table-column label="最近采集" width="165">
              <template #default="{ row }">{{ fmtTime(row.last_collected_at) }}</template>
            </el-table-column>
            <el-table-column label="备注" min-width="150" show-overflow-tooltip>
              <template #default="{ row }">{{ row.notes || '—' }}</template>
            </el-table-column>
            <el-table-column label="操作" width="140" fixed="right">
              <template #default="{ row }">
                <el-button size="small" type="primary" text @click="openSource(row)">编辑</el-button>
                <el-popconfirm title="确定删除该来源？" @confirm="removeSource(row)">
                  <template #reference><el-button size="small" type="danger" text>删除</el-button></template>
                </el-popconfirm>
              </template>
            </el-table-column>
          </el-table>
          <EmptyHint v-if="!loading && !sources.length" text="暂无来源" />
        </div>
      </el-tab-pane>

      <el-tab-pane label="分析" name="analysis">
        <div class="nf-card" v-if="analysis && analysis.has_data === false">
          <EmptyHint :text="analysis.message || '暂无市场数据，点击立即研究主动采集公开榜单'" />
        </div>
        <template v-else-if="analysis">
          <div class="nf-metrics" style="margin-bottom: 16px">
            <div class="nf-metric">
              <div class="nf-metric-label">条目总数</div>
              <div class="nf-metric-value">{{ fmtNum(analysis.total_entries) }}</div>
              <div class="nf-metric-sub">去重书目 {{ fmtNum(analysis.distinct_titles) }}</div>
            </div>
            <div class="nf-metric">
              <div class="nf-metric-label">题材数</div>
              <div class="nf-metric-value">{{ fmtNum(analysis.genre_count) }}</div>
              <div class="nf-metric-sub">采集批次 {{ (analysis.batches || []).length }}</div>
            </div>
            <div class="nf-metric">
              <div class="nf-metric-label">同质化判断</div>
              <div class="nf-metric-value" style="font-size: 15px">
                {{ analysis.homogenization?.warning || '暂无数据' }}
              </div>
              <div class="nf-metric-sub">头部题材占比 {{ analysis.homogenization?.top_genre_share != null ? (analysis.homogenization.top_genre_share * 100).toFixed(1) + '%' : '未知' }}</div>
            </div>
          </div>

          <div class="nf-card">
            <div class="nf-card-title">各题材条目数</div>
            <EChart :option="genreChartOption" height="300px" />
          </div>

          <div class="nf-card">
            <div class="nf-card-title">题材明细</div>
            <el-table :data="analysis.genres || []" size="small" max-height="420">
              <el-table-column label="题材" prop="genre" width="130" />
              <el-table-column label="条目数" prop="entries" width="90" />
              <el-table-column label="占比" width="90">
                <template #default="{ row }">{{ (row.share * 100).toFixed(1) }}%</template>
              </el-table-column>
              <el-table-column label="趋势" width="90">
                <template #default="{ row }">
                  <el-tag size="small" :type="row.trend === '上升' ? 'success' : row.trend === '下降' ? 'danger' : 'info'">{{ labelOf(TREND_LABELS, row.trend) }}</el-tag>
                </template>
              </el-table-column>
              <el-table-column label="热度" prop="heat" width="90" />
              <el-table-column label="竞争" width="90">
                <template #default="{ row }">
                  <el-tag size="small" :type="row.competition_level === '高' ? 'danger' : row.competition_level === '中' ? 'warning' : 'success'">
                    {{ labelOf(TREND_LABELS, row.competition_level) }}
                  </el-tag>
                </template>
              </el-table-column>
              <el-table-column label="平均排名" width="100">
                <template #default="{ row }">{{ row.avg_rank ?? '未知' }}</template>
              </el-table-column>
              <el-table-column label="平均评分" width="100">
                <template #default="{ row }">{{ row.avg_score ?? '未知' }}</template>
              </el-table-column>
              <el-table-column label="平均可信度" width="110">
                <template #default="{ row }">{{ row.avg_credibility ?? '未知' }}</template>
              </el-table-column>
            </el-table>
          </div>

          <div class="nf-card">
            <div class="nf-card-title">竞争分析</div>
            <el-table :data="analysis.competition || []" size="small">
              <el-table-column label="题材" prop="genre" width="140" />
              <el-table-column label="条目数" prop="entries" width="90" />
              <el-table-column label="占比" width="90">
                <template #default="{ row }">{{ (row.share * 100).toFixed(1) }}%</template>
              </el-table-column>
              <el-table-column label="平均排名" width="110">
                <template #default="{ row }">{{ row.avg_rank ?? '未知' }}</template>
              </el-table-column>
              <el-table-column label="竞争程度" width="110">
                <template #default="{ row }">
                  <el-tag size="small" :type="row.competition_level === '高' ? 'danger' : row.competition_level === '中' ? 'warning' : 'success'">
                    {{ labelOf(TREND_LABELS, row.competition_level) }}
                  </el-tag>
                </template>
              </el-table-column>
            </el-table>
          </div>
        </template>
        <EmptyHint v-else-if="!loading" text="点击上方“刷新”加载分析数据" />
      </el-tab-pane>

      <el-tab-pane label="市场报告" name="reports">
        <div class="nf-card">
          <div class="nf-card-title">
            <span>报告列表</span>
            <el-button size="small" type="primary" :loading="generating" @click="generateVisible = true">生成报告</el-button>
          </div>
          <el-table :data="reports" v-loading="loading">
            <el-table-column label="标题" prop="title" min-width="220" show-overflow-tooltip />
            <el-table-column label="周期" width="150">
              <template #default="{ row }">{{ row.period || '—' }}</template>
            </el-table-column>
            <el-table-column label="置信度" width="90">
              <template #default="{ row }">{{ row.confidence ?? '未知' }}</template>
            </el-table-column>
            <el-table-column label="数据快照" width="120">
              <template #default="{ row }">{{ row.data_snapshot?.entry_count ?? '—' }} 条</template>
            </el-table-column>
            <el-table-column label="生成模型" min-width="200">
              <template #default="{ row }"><ModelBadge :source="row" show-missing /></template>
            </el-table-column>
            <el-table-column label="创建时间" width="165">
              <template #default="{ row }">{{ fmtTime(row.created_at) }}</template>
            </el-table-column>
            <el-table-column label="操作" width="150" fixed="right">
              <template #default="{ row }">
                <el-button size="small" type="primary" text @click="openReport(row._id)">查看</el-button>
                <el-popconfirm title="确定删除该报告？" @confirm="removeReport(row)">
                  <template #reference><el-button size="small" type="danger" text>删除</el-button></template>
                </el-popconfirm>
              </template>
            </el-table-column>
          </el-table>
          <EmptyHint v-if="!loading && !reports.length" text="暂无报告，点击右上角生成" />
          <Pager v-model:page="reportPage" v-model:page-size="reportPageSize" :total="reportTotal" @change="loadReports" />
        </div>
      </el-tab-pane>
    </el-tabs>

    <!-- 导入 -->
    <el-dialog v-model="importVisible" title="导入市场数据 CSV" width="760px">
      <el-form label-width="100px">
        <el-form-item label="来源名称">
          <el-input v-model="importForm.source_name" placeholder="如：番茄榜单（不存在会自动创建）" />
        </el-form-item>
        <el-form-item label="分类"><el-input v-model="importForm.category" placeholder="如：榜单" /></el-form-item>
        <el-form-item label="可信度"><el-input-number v-model="importForm.credibility" :min="0" :max="1" :step="0.1" /></el-form-item>
        <el-form-item label="CSV 内容">
          <el-input
            v-model="importForm.csv_text"
            type="textarea"
            :rows="12"
            placeholder="首行为表头，支持列：title,author,genre,category,rank,ranking_name,word_count,status,score,public_evaluation,collected_at"
          />
        </el-form-item>
      </el-form>
      <div class="text-muted">
        示例表头：<code>title,author,genre,category,rank,ranking_name,word_count,status,score,public_evaluation,collected_at</code><br />
        示例行：<code>诡秘之主,爱潜水的乌贼,玄幻,畅销榜,1,玄幻畅销榜,3000000,完本,9.6,设定宏大节奏稳健,2026-01-02</code>
      </div>
      <template #footer>
        <el-button @click="importVisible = false">取消</el-button>
        <el-button type="primary" :loading="importing" @click="doImport">导入</el-button>
      </template>
    </el-dialog>

    <!-- 导出 -->
    <el-dialog v-model="exportVisible" title="导出市场数据 CSV" width="820px">
      <template v-if="exportRes">
        <div class="text-muted" style="margin-bottom: 8px">
          共 {{ exportRes.rows }} 行，文件名：{{ exportRes.filename }}
        </div>
        <el-input v-model="exportRes.csv_text" type="textarea" :rows="14" readonly />
        <div style="margin-top: 10px; display: flex; gap: 8px">
          <el-button type="primary" @click="copyExport">复制 CSV</el-button>
          <el-button @click="downloadExport">下载文件</el-button>
        </div>
      </template>
    </el-dialog>

    <!-- 来源编辑 -->
    <el-dialog v-model="sourceVisible" :title="sourceForm._id ? '编辑来源' : '新增来源'" width="560px">
      <el-form label-width="90px">
        <el-form-item label="名称" required><el-input v-model="sourceForm.name" /></el-form-item>
        <el-form-item label="URL"><el-input v-model="sourceForm.url" placeholder="可留空" /></el-form-item>
        <el-form-item label="访问方式">
          <el-select v-model="sourceForm.access_type">
            <el-option label="手工导入" value="manual_csv" />
            <el-option label="公开网页" value="public_web" />
            <el-option label="公开接口" value="public_api" />
          </el-select>
        </el-form-item>
        <el-form-item label="可信度">
          <el-select v-model="sourceForm.trust_level">
            <el-option label="高" value="高" />
            <el-option label="中" value="中" />
            <el-option label="低" value="低" />
          </el-select>
        </el-form-item>
        <el-form-item label="备注"><el-input v-model="sourceForm.notes" type="textarea" :rows="2" /></el-form-item>
        <el-form-item label="启用"><el-switch v-model="sourceForm.enabled" /></el-form-item>
      </el-form>
      <template #footer>
        <el-button @click="sourceVisible = false">取消</el-button>
        <el-button type="primary" :loading="sourceSaving" @click="saveSource">保存</el-button>
      </template>
    </el-dialog>

    <!-- 合规采集 -->
    <el-dialog v-model="collectVisible" title="合规采集公开页面（遵守 robots.txt，不登录、不采个人信息）" width="640px">
      <el-form label-width="100px">
        <el-form-item label="页面 URL" required>
          <el-input v-model="collectForm.url" placeholder="http(s)://..." />
        </el-form-item>
        <el-form-item label="来源名称"><el-input v-model="collectForm.source_name" /></el-form-item>
        <el-form-item label="题材"><el-input v-model="collectForm.genre" placeholder="可留空" /></el-form-item>
        <el-form-item label="可信度"><el-input-number v-model="collectForm.credibility" :min="0" :max="1" :step="0.1" /></el-form-item>
      </el-form>
      <div class="text-muted">若后端返回 403，表示 robots.txt 禁止或检查失败，错误原因会直接弹出提示。</div>
      <template #footer>
        <el-button @click="collectVisible = false">取消</el-button>
        <el-button type="primary" :loading="collecting" @click="doCollect">采集</el-button>
      </template>
    </el-dialog>

    <!-- 生成报告 -->
    <el-dialog v-model="generateVisible" title="生成市场研究报告" width="520px">
      <el-form label-width="100px">
        <el-form-item label="时间范围(天)"><el-input-number v-model="reportForm.days" :min="1" :max="365" /></el-form-item>
        <el-form-item label="样本上限"><el-input-number v-model="reportForm.limit" :min="1" :max="200" /></el-form-item>
        <el-form-item label="报告标题"><el-input v-model="reportForm.title" placeholder="留空则由智能体自拟" /></el-form-item>
      </el-form>
      <template #footer>
        <el-button @click="generateVisible = false">取消</el-button>
        <el-button type="primary" :loading="generating" @click="generateReport">生成</el-button>
      </template>
    </el-dialog>

    <!-- 报告详情 -->
    <el-dialog v-model="reportVisible" title="市场报告详情" width="880px">
      <div v-if="report">
        <el-descriptions :column="2" border size="small">
          <el-descriptions-item label="标题" :span="2">{{ report.title || '—' }}</el-descriptions-item>
          <el-descriptions-item label="周期">{{ report.period || '—' }}</el-descriptions-item>
          <el-descriptions-item label="置信度">{{ report.confidence ?? '未知' }}</el-descriptions-item>
          <el-descriptions-item label="创建时间">{{ fmtTime(report.created_at) }}</el-descriptions-item>
          <el-descriptions-item label="数据条数">{{ report.data_snapshot?.entry_count ?? '未知' }}</el-descriptions-item>
          <el-descriptions-item label="来源" :span="2">{{ (report.sources || []).join('、') || '—' }}</el-descriptions-item>
          <el-descriptions-item label="生成模型" :span="2"><ModelBadge :source="report" show-missing /></el-descriptions-item>
        </el-descriptions>

        <div class="nf-card-title mt-12">摘要</div>
        <div class="nf-prose" style="max-height: 200px">{{ report.summary || '暂无数据' }}</div>

        <div class="nf-card-title mt-12">热门题材</div>
        <div v-if="(report.hot_genres || []).length">
          <div v-for="(h, i) in report.hot_genres" :key="i" class="nf-diff-block nf-diff-equal">{{ itemText(h) }}</div>
        </div>
        <div v-else class="text-muted">暂无数据</div>

        <div class="nf-card-title mt-12">读者偏好</div>
        <div v-if="(report.reader_preferences || []).length">
          <div v-for="(h, i) in report.reader_preferences" :key="i" class="nf-diff-block nf-diff-equal">{{ itemText(h) }}</div>
        </div>
        <div v-else class="text-muted">暂无数据</div>

        <div class="nf-card-title mt-12">竞争分析</div>
        <JsonBlock v-if="report.competition_analysis && Object.keys(report.competition_analysis).length" :value="report.competition_analysis" />
        <div v-else class="text-muted">暂无数据</div>

        <div class="nf-card-title mt-12">同质化风险</div>
        <div v-if="(report.homogenization_risks || []).length">
          <div v-for="(h, i) in report.homogenization_risks" :key="i" class="nf-diff-block nf-diff-changed">{{ itemText(h) }}</div>
        </div>
        <div v-else class="text-muted">暂无数据</div>

        <div class="nf-card-title mt-12">选题建议</div>
        <div v-if="(report.topic_suggestions || []).length">
          <div v-for="(h, i) in report.topic_suggestions" :key="i" class="nf-diff-block nf-diff-added">{{ itemText(h) }}</div>
        </div>
        <div v-else class="text-muted">暂无数据</div>

        <div class="nf-card-title mt-12">原始报告数据</div>
        <JsonBlock v-if="report.report" :value="omitAttribution(report.report)" />
      </div>
    </el-dialog>
  </div>
</template>

<script setup lang="ts">
import { computed, onMounted, reactive, ref } from 'vue'
import { ElMessage } from 'element-plus'
import { del, get, post, put } from '../api'
import { fmtNum, fmtTime, itemsOf } from '../format'
import { labelOf, ACCESS_TYPE_LABELS, SOURCE_HEALTH_LABELS, SOURCE_KIND_LABELS, STATUS_LABELS, TREND_LABELS } from '../labels'
import { copyText } from '../clipboard'
import PageHeader from '../components/PageHeader.vue'
import Pager from '../components/Pager.vue'
import EmptyHint from '../components/EmptyHint.vue'
import EChart from '../components/EChart.vue'
import JsonBlock from '../components/JsonBlock.vue'
import ModelBadge from '../components/ModelBadge.vue'
import { omitAttribution } from '../modelAttribution'

const tab = ref('overview')
const loading = ref(false)
const autoStatus = ref<any>(null)
const autoRunning = ref(false)
const autoSaving = ref(false)
const autoForm = reactive({ enabled: true, interval_hours: 24, focus_keywords_text: '' })
const enabledSourceCount = computed(() =>
  (autoStatus.value?.sources || []).filter((s: any) => s.enabled !== false && s.access_type === 'public_web').length)

// ---- 数据条目 ----
const entries = ref<any[]>([])
const total = ref(0)
const page = ref(1)
const pageSize = ref(20)
const search = ref('')
const genre = ref('')
const source = ref('')
const facets = ref<{ genres: string[]; sources: string[] }>({ genres: [], sources: [] })

// ---- 来源 ----
const sources = ref<any[]>([])
const sourceVisible = ref(false)
const sourceSaving = ref(false)
const sourceForm = reactive<any>({})

// ---- 分析 ----
const analysis = ref<any>(null)

// ---- 报告 ----
const reports = ref<any[]>([])
const reportTotal = ref(0)
const reportPage = ref(1)
const reportPageSize = ref(10)
const generateVisible = ref(false)
const generating = ref(false)
const reportForm = reactive({ days: 90, limit: 80, title: '' })
const reportVisible = ref(false)
const report = ref<any>(null)

// ---- 导入 / 导出 / 采集 ----
const importVisible = ref(false)
const importing = ref(false)
const importForm = reactive({ csv_text: '', source_name: '手工导入', category: '榜单', credibility: 0.7 })
const exportVisible = ref(false)
const exporting = ref(false)
const exportRes = ref<any>(null)
const collectVisible = ref(false)
const collecting = ref(false)
const collectForm = reactive({ url: '', source_name: '公开页面', genre: '', credibility: 0.5 })

const genreChartOption = computed(() => {
  const genres = analysis.value?.genres || []
  return {
    tooltip: { trigger: 'axis', axisPointer: { type: 'shadow' } },
    grid: { left: 55, right: 16, top: 30, bottom: 60 },
    xAxis: { type: 'category', data: genres.map((g: any) => g.genre), axisLabel: { rotate: 30 } },
    yAxis: { type: 'value', name: '条目数' },
    series: [{ type: 'bar', data: genres.map((g: any) => g.entries), itemStyle: { color: '#409eff' }, barWidth: 26 }],
  }
})

function itemText(h: any): string {
  if (h == null) return ''
  if (typeof h === 'string') return h
  try {
    return JSON.stringify(h)
  } catch (e) {
    return String(h)
  }
}

function reloadEntries() {
  page.value = 1
  loadEntries()
}

async function loadEntries() {
  loading.value = true
  try {
    const data: any = await get('/api/market/entries', {
      page: page.value,
      page_size: pageSize.value,
      genre: genre.value,
      source: source.value,
      search: search.value,
    })
    entries.value = itemsOf(data)
    total.value = data?.total ?? entries.value.length
    if (data?.facets) facets.value = data.facets
  } catch (e) {
    /* 拦截器已提示 */
  } finally {
    loading.value = false
  }
}

async function loadSources() {
  loading.value = true
  try {
    const data: any = await get('/api/market/sources')
    sources.value = data?.items || []
  } catch (e) {
    /* 拦截器已提示 */
  } finally {
    loading.value = false
  }
}

async function loadAnalysis() {
  loading.value = true
  try {
    analysis.value = await get('/api/market/analysis')
  } catch (e) {
    /* 拦截器已提示 */
  } finally {
    loading.value = false
  }
}

async function loadReports() {
  loading.value = true
  try {
    const data: any = await get('/api/market/reports', { page: reportPage.value, page_size: reportPageSize.value })
    reports.value = itemsOf(data)
    reportTotal.value = data?.total ?? reports.value.length
  } catch (e) {
    /* 拦截器已提示 */
  } finally {
    loading.value = false
  }
}

async function loadOverview() {
  loading.value = true
  try {
    const [status, analysisData]: any[] = await Promise.all([
      get('/api/market/auto/status'),
      get('/api/market/analysis'),
    ])
    autoStatus.value = status
    analysis.value = analysisData
    autoForm.enabled = status?.enabled !== false
    autoForm.interval_hours = status?.interval_hours ?? 24
    autoForm.focus_keywords_text = (status?.focus_keywords || []).join('、')
    sources.value = status?.sources || []
  } catch (e) {
    /* 拦截器已提示 */
  } finally {
    loading.value = false
  }
}

async function runAuto() {
  autoRunning.value = true
  try {
    const result: any = await post('/api/market/auto/run', {})
    const run = result?.run || {}
    if (result?.already_running) ElMessage.info('主动市场研究正在运行')
    else ElMessage.success(`研究完成：新增 ${run.inserted ?? 0} 条，选题候选 ${(run.topic_candidate_ids || []).length} 个`)
    await loadOverview()
  } catch (e) {
    await loadOverview()
  } finally {
    autoRunning.value = false
  }
}

async function saveAutoSettings() {
  autoSaving.value = true
  try {
    await put('/api/settings', { values: {
      market_auto_enabled: autoForm.enabled,
      market_auto_interval_hours: autoForm.interval_hours,
      market_focus_keywords: autoForm.focus_keywords_text.split(/[,，;；\s]+/).map((x) => x.trim()).filter(Boolean),
    } })
    ElMessage.success('自动研究设置已保存')
    await loadOverview()
  } catch (e) {
    /* 拦截器已提示 */
  } finally {
    autoSaving.value = false
  }
}

async function toggleSource(row: any, enabled: any) {
  try {
    await put(`/api/market/sources/${row._id}`, { name: row.name, enabled: !!enabled })
    ElMessage.success(enabled ? '来源已启用' : '来源已停用')
    await loadOverview()
    if (tab.value === 'sources') await loadSources()
  } catch (e) {
    await loadOverview()
  }
}

function loadTab() {
  if (tab.value === 'overview') loadOverview()
  else if (tab.value === 'entries') loadEntries()
  else if (tab.value === 'sources') loadSources()
  else if (tab.value === 'analysis') loadAnalysis()
  else if (tab.value === 'reports') loadReports()
}

function openSource(row?: any) {
  Object.assign(sourceForm, row || {})
  if (!row) {
    Object.assign(sourceForm, {
      _id: undefined,
      name: '',
      url: '',
      access_type: 'manual_csv',
      trust_level: '中',
      notes: '',
      enabled: true,
    })
  }
  sourceVisible.value = true
}

async function saveSource() {
  if (!sourceForm.name?.trim()) {
    ElMessage.warning('请填写来源名称')
    return
  }
  sourceSaving.value = true
  try {
    const body = {
      name: sourceForm.name,
      url: sourceForm.url || '',
      access_type: sourceForm.access_type || 'manual_csv',
      trust_level: sourceForm.trust_level || '中',
      notes: sourceForm.notes || '',
      enabled: sourceForm.enabled !== false,
      ranking_name: sourceForm.ranking_name || '',
      genre: sourceForm.genre || '',
      category: sourceForm.category || '榜单',
      credibility: sourceForm.credibility ?? 0.5,
      source_kind: sourceForm.source_kind || 'manual',
    }
    if (sourceForm._id) await put(`/api/market/sources/${sourceForm._id}`, body)
    else await post('/api/market/sources', body)
    ElMessage.success('来源已保存')
    sourceVisible.value = false
    loadSources()
  } catch (e) {
    /* 拦截器已提示 */
  } finally {
    sourceSaving.value = false
  }
}

async function removeSource(row: any) {
  try {
    await del(`/api/market/sources/${row._id}`)
    ElMessage.success('来源已删除')
    loadSources()
  } catch (e) {
    /* 拦截器已提示 */
  }
}

async function doImport() {
  if (!importForm.csv_text.trim()) {
    ElMessage.warning('请粘贴 CSV 内容')
    return
  }
  importing.value = true
  try {
    await post('/api/market/entries/import', { ...importForm })
    ElMessage.success('导入完成')
    importVisible.value = false
    loadEntries()
  } catch (e) {
    /* 拦截器已提示 */
  } finally {
    importing.value = false
  }
}

async function doExport() {
  exporting.value = true
  try {
    exportRes.value = await get('/api/market/entries/export', { genre: genre.value, source: source.value })
    exportVisible.value = true
  } catch (e) {
    /* 拦截器已提示 */
  } finally {
    exporting.value = false
  }
}

async function copyExport() {
  await copyText(exportRes.value?.csv_text || '', '已复制')
}

function downloadExport() {
  const blob = new Blob([exportRes.value?.csv_text || ''], { type: 'text/csv;charset=utf-8' })
  const a = document.createElement('a')
  a.href = URL.createObjectURL(blob)
  a.download = exportRes.value?.filename || 'market_entries.csv'
  document.body.appendChild(a)
  a.click()
  a.remove()
}

async function doCollect() {
  if (!/^https?:\/\//.test(collectForm.url)) {
    ElMessage.warning('请输入 http/https 地址')
    return
  }
  collecting.value = true
  try {
    const res: any = await post('/api/market/collect', { ...collectForm })
    ElMessage.success(res?.robots ? `采集成功（${res.robots}）` : '公开页面采集成功')
    collectVisible.value = false
    loadEntries()
  } catch (e) {
    /* 拦截器已提示（403 会展示 detail） */
  } finally {
    collecting.value = false
  }
}

async function generateReport() {
  generating.value = true
  try {
    await post('/api/market/reports/generate', { ...reportForm })
    ElMessage.success('市场研究报告已生成')
    generateVisible.value = false
    tab.value = 'reports'
    loadReports()
  } catch (e) {
    /* 拦截器已提示 */
  } finally {
    generating.value = false
  }
}

async function openReport(id: string) {
  try {
    report.value = await get(`/api/market/reports/${id}`)
    reportVisible.value = true
  } catch (e) {
    /* 拦截器已提示 */
  }
}

async function removeReport(row: any) {
  try {
    await del(`/api/market/reports/${row._id}`)
    ElMessage.success('报告已删除')
    loadReports()
  } catch (e) {
    /* 拦截器已提示 */
  }
}

onMounted(loadOverview)
</script>

<style scoped>
code {
  background: #f1f5f9;
  padding: 1px 5px;
  border-radius: 4px;
}
</style>
