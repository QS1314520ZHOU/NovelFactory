# 03 · API 接口清单

- 基础地址：`http://127.0.0.1:8010/api`（Swagger 文档：`/docs`，OpenAPI JSON：`/openapi.json`）
- 访问控制：CORS 仅白名单来源（本机 5173/8010，可用 `NF_CORS_ORIGINS` 扩展）；带非白名单 `Origin` 的请求 403；写请求（POST/PUT/DELETE 等）必须带自定义头 `X-NovelFactory-Client`（任意值，前端与脚本已同步），否则 403；设置环境变量 `NF_API_TOKEN` 后，所有 `/api` 请求还须带 `X-API-Token: <令牌>` 或 `Authorization: Bearer <令牌>`，否则 401（前端在「系统配置」页保存令牌）。
- 统一成功响应：`{"success": true, "message": "...", "data": ...}`；失败为 `{"detail": "..."}`（422 校验错误已中文化为字符串且不回显输入）。备份/恢复维护期间写请求返回 409。
- 分页参数：`page` / `page_size`（上限 100），分页响应：`{items, total, page, page_size, pages}`。
- 所有项目级数据都以 `project_id` 过滤；所有写操作都会记录系统日志（任务状态流转另写 `task_logs`）。
- 共 171 个接口、142 条路径（由应用 OpenAPI 自动导出核对：`sum(len(ops) for ops in openapi['paths'].values())`；以下是按资源分组的完整清单）。


## 根路径（1）

| 方法 | 路径 | 摘要 |
| --- | --- | --- |
| GET | `/api` | Api Root |

## 项目与策划/生产/导出（29）

| 方法 | 路径 | 摘要 |
| --- | --- | --- |
| GET | `/api/projects` | List Projects |
| POST | `/api/projects` | Create Project |
| GET | `/api/projects/{project_id}` | Get Project |
| PUT | `/api/projects/{project_id}` | Update Project |
| DELETE | `/api/projects/{project_id}` | Delete Project |
| GET | `/api/projects/{project_id}/arcs` | List Arcs |
| POST | `/api/projects/{project_id}/arcs` | Create Arc |
| POST | `/api/projects/{project_id}/auto-plan` | Auto Plan |
| GET | `/api/projects/{project_id}/bible` | Get Bible |
| PUT | `/api/projects/{project_id}/bible` | Update Bible |
| POST | `/api/projects/{project_id}/bible/generate` | Generate Bible |
| GET | `/api/projects/{project_id}/chapter-plans` | List Plans |
| POST | `/api/projects/{project_id}/chapter-plans/generate` | Generate Plans |
| GET | `/api/projects/{project_id}/characters` | List Characters |
| POST | `/api/projects/{project_id}/characters` | Create Character |
| GET | `/api/projects/{project_id}/context-preview` | Context Preview |
| GET | `/api/projects/{project_id}/events` | List Events |
| GET | `/api/projects/{project_id}/export` | Export Project Data |
| GET | `/api/projects/{project_id}/foreshadows` | List Foreshadows |
| POST | `/api/projects/{project_id}/foreshadows` | Create Foreshadow |
| GET | `/api/projects/{project_id}/memories` | List Memories |
| GET | `/api/projects/{project_id}/overview` | Project Overview |
| GET | `/api/projects/{project_id}/score-guard` | 分数趋势守卫状态/诊断/分数趋势 |
| POST | `/api/projects/{project_id}/produce` | Produce |
| GET | `/api/projects/{project_id}/relations` | List Relations |
| GET | `/api/projects/{project_id}/volumes` | List Volumes |
| PUT | `/api/projects/{project_id}/volumes` | Put Volumes |
| POST | `/api/projects/{project_id}/volumes/sync-from-plan` | Sync Volumes From Plan |
| POST | `/api/projects/{project_id}/relations` | Create Relation |

## 人物（3）

| 方法 | 路径 | 摘要 |
| --- | --- | --- |
| GET | `/api/characters/{character_id}` | Get Character |
| PUT | `/api/characters/{character_id}` | Update Character |
| DELETE | `/api/characters/{character_id}` | Delete Character |

## 章节与正文/版本对比（5）

