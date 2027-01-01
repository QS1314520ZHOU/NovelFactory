# Novel Factory · AI 小说生产工厂

面向番茄小说平台的本地可部署 AI 小说生产系统：多项目隔离、多模型接入与主备切换、14 个专业 Agent 协作、10 维验收保障、24 个中文前端页面。后端 Python 3.12 + FastAPI + MongoDB，前端 Vue 3 + TypeScript + Vite + Element Plus + ECharts。

> 当前版本已在 Windows 11 本机完成真实运行验证：前后端默认监听 `0.0.0.0`（后端 8010、前端 5173），可用本机局域网 IP 访问（启动脚本会打印实际地址；构建产物存在时也可直接通过后端 8010 访问界面），MongoDB 使用独立库 `novel_factory`（42 个集合、117 个索引，含 42 个 `_id` 索引与 75 个业务索引），不影响机器上其它已有数据库。

---

## 1. 快速开始（Windows）

### 一键启动 / 停止

```bat
scripts\start.bat     :: 检查 MongoDB -> 启动后端(8010) -> 等待健康检查 -> 启动前端(5173)
scripts\stop.bat      :: 停止前端与后端（按 data\*.pid 精确停止，并清理残留子进程）
```

PowerShell 等价：`powershell -ExecutionPolicy Bypass -File scripts\start.ps1` / `stop.ps1`。

启动后访问（`<局域网IP>` 以启动脚本输出的本机内网地址为准，例如 `192.168.x.x`）：

| 入口 | 地址 |
| --- | --- |
| 前端界面（Vite 开发服务，`/api` 代理到 8010） | `http://<局域网IP>:5173/` |
| 前端构建产物（由后端静态托管） | `http://<局域网IP>:8010/` |
| 后端 API 文档（Swagger） | `http://<局域网IP>:8010/docs` |
| 健康检查 | `http://<局域网IP>:8010/api/health` |

运行日志位于 `data/logs/`（`backend.out.log`、`backend.err.log`、`frontend.out.log`、`frontend.err.log`）。
PID 文件：`data/backend.pid`、`data/frontend.pid`。

### 首次配置模型

1. 打开「模型管理」页面新增模型：`base_url`（OpenAI 兼容或 Anthropic 原生）、`model_name`、API Key（提交后以 Fernet 加密存储，任何接口/日志/备份都不会明文返回）；
2. 在「模型管理 → 任务模型分配」为 16 类任务指定默认模型，或直接“设为默认”主模型；
3. 点击「能力探测」实测连通性 / JSON 模式 / 工具调用 / 流式输出 / 延迟；点击「健康检查」确认可用。

本机交付环境已配置并探测通过两个真实模型（小米 MiMo Flash 主模型 / Pro 备用模型）。真实模型实测已完成探测、自动策划、第 1 章草稿与三路审查；返工阶段曾因 MiMo 长输出截断未完成到归档（`docs/06`）；后续本机真实模型已把第 1 章推进到归档 v12、记忆 v2、`PUBLISH_PENDING`（`docs/07`）。

### 手动启动（与脚本等价）

```powershell
# 后端
cd D:\NovelFactory\backend
C:\Users\29342\AppData\Local\Programs\Python\Python312\python.exe -m uvicorn app.main:app --host 0.0.0.0 --port 8010

# 前端（PowerShell 若拦截 npm，使用 cmd /c）
cd D:\NovelFactory\frontend
cmd /c "npm install"
cmd /c "npm run dev -- --host 0.0.0.0 --port 5173"
cmd /c "npm run build"        # 生成 dist/，后端会自动托管
```

### 依赖安装

```powershell
C:\Users\29342\AppData\Local\Programs\Python\Python312\python.exe -m pip install -r backend\requirements.txt
```

`backend/requirements.txt`：fastapi 0.168.1、uvicorn 0.57.0、pydantic 2.14.4、pymongo 4.20.2、httpx 0.29.0、cryptography 50.0.2、pytest 9.2.0、anyio 4.16.0。

---

## 2. 核心能力

