"""MongoDB 访问层：独立数据库 novel_factory，索引创建，日志与配置辅助。"""
from __future__ import annotations

import logging
from datetime import timedelta
from typing import Any

from pymongo import ASCENDING, DESCENDING, AsyncMongoClient
from pymongo.errors import DuplicateKeyError

from . import config
from .utils import new_id, now

logger = logging.getLogger("novelfactory.db")

# 业务集合清单（验收要求至少 25 个，另加市场条目、日志等支撑集合）
COLLECTIONS = [
    "projects", "market_reports", "market_sources", "market_entries", "topic_candidates",
    "story_bibles", "characters", "character_relations", "plot_arcs", "chapter_plans",
    "chapters", "chapter_versions", "story_memories", "foreshadows", "story_events",
    "agent_tasks", "agent_runs", "reviews", "originality_checks", "compliance_checks",
    "publishing_jobs", "publishing_records", "performance_metrics", "model_configs",
    "model_usage", "system_settings", "system_logs", "task_logs", "ops_reports",
]

TASK_STATES = ["PENDING", "RUNNING", "REVIEWING", "REVISING", "APPROVED", "ARCHIVED",
               "PUBLISH_PENDING", "PUBLISHED", "FAILED", "QUARANTINED"]


class _AggResult:
    """让 `await col.aggregate(pipeline).to_list(n)` 写法可用（PyMongo 异步 aggregate 本身是协程）。"""

    def __init__(self, col, pipeline):
        self._col = col
        self._pipeline = pipeline

    async def to_list(self, length: int | None = None):
        cursor = await self._col.aggregate(self._pipeline)
        return await cursor.to_list(length)

    async def _aiter(self):
        cursor = await self._col.aggregate(self._pipeline)
        async for doc in cursor:
            yield doc

    def __aiter__(self):
        return self._aiter()


class _CollectionProxy:
    def __init__(self, col):
        self._col = col

    def aggregate(self, pipeline, *args, **kwargs):
        return _AggResult(self._col, pipeline)

    def __getattr__(self, name):
        return getattr(self._col, name)


