"""运行配置。密钥只从环境变量 / 加密文件读取，绝不写入代码或仓库。"""
from __future__ import annotations

import os
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parents[2]          # D:\NovelFactory
DATA_DIR = Path(os.environ.get("NF_DATA_DIR", BASE_DIR / "data"))
EXPORT_DIR = DATA_DIR / "exports"
ARCHIVE_DIR = DATA_DIR / "archives"
BACKUP_DIR = DATA_DIR / "backups"
PACKAGE_DIR = DATA_DIR / "packages"
LOG_DIR = DATA_DIR / "logs"
SECRET_KEY_FILE = DATA_DIR / ".secret.key"

for _d in (DATA_DIR, EXPORT_DIR, ARCHIVE_DIR, BACKUP_DIR, PACKAGE_DIR, LOG_DIR):
    _d.mkdir(parents=True, exist_ok=True)

MONGODB_URI = os.environ.get("NF_MONGODB_URI", "mongodb://127.0.0.1:27017")
DB_NAME = os.environ.get("NF_DB_NAME", "novel_factory")

API_HOST = os.environ.get("NF_API_HOST", "127.0.0.1")
API_PORT = int(os.environ.get("NF_API_PORT", "8010"))

# 默认业务参数（可在系统配置中覆盖）
DEFAULT_SETTINGS: dict = {
    "worker_concurrency": 2,
    "project_concurrency": 1,
    "task_lease_seconds": 90,
    "task_timeout_seconds": 600,
    "max_rework_rounds": 3,
    "quality_pass_score": 85,
    "word_count_min": 2000,
    "word_count_max": 6000,
    "rework_word_count_min": 1200,
    "originality_internal_threshold": 0.55,
    "originality_cross_threshold": 0.55,
    "global_cost_limit": 0.0,          # 0 表示不限制
    "max_llm_calls_per_task": 30,
    "auto_publish_enabled": False,     # 没有平台正式授权时强制为 False
    "publish_mode": "manual_export",
    "backup_interval_minutes": 360,
    "worker_enabled": True,
    "model_assignments": {},           # {"writer": model_id, ...}
    "default_model_id": "",            # 默认模型（model_configs._id）
    "initial_plan_chapters": 6,        # 自动策划默认生成的初始章节计划数
    "default_max_tokens": 4096,
    "default_temperature": 0.8,
}

# 每个 Agent 对应的任务类型（用于按任务分配模型）
AGENT_ROLES: dict[str, dict] = {
    "orchestrator": {"name": "项目总控", "description": "管理项目、分配任务、控制优先级、处理失败与成本统计"},
    "market_researcher": {"name": "市场研究", "description": "采集合法公开市场信息，分析题材趋势与竞争，生成市场报告"},
    "topic_selector": {"name": "选题策划", "description": "每轮提出10个原创方向，量化评分并选出3个进入策划"},
    "chief_editor": {"name": "总编", "description": "设计核心定位、核心冲突、开篇卖点与总体大纲"},
    "world_builder": {"name": "世界观设计", "description": "构建世界背景、规则体系、地点、组织、历史并检查矛盾"},
    "character_designer": {"name": "人物设计", "description": "创建人物档案、动机、关系、成长线并检查一致性"},
    "plot_planner": {"name": "剧情规划", "description": "设计主线支线、章节计划、伏笔与反转"},
    "writer": {"name": "主笔", "description": "根据故事圣经与剧情计划创作章节正文"},
    "quality_reviewer": {"name": "质量审查", "description": "多维度审稿并给出原文证据、问题类型、建议与严重程度"},
    "originality_reviewer": {"name": "原创性审查", "description": "检查章节内/章节间/跨项目相似与引用风险"},
    "compliance_reviewer": {"name": "合规审查", "description": "检查法律法规、平台要求、未成年人保护与侵权风险，一票否决"},
    "memory_manager": {"name": "记忆管理", "description": "提取章节事实并更新人物状态、时间线、伏笔与长期记忆"},
    "publishing_manager": {"name": "发布管理", "description": "生成标题简介标签、整理发布包并管理发布队列"},
    "ops_analyst": {"name": "运营分析", "description": "分析真实阅读数据、留存与成本，给出创作调整建议"},
}