- **14 个 Agent**：项目总控、市场研究、选题策划、总编、世界观设计、人物设计、剧情规划、主笔、质量审查、原创性审查、合规审查、记忆管理、发布管理、运营分析（`app/config.py: AGENT_ROLES`）。
- **选题**：每轮 10 个原创候选，量化评分排序，前 3 名进入策划，可人工勾选/采用并绑定项目。
- **章节生产状态机**：`start → context → scene_plan → draft → review ↔ revising → memory → archive → publish_prep → done`，每个阶段持久化 checkpoint；任务状态 `PENDING/RUNNING/REVIEWING/REVISING/APPROVED/ARCHIVED/PUBLISH_PENDING/PUBLISHED/FAILED/QUARANTINED`，每次状态流转写入 `task_logs`。
- **质量审查**：6 维度（满分 100），总分达到 `quality_pass_score`（默认 85）且无 critical、确定性硬伤（字数/重复/矛盾/首句残缺等系统实测 critical/major）、单维度极低（任一维度低于 `quality_dimension_floor`，默认 50）才通过；LLM 审查的普通 major/minor 无论多少条，总分达标且无 critical 时一律降级为建议并留痕、不阻断通过（Qin 2026-12-30 定版，取消二阶段 major≥2/minor≥12 封顶）；例外是时间线/连续性 major（`category=continuity`：时间倒流、人物状态不一致、剧情与前章重复、世界观矛盾）高分也不降级，返工轮次内触发返工，耗尽后自动选优归档并留风险标记，低分/critical/合规未通过时返工（默认最多 3 轮）；返工上限耗尽仍未通过则自动选优（critical 最少、连续性 major 最少、分数最高版）归档待发布并留痕风险标记，不停等人工（Qin 定版全程自动）。原创性仅高风险/critical/确定性重复·相似硬性阻断。质量审查同时逐字校对（错别字/别字/漏字/多字/的得地/标点，`category=typo`，须给原文片段与「原文→改后」），确定性检查内置常见错别字/的得地误用/重复字模式库初筛；质量达标但有错别字时不带病归档——能唯一定位的自动校对修正生成新版本留痕（不整章返工、不重跑三路审查），定位不了/不唯一的留痕提示人工。发布格式（复制正文/发布包/导出）段间空行且直引号成对转中文引号。
- **原创性审查**：章节内重复段落/句子、章节间 n-gram 相似度、跨项目相似度、与短故事库相似度检测（短故事查长篇与长篇查短故事双向），超阈值即返工。归档时预计算 8-gram 片段哈希落库（`chapters.shingle_hashes`，带多键索引），审查时只取有片段重合的候选章节比对，不再每轮全量加载全部正文；存量已归档章节在首次审查时懒回填哈希。阈值与判定口径不变。
- **合规审查**：确定性违规词初筛（minor 提示留痕）+ LLM 合规审查；不通过先返工，返工上限耗尽自动选优放行归档待发布，发布包与章节详情醒目标注「合规未通过自动放行」风险留痕（平台审核风险自负，不静默）。质量/原创性/合规三路审查并行执行，合规/原创使用精简上下文；任一路异常时其余两路结果仍落库，错误如实写入任务。
- **记忆一致性**：每章提取摘要、事实、人物状态变化、时间线、伏笔变化写入 `story_memories`；人物 `current_state`/`version` 按章更新（同章多次变化只递增一次版本）；下一章上下文强制注入人物位置/状态/时间线/未回收伏笔，保证前后一致。
- **正文生成**：主笔/返工输出纯文本（首行 `标题：…`，其余为正文；兼容模型仍返回 JSON），不再要求整章 JSON 长输出；`finish_reason=length` 截断或字数不足时自动续写拼接（非流式落盘）。字数范围由 `word_count_min`/`word_count_max` 控制（目标上限），返工下限由 `rework_word_count_min` 控制，均进入提示与确定性检查；超过上限但在 `word_count_tolerance_ratio`（默认 1.15）容忍带内只记建议不阻断，达到 `word_count_split_ratio`（默认 1.5）严重超量时在段落边界自动拆章（后续计划/待排任务顺延、目标章数 +1，后续已有章节时不拆留痕）。系统设置保存后立即生效（版本号校验跨进程失效，长任务每轮审查重读设置）。
- **可靠性与成本**：任务租约 + 心跳续租、超时回收、原子领取、幂等键防重复章节与重复发布、worker 真并发（`worker_concurrency` 全局 + `project_concurrency` 单项目同时生效，空闲退避减少轮询）、断点恢复幂等（draft/revising 版本复用、memory 重入不重复插事件/facts/人物版本、archive 恢复可续跑）、模型超时重试与主备切换（每次调用含失败均记入 `model_usage`；失败拿不到真实用量时按提示长度估算 token 并标记 `estimated`，成本页标注「估算」）、全局与项目费用上限（调用前按提示长度与 `max_tokens` 预估，并发下仍可能小幅超支，由单任务调用上限兜底；单价为 0 时金额上限不生效）、单任务最大 LLM 调用次数 `max_llm_calls_per_task` 按任务计数强制、单任务超时 `task_timeout_seconds` 强制（默认 3600 秒，超时置 `FAILED` 并释放锁；任务租约默认 90 秒、心跳每租约/3 秒续租）；新建模型默认超时 300 秒（存量模型配置不受新默认值影响）、定时/手动 JSON 备份（流式写出）、项目完整导出（Markdown + JSON + manifest + zip）、日志脱敏不泄露 API Key。
- **模型归属可见**：每个 AI 产出（章节版本/返工/校对、三路审查每轮、短故事大纲/分段/版本/审查、选题、市场报告、发布元数据、大纲/世界观/人物/章节计划、记忆）落库实际使用模型（模型名、服务商/接口、主备切换、thinking/reasoning、token、耗时、费用估算），界面以模型徽标贴在内容标题旁、详情折叠展开；任务详情与成本页按模型汇总调用/token/费用/平均耗时/失败率，项目与短故事详情显示本篇模型构成，模型管理区分「配置分配」与「实际使用」。存量记录按用量记录推导并标注，推导不出显示「模型未记录」不编造。归属只在界面元数据区，绝不写入正文、复制正文、发布包/投稿包正文（manifest/meta 可带元数据）。
- **思考模式**：模型配置 `thinking_mode` 三档（模型管理页中文下拉）：`auto`（默认，`mimo-*` 默认关闭思考防思考耗尽输出额度返回空正文，其他模型不下发该参数）、`disabled`（显式关闭）、`enabled`（显式下发开启，不依赖网关默认）；兼容旧 `enable_thinking=true`；网关因 thinking 参数返回 400 时自动去参在同一模型重试一次；Anthropic 原生路径不下发 thinking。
- **分卷管理**：项目详情可维护分卷（卷号/卷名/起止章/简介，章范围不重叠校验，结束章留空=本卷未完），存量项目默认第一卷从第 1 章起；大纲 `volume_plan` 可一键同步成分卷（解析「1-50」「第51章起」等范围，解析不了保留卷名待人工补，人工分卷不被覆盖，策划时自动同步）；章节按章号自动归卷，章节列表可按卷筛选；拆章顺延时卷范围同步调整（后半留原卷）；发布包 `publish_info.md`/manifest 按卷分组并列卷名，发布页可复制卷名去番茄后台建卷，导出含 `volumes.json` 与按卷分节的 `book.md`。
- **自动续写（可选、默认关）**：项目详情页可开启并设置本轮上限 `auto_continue_max_chapters`（必填 1-1000 章，重新开启计数清零）；章节进入待发布/归档后自动幂等排下一章，达到上限、目标章数或项目费用上限（`cost_limit>0`）自动停止（硬预算防失控）；单章低分/critical/失败/隔离不停止续写链；不开启时行为与手动生产一致。
- **发布保护**：未获番茄小说平台正式授权，自动发布一律拒绝（`409` + 说明），系统仅生成发布包并使记录停留在 `PUBLISH_PENDING`，需人工在官方作者后台发布后回填结果（`mark-published` / `mark-failed`）。
- **移动端适配**：按视口宽度自动识别（≤768px 手机侧栏收为抽屉、769–1024px 平板图标栏、桌面布局不变），卡片单列、表格横向滚动、对话框不超屏，局域网手机浏览器可直接使用。
- **24 个中文前端页面**：系统总览、项目列表、项目详情、海外创作、头条创作、市场研究、题材选题、故事圣经、人物、剧情、章节（正文/版本对比/审稿意见）、短故事、Agent、任务中心（暂停/恢复/重试/取消/自动刷新）、质量审查、原创性审查、合规审查、发布管理、运营分析、数据闭环、模型管理、成本管理、系统配置、日志中心。所有页面读取真实后端接口，支持分页/搜索/筛选，无数据时显示“未知/暂无数据”，不编造业务指标。
- **主动市场研究（默认开启）**：首次启动预置起点人气榜、起点月票榜与两个番茄榜单第三方公开快照，worker 按 `market_auto_interval_hours`（默认 24 小时）周期采集启用来源，解析榜单元数据并按日快照去重/计算排名涨跌，自动更新趋势、生成市场报告并把选题候选写入选题池（标注市场研究来源与榜单依据，不自动采用）。市场页首屏显示上次/下次运行、来源健康、最新趋势与候选，可点「立即研究」；关注题材、间隔与开关可在市场页或系统配置修改，关闭 `market_auto_enabled` 即停周期研究。CSV 手工导入与单页采集降为次级补充入口。
- **番茄短故事**：独立集合 `short_stories`/`short_story_versions` 与长篇数据隔离，全流程闭环（市场选题→档位决策默认超短→五段式大纲按题材比例→分段生成→严格审核→返工/多指标选优/淘汰→校对→投稿包含试读节点→人工投稿回填→数据复盘），每环 `stage` 可见、checkpoint 幂等恢复；**投稿线严格审核总分 ≥88 分**（`short_story_pass_score`，与长篇 85 分口径区分）且关键维度不低于 80、无 critical/连续性 major/合规红线才进投稿包 ready，低于 88 自动返工，86–88 贴线自动多润色一轮选优、仍不达标记淘汰不凑数；规则口径与用法见 `docs/08-番茄短故事规则与用法.md`（第三方来源，投稿前以官方为准）。**字数硬预算**：每段目标±15% 为硬上限（输出 token 上限随段目标缩放，超段先压缩重写该段、仍超段落边界截断），全篇硬上限=min(目标×1.15, 目标档上限)，累计达上限停中间段收束结局，不允许目标 12000 写到 5 万字；返工以大纲段字数为目标（超长稿先按段压缩、未超段不重写），超档确定性 major 在审查前拦截先压缩再审查，审查分片每路最多 3 片；生成前预估调用数（大纲+分段+审查+返工），预计超单任务调用上限先自动调低返工轮次、仍超明确提示调高「单任务模型调用上限」，剩余预算不足一轮返工+复审时按耗尽选优/淘汰收尾，不烧到上限才失败；达上限保留版本与进度，任务重试开新预算窗口、重新生成复制检查点从断点/压缩状态续。档位标签以目标档为准，实际超档单独标「超档」（如「超短·超档」），不改成另一档标签。
- **分数趋势守卫（长篇，默认开启）**：按章记录最终质量分与六维度分（复用审查落库，缺数据跳过），连续 3 章总分下降、或近 5 章均分较此前 5 章降 ≥3 分、或关键维度（情节推进/阅读吸引力/前后连贯性）连续 3 章下降时触发（单章噪声不触发，阈值可在系统配置调整）；自动诊断掉分维度与可能原因（剧情重复/上下文堆脏/伏笔积压/计划冲突弱/返工过拟合/审稿漂移，每条给证据数字）落 `score_guard_events`（同一触发窗口幂等）；下一章生产自动应用策略并留痕（任务日志+诊断记录+计划备注）：上下文压缩只留关键事实、强化计划冲突与钩子、注入高分章风格锚点、提前回收到期伏笔、返工选优兼顾吸引力防越改越差；换备用模型写一章默认关（`score_guard_switch_backup_model`，设置页可开）。应用后观察 2 章：回升解除，未回升升级策略（更强计划刷新/更严压缩）但不停链、不等人工、不隔离。项目详情有分数趋势折线（总分+关键维度）、守卫状态、诊断与观察结果；短故事单篇不适用、不误触发。
- **海外创作（KDP/Webnovel/Dreame）**：独立集合 `overseas_sources`/`overseas_entries`/`overseas_works` 与长篇、短故事数据隔离。预置 Apple Books 付费/免费榜、Wattpad 言情、Wuxiaworld、AlphaNovel、Dreame 热门榜 6 个公开来源主动采集（KDP/Webnovel 榜单页实测反爬不可达，只作发布目标不作采集源）（robots 合规、不登录、只取榜单元数据、失败留痕不编造），条目按欧美套路归类算题材热度与涨跌趋势；内置套路库（狼人命定伴侣/吸血鬼/亿万富翁契约婚姻/复仇女主/黑手党/重生复仇/办公室恋情等）与国内题材映射建议（附榜单证据）。本地化再创作明确不直译：可原创英文大纲或从中文项目/短故事改编（只借故事引擎，人名/文化/场景/钩子全换），英文正文逐章生成带章末钩子，确定性英文校对（中文残留/重复词/引号/句长/套话）+质量评分+海外合规（未成年性内容硬拦截、成人描写与分级匹配、AI 披露必填）；模型归属只进元数据，正文与发布包正文不带归属。发布包含英文书名候选/简介/7 关键词/分类/AI 披露文本/封面规格/定价与 KU 说明/Webnovel 与 Dreame 连载差异/人工发布清单，Payoneer/万里汇与税务仅清单提示不代办，不自动发布不模拟登录；销量/阅读/收益人工回填按套路复盘。设计与用法见 `docs/10-海外模块设计与用法.md`，真实榜单召回与英文母语质量待本机验证。
- **真实数据闭环**：「数据闭环」页统一回填四条线真实表现（阅读/完读/追读/签约/收益，支持 CSV/粘贴表格批量导入预览确认、不静默覆盖，存量分散复盘只读汇总）；校准分析算审稿分与完读/追读/收益相关、分数段签约率、维度预测力、题材真实排行、模型产出比与标题表现，样本不足明示不下结论；反哺选题题材权重（0.8–1.25 有界、小样本收缩、留痕可回滚）、审稿阈值只建议须用户确认才生效、趋势守卫诊断参考真实完读掉点。见 `docs/11-真实数据闭环.md`。
- **运营分析**：仅使用用户合法导入的真实数据（CSV，支持中英文表头）与系统真实成本；未导入指标显示未知（null）；计算阅读/留存/收益/章节表现与项目投入产出（ROI），生成运营建议。