class Database:
    def __init__(self, uri: str, db_name: str):
        self.client = AsyncMongoClient(uri, tz_aware=True, serverSelectionTimeoutMS=5000)
        self.db_name = db_name
        self.db = self.client[db_name]
        self._settings_cache: dict | None = None

    def col(self, name: str):
        return _CollectionProxy(self.db[name])

    async def ping(self) -> bool:
        try:
            await self.client.admin.command("ping")
            return True
        except Exception:
            return False

    async def init_indexes(self) -> None:
        # 确保集合存在（不删除任何已有数据）
        existing = set(await self.db.list_collection_names())
        for name in COLLECTIONS:
            if name not in existing:
                try:
                    await self.db.create_collection(name)
                except Exception:
                    pass

        async def idx(col: str, keys: list[tuple[str, int]], **kw):
            try:
                await self.db[col].create_index(keys, **kw)
            except Exception as e:  # 已存在同名不同参数索引时忽略
                logger.warning("create_index %s %s failed: %s", col, keys, e)

        await idx("projects", [("name", ASCENDING)], unique=True, name="uq_project_name")
        await idx("projects", [("status", ASCENDING), ("updated_at", DESCENDING)], name="ix_project_status")
        await idx("market_sources", [("name", ASCENDING)], unique=True, name="uq_market_source_name")
        await idx("market_entries", [("dedupe_key", ASCENDING)], unique=True, sparse=True, name="uq_market_entry_dedupe")
        await idx("market_entries", [("genre", ASCENDING), ("collected_at", DESCENDING)], name="ix_market_genre_time")
        await idx("market_reports", [("created_at", DESCENDING)], name="ix_market_report_time")
        await idx("topic_candidates", [("batch_id", ASCENDING), ("ranking", ASCENDING)], name="ix_topic_batch")
        await idx("topic_candidates", [("project_id", ASCENDING), ("status", ASCENDING)], name="ix_topic_project")
        await idx("story_bibles", [("project_id", ASCENDING)], unique=True, name="uq_bible_project")
        await idx("characters", [("project_id", ASCENDING), ("name", ASCENDING)], unique=True, name="uq_character_project_name")
        await idx("characters", [("project_id", ASCENDING), ("role", ASCENDING)], name="ix_character_role")
        await idx("character_relations", [("project_id", ASCENDING), ("from_name", ASCENDING), ("to_name", ASCENDING)],
                  unique=True, name="uq_relation")
        await idx("plot_arcs", [("project_id", ASCENDING), ("arc_type", ASCENDING)], name="ix_arc_project")
        await idx("chapter_plans", [("project_id", ASCENDING), ("chapter_number", ASCENDING)], unique=True,
                  name="uq_plan_project_chapter")
        await idx("chapters", [("project_id", ASCENDING), ("chapter_number", ASCENDING)], unique=True,
                  name="uq_chapter_project_number")
        await idx("chapters", [("project_id", ASCENDING), ("status", ASCENDING)], name="ix_chapter_status")
        await idx("chapter_versions", [("chapter_id", ASCENDING), ("version_number", ASCENDING)], unique=True,
                  name="uq_version_chapter_number")
        await idx("chapter_versions", [("project_id", ASCENDING), ("chapter_number", ASCENDING)], name="ix_version_project_chapter")
        await idx("story_memories", [("project_id", ASCENDING), ("chapter_number", ASCENDING), ("version", ASCENDING)],
                  unique=True, name="uq_memory_project_chapter_version")
        await idx("foreshadows", [("project_id", ASCENDING), ("status", ASCENDING)], name="ix_foreshadow_status")
        await idx("story_events", [("project_id", ASCENDING), ("chapter_number", ASCENDING)], name="ix_event_project_chapter")
        # 任务领取索引
        await idx("agent_tasks", [("status", ASCENDING), ("paused", ASCENDING), ("priority", DESCENDING),
                                  ("created_at", ASCENDING)], name="ix_task_claim")
        await idx("agent_tasks", [("project_id", ASCENDING), ("status", ASCENDING)], name="ix_task_project_status")
        await idx("agent_tasks", [("project_id", ASCENDING), ("idempotency_key", ASCENDING)], unique=True,
                  partialFilterExpression={"idempotency_key": {"$type": "string"}}, name="uq_task_idempotency")
        await idx("agent_runs", [("task_id", ASCENDING), ("created_at", ASCENDING)], name="ix_run_task")
        await idx("agent_runs", [("project_id", ASCENDING), ("agent", ASCENDING), ("created_at", DESCENDING)], name="ix_run_project_agent")
        await idx("reviews", [("chapter_id", ASCENDING), ("created_at", DESCENDING)], name="ix_review_chapter")
        await idx("reviews", [("project_id", ASCENDING), ("passed", ASCENDING)], name="ix_review_project")
        await idx("originality_checks", [("chapter_id", ASCENDING), ("created_at", DESCENDING)], name="ix_orig_chapter")
        await idx("originality_checks", [("project_id", ASCENDING), ("created_at", DESCENDING)], name="ix_orig_project")
        await idx("compliance_checks", [("chapter_id", ASCENDING), ("created_at", DESCENDING)], name="ix_comp_chapter")
        await idx("compliance_checks", [("project_id", ASCENDING), ("passed", ASCENDING)], name="ix_comp_project")
        await idx("publishing_jobs", [("project_id", ASCENDING), ("idempotency_key", ASCENDING)], unique=True,
                  partialFilterExpression={"idempotency_key": {"$type": "string"}}, name="uq_pub_job_idem")
        await idx("publishing_jobs", [("status", ASCENDING), ("created_at", DESCENDING)], name="ix_pub_job_status")
        await idx("publishing_records", [("job_id", ASCENDING), ("chapter_id", ASCENDING)], unique=True,
                  name="uq_pub_record_job_chapter")
        await idx("publishing_records", [("project_id", ASCENDING), ("status", ASCENDING)], name="ix_pub_record_project")
        await idx("performance_metrics", [("project_id", ASCENDING), ("date", ASCENDING), ("metric_type", ASCENDING)], name="ix_metric_project_date")
        await idx("model_configs", [("name", ASCENDING)], unique=True, name="uq_model_name")
        await idx("model_usage", [("call_id", ASCENDING)], unique=True, name="uq_usage_call")
        await idx("model_usage", [("project_id", ASCENDING), ("created_at", DESCENDING)], name="ix_usage_project_time")
        await idx("model_usage", [("model_config_id", ASCENDING), ("created_at", DESCENDING)], name="ix_usage_model_time")
        await idx("system_logs", [("created_at", DESCENDING)], name="ix_log_time")
        await idx("system_logs", [("category", ASCENDING), ("created_at", DESCENDING)], name="ix_log_category")
        await idx("task_logs", [("task_id", ASCENDING), ("created_at", ASCENDING)], name="ix_task_log_task")

    async def get_settings(self, refresh: bool = False) -> dict:
        if self._settings_cache is not None and not refresh:
            return dict(self._settings_cache)
        merged = dict(config.DEFAULT_SETTINGS)
        merged["model_assignments"] = {}
        try:
            async for doc in self.db["system_settings"].find({}):
                if doc["_id"] in merged:
                    merged[doc["_id"]] = doc.get("value")
        except Exception:
            pass
        # 未获平台正式授权时强制关闭自动发布
        merged["auto_publish_enabled"] = False
        self._settings_cache = merged
        return dict(merged)

    async def set_setting(self, key: str, value: Any) -> None:
        await self.db["system_settings"].update_one(
            {"_id": key}, {"$set": {"value": value, "updated_at": now()}}, upsert=True)
        self._settings_cache = None

    async def log(self, category: str, message: str, level: str = "INFO",
                  project_id: str | None = None, **meta) -> None:
        try:
            await self.db["system_logs"].insert_one({
                "_id": new_id("log_"), "category": category, "level": level, "message": message,
                "project_id": project_id, "meta": meta or {}, "created_at": now(),
            })
        except Exception:
            logger.exception("write system log failed")

    async def transition_task(self, task: dict | None, to_status: str, reason: str = "",
                              task_id: str | None = None, project_id: str | None = None,
                              extra_set: dict | None = None) -> None:
        """记录任务状态机变更：更新 agent_tasks 并写入 task_logs / system_logs。"""
        tid = task_id or (task or {}).get("_id")
        pid = project_id or (task or {}).get("project_id")
        from_status = (task or {}).get("status")
        timestamp = now()
        update = {"status": to_status, "updated_at": timestamp}
        if extra_set:
            update.update(extra_set)
        if tid:
            await self.db["agent_tasks"].update_one({"_id": tid}, {"$set": update})
        await self.db["task_logs"].insert_one({
            "_id": new_id("tlog_"), "task_id": tid, "project_id": pid, "from_status": from_status,
            "to_status": to_status, "reason": reason, "created_at": timestamp,
        })
        await self.log("task_state", f"任务状态 {from_status} -> {to_status}: {reason or '-'}",
                       project_id=pid, task_id=tid, from_status=from_status, to_status=to_status)

    async def close(self) -> None:
        await self.client.close()


async def backup_database(db: Database) -> dict:
    """导出全部非系统集合为 JSON 备份文件（重要数据定期备份）。"""
    import json
    from .utils import iso
    stamp = now().strftime("%Y%m%d_%H%M%S")
    path = config.BACKUP_DIR / f"novel_factory_{stamp}.json"
    payload = {"db": db.db_name, "created_at": iso(now()), "collections": {}}
    total = 0
    for name in COLLECTIONS:
        docs = []
        async for doc in db.db[name].find({}):
            docs.append(doc)
        payload["collections"][name] = docs
        total += len(docs)
    # 不备份密钥字段的明文（密文可备份，但为降低风险剔除 api_key_enc）
    for m in payload["collections"].get("model_configs", []):
        m.pop("api_key_enc", None)
    path.write_text(json.dumps(payload, ensure_ascii=False, default=str), encoding="utf-8")
    return {"file": str(path), "collections": len(COLLECTIONS), "documents": total,
            "size_bytes": path.stat().st_size, "created_at": iso(now())}


__all__ = ["Database", "COLLECTIONS", "TASK_STATES", "backup_database", "DuplicateKeyError", "timedelta"]
