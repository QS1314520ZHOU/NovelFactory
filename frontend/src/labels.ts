/** 用户可见中文标签映射：后端枚举值/字段名只作存储与接口值，界面一律显示中文。未知值回退原值。 */

export type LabelMap = Record<string, string>

export function labelOf(map: LabelMap, v: any, fallback = '—'): string {
  if (v == null || v === '') return fallback
  return map[String(v)] || String(v)
}

/** 质量审查六维 */
export const SCORE_LABELS: LabelMap = {
  plot_advance: '情节推进',
  character: '人物表现',
  language: '语言自然度',
  scene_detail: '场景细节',
  readability: '阅读吸引力',
  coherence: '前后连贯性',
}

/** 选题评分维度 */
export const TOPIC_SCORE_LABELS: LabelMap = {
  market_heat: '市场热度',
  competition: '竞争空间',
  expandability: '可扩展性',
  opening_appeal: '开篇吸引力',
  originality: '原创性',
  compliance_safety: '合规安全',
}

export const SEVERITY_LABELS: LabelMap = {
  critical: '致命',
  major: '严重',
  minor: '轻微',
  unknown: '未知',
}

/** 全部状态枚举（任务/章节/项目/选题/剧情弧/章节计划/伏笔/发布/运行记录） */
export const STATUS_LABELS: LabelMap = {
  PENDING: '待处理',
  RUNNING: '进行中',
  REVIEWING: '审查中',
  REVISING: '修订中',
  APPROVED: '已通过',
  ARCHIVED: '已归档',
  PUBLISH_PENDING: '待发布',
  PUBLISHED: '已发布',
  FAILED: '失败',
  QUARANTINED: '已隔离',
  draft: '草稿',
  planning: '策划中',
  writing: '创作中',
  archived: '已归档',
  published: '已发布',
  candidate: '候选',
  shortlisted: '入围',
  adopted: '已采用',
  rejected: '未入选',
  active: '进行中',
  completed: '已完成',
  paused: '已暂停',
  planned: '已计划',
  written: '已创作',
  revised: '已修订',
  done: '已完成',
  open: '未回收',
  in_progress: '推进中',
  resolved: '已回收',
  planted: '已埋设',
  success: '成功',
  partial: '部分完成',
  skipped: '已跳过',
  running: '运行中',
  scheduled: '定时触发',
  manual: '手动触发',
  failed: '失败',
  error: '出错',
  blocked: '已阻断',
  quarantined: '已隔离',
  not_ready: '未就绪',
  ok: '正常',
  degraded: '降级',
  healthy: '健康',
  unhealthy: '不健康',
  unknown: '未知',
  split_in: '拆章后半',
  split_out: '拆章前半',
  queued: '排队中',
  generating: '生成中',
  reviewing: '审查中',
  revising: '修订中',
  ready: '已就绪',
  eliminated: '已淘汰',
}

/** 番茄短故事状态 */
export const SHORT_STORY_STATUS_LABELS: LabelMap = {
  draft: '草稿',
  queued: '排队中',
  generating: '生成中',
  reviewing: '审查中',
  revising: '修订中',
  ready: '已就绪',
  failed: '失败',
  eliminated: '已淘汰',
  archived: '已归档',
}

/** 番茄短故事投稿状态（rejected 在此语境为退稿，不同于选题未入选） */
export const SUBMISSION_STATUS_LABELS: LabelMap = {
  not_submitted: '未投稿',
  submitted: '已投稿',
  signed: '已签约',
  rejected: '已退稿',
}

/** 番茄短故事字数档位 */
export const WORD_TIER_LABELS: LabelMap = {
  ultra_short: '超短',
  mid_short: '中短',
  too_short: '字数不足',
  below_min: '字数不足',
  under_min: '字数不足',
  below_tier: '未达档位下限',
  in_range: '档位内',
  in_tier: '档位内',
  over_limit: '超出档位上限',
  too_long: '超出档位上限',
  above_max: '超出档位上限',
  unknown: '未知',
}

export const LEVEL_LABELS: LabelMap = {
  INFO: '信息',
  WARNING: '警告',
  ERROR: '错误',
}

export const RISK_LABELS: LabelMap = {
  low: '低风险',
  medium: '中风险',
  high: '高风险',
  unknown: '未知',
  无: '无风险',
  低: '低风险',
  中: '中风险',
  高: '高风险',
}