---

## 3. 目录结构

```
D:\NovelFactory
├─ backend/
│  ├─ app/
│  │  ├─ main.py            FastAPI 入口、lifespan（worker + 定时备份）、静态托管 frontend/dist
│  │  ├─ config.py          路径/环境变量/默认配置/14 个 Agent 角色
│  │  ├─ db.py              MongoDB 访问层、42 集合、75 个业务索引、任务状态流转、备份/恢复
│  │  ├─ score_guard.py     分数趋势守卫：趋势监测/连降诊断/策略切换/观察升级（长篇）
│  │  ├─ short_story.py     番茄短故事：档位决策/五段大纲/分段生成/严格审核88分投稿线/淘汰/投稿包
│  │  ├─ market_auto.py     主动市场研究：预置榜单、合规采集、快照解析、周期调度、报告与选题候选
│  │  ├─ security.py        Fernet 密钥加密、掩码、日志脱敏
│  │  ├─ llm.py             模型链解析、调用日志、重试/主备切换、预算、能力探测、健康检查
│  │  ├─ context.py         章节上下文组装（人物状态/时间线/记忆/伏笔/前情）
│  │  ├─ checks.py          确定性质量/原创性/合规检查
│  │  ├─ agents.py          14 个 Agent 提示词与调用、选题评分、采用、市场/运营分析
│  │  ├─ production.py      章节生产状态机、checkpoint、版本归档、任务入队
│  │  ├─ publishing.py      发布队列、发布包生成、人工回填、自动发布拒绝
│  │  ├─ export.py          项目完整导出（Markdown/JSON/manifest/zip）
│  │  ├─ worker.py          任务 worker：租约/心跳/回收/原子领取/真并发任务池/任务超时/多种 handler
│  │  ├─ netguard.py        出站地址校验：市场采集 SSRF 防护、模型 base_url 校验
│  │  └─ routers/           projects, market, topics, story, chapters, tasks, publishing, operations, system, short_stories, toutiao, overseas, feedback
│  ├─ scripts/              import_opencode_key.py（可选本地凭据导入）、real_model_e2e.py（真实模型端到端验证）
│  ├─ tests/                mock_llm.py、conftest.py、helpers.py 及 test_*.py 回归测试（见下）
│  └─ requirements.txt
├─ frontend/                Vue 3 + TS + Vite + Element Plus + ECharts（24 个页面）
├─ scripts/                 start.ps1 / stop.ps1 / start.bat / stop.bat
├─ docs/                    环境检查报告、架构与数据库设计、API 清单、验收报告、部署手册、真实模型验证
└─ data/                    运行时数据（已 gitignore）：.secret.key、archives/、backups/、exports/、packages/、logs/
```