| 方法 | 路径 | 摘要 |
| --- | --- | --- |
| GET | `/api/chapters` | List Chapters |
| GET | `/api/chapters/{chapter_id}` | Get Chapter |
| GET | `/api/chapters/{chapter_id}/reviews` | Chapter Reviews |
| GET | `/api/chapters/{chapter_id}/versions` | List Versions |
| GET | `/api/chapters/{chapter_id}/versions/compare` | Compare Versions |

## 章节计划（1）

| 方法 | 路径 | 摘要 |
| --- | --- | --- |
| PUT | `/api/chapter-plans/{plan_id}` | Update Plan |

## 章节版本（1）

| 方法 | 路径 | 摘要 |
| --- | --- | --- |
| GET | `/api/chapter-versions/{version_id}` | Get Version |

## 剧情弧（2）

| 方法 | 路径 | 摘要 |
| --- | --- | --- |
| PUT | `/api/arcs/{arc_id}` | Update Arc |
| DELETE | `/api/arcs/{arc_id}` | Delete Arc |

## 伏笔（2）

| 方法 | 路径 | 摘要 |
| --- | --- | --- |
| PUT | `/api/foreshadows/{foreshadow_id}` | Update Foreshadow |
| DELETE | `/api/foreshadows/{foreshadow_id}` | Delete Foreshadow |

## 记忆（1）

| 方法 | 路径 | 摘要 |
| --- | --- | --- |
| GET | `/api/memories/{memory_id}` | Get Memory |

## 人物关系（2）

| 方法 | 路径 | 摘要 |
| --- | --- | --- |
| PUT | `/api/relations/{relation_id}` | Update Relation |
| DELETE | `/api/relations/{relation_id}` | Delete Relation |

## 市场研究（15）

| 方法 | 路径 | 摘要 |
| --- | --- | --- |
| GET | `/api/market/analysis` | Market Analysis |
| GET | `/api/market/auto/status` | Auto Status |
| POST | `/api/market/auto/run` | Auto Run |
| POST | `/api/market/collect` | Collect Public Page |
| GET | `/api/market/entries` | List Entries |
| GET | `/api/market/entries/export` | Export Entries |
| POST | `/api/market/entries/import` | Import Entries |
| GET | `/api/market/reports` | List Reports |
| POST | `/api/market/reports/generate` | Generate Report |
| GET | `/api/market/reports/{report_id}` | Get Report |
| DELETE | `/api/market/reports/{report_id}` | Delete Report |
| GET | `/api/market/sources` | List Sources |
| POST | `/api/market/sources` | Create Source |
| PUT | `/api/market/sources/{source_id}` | Update Source |
| DELETE | `/api/market/sources/{source_id}` | Delete Source |

## 题材选题（5）

| 方法 | 路径 | 摘要 |
| --- | --- | --- |
| GET | `/api/topics` | List Topics |
| POST | `/api/topics/generate` | Generate Topics |
| POST | `/api/topics/select` | Select Shortlist |
| GET | `/api/topics/{topic_id}` | Get Topic |
| POST | `/api/topics/{topic_id}/adopt` | Adopt |

## Agent 管理（2）

| 方法 | 路径 | 摘要 |
| --- | --- | --- |
| GET | `/api/agents` | List Agents |
| GET | `/api/agents/runs` | List Agent Runs |

## 任务中心（8）

| 方法 | 路径 | 摘要 |
| --- | --- | --- |
| GET | `/api/tasks` | List Tasks |
| POST | `/api/tasks` | Create Task |
| GET | `/api/tasks/{task_id}` | Get Task |
| POST | `/api/tasks/{task_id}/cancel` | Cancel Task |
| GET | `/api/tasks/{task_id}/logs` | Task Logs |
| POST | `/api/tasks/{task_id}/pause` | Pause Task |
| POST | `/api/tasks/{task_id}/resume` | Resume Task |
| POST | `/api/tasks/{task_id}/retry` | Retry Task |

## 质量审查（2）

| 方法 | 路径 | 摘要 |
| --- | --- | --- |
| GET | `/api/reviews` | List Reviews |
| GET | `/api/reviews/{review_id}` | Get Review |

## 原创性审查（2）

| 方法 | 路径 | 摘要 |
| --- | --- | --- |
| GET | `/api/originality-checks` | List Originality |
| GET | `/api/originality-checks/{check_id}` | Get Originality |

## 合规审查（3）