/** 任务类型（worker 任务 + 模型调用类型） */
export const TASK_TYPE_LABELS: LabelMap = {
  probe: '能力探测',
  health_check: '健康检查',
  write_chapter: '章节生产',
  write_short_story: '短故事生成',
  plan_novel: '整本策划',
  publish_prepare: '发布包准备',
  detemplate_polish: '去模板化批量润色',
  market_report: '市场研究报告',
  topic_selection: '选题候选生成',
  world_building: '世界观构建',
  characters: '人物设计',
  plot_plan: '剧情与章节计划',
  scene_plan: '场景计划',
  chapter_draft: '主笔正文创作',
  chapter_revise: '返工修订',
  quality_review: '质量审查',
  originality_review: '原创性审查',
  compliance_review: '合规审查',
  memory_extract: '记忆提取',
  publishing_meta: '发布元数据',
  ops_analysis: '运营分析',
  short_story_outline: '短故事大纲',
  short_story_draft: '短故事正文',
  short_story_revise: '短故事返工',
  outline: '大纲策划',
  setting_card: '设定卡',
  proofread: '校对',
  typo_correction: '校对修正',
  memory: '记忆提取',
  scene: '场景计划',
  revise: '返工修订',
  draft: '正文创作',
  review: '审查',
}

/** 智能体角色 */
export const AGENT_LABELS: LabelMap = {
  orchestrator: '项目总控',
  market_researcher: '市场研究',
  topic_selector: '选题策划',
  chief_editor: '总编',
  world_builder: '世界观设计',
  character_designer: '人物设计',
  plot_planner: '剧情规划',
  writer: '主笔',
  probe: '能力探测',
  health_check: '健康检查',
  quality_reviewer: '质量审查',
  originality_reviewer: '原创性审查',
  compliance_reviewer: '合规审查',
  memory_manager: '记忆管理',
  publishing_manager: '发布管理',
  ops_analyst: '运营分析',
  editor: '编辑',
  reviser: '返工修订',
  proofreader: '校对',
  planner: '策划',
  outliner: '大纲策划',
  setting_designer: '设定设计',
  short_story_writer: '短故事主笔',
  reviewer: '审查',
  summarizer: '摘要整理',
}

/** 系统日志分类 */
export const LOG_CATEGORY_LABELS: LabelMap = {
  backup: '备份',
  bible: '故事圣经',
  character: '人物',
  compliance: '合规',
  error: '错误',
  export: '导出',
  market: '市场',
  market_collect: '市场采集',
  market_auto: '主动市场研究',
  model: '模型',
  model_fallback: '模型切换',
  operations: '运营',
  project: '项目',
  publishing: '发布',
  publishing_denied: '拒绝自动发布',
  settings: '系统配置',
  system: '系统',
  task: '任务',
  task_failed: '任务失败',
  task_state: '任务状态',
  topic: '选题',
  auto_continue: '自动续写',
  chapter_split: '自动拆章',
  short_story: '短故事',
  校对修正: '校对修正',
  auto_select: '自动选题',
  feedback: '数据闭环',
  overseas: '海外创作',
  score_guard: '分数趋势守卫',
  security: '安全',
  toutiao: '头条创作',
  chapter: '章节',
  worker: '后台任务',
  health: '健康检查',
}

/** 运营指标类型 */
export const METRIC_LABELS: LabelMap = {
  reads: '阅读量',
  retention: '留存率',
  revenue: '收益',
  reader_feedback: '读者反馈',
  favorites: '收藏',
  chapter_reads: '章节阅读',
  other: '其他',
}

/** 市场来源接入方式 */
export const ACCESS_TYPE_LABELS: LabelMap = {
  manual_csv: '手工导入',
  public_web: '公开网页',
  public_api: '公开接口',
}

export const SOURCE_KIND_LABELS: LabelMap = {
  official: '官方来源',
  third_party: '第三方快照',
  manual: '手工来源',
}

export const SOURCE_HEALTH_LABELS: LabelMap = {
  正常: '正常',
  异常: '异常',
  已跳过: '已跳过',
  未采集: '未采集',
}

/** 模型服务类型与角色 */
export const PROVIDER_LABELS: LabelMap = {
  openai_compatible: 'OpenAI 兼容接口',
  openai: 'OpenAI 接口',
  anthropic: 'Anthropic 原生接口',
  anthropic_compatible: 'Anthropic 兼容接口',
  ollama: '本地模型接口',
  local: '本地模型接口',
  vllm: '本地推理接口',
}