---

## 4. 测试

测试使用**独立测试库** `novel_factory_test`（`conftest.py` 中断言库名以 `_test` 结尾，绝不触碰正式库 `novel_factory`），并使用本地模拟的 OpenAI 兼容服务（随机端口），不消耗真实模型额度。

```powershell
cd D:\NovelFactory\backend
$env:PYTHONIOENCODING="utf-8"
C:\Users\29342\AppData\Local\Programs\Python\Python312\python.exe -m pytest tests\ -q
```

- `tests/test_acceptance.py`：10 项验收测试（多项目隔离、模型切换、章节生产、记忆一致性、剧情矛盾、自动返工、断点恢复、成本统计、发布保护、完整导出）。
- `tests/test_extended.py`：8 组扩展测试（合规隔离、任务控制与幂等、模型管理与密钥保护、任务/项目级模型切换、市场研究全链路、运营真实数据、设定/人物/剧情管理 API、系统管理/总览/日志/备份）。
- `tests/test_p0_p1.py`：P0/P1 回归测试（纯文本解析与续写、worker 真并发与任务超时、原创性候选比对与懒回填、自定义头/Origin/令牌/SSRF/模型地址校验、archive 恢复与 memory 重入幂等、草稿版本崩溃复用、上下文预算、并行审查一路失败、单任务调用上限、初筛/时间线降级）。
- `tests/test_comprehensive.py`：全面检查回归（状态机/fencing/纯文本边界/Anthropic 截断/调用上限并发/GET 副作用守卫等）。
- `tests/test_handoff.py`：交接清单回归（thinking_mode 三档与 400 去参重试、超时默认、质量收敛与单维度护栏、自动续写有界、失败用量估算、正文首句残缺）。
- `tests/test_paragraphs.py` / `test_typos.py` / `test_wordcount_split.py`：段落规范化与复制格式、错别字校对修正、字数容忍带与自动拆章回归。
- `tests/test_audit_fixes.py`：四路全面审计 34 项修复回归（截断续写、延迟模型超时切备用、取消落账、LLM typo 整管线、设置/模型校验参数化、labels 枚举完整性与 format.ts 镜像静态断言等）。
- `tests/test_short_story.py`：番茄短故事回归（档位判定/默认超短/五段大纲与解锁点/开篇300字钩子检查/投稿线88分门禁含89.9/88通过、87贴线润色与关键维度下限/连续性major阻断/证据不足不淘汰/试读节点约束/多指标选优/全流程 ready 与投稿包/低于贴线区返工耗尽淘汰/贴线润色未达淘汰/字数不足阻断投稿/候选转入/与长篇数据隔离/checkpoint 断点恢复/同故事防重复/段硬预算压缩截断/累计上限/超档审查前拦截/调用预算预估/标签以目标档为准标超档/重试新预算窗口）。
- `tests/test_score_guard.py`：分数趋势守卫回归（连降/均分/维度触发、单章噪声不触发、诊断证据、策略应用留痕与观察解除/升级、幂等、短故事不触发、开关关闭、备用模型默认关与开启、生产管线注入）。
- `tests/test_market_auto.py`：主动市场研究回归（预置来源种子/删除不复活、榜单解析、robots 禁止跳过、同日快照去重与排名涨跌、周期到期触发、立即研究全流程与候选不自动采用；HTTP 全 mock/本地模拟）。

