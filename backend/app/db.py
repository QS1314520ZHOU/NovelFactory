"""MongoDB 访问层：独立数据库 novel_factory，索引创建，日志与配置辅助。"""
from __future__ import annotations

import asyncio
import logging
import os
import time
from datetime import timedelta
from typing import Any

from pymongo import ASCENDING, DESCENDING, AsyncMongoClient
from pymongo.errors import DuplicateKeyError

from . import config
from .security import redact, redact_value
from .utils import new_id, now, status_cn

logger = logging.getLogger("novelfactory.db")

# 业务集合清单（验收要求至少 25 个，另加市场条目、日志等支撑集合）
COLLECTIONS = [
    "projects", "market_reports", "market_sources", "market_entries", "topic_candidates",
    "story_bibles", "characters", "character_relations", "plot_arcs", "chapter_plans",
    "chapters", "chapter_versions", "story_memories", "foreshadows", "story_events",
    "agent_tasks", "agent_runs", "reviews", "originality_checks", "compliance_checks",
    "publishing_jobs", "publishing_records", "performance_metrics", "model_configs",
    "model_usage", "system_settings", "system_logs", "task_logs", "ops_reports",
    "chapter_splits", "market_research_runs",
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
        self._settings_cache_at: float = 0.0
        self._settings_cache_version: int | None = None
        self.index_errors: list[str] = []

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
            except Exception as e:
                if kw.get("unique"):
                    # 唯一约束建不出来 = 防重复不变量不成立，必须显式失败而非静默降级
                    self.index_errors.append(f"{col}.{kw.get('name')}: {e}")
                    raise RuntimeError(
                        f"唯一索引创建失败 {col}.{kw.get('name')}：{e}。"
                        "请先清理存量重复数据再启动。") from e
                logger.warning("create_index %s %s failed: %s", col, keys, e)
                self.index_errors.append(f"{col}.{kw.get('name')}: {e}")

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
        # 原创性候选检索：归档时预计算 8-gram 哈希，多键索引按 $in 取候选
        await idx("chapters", [("shingle_hashes", ASCENDING)], name="ix_chapter_shingle")
        await idx("chapter_versions", [("chapter_id", ASCENDING), ("version_number", ASCENDING)], unique=True,
                  name="uq_version_chapter_number")
        await idx("chapter_versions", [("project_id", ASCENDING), ("chapter_number", ASCENDING)], name="ix_version_project_chapter")
        await idx("story_memories", [("project_id", ASCENDING), ("chapter_number", ASCENDING), ("version", ASCENDING)],
                  unique=True, name="uq_memory_project_chapter_version")
        await idx("foreshadows", [("project_id", ASCENDING), ("status", ASCENDING)], name="ix_foreshadow_status")
        await idx("foreshadows", [("project_id", ASCENDING), ("title", ASCENDING)],
                  unique=True, name="uq_foreshadow_project_title")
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
        await idx("performance_metrics",
                  [("project_id", ASCENDING), ("date", ASCENDING), ("metric_type", ASCENDING),
                   ("source", ASCENDING), ("extra.chapter_number", ASCENDING)],
                  unique=True, name="uq_metric_natural_key")
        await idx("model_configs", [("name", ASCENDING)], unique=True, name="uq_model_name")
        await idx("model_usage", [("call_id", ASCENDING)], unique=True, name="uq_usage_call")
        await idx("model_usage", [("project_id", ASCENDING), ("created_at", DESCENDING)], name="ix_usage_project_time")
        await idx("model_usage", [("model_config_id", ASCENDING), ("created_at", DESCENDING)], name="ix_usage_model_time")
        await idx("model_usage", [("task_id", ASCENDING)], name="ix_usage_task")
        await idx("system_logs", [("created_at", DESCENDING)], name="ix_log_time")
        await idx("system_logs", [("category", ASCENDING), ("created_at", DESCENDING)], name="ix_log_category")
        await idx("task_logs", [("task_id", ASCENDING), ("created_at", ASCENDING)], name="ix_task_log_task")
        await idx("ops_reports", [("project_id", ASCENDING), ("created_at", DESCENDING)], name="ix_ops_report_project")
        await idx("chapter_splits", [("project_id", ASCENDING), ("created_at", DESCENDING)], name="ix_split_project_time")
        await idx("market_research_runs", [("started_at", DESCENDING)], name="ix_market_run_time")
        await idx("market_research_runs", [("active_key", ASCENDING)], unique=True, sparse=True,
                  name="uq_market_run_active")

    async def _settings_version(self) -> int | None:
        """设置版本号（set_setting 原子递增）：跨进程廉价校验缓存是否过期。"""
        try:
            doc = await self.db["system_settings"].find_one(
                {"_id": "__settings_version__"}, {"value": 1})
            return int(doc.get("value") or 0) if doc else 0
        except Exception:
            return None

    async def get_settings(self, refresh: bool = False) -> dict:
        # 缓存有效条件：30 秒内且版本号未变。set_setting 会递增版本号，
        # 因此其他进程保存设置后，本进程下一次读取即失效重读（不再等 TTL）；
        # 直改库绕过 set_setting 时仍靠 30 秒 TTL 兜底。
        if self._settings_cache is not None and not refresh \
                and time.monotonic() - self._settings_cache_at < 30:
            version = await self._settings_version()
            if version is not None and version == self._settings_cache_version:
                return {**self._settings_cache,
                        "model_assignments": dict(self._settings_cache.get("model_assignments") or {}),
                        "market_focus_keywords": list(self._settings_cache.get("market_focus_keywords") or [])}
        merged = dict(config.DEFAULT_SETTINGS)
        merged["model_assignments"] = {}
        version = 0
        try:
            async for doc in self.db["system_settings"].find({}):
                if doc["_id"] == "__settings_version__":
                    version = int(doc.get("value") or 0)
                elif doc["_id"] in merged:
                    merged[doc["_id"]] = doc.get("value")
        except Exception:
            # 读取失败不写缓存，避免启动时 DB 抖动把默认值钉死
            logger.exception("read system_settings failed, using defaults without caching")
            merged["auto_publish_enabled"] = False
            return merged
        merged["auto_publish_enabled"] = False
        self._settings_cache = merged
        self._settings_cache_at = time.monotonic()
        self._settings_cache_version = version
        return {**merged, "model_assignments": dict(merged.get("model_assignments") or {}),
                "market_focus_keywords": list(merged.get("market_focus_keywords") or [])}

    async def set_setting(self, key: str, value: Any) -> None:
        await self.db["system_settings"].update_one(
            {"_id": key}, {"$set": {"value": value, "updated_at": now()}}, upsert=True)
        # 递增版本号：同进程清缓存 + 其他进程下一次 get_settings 版本校验失效
        await self.db["system_settings"].update_one(
            {"_id": "__settings_version__"},
            {"$inc": {"value": 1}, "$set": {"updated_at": now()}}, upsert=True)
        self._settings_cache = None
        self._settings_cache_at = 0.0
        self._settings_cache_version = None

    async def log(self, category: str, message: str, level: str = "INFO",
                  project_id: str | None = None, **meta) -> None:
        safe_meta = redact_value(dict(meta or {}))
        try:
            await self.db["system_logs"].insert_one({
                "_id": new_id("log_"), "category": category, "level": level,
                "message": redact(str(message)),
                "project_id": project_id, "meta": safe_meta, "created_at": now(),
            })
        except Exception:
            logger.exception("write system log failed")

    async def transition_task(self, task: dict | None, to_status: str, reason: str = "",
                              task_id: str | None = None, project_id: str | None = None,
                              extra_set: dict | None = None,
                              expect: dict | None = None,
                              inc: dict | None = None) -> bool:
        """记录任务状态机变更：更新 agent_tasks 并写入 task_logs / system_logs。

        expect 非空时做 CAS：仅当任务仍满足 expect 条件才流转（如租约回收时
        校验 status+lease_expires_at 未被其他 worker 改动），不满足返回 False
        且不写日志，防多 worker 重复回收/覆盖。
        """
        tid = task_id or (task or {}).get("_id")
        pid = project_id or (task or {}).get("project_id")
        from_status = (task or {}).get("status")
        timestamp = now()
        update = {"status": to_status, "updated_at": timestamp}
        if extra_set:
            update.update(extra_set)
        if tid:
            query = {"_id": tid, **(expect or {})}
            doc: dict = {"$set": update}
            if inc:
                doc["$inc"] = inc
            res = await self.db["agent_tasks"].update_one(query, doc)
            if expect and res.matched_count == 0:
                return False
        await self.db["task_logs"].insert_one({
            "_id": new_id("tlog_"), "task_id": tid, "project_id": pid, "from_status": from_status,
            "to_status": to_status, "reason": reason, "created_at": timestamp,
        })
        await self.log("task_state", f"任务状态 {status_cn(from_status)} → {status_cn(to_status)}：{reason or '-'}",
                       project_id=pid, task_id=tid, from_status=from_status, to_status=to_status)
        return True

    async def close(self) -> None:
        await self.client.close()


_backup_lock = asyncio.Lock()


async def backup_database(db: Database) -> dict:
    """流式导出全部集合为 JSON 备份（逐条写，不全量载入内存；不含 api_key_enc）。

    原子落名：先写临时文件再 os.replace；进程内锁防手动/定时备份互踩；
    datetime 以 {"$date": iso} 标记，恢复时可转回 datetime（见部署手册）。
    """
    import json
    from datetime import datetime as _dt
    from .utils import iso

    def _default(o):
        if isinstance(o, _dt):
            return {"$date": iso(o)}
        return str(o)

    async with _backup_lock:
        stamp = now().strftime("%Y%m%d_%H%M%S")
        path = config.BACKUP_DIR / f"novel_factory_{stamp}_{new_id()[:8]}.json"
        tmp = path.with_suffix(".json.tmp")
        total = 0
        try:
            with open(tmp, "w", encoding="utf-8", newline="\n") as fh:
                buf: list[str] = []

                async def flush():
                    if buf:
                        chunk = "".join(buf)
                        buf.clear()
                        await asyncio.to_thread(fh.write, chunk)

                buf.append('{"db": ' + json.dumps(db.db_name) + ', "created_at": '
                           + json.dumps(iso(now())) + ', "collections": {')
                for ci, name in enumerate(COLLECTIONS):
                    if ci:
                        buf.append(", ")
                    buf.append(json.dumps(name) + ": [")
                    first = True
                    async for doc in db.db[name].find({}):
                        if name == "model_configs":
                            doc.pop("api_key_enc", None)
                        if not first:
                            buf.append(", ")
                        first = False
                        buf.append(json.dumps(doc, ensure_ascii=False, default=_default))
                        total += 1
                        if len(buf) >= 200:
                            await flush()
                    buf.append("]")
                buf.append("}}")
                await flush()
            os.replace(tmp, path)
        except BaseException:
            tmp.unlink(missing_ok=True)
            raise
        return {"file": str(path), "collections": len(COLLECTIONS), "documents": total,
                "size_bytes": path.stat().st_size, "created_at": iso(now())}


__all__ = ["Database", "COLLECTIONS", "TASK_STATES", "backup_database", "DuplicateKeyError", "timedelta"]