| 方法 | 路径 | 摘要 |
| --- | --- | --- |
| GET | `/api/compliance-checks` | List Compliance |
| GET | `/api/compliance-checks/{check_id}` | Get Compliance |
| POST | `/api/compliance-checks/{check_id}/resolve` | Resolve Compliance |

## 发布管理（26）

| 方法 | 路径 | 摘要 |
| --- | --- | --- |
| GET | `/api/publishing/jobs` | List Jobs |
| GET | `/api/publishing/jobs/{job_id}` | Get Job |
| GET | `/api/publishing/jobs/{job_id}/download` | Download Package |
| GET | `/api/publishing/jobs/{job_id}/package` | Get Package |
| POST | `/api/publishing/prepare` | Prepare |
| GET | `/api/publishing/records` | List Records |
| GET | `/api/publishing/records/{record_id}` | Get Record |
| POST | `/api/publishing/records/{record_id}/attempt-auto` | Attempt Auto Publish |
| POST | `/api/publishing/records/{record_id}/mark-failed` | Mark Record Failed |
| POST | `/api/publishing/records/{record_id}/mark-published` | Mark Record Published |
| GET | `/api/publishing/projects/{project_id}/precheck` | 发布预检/签约就绪度扫描 |
| GET | `/api/publishing/projects/{project_id}/precheck/report.md` | 预检报告下载 |
| GET | `/api/publishing/projects/{project_id}/signing-checklist` | 签约前清单 |
| POST | `/api/publishing/projects/{project_id}/meta-candidates` | 书名/简介候选与封面提示词 |
| POST | `/api/publishing/projects/{project_id}/fix-duplicate-titles` | 重复标题一键改名 |
| POST | `/api/publishing/chapters/{chapter_id}/rename-title` | 单章改名 |
| POST | `/api/publishing/projects/{project_id}/detemplate/estimate` | 去模板润色预估 |
| POST | `/api/publishing/projects/{project_id}/detemplate/start` | 启动去模板批量润色 |
| POST | `/api/publishing/projects/{project_id}/detemplate/resume` | 润色续跑（应用当前模型） |
| GET | `/api/publishing/projects/{project_id}/detemplate/latest` | 最新润色任务进度 |
| GET | `/api/publishing/projects/{project_id}/detemplate/changed` | 润色改动章清单/效果分级 |
| GET | `/api/publishing/projects/{project_id}/detemplate/changed/download` | 改动章发布包下载 |
| GET | `/api/publishing/chapters/{chapter_id}/detemplate/publish-text` | 单章润色后发布文本 |
| POST | `/api/publishing/chapters/{chapter_id}/detemplate/mark-replaced` | 标记已在后台替换 |
| POST | `/api/publishing/chapters/{chapter_id}/detemplate/rollback-original` | 润色变差一键回滚原版 |
| POST | `/api/publishing/chapters/{chapter_id}/rollback-version` | 章节回滚到历史版本 |

## 运营分析（5）

| 方法 | 路径 | 摘要 |
| --- | --- | --- |
| POST | `/api/operations/advice` | Ops Advice |
| GET | `/api/operations/advice` | Get Ops Advice |
| GET | `/api/operations/metrics` | List Metrics |
| POST | `/api/operations/metrics/import` | Import Metrics |
| GET | `/api/operations/overview` | Ops Overview |

## 模型管理（8）

| 方法 | 路径 | 摘要 |
| --- | --- | --- |
| GET | `/api/models` | List Models |
| POST | `/api/models` | Create Model |
| GET | `/api/models/assignments` | Get Assignments |
| PUT | `/api/models/assignments` | Set Assignments |
| PUT | `/api/models/{model_id}` | Update Model |
| DELETE | `/api/models/{model_id}` | Delete Model |
| POST | `/api/models/{model_id}/health` | Model Health |
| POST | `/api/models/{model_id}/probe` | Probe |

## 成本管理（2）

| 方法 | 路径 | 摘要 |
| --- | --- | --- |
| GET | `/api/costs/summary` | Costs Summary |
| GET | `/api/costs/usage` | Costs Usage |

## 系统配置（2）

| 方法 | 路径 | 摘要 |
| --- | --- | --- |
| GET | `/api/settings` | Get Settings |
| PUT | `/api/settings` | Put Settings |

## 日志中心（2）