最近一次完整运行结果见 `docs/04-八阶段交付与验收测试报告.md`。

### 真实模型端到端验证

后端启动后运行：

```powershell
cd D:\NovelFactory\backend
C:\Users\29342\AppData\Local\Programs\Python\Python312\python.exe scripts\real_model_e2e.py
```

脚本通过真实 HTTP API 完成：健康检查 → 默认模型能力探测 → 新建项目 → 自动策划 → 生产第 1 章 → 生成发布包 → 导出项目，并把不含任何密钥的证据写入 `docs/evidence/real_model_e2e.json`。结果说明见 `docs/06-真实模型端到端验证报告.md`。

---

## 5. 配置项（环境变量）

| 变量 | 默认值 | 说明 |
| --- | --- | --- |
| `NF_DB_NAME` | `novel_factory` | MongoDB 数据库名（独立库） |
| `NF_MONGODB_URI` | `mongodb://127.0.0.1:27017` | MongoDB 连接串 |
| `NF_DATA_DIR` | 仓库根目录下 `data/`（可由环境变量改到如 `D:\NovelFactory\data`） | 归档/备份/导出/发布包/日志根目录 |
| `NF_API_HOST` / `NF_API_PORT` | `0.0.0.0` / `8010` | 后端监听地址与端口（默认允许局域网访问） |
| `NF_SECRET_KEY` | 无（使用 `data/.secret.key`） | Fernet 主密钥；未设置时自动生成并保存到 `data/.secret.key` |
| `NF_WORKER_DISABLED` | 未设置 | 设为 `1` 仅用于测试（不启动后台 worker） |
| `NF_BACKUP_DISABLED` | 未设置 | 设为 `1` 关闭定时备份（测试用） |
| `NF_PYTHON` | 自动探测 Python 3.12 | 启动脚本使用的 Python 解释器 |
| `NF_API_PORT` / `NF_FRONTEND_PORT` | `8010` / `5173` | 启动/停止脚本使用的端口 |
| `NF_API_TOKEN` | 未设置 | 设置后所有 `/api`（及 `/docs`）须带 `X-API-Token` 或 Bearer 令牌 |
| `NF_CORS_ORIGINS` | 本机 5173/8010 | 逗号分隔的 CORS/Origin 白名单（`*` 不生效） |
| `NF_ALLOW_PRIVATE_MODEL_URL` | 未设置 | 设为 `1` 允许模型 base_url 指向局域网私网地址 |
| `NF_MARKET_COLLECT_ALLOW_HOSTS` | 未设置 | 市场采集精确放行 host:port（本地联调用） |
| `NF_OPENCODE_DB` / `NF_MODEL_BASE_URL` / `NF_FLASH_MODEL` / `NF_PRO_MODEL` | 见脚本 | `import_opencode_key.py` 导入脚本参数 |