/** 思考模式与推理强度 */
export const THINKING_MODE_LABELS: LabelMap = {
  auto: '自动',
  enabled: '开启思考',
  enable: '开启思考',
  on: '开启思考',
  true: '开启思考',
  disabled: '关闭思考',
  disable: '关闭思考',
  off: '关闭思考',
  none: '关闭思考',
  false: '关闭思考',
  default: '服务商默认',
}

export const REASONING_EFFORT_LABELS: LabelMap = {
  none: '关闭',
  minimal: '极低',
  low: '低',
  medium: '中',
  high: '高',
  xhigh: '极高',
  max: '最高',
  auto: '自动',
  default: '服务商默认',
}

export const MODEL_ROLE_LABELS: LabelMap = {
  primary: '主用',
  backup: '备用',
}

/** 剧情线类型 */
export const ARC_TYPE_LABELS: LabelMap = {
  main: '主线',
  sub: '支线',
}

/** 生产阶段（checkpoint stage / agent run stage） */
export const STAGE_LABELS: LabelMap = {
  start: '开始',
  context: '组装上下文',
  scene_plan: '场景计划',
  draft: '正文草稿',
  review: '审查',
  revising: '返工修订',
  revision: '返工修订',
  memory: '记忆更新',
  archive: '定稿归档',
  publish_prep: '发布准备',
  done: '完成',
  quarantined: '合规隔离',
  failed: '失败',
  queued: '排队中',
  setting_card: '设定卡',
  outline: '五段大纲',
  drafting: '正文创作',
  writing: '正文创作',
  generating: '正文生成',
  reviewing: '审查',
  packaging: '投稿包准备',
  submission_package: '投稿包准备',
  finalize: '定稿',
  ready: '已就绪',
  proofread: '校对',
  proofreading: '校对',
  typo_correction: '校对修正',
  quality_review: '质量审查',
  originality_review: '原创性审查',
  compliance_review: '合规审查',
  publishing_meta: '发布元数据',
  market_report: '市场报告',
  topic_selection: '选题生成',
  world_building: '世界观构建',
  characters: '人物设计',
  plot_plan: '剧情与章节计划',
  plan: '策划',
  bible: '故事圣经',
  eliminated: '已淘汰',
  polish: '润色',
  short_story_outline: '短故事大纲',
  short_story_segment: '短故事分段正文',
  short_story_revise: '短故事返工',
  tier_decision: '档位判定',
  overseas_outline: '海外大纲',
  overseas_chapter: '海外章节',
  segment: '分段生成',
  submission: '投稿准备',
  compliance: '合规检查',
  originality: '原创性检查',
  quality: '质量审查',
  memory_extract: '记忆提取',
}

/** 章节版本来源 / 审查来源 */
export const SOURCE_LABELS: LabelMap = {
  draft: '草稿',
  revision: '返工稿',
  final: '定稿',
  auto_split: '自动拆章',
  typo_correction: '校对修正',
  manual_fix: '人工修正',
  'llm+deterministic': '模型审查加规则检查',
  deterministic_only: '仅规则检查',
  manual_csv: '手工导入',
  public_web: '公开网页采集',
}

/** 发布模式与任务类型 */
export const PUBLISH_MODE_LABELS: LabelMap = {
  manual_export: '人工发布',
  chapter_queue: '章节待发布队列',
  publish_package: '发布包',
  fanqie: '番茄小说',
}

/** 合规处理动作 */
export const RESOLUTION_LABELS: LabelMap = {
  confirm_quarantine: '确认隔离',
  release_requires_rewrite: '改写后放行',
  note: '仅记录',
}

/** 优先级（运营建议等中文值直通，英文值映射） */
export const PRIORITY_LABELS: LabelMap = {
  high: '高',
  medium: '中',
  low: '低',
}

/** 趋势 / 竞争程度等市场分析枚举 */
export const TREND_LABELS: LabelMap = {
  rising: '上升',
  up: '上升',
  stable: '平稳',
  flat: '平稳',
  falling: '下降',
  down: '下降',
  high: '高',
  medium: '中',
  low: '低',
}