| 方法 | 路径 | 摘要 |
| --- | --- | --- |
| GET | `/api/logs` | List Logs |
| GET | `/api/logs/transitions` | List Transitions |

## 系统总览（1）

| 方法 | 路径 | 摘要 |
| --- | --- | --- |
| GET | `/api/dashboard/overview` | Dashboard |

## 系统（备份）（4）

| 方法 | 路径 | 摘要 |
| --- | --- | --- |
| GET | `/api/system/backups` | List Backups |
| POST | `/api/system/backups` | Create Backup |
| POST | `/api/system/backups/restore` | Restore Backup |
| POST | `/api/system/secret/rotate` | Rotate Secret |

## health（1）

| 方法 | 路径 | 摘要 |
| --- | --- | --- |
| GET | `/api/health` | Health |

## 番茄短故事（10）

| 方法 | 路径 | 摘要 |
| --- | --- | --- |
| GET | `/api/short-stories` | List Short Stories |
| POST | `/api/short-stories` | Create Short Story |
| GET | `/api/short-stories/{story_id}` | Get Short Story |
| PUT | `/api/short-stories/{story_id}` | Update Short Story |
| DELETE | `/api/short-stories/{story_id}` | Delete Short Story |
| POST | `/api/short-stories/{story_id}/generate` | Generate Short Story |
| POST | `/api/short-stories/{story_id}/rework` | 淘汰/失败稿一键返工（保留大纲正文） |
| POST | `/api/short-stories/{story_id}/submission-status` | Submission Status |
| GET | `/api/short-stories/{story_id}/submission-package` | Submission Package |
| GET | `/api/short-stories/auto-created-toutiao` | 头条素材误建短故事清单 |
| POST | `/api/short-stories/auto-created-toutiao/cleanup` | 批量清理误建短故事 |

## 海外创作（11）

| 方法 | 路径 | 摘要 |
| --- | --- | --- |
| GET | `/api/overseas/overview` | 海外总览（榜单/套路热度/映射/作品/复盘） |
| POST | `/api/overseas/collect` | 采集 KDP/Webnovel/Dreame 公开榜单 |
| PUT | `/api/overseas/sources/{source_id}` | 更新榜单来源 |
| GET | `/api/overseas/mapping` | 国内题材到海外套路映射 |
| POST | `/api/overseas/works` | 新建海外作品（本地化再创作大纲） |
| GET | `/api/overseas/works/{work_id}` | 海外作品详情 |
| DELETE | `/api/overseas/works/{work_id}` | 删除海外作品 |
| POST | `/api/overseas/works/{work_id}/chapters` | 生成英文正文章节并审稿 |
| GET | `/api/overseas/works/{work_id}/package` | KDP/Webnovel/Dreame 发布包 |
| POST | `/api/overseas/works/{work_id}/performance` | 回填销量/阅读/收益复盘 |
| POST | `/api/overseas/works/{work_id}/summary-cn` | 海外作品中文摘要 |

## 头条创作（6）

| 方法 | 路径 | 摘要 |
| --- | --- | --- |
| GET | `/api/toutiao/overview` | 头条总览（热榜/领域热度/选题/作品） |
| POST | `/api/toutiao/collect` | 主动采集热榜 |
| PUT | `/api/toutiao/sources/{source_id}` | 更新热榜来源 |
| PUT | `/api/toutiao/focus` | 关注领域设置 |
| POST | `/api/toutiao/topics` | 选题落池 |
| POST | `/api/toutiao/works` | 新建头条作品/发布包 |

## 真实数据闭环（8）

| 方法 | 路径 | 摘要 |
| --- | --- | --- |
| GET | `/api/feedback/works` | 四线作品清单 |
| GET | `/api/feedback/overview` | 校准分析总览 |
| POST | `/api/feedback/snapshots` | 回填真实表现快照 |
| POST | `/api/feedback/import/preview` | 批量导入预览 |
| POST | `/api/feedback/import/confirm` | 批量导入确认（不静默覆盖） |
| POST | `/api/feedback/weights/refresh` | 题材权重反哺刷新 |
| POST | `/api/feedback/threshold/confirm` | 审稿阈值建议确认生效 |
| POST | `/api/feedback/adjustments/{adjustment_id}/rollback` | 权重/阈值调整回滚 |