系统业务参数（返工轮数、通过分数、字数上下限、原创性阈值、全局费用上限、单任务最大 LLM 调用数、并发数、租约、备份间隔、默认模型、任务模型分配等）可在「系统配置」页面热更新并立即对新任务生效。`auto_publish_enabled` 固定为 `false`、`publish_mode` 固定为 `manual_export`，接口拒绝任何开启尝试。

---

## 6. 安全与数据说明

- **密钥**：API Key 使用 Fernet 加密存入 `model_configs.api_key_enc`；对外接口只返回 `has_api_key` 与掩码 `api_key_mask`（如 `sk-****39vq`）；系统日志、任务日志、模型调用日志、错误信息均经过脱敏；备份文件不包含 `api_key_enc` 字段；`.gitignore` 排除 `data/` 与 `*.key`。
- **数据隔离**：所有业务集合均带 `project_id`；项目名唯一；跨项目查询均按 `project_id` 过滤（见验收测试 `test_01`）。
- **不可变归档**：`chapter_versions` 版本不可修改，归档 Markdown 以临时文件+原子 rename 写入（半成品自动修复） `data/archives/{project_id}/chapter_%04d_v%d.md`，绝不覆盖已归档正文（Windows 下统一 LF 换行）。
- **备份/恢复**：`POST /api/system/backups` 只备份 42 个白名单业务集合生成 JSON 备份（不含密钥字段，manifest 含每集合计数与 SHA-256），定时任务按 `backup_interval_minutes` 自动执行；路径 `data/backups/novel_factory_<时间>_<随机>.json`（原子落名，BSON Extended JSON 无损）。备份/恢复期间写隔离（API 写请求 409、worker 不领取、入队拒绝）。恢复走 `POST /api/system/backups/restore`（`confirm=true`）整库替换：白名单与 manifest 完整性校验、staging 索引预检、换名后索引复核才删回滚集合，恢复保留现库同 id 模型的加密密钥；详见 `docs/05-部署运维手册.md`。
- **已有数据保护**：仅使用独立库 `novel_factory`；测试使用 `novel_factory_test`；不修改机器上其它任何数据库。
- **本地 API 防护**：CORS 仅白名单来源（本机 5173/8010，可用 `NF_CORS_ORIGINS` 扩展）；带非白名单 `Origin` 的 `/api` 请求直接 403；写请求及有写盘副作用的 GET（导出/下载）必须带自定义头 `X-NovelFactory-Client`（前端与脚本已同步），防止浏览器跨站简单请求驱动本地 API。设置 `NF_API_TOKEN` 后所有 `/api` 还须带令牌。未设置令牌时仍是本机信任模型，不要把后端端口暴露到局域网/公网。
- **出站请求防护**：市场采集只允许公网 http/https，拒绝回环/私网/链路本地/保留地址，重定向逐跳校验，响应大小设上限（页面 2MB、robots 512KB）；DNS 解析后逐个 IP 校验，仍存在 DNS rebinding 的 TOCTOU 残余风险。模型 `base_url` 允许回环（本机 Ollama/mock，意味着本机进程可被后端调用，请只配置可信本机服务），非回环私网默认拒绝，确需局域网推理机时显式设置 `NF_ALLOW_PRIVATE_MODEL_URL=1`。