/** 设置项与存储路径等字段名 */
export const FIELD_LABELS: LabelMap = {
  worker_concurrency: '全局并发任务数',
  project_concurrency: '单项目并发任务数',
  task_lease_seconds: '任务租约（秒）',
  task_timeout_seconds: '任务超时（秒）',
  max_llm_calls_per_task: '单任务模型调用上限',
  worker_enabled: '启用后台任务',
  backup_interval_minutes: '自动备份间隔（分钟）',
  market_auto_enabled: '主动市场研究',
  market_auto_interval_hours: '市场研究间隔（小时）',
  market_focus_keywords: '市场关注题材',
  auto_create_from_topics: '自动选题并创作',
  auto_create_min_score: '自动创作最低分',
  auto_create_max_per_run: '每轮自动创作上限',
  short_story_pass_score: '短故事投稿线分数',
  toutiao_focus_domains: '头条关注领域',
  toutiao_auto_enabled: '头条主动采集',
  toutiao_collect_interval_hours: '头条采集间隔（小时）',
  max_rework_rounds: '最大返工轮数',
  quality_pass_score: '质量通过分数',
  quality_dimension_floor: '单维度最低分',
  score_guard_enabled: '分数趋势守卫',
  score_guard_decline_chapters: '守卫连降章数',
  score_guard_mean_window: '守卫均分窗口（章）',
  score_guard_mean_drop_threshold: '守卫均分下降阈值',
  score_guard_observation_chapters: '守卫观察章数',
  score_guard_switch_backup_model: '守卫换备用模型',
  score_guard_events: '分数趋势守卫记录',
  thinking_mode: '思考模式',
  auto_continue: '自动续写',
  auto_continue_max_chapters: '自动续写上限（章）',
  auto_continue_count: '本轮已自动排队（章）',
  auto_continue_stop_reason: '自动续写停止原因',
  estimated: '估算',
  hard_rule_failed: '硬性未通过',
  word_count_min: '章节最少字数',
  word_count_max: '章节最多字数',
  word_count_tolerance_ratio: '字数容忍倍率',
  word_count_split_ratio: '严重超量拆章倍率',
  rework_word_count_min: '返工稿最少字数',
  originality_internal_threshold: '项目内相似度阈值',
  originality_cross_threshold: '跨项目相似度阈值',
  global_cost_limit: '全局费用上限',
  initial_plan_chapters: '初始策划章节数',
  default_max_tokens: '默认最大输出长度',
  default_temperature: '默认温度',
  publish_policy: '发布策略',
  auto_publish_available: '自动发布是否可用',
  auto_publish_enabled: '自动发布开关',
  publish_mode: '发布模式',
  mode: '模式',
  note: '说明',
  paths: '存储路径',
  data_dir: '数据目录',
  export_dir: '导出目录',
  archive_dir: '归档目录',
  backup_dir: '备份目录',
  package_dir: '发布包目录',
  log_dir: '日志目录',
  db_name: '数据库名',
  mongodb_uri: '数据库连接',
  reachable: '可连通',
  basic_ok: '基本对话',
  supports_json_mode: '结构化输出',
  supports_tool_calls: '工具调用',
  supports_streaming: '流式输出',
  latency_ms: '延迟（毫秒）',
  error: '错误',
  healthy: '是否健康',
  checked_at: '检查时间',
  capabilities: '能力',
  chapters: '章节',
  chapter_versions: '章节版本',
  characters: '人物',
  character_relations: '人物关系',
  plot_arcs: '剧情线',
  chapter_plans: '章节计划',
  story_memories: '长期记忆',
  foreshadows: '伏笔',
  story_events: '剧情事件',
  reviews: '质量审查',
  originality_checks: '原创性审查',
  compliance_checks: '合规审查',
  publishing_jobs: '发布任务',
  publishing_records: '发布记录',
  short_stories: '短故事',
  overseas_auto_enabled: '海外榜单主动采集',
  overseas_collect_interval_hours: '海外采集间隔（小时）',
  feedback_genre_weights: '题材真实权重',
  model_assignments: '任务模型分配',
  default_model_id: '默认模型',
  reasoning_effort: '推理强度',
  agent_tasks: '智能体任务',
  agent_runs: '智能体运行记录',
  model_configs: '模型配置',
  model_usage: '模型调用记录',
  system_logs: '系统日志',
  task_logs: '任务状态日志',
  projects: '项目',
  toutiao_works: '头条发布包',
  overseas_works: '海外作品',
  feedback_snapshots: '真实数据回填',
  topic_candidates: '选题候选',
  market_entries: '市场榜单条目',
  settings: '系统配置',
}
