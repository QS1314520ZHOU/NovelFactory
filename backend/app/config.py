"""运行配置。密钥只从环境变量 / 加密文件读取，绝不写入代码或仓库。"""
from __future__ import annotations

import os
import socket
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

API_HOST = os.environ.get("NF_API_HOST", "0.0.0.0")
API_PORT = int(os.environ.get("NF_API_PORT", "8010"))


def _default_cors_hosts() -> list[str]:
    """本机 + 局域网 IPv4 主机名，供浏览器经 0.0.0.0 绑定后的局域网 IP 访问。"""
    hosts = {"127.0.0.1", "localhost", "0.0.0.0"}
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ip = info[4][0]
            if ip and not ip.startswith("169.254."):
                hosts.add(ip)
    except OSError:
        pass
    return sorted(hosts)


# 安全：CORS 白名单（逗号分隔可用 NF_CORS_ORIGINS 扩展/覆盖）；
# NF_API_TOKEN 设置后所有 /api 请求必须带 X-API-Token（或 Authorization: Bearer）。
_DEFAULT_CORS_ORIGINS = [
    f"http://{host}:{port}"
    for host in _default_cors_hosts() for port in (5173, 8010)
]
CORS_ORIGINS = [o.strip().rstrip("/") for o in os.environ.get(
    "NF_CORS_ORIGINS", ",".join(_DEFAULT_CORS_ORIGINS)).split(",") if o.strip() and o.strip() != "*"]


def api_token() -> str:
    """每次请求时读环境变量，便于测试与热轮换；未设置返回空串（不启用令牌）。"""
    return os.environ.get("NF_API_TOKEN", "").strip()


# 默认业务参数（可在系统配置中覆盖）
DEFAULT_SETTINGS: dict = {
    "worker_concurrency": 2,
    "project_concurrency": 1,
    # 租约 90s 与心跳 lease/3=30s 续租匹配：单次续租失败仍有 60s 余量，
    # 连续两次失败才过期回收；真实模型单次调用虽可达数分钟，心跳是独立协程不受影响。
    "task_lease_seconds": 90,
    # 真实模型单次调用 80-245s，整章（草稿+三路审查+返工+记忆）可达 10-30 分钟，
    # 默认任务超时 3600s（存量库已保存的设置不受默认值变更影响）。
    "task_timeout_seconds": 3600,
    "max_rework_rounds": 3,
    "quality_pass_score": 85,          # 长篇质量通过分（短故事不用此口径）
    "short_story_pass_score": 88,      # 短故事投稿线（Qin定版88，贴线86-88多润色一轮；与长篇85区分）
    # 单维度下限：总分达标但任一维度低于此分仍不通过，防单项极差被平均分掩盖
    "quality_dimension_floor": 50,
    # 分数趋势守卫（长篇连降自动诊断并切换策略；短故事不适用）
    "score_guard_enabled": True,
    "score_guard_decline_chapters": 3,       # 连续下降章数触发
    "score_guard_mean_window": 5,            # 近N章均分 vs 此前N章
    "score_guard_mean_drop_threshold": 3.0,  # 均分下降阈值（分）
    "score_guard_observation_chapters": 2,   # 策略应用后观察章数
    "score_guard_switch_backup_model": False,  # 换备用模型写一章（默认关）
    "word_count_min": 2000,
    "word_count_max": 6000,
    # 容忍带：超过目标上限但在 max*1.15 内只记 minor 建议、不阻断/不返工；
    # 达到 max*1.5 视为严重超量，优先在段落边界自动拆章而非强压删内容。
    "word_count_tolerance_ratio": 1.15,
    "word_count_split_ratio": 1.5,
    "rework_word_count_min": 1200,
    "originality_internal_threshold": 0.55,
    "originality_cross_threshold": 0.55,
    "global_cost_limit": 100.0,        # 默认上限100元；存量0按默认100生效（不再不限）
    "max_llm_calls_per_task": 60,
    "auto_publish_enabled": False,     # 没有平台正式授权时强制为 False
    "publish_mode": "manual_export",
    "backup_interval_minutes": 360,
    # 主动市场研究：默认开启，周期采集预置公开榜单并生成报告/选题候选（不自动采用）
    "market_auto_enabled": True,
    "market_auto_interval_hours": 24,
    "market_focus_keywords": [],
    # 自动选题并创作：默认关闭；开启后高分候选自动创建长篇/短故事并入队
    "auto_create_from_topics": False,
    "auto_create_min_score": 80,        # 候选最低分（50-100）
    "auto_create_max_per_run": 1,       # 每轮最多自动创建（1-5）
    # 头条创作：关注领域热度权重加倍；主动采集默认开启
    "toutiao_focus_domains": [],
    "toutiao_auto_enabled": True,
    "toutiao_collect_interval_hours": 6,
    # 海外模块：主动采集 KDP/Webnovel/Dreame 公开榜单（robots 合规）
    "overseas_auto_enabled": True,
    "overseas_collect_interval_hours": 24,
    # 真实数据闭环：题材真实权重（0.8-1.25，系统按真实表现重算，留痕可回滚）
    "feedback_genre_weights": {},
    "worker_enabled": True,
    "model_assignments": {},           # {"writer": model_id, ...}
    "default_model_id": "",            # 默认模型（model_configs._id）
    "initial_plan_chapters": 6,        # 自动策划默认生成的初始章节计划数
    "default_max_tokens": 4096,
    "default_temperature": 0.8,
}

# 可分配模型的任务类型键（model_assignments / model_overrides 校验用）
MODEL_TASK_TYPES = (
    "market_report", "topic_selection", "plan_novel", "world_building",
    "characters", "plot_plan", "scene_plan", "chapter_draft", "chapter_revise",
    "detemplate_polish", "quality_review", "originality_review", "compliance_review",
    "memory_extract", "publishing_meta", "ops_analysis",
)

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