---

## 7. 已知边界与未实现项（如实说明）

1. **未接入番茄小说平台自动发布**：因未获得平台正式授权，系统不实现也不提供自动发布入口；发布流程只生成发布包并停留在 `PUBLISH_PENDING`，自动发布 API 一律返回 `409`。人工在官方作者后台发布后，可在「发布管理」回填已发布/失败结果。
2. **市场采集边界**：主动研究只访问预置/用户启用的公开榜单页元数据（书名、作者、分类、排名、热度等），每次抓取及重定向逐跳校验 `robots.txt` 与公网地址，robots 禁止或不可用即跳过并记录原因；不登录、不绕过验证码、不抓取正文、不采集个人信息。番茄两个预置来源为第三方公开快照而非官方页面，已在界面标注且可信度低于起点官方榜单；页面结构变化时解析条目可能为 0，系统只记录异常不编造数据。手工 CSV 与单页采集仍可作补充。
3. **真实模型计费单价**：本机小米 MiMo 模型的 `input_cost_per_1k` / `output_cost_per_1k` 默认配置为 `0`（未在代码中硬编码官方价格），Token 会真实统计但成本金额为 0；请按官方计费标准在「模型管理」中填写后，成本统计与项目费用上限即按真实单价生效。
4. **运营数据来源**：阅读/留存/收益等指标必须由用户从作者后台导出 CSV 后导入，系统不自动抓取平台后台数据，未导入指标显示“未知”。
5. **前端构建**：`frontend/dist` 已在本地构建用于后端静态托管；源码在 `frontend/`，可按需重新 `npm run build`。
6. **真实模型端到端验证现状**：早期验证（`docs/06`）第 1 章返工阶段因 MiMo 长输出空内容截断未到归档；此后正文/返工改纯文本+截断续写，本机真实模型后续已完成第 1 章审查通过（90.5 分）、归档 v12、记忆 v2 并进入 `PUBLISH_PENDING`（见 `docs/07` 本机记录）。四路全面审计修复（`test_audit_fixes.py`）仅在独立测试库 + 本地 mock 上验证，**未做真实模型联调**，不得视为已在真实模型上跑通。

7. **单机部署**：当前面向 Windows 本机单实例部署，未提供 Docker/Kubernetes 编排与多机分布式 worker；MongoDB 使用本机已安装的 Windows 服务。

---

## 8. 文档索引

- `docs/01-环境检查报告.md`
- `docs/02-架构与数据库设计.md`
- `docs/03-API接口清单.md`
- `docs/04-八阶段交付与验收测试报告.md`
- `docs/05-部署运维手册.md`
- `docs/06-真实模型端到端验证报告.md`
- `docs/07-遗留问题与交接说明.md`
- `docs/08-番茄短故事规则与用法.md`
- `docs/09-头条创作模块.md`
- `docs/10-海外模块设计与用法.md`
- `docs/11-真实数据闭环.md`
- `docs/12-平台审核失败整改方案.md`
- `docs/evidence/real_model_e2e.json`（真实模型端到端验证原始证据，不含密钥）
