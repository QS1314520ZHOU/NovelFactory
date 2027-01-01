"""MongoDB 访问层：独立数据库 novel_factory，索引创建，日志与配置辅助。"""
from __future__ import annotations

import asyncio
import logging
import os
import time
from datetime import timedelta
from typing import Any

from pymongo import ASCENDING, DESCENDING, AsyncMongoClient, ReturnDocument
from pymongo.errors import DuplicateKeyError

from . import config
from .security import redact, redact_value
from .utils import iso, new_id, now, status_cn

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
    "short_stories", "short_story_versions", "score_guard_events",
    "toutiao_sources", "toutiao_entries", "toutiao_works",
    "overseas_sources", "overseas_entries", "overseas_works",
    "performance_snapshots", "feedback_adjustments",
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


_SETTING_RANGES = {
    "worker_concurrency": (1, 16), "project_concurrency": (1, 8),
    "task_lease_seconds": (1, 7200), "task_timeout_seconds": (1, 7200),
    "max_rework_rounds": (0, 5), "quality_pass_score": (50, 100),
    "short_story_pass_score": (50, 100),
    "quality_dimension_floor": (0, 100), "word_count_min": (100, 20000),
    "rework_word_count_min": (100, 20000), "word_count_max": (500, 30000),
    "max_llm_calls_per_task": (1, 500), "default_max_tokens": (256, 128000),
    "backup_interval_minutes": (30, 10080), "market_auto_interval_hours": (1, 720),
    "initial_plan_chapters": (0, 1000),
    "word_count_tolerance_ratio": (1.0, 1.5), "word_count_split_ratio": (1.2, 3.0),
    "originality_internal_threshold": (0.0, 1.0),
    "originality_cross_threshold": (0.0, 1.0),
    "global_cost_limit": (0.0, 1e9), "default_temperature": (0.0, 2.0),
    "score_guard_decline_chapters": (2, 10), "score_guard_mean_window": (2, 20),
    "score_guard_mean_drop_threshold": (0.5, 20.0),
    "score_guard_observation_chapters": (1, 10),
    "auto_create_min_score": (50, 100), "auto_create_max_per_run": (1, 5),
    "toutiao_collect_interval_hours": (1, 72),
    "overseas_collect_interval_hours": (1, 720),
}


def _clamp_settings(merged: dict) -> dict:
    """设置类型钳制：库中脏值（类型错/越界/NaN）回退默认或钳到范围，
    不让坏设置打崩 worker/生产链路。"""
    import math as _math
    out = dict(merged)
    for key, default in config.DEFAULT_SETTINGS.items():
        v = out.get(key, default)
        if isinstance(default, bool):
            out[key] = v if isinstance(v, bool) else default
        elif isinstance(default, int):
            if isinstance(v, bool) or not isinstance(v, (int, float)) \
                    or not _math.isfinite(float(v)):
                out[key] = default
            else:
                lo, hi = _SETTING_RANGES.get(key, (-10**9, 10**9))
                out[key] = max(lo, min(hi, int(v)))
        elif isinstance(default, float):
            if isinstance(v, bool) or not isinstance(v, (int, float)) \
                    or not _math.isfinite(float(v)):
                out[key] = default
            else:
                lo, hi = _SETTING_RANGES.get(key, (0.0, 1e9))
                out[key] = max(lo, min(hi, float(v)))
        elif isinstance(default, list):
            out[key] = [str(x)[:30] for x in v if str(x).strip()][:20] \
                if isinstance(v, list) else list(default)
        elif isinstance(default, dict):
            out[key] = v if isinstance(v, dict) else dict(default)
        elif isinstance(default, str):
            out[key] = v if isinstance(v, str) else default
    if out.get("word_count_max", 0) < out.get("word_count_min", 0):
        out["word_count_max"] = out["word_count_min"]
    return out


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

    async def recover_interrupted_restore(self) -> int:
        """启动恢复：上次恢复在换名中途崩溃时，据 journal 把缺失的正式
        集合从 __rollback_* 换回（staging 残留清理），不让正式集合消失。"""
        try:
            journal = await self.db["system_settings"].find_one(
                {"_id": "__restore_journal__"})
        except Exception:
            return 0
        if not journal:
            return 0
        recovered = 0
        names = set(await self.db.list_collection_names())
        for name in journal.get("collections") or []:
            rollback = f"__rollback_{name}"
            stage = f"__restore_{name}"
            if name not in names and rollback in names:
                try:
                    await self.db[rollback].rename(name)
                    recovered += 1
                    names.add(name)
                except Exception:
                    logger.exception("recover interrupted restore failed for %s", name)
            if stage in names:
                try:
                    await self.db.drop_collection(stage)
                except Exception:
                    pass
        names = set(await self.db.list_collection_names())
        if all(n in names for n in journal.get("collections") or []):
            if journal.get("phase") == "indexing":
                # 换名已全部完成、崩在索引/删 rollback 前：正式集合即恢复
                # 结果，清掉 rollback 残留与 journal，不回滚已完成的恢复。
                for name in journal.get("collections") or []:
                    try:
                        await self.db.drop_collection(f"__rollback_{name}")
                    except Exception:
                        pass
            await self.db["system_settings"].delete_one(
                {"_id": "__restore_journal__"})
        if recovered:
            logger.error("recovered %d collections from interrupted restore", recovered)
        return recovered

    async def init_indexes(self, _collection_map: dict | None = None,
                           _skip_recover: bool = False) -> None:
        """建全部业务索引。_collection_map 非空时为恢复 staging 预检：
        在 __restore_* 集合上按同一规格建索引（硬唯一建不出即抛错，
        恢复在换名前中止、正式集合不动），不做启动恢复/去重/建集合。
        _skip_recover 供恢复换名后复核用：此时 journal/rollback 仍在，
        不能让启动恢复提前清掉回滚保护。"""
        staging = _collection_map is not None
        if not staging and not _skip_recover:
            await self.recover_interrupted_restore()
            # 确保集合存在（不删除任何已有数据）
            existing = set(await self.db.list_collection_names())
            for name in COLLECTIONS:
                if name not in existing:
                    try:
                        await self.db.create_collection(name)
                    except Exception:
                        pass

        async def idx(col: str, keys: list[tuple[str, int]], **kw):
            soft = kw.pop("soft_unique", False)
            target = (_collection_map or {}).get(col, col)
            try:
                await self.db[target].create_index(keys, **kw)
            except Exception as e:
                if kw.get("unique") and soft:
                    # 新增活跃唯一索引：存量重复已先安全处理；仍建不出（如多个
                    # 执行中重复无法安全取消）不崩启动，留痕待人工清理，
                    # 入队层查重+冲突回查仍兜底。
                    self.index_errors.append(f"{col}.{kw.get('name')}: {e}")
                    logger.error("soft unique index %s.%s failed (startup continues): %s",
                                 col, kw.get("name"), e)
                    if not staging:  # 预检不写正式库日志，换名后 init 再留痕
                        try:
                            await self.log("index", f"活跃唯一索引创建失败（存量重复待人工清理）："
                                           f"{col}.{kw.get('name')}：{e}", level="ERROR")
                        except Exception:
                            pass
                    return
                if kw.get("unique"):
                    # 唯一约束建不出来 = 防重复不变量不成立，必须显式失败而非静默降级
                    self.index_errors.append(f"{col}.{kw.get('name')}: {e}")
                    raise RuntimeError(
                        f"唯一索引创建失败 {col}.{kw.get('name')}：{e}。"
                        "请先清理存量重复数据再启动。") from e
                logger.warning("create_index %s %s failed: %s", col, keys, e)
                self.index_errors.append(f"{col}.{kw.get('name')}: {e}")

        if not staging:
            await self._dedupe_active_records()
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
        # 活跃任务唯一（部分索引）：并发入队同章/同策划/同短故事只留一个，
        # 冲突方靠 DuplicateKeyError 回查复用（见 production.enqueue_task）。
        await idx("agent_tasks", [("project_id", ASCENDING), ("payload.chapter_number", ASCENDING)],
                  unique=True, soft_unique=True, name="uq_task_active_chapter",
                  partialFilterExpression={"task_type": "write_chapter",
                                           "status": {"$in": ["PENDING", "RUNNING", "REVIEWING",
                                                              "REVISING", "APPROVED", "ARCHIVED",
                                                              "PUBLISH_PENDING"]}})
        await idx("agent_tasks", [("project_id", ASCENDING)],
                  unique=True, soft_unique=True, name="uq_task_active_plan",
                  partialFilterExpression={"task_type": "plan_novel",
                                           "status": {"$in": ["PENDING", "RUNNING",
                                                              "REVIEWING", "REVISING"]}})
        await idx("agent_tasks", [("payload.story_id", ASCENDING)],
                  unique=True, soft_unique=True, name="uq_task_active_short_story",
                  partialFilterExpression={"task_type": "write_short_story",
                                           "status": {"$in": ["PENDING", "RUNNING",
                                                              "REVIEWING", "REVISING"]}})
        await idx("agent_tasks", [("project_id", ASCENDING)],
                  unique=True, soft_unique=True, name="uq_task_active_detemplate",
                  partialFilterExpression={"task_type": "detemplate_polish",
                                           "status": {"$in": ["PENDING", "RUNNING",
                                                              "REVIEWING", "REVISING"]}})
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
        # 番茄短故事：与长篇 projects/chapters 数据隔离，独立集合与索引
        await idx("short_stories", [("status", ASCENDING), ("updated_at", DESCENDING)],
                  name="ix_short_story_status")
        await idx("short_stories", [("genre", ASCENDING), ("updated_at", DESCENDING)],
                  name="ix_short_story_genre")
        await idx("short_stories", [("submission_status", ASCENDING), ("updated_at", DESCENDING)],
                  name="ix_short_story_submission")
        await idx("short_stories", [("shingle_hashes", ASCENDING)], name="ix_short_story_shingle")
        await idx("short_story_versions", [("story_id", ASCENDING), ("version_number", ASCENDING)],
                  unique=True, name="uq_short_version_story_number")
        await idx("short_story_versions", [("story_id", ASCENDING), ("created_at", DESCENDING)],
                  name="ix_short_version_story_time")
        # 分数趋势守卫诊断：同一触发窗口幂等（唯一键），按项目查状态
        await idx("score_guard_events", [("project_id", ASCENDING), ("trigger_key", ASCENDING)],
                  unique=True, name="uq_score_guard_trigger")
        await idx("score_guard_events", [("project_id", ASCENDING), ("status", ASCENDING),
                                         ("created_at", DESCENDING)],
                  name="ix_score_guard_project_status")
        # 同项目至多一个 observing 守卫事件（并发触发只留一个）
        await idx("score_guard_events", [("project_id", ASCENDING)],
                  unique=True, soft_unique=True, name="uq_score_guard_active",
                  partialFilterExpression={"status": "observing"})
        # 真实数据闭环：统一快照与权重/阈值调整留痕
        await idx("performance_snapshots", [("work_type", ASCENDING), ("work_id", ASCENDING),
                                            ("date", DESCENDING)], name="ix_perf_work_date")
        await idx("performance_snapshots", [("genre", ASCENDING), ("date", DESCENDING)],
                  name="ix_perf_genre_date")
        await idx("feedback_adjustments", [("kind", ASCENDING), ("created_at", DESCENDING)],
                  name="ix_feedback_adj_kind_time")
        # 海外模块：独立集合，与长篇/短故事数据隔离
        await idx("overseas_entries", [("dedupe_key", ASCENDING)],
                  unique=True, name="uq_overseas_entry_dedupe")
        await idx("overseas_entries", [("platform", ASCENDING),
                                       ("collected_at", DESCENDING)],
                  name="ix_overseas_entry_platform")
        await idx("overseas_entries", [("trope_key", ASCENDING),
                                       ("collected_at", DESCENDING)],
                  name="ix_overseas_entry_trope")
        await idx("overseas_works", [("trope_key", ASCENDING),
                                     ("updated_at", DESCENDING)],
                  name="ix_overseas_work_trope")
        await idx("overseas_works", [("platform", ASCENDING),
                                     ("status", ASCENDING)],
                  name="ix_overseas_work_platform")
        # 头条/反馈去重唯一键（模块初始化会先清存量重复；此处软失败不崩启动）
        await idx("toutiao_entries", [("dedupe_key", ASCENDING)],
                  unique=True, sparse=True, soft_unique=True, name="uq_toutiao_entry_dedupe")
        await idx("topic_candidates", [("toutiao_dedupe_key", ASCENDING)],
                  unique=True, sparse=True, soft_unique=True, name="uq_topic_toutiao_dedupe")
        await idx("performance_snapshots", [("snapshot_key", ASCENDING)],
                  unique=True, sparse=True, soft_unique=True, name="uq_perf_snapshot_key")

    async def _dedupe_active_records(self) -> None:
        """建活跃唯一索引前安全处理存量重复：保留最早/执行中者，
        其余 PENDING 重复任务取消留痕、重复 observing 守卫事件关闭留痕。
        多个执行中重复不强杀（索引软失败留痕，待其自然结束后再建）。"""
        try:
            groups: dict[tuple, list[dict]] = {}
            async for t in self.db["agent_tasks"].find(
                    {"status": {"$in": ["PENDING", "RUNNING", "REVIEWING", "REVISING",
                                        "APPROVED", "ARCHIVED", "PUBLISH_PENDING"]}},
                    {"project_id": 1, "task_type": 1, "payload": 1, "status": 1,
                     "locked_by": 1, "created_at": 1}):
                tt = t.get("task_type")
                if tt == "write_chapter":
                    key = (tt, t.get("project_id"),
                           (t.get("payload") or {}).get("chapter_number"))
                    if t.get("status") not in ("PENDING", "RUNNING", "REVIEWING",
                                               "REVISING", "APPROVED", "ARCHIVED",
                                               "PUBLISH_PENDING"):
                        continue
                elif tt == "plan_novel":
                    if t.get("status") not in ("PENDING", "RUNNING", "REVIEWING", "REVISING"):
                        continue
                    key = (tt, t.get("project_id"), None)
                elif tt == "detemplate_polish":
                    if t.get("status") not in ("PENDING", "RUNNING",
                                               "REVIEWING", "REVISING"):
                        continue
                    key = (tt, t.get("project_id"), None)
                elif tt == "write_short_story":
                    if t.get("status") not in ("PENDING", "RUNNING", "REVIEWING", "REVISING"):
                        continue
                    key = (tt, (t.get("payload") or {}).get("story_id"), None)
                else:
                    continue
                if key[1] is None:
                    continue
                groups.setdefault(key, []).append(t)
            for key, tasks in groups.items():
                if len(tasks) < 2:
                    continue
                # 执行中优先保留，其次最早创建
                tasks.sort(key=lambda x: (0 if x.get("locked_by") else 1,
                                          str(x.get("created_at") or "")))
                for dup in tasks[1:]:
                    if dup.get("status") != "PENDING":
                        continue  # 执行中重复不强杀
                    res = await self.db["agent_tasks"].update_one(
                        {"_id": dup["_id"], "status": "PENDING"},
                        {"$set": {"status": "FAILED", "cancel_requested": True,
                                  "error": "存量活跃重复任务，建唯一索引前自动取消（保留最早任务）",
                                  "finished_at": now(), "updated_at": now()}})
                    if res.matched_count:
                        await self.db["task_logs"].insert_one({
                            "_id": new_id("tlog_"), "task_id": dup["_id"],
                            "project_id": dup.get("project_id"),
                            "from_status": "PENDING", "to_status": "FAILED",
                            "reason": "存量活跃重复任务自动取消（保留最早任务）",
                            "created_at": now()})
            seen: set = set()
            async for ev in self.db["score_guard_events"].find(
                    {"status": "observing"}).sort("created_at", 1):
                pid = ev.get("project_id")
                if pid in seen:
                    await self.db["score_guard_events"].update_one(
                        {"_id": ev["_id"], "status": "observing"},
                        {"$set": {"status": "resolved", "resolved_at": now(),
                                  "observation.result": "superseded_duplicate",
                                  "updated_at": now()},
                         "$push": {"history": {"at": now(), "action": "superseded",
                                               "detail": "存量重复活跃守卫事件，建唯一索引前自动关闭"}}})
                else:
                    seen.add(pid)
        except Exception:
            logger.exception("dedupe active records failed; indexes will soft-fail if needed")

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
        _pass88_migrated = False
        try:
            async for doc in self.db["system_settings"].find({}):
                if doc["_id"] == "__settings_version__":
                    version = int(doc.get("value") or 0)
                elif doc["_id"] == "__short_story_pass_88_migrated__":
                    _pass88_migrated = True
                elif doc["_id"] in merged:
                    merged[doc["_id"]] = doc.get("value")
            if not _pass88_migrated:
                # 一次性迁移：存量库保存的旧默认投稿线90降为88（Qin定版）；
                # 迁移后用户再手动改回90不受影响。
                if merged.get("short_story_pass_score") == 90:
                    merged["short_story_pass_score"] = 88
                    await self.db["system_settings"].update_one(
                        {"_id": "short_story_pass_score"},
                        {"$set": {"value": 88, "updated_at": now()}},
                        upsert=True)
                await self.db["system_settings"].update_one(
                    {"_id": "__short_story_pass_88_migrated__"},
                    {"$set": {"value": True, "updated_at": now()}},
                    upsert=True)
        except Exception:
            # 读取失败不写缓存，避免启动时 DB 抖动把默认值钉死
            logger.exception("read system_settings failed, using defaults without caching")
            merged["auto_publish_enabled"] = False
            return merged
        merged = _clamp_settings(merged)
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
        if tid:
            fresh = await self.db["agent_tasks"].find_one({"_id": tid}, {"status": 1, "project_id": 1})
            if fresh:
                from_status = fresh.get("status")  # 日志以库中真实状态为准
                pid = pid or fresh.get("project_id")
                # PUBLISHED 为终态：不得流转到其他状态（防已发布被降级）
                if from_status == "PUBLISHED" and to_status != "PUBLISHED":
                    return False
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
            if res.matched_count == 0:
                return False  # 未真正流转不写日志（expect 不符/任务不存在）
        try:
            await self.db["task_logs"].insert_one({
                "_id": new_id("tlog_"), "task_id": tid, "project_id": pid, "from_status": from_status,
                "to_status": to_status, "reason": reason, "created_at": timestamp,
            })
        except Exception:
            # 状态已落库：日志失败只告警，绝不误报流转失败（否则调用方
            # 会重复执行副作用/把成功当失败重试）
            logger.exception("write task_log failed after transition %s -> %s",
                             from_status, to_status)
        await self.log("task_state", f"任务状态 {status_cn(from_status)} → {status_cn(to_status)}：{reason or '-'}",
                       project_id=pid, task_id=tid, from_status=from_status, to_status=to_status)
        return True

    async def close(self) -> None:
        await self.client.close()


_backup_lock = asyncio.Lock()

# 跨进程维护锁（备份/恢复互斥）+ 恢复期写隔离标记，存 system_settings。
# 锁带 owner 与过期时间并由心跳续期；进程崩溃后过期自动可抢。
_MAINT_ID = "__maintenance_lock__"
_MAINT_TTL_SECONDS = 120


async def acquire_maintenance(db: Database, kind: str, *,
                              block_writes: bool = False) -> str:
    """跨进程维护锁：已被占用（未过期）抛 RuntimeError，不排队死等。"""
    owner = new_id("maint_")
    deadline = now() + timedelta(seconds=_MAINT_TTL_SECONDS)
    doc = {"_id": _MAINT_ID, "owner": owner, "kind": kind,
           "block_writes": bool(block_writes), "expires_at": deadline,
           "started_at": now(), "updated_at": now()}
    try:
        await db.db["system_settings"].insert_one(doc)
        return owner
    except DuplicateKeyError:
        pass
    # 已存在：仅当过期才 CAS 抢占
    res = await db.db["system_settings"].find_one_and_update(
        {"_id": _MAINT_ID, "expires_at": {"$lt": now()}},
        {"$set": {k: v for k, v in doc.items() if k != "_id"}},
        return_document=ReturnDocument.AFTER)
    if res and res.get("owner") == owner:
        return owner
    cur = await db.db["system_settings"].find_one({"_id": _MAINT_ID})
    raise RuntimeError(
        f"维护操作进行中（{(cur or {}).get('kind') or 'unknown'}），请稍后再试")


async def _maintenance_heartbeat(db: Database, owner: str) -> None:
    while True:
        await asyncio.sleep(_MAINT_TTL_SECONDS / 3)
        try:
            await db.db["system_settings"].update_one(
                {"_id": _MAINT_ID, "owner": owner},
                {"$set": {"expires_at": now() + timedelta(seconds=_MAINT_TTL_SECONDS),
                          "updated_at": now()}})
        except Exception:
            logger.exception("maintenance heartbeat failed")


async def release_maintenance(db: Database, owner: str) -> None:
    try:
        await db.db["system_settings"].delete_one({"_id": _MAINT_ID, "owner": owner})
    except Exception:
        logger.exception("release maintenance lock failed")


async def maintenance_write_blocked(db: Database) -> bool:
    """恢复期间写隔离：worker 不领取、入队拒绝（见 worker/production）。"""
    try:
        doc = await db.db["system_settings"].find_one(
            {"_id": _MAINT_ID, "block_writes": True,
             "expires_at": {"$gt": now()}}, {"_id": 1})
        return doc is not None
    except Exception:
        return False


class _Maintenance:
    """async with 上下文：进程内锁 + 跨进程锁 + 心跳续期。"""

    def __init__(self, db: Database, kind: str, block_writes: bool = False):
        self.db, self.kind, self.block_writes = db, kind, block_writes
        self.owner: str | None = None
        self._hb: asyncio.Task | None = None

    async def __aenter__(self):
        await _backup_lock.acquire()
        try:
            self.owner = await acquire_maintenance(
                self.db, self.kind, block_writes=self.block_writes)
        except BaseException:
            _backup_lock.release()
            raise
        self._hb = asyncio.create_task(_maintenance_heartbeat(self.db, self.owner))
        return self

    async def __aexit__(self, *exc):
        if self._hb:
            self._hb.cancel()
            try:
                await self._hb
            except (asyncio.CancelledError, Exception):
                pass
        if self.owner:
            await release_maintenance(self.db, self.owner)
        _backup_lock.release()
        return False
BACKUP_FORMAT = "novel_factory_backup_v2"
BACKUP_KEEP_DEFAULT = 10
# 备份/恢复集合白名单：只备份、只恢复业务集合。未知集合（system.*、
# __restore_*/__rollback_* 残留、外部塞入的集合）一律不进备份、恢复时
# 出现即拒绝，防借备份覆盖系统集合或把残留集合换成正式集合。
BACKUP_COLLECTIONS = tuple(COLLECTIONS)
# system_settings 内的瞬态内部文档不进备份、恢复时剔除：维护锁与恢复
# journal 若随备份复活，会误锁写隔离或误触发启动恢复。
_BACKUP_EXCLUDED_SETTING_IDS = frozenset({_MAINT_ID, "__restore_journal__"})


def _fsync_dir(path) -> None:
    try:
        fd = os.open(path, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    except OSError:
        pass


async def backup_database(db: Database, keep: int | None = None) -> dict:
    """流式备份白名单业务集合为 BSON Extended JSON（无损）。

    - 只备份 BACKUP_COLLECTIONS，未知集合仅在 manifest 中列名留痕；
    - 备份期间 block_writes 写隔离（API 写 409、worker 不领取、入队
      拒绝），保证跨集合快照一致，不备份到写一半的状态；
    - manifest 记录每集合文档数与 SHA-256，恢复时逐集合校验；
    - model_configs 不含 api_key_enc（密钥不进备份文件，恢复时保留
      现库同 id 模型的加密密钥）；维护锁/journal 等瞬态文档不进备份；
    - 临时文件写入后 fsync + 原子 rename，文件权限 0600；
    - 只保留最近 keep 份（默认 NF_BACKUP_KEEP 或 10），旧备份自动清理。
    """
    import hashlib
    import json
    from bson import json_util

    if keep is None:
        try:
            keep = int(os.environ.get("NF_BACKUP_KEEP", BACKUP_KEEP_DEFAULT))
        except ValueError:
            keep = BACKUP_KEEP_DEFAULT
    keep = max(1, keep)
    async with _Maintenance(db, "backup", block_writes=True):
        existing = await db.db.list_collection_names()
        unknown = sorted(n for n in existing
                         if n not in BACKUP_COLLECTIONS
                         and not n.startswith("system."))
        names = list(BACKUP_COLLECTIONS)
        stamp = now().strftime("%Y%m%d_%H%M%S")
        path = config.BACKUP_DIR / f"novel_factory_{stamp}_{new_id()[:8]}.json"
        tmp = path.with_suffix(f".json.tmp{new_id()[:6]}")
        manifest: dict[str, dict] = {}
        total = 0
        try:
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
                def write(chunk: str):
                    fh.write(chunk)
                write('{"format": ' + json.dumps(BACKUP_FORMAT)
                      + ', "db": ' + json.dumps(db.db_name)
                      + ', "created_at": ' + json.dumps(iso(now()))
                      + ', "excluded_fields": {"model_configs": ["api_key_enc"]}'
                      + ', "collections": {')
                for ci, name in enumerate(names):
                    if ci:
                        write(", ")
                    write(json.dumps(name) + ": [")
                    h = hashlib.sha256()
                    count = 0
                    first = True
                    async for doc in db.db[name].find({}):
                        if name == "system_settings" \
                                and doc.get("_id") in _BACKUP_EXCLUDED_SETTING_IDS:
                            continue
                        if name == "model_configs":
                            doc.pop("api_key_enc", None)
                        line = json_util.dumps(doc, ensure_ascii=False)
                        h.update(line.encode("utf-8"))
                        h.update(b"\n")
                        if not first:
                            write(", ")
                        first = False
                        write(line)
                        count += 1
                        total += 1
                    write("]")
                    manifest[name] = {"count": count, "sha256": h.hexdigest()}
                write('}, "manifest": ' + json.dumps(
                    {"collections": manifest,
                     "unknown_collections": unknown,
                     "excluded_unknown_collections": unknown,
                     "documents": total}, ensure_ascii=False) + "}")
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, path)
            try:
                os.chmod(path, 0o600)
            except OSError:
                pass
            _fsync_dir(config.BACKUP_DIR)
        except BaseException:
            tmp.unlink(missing_ok=True)
            raise
        # 保留最近 keep 份
        backups = sorted(config.BACKUP_DIR.glob("novel_factory_*.json"),
                         key=lambda x: x.stat().st_mtime, reverse=True)
        removed = 0
        for old in backups[keep:]:
            if old.is_symlink():
                continue
            try:
                old.unlink()
                removed += 1
            except OSError:
                pass
        return {"file": str(path), "collections": len(names), "documents": total,
                "size_bytes": path.stat().st_size, "created_at": iso(now()),
                "manifest": manifest, "unknown_collections": unknown,
                "excluded_unknown_collections": unknown,
                "pruned": removed, "keep": keep}


async def restore_database(db: Database, backup_path) -> dict:
    """正式恢复：整库替换（完整性校验 -> staging+索引预检 -> 原子换名
    -> 索引复核 -> 删 rollback，回滚保护贯穿换名与索引阶段）。

    完整性校验（任一不过即拒绝、不触碰现库）：format 为 v2；集合集合
    与白名单 BACKUP_COLLECTIONS 精确相等（多未知集合、少业务集合都
    拒绝，防残留旧数据冒充整库替换）；manifest 集合与 collections
    精确对齐、总文档数一致；每集合 count/sha256 与内容一致；文档为
    对象、带 _id 且集合内 _id 不重复。备份内若混入 api_key_enc 或
    维护锁/journal 文档一律剔除；恢复保留现库同 id 模型的
    api_key_enc（备份不含密钥，恢复不应把已配密钥清掉）。
    仅允许恢复 BACKUP_DIR 内的非符号链接备份文件。
    """
    import hashlib
    import json
    from pathlib import Path as _Path
    from bson import json_util

    path = _Path(backup_path)
    if path.is_symlink() or not path.is_file():
        raise ValueError("备份文件不存在或为符号链接，拒绝恢复")
    if config.BACKUP_DIR.resolve() not in path.resolve().parents:
        raise ValueError("只能恢复备份目录内的备份文件")
    raw = await asyncio.to_thread(path.read_text, encoding="utf-8")
    try:
        data = json.loads(raw)
    except Exception as e:
        raise ValueError(f"备份文件不是合法 JSON：{e}") from e
    if not isinstance(data, dict) or not isinstance(data.get("collections"), dict):
        raise ValueError("备份文件结构无效")
    collections = data["collections"]
    manifest_root = data.get("manifest")
    manifest = (manifest_root or {}).get("collections") \
        if isinstance(manifest_root, dict) else None
    # 校验 manifest（v2 必查；旧格式无 manifest 拒绝整库替换，防无校验恢复）
    if data.get("format") != BACKUP_FORMAT or not isinstance(manifest, dict) \
            or not manifest:
        raise ValueError("备份文件缺少 manifest 校验信息（旧格式），拒绝整库恢复")
    # 集合白名单 + 完整性：与白名单精确相等，多/少都拒绝
    whitelist = set(BACKUP_COLLECTIONS)
    extra = sorted(set(collections) - whitelist)
    if extra:
        raise ValueError(
            f"备份含白名单外集合 {extra}，拒绝恢复（只恢复业务集合）")
    missing = sorted(whitelist - set(collections))
    if missing:
        raise ValueError(
            f"备份缺少业务集合 {missing}，不完整，拒绝整库恢复")
    if set(manifest) != set(collections):
        raise ValueError("备份 manifest 集合与 collections 不一致，拒绝恢复")
    parsed: dict[str, list] = {}
    total_docs = 0
    for name in BACKUP_COLLECTIONS:
        docs = collections[name]
        if not isinstance(docs, list):
            raise ValueError(f"备份集合 {name} 不是列表")
        info = manifest.get(name)
        if not isinstance(info, dict) \
                or isinstance(info.get("count"), bool) \
                or not isinstance(info.get("count"), int) \
                or info.get("count") != len(docs):
            raise ValueError(f"备份集合 {name} 文档数与 manifest 不一致，拒绝恢复")
        sha = info.get("sha256")
        if not isinstance(sha, str) or len(sha) != 64 \
                or any(c not in "0123456789abcdef" for c in sha):
            raise ValueError(f"备份集合 {name} manifest 哈希格式无效，拒绝恢复")
        h = hashlib.sha256()
        restored_docs = []
        seen_ids: set[str] = set()
        for doc in docs:
            if not isinstance(doc, dict) or "_id" not in doc:
                raise ValueError(f"备份集合 {name} 含无 _id 的文档，拒绝恢复")
            line = json_util.dumps(doc, ensure_ascii=False)
            # manifest 哈希按备份写入时的 BSON Extended JSON 行计算；
            # 这里用解析后重序列化比对（键序由 json.loads 保持）
            h.update(line.encode("utf-8"))
            h.update(b"\n")
            restored = json_util.loads(line)
            id_key = json_util.dumps(restored.get("_id"), ensure_ascii=False)
            if id_key in seen_ids:
                raise ValueError(f"备份集合 {name} 含重复 _id，拒绝恢复")
            seen_ids.add(id_key)
            if name == "model_configs":
                restored.pop("api_key_enc", None)  # 备份不带密钥，混入也剔除
            if name == "system_settings" \
                    and restored.get("_id") in _BACKUP_EXCLUDED_SETTING_IDS:
                continue  # 瞬态锁/journal 不复活（计数/哈希已按文件校验）
            restored_docs.append(restored)
        if h.hexdigest() != sha:
            raise ValueError(f"备份集合 {name} 哈希校验失败，拒绝恢复")
        parsed[name] = restored_docs
        total_docs += len(docs)
    manifest_total = manifest_root.get("documents")
    if isinstance(manifest_total, bool) \
            or not isinstance(manifest_total, int) \
            or manifest_total != total_docs:
        raise ValueError("备份 manifest 总文档数与内容不一致，拒绝恢复")
    async with _Maintenance(db, "restore", block_writes=True):
        # 保留现库模型加密密钥：备份不含 api_key_enc，按同 _id 回填，
        # 恢复后已配模型不丢密钥（备份里没有的模型随整库替换消失）。
        preserved_keys = 0
        current_keys = {}
        async for m in db.db["model_configs"].find(
                {"api_key_enc": {"$nin": [None, ""]}},
                {"_id": 1, "api_key_enc": 1}):
            current_keys[m["_id"]] = m["api_key_enc"]
        for doc in parsed.get("model_configs") or []:
            enc = current_keys.get(doc.get("_id"))
            if enc:
                doc["api_key_enc"] = enc
                preserved_keys += 1
        # staging 写入 + 计数校验 + 索引预检（硬唯一建不出在换名前
        # 中止，正式集合不动；预检建好的索引随 rename 进入正式集合）
        staging: dict[str, str] = {}
        try:
            for name, docs in parsed.items():
                stage = f"__restore_{name}"
                await db.db.drop_collection(stage)
                # 空集合也要建 staging，否则换名时源集合不存在
                await db.db.create_collection(stage)
                staging[name] = stage
                if docs:
                    await db.db[stage].insert_many(docs)
                count = await db.db[stage].count_documents({})
                if count != len(docs):
                    raise ValueError(f"恢复 staging 集合 {name} 计数不一致")
            try:
                await db.init_indexes(_collection_map=staging)
            except Exception as e:
                raise ValueError(
                    f"恢复索引预检失败（备份数据违反唯一约束），"
                    f"已中止且未触碰现库：{e}") from e
        except BaseException:
            for stage in staging.values():
                try:
                    await db.db.drop_collection(stage)
                except Exception:
                    pass
            raise
        # 回滚记录先行：换名前先落维护记录（集合清单+阶段），进程崩溃后
        # init_indexes 可据此把缺失的正式集合从 rollback 换回（见
        # recover_interrupted_restore），正式集合绝不凭空消失。
        await db.db["system_settings"].update_one(
            {"_id": "__restore_journal__"},
            {"$set": {"collections": sorted(staging), "phase": "swapping",
                      "backup_file": str(path), "updated_at": now()}},
            upsert=True)
        # 换名替换：旧集合先改名 rollback，staging 改名正式，全部成功后删 rollback
        _maint_doc = await db.db["system_settings"].find_one({"_id": _MAINT_ID})
        swapped: list[str] = []
        current: str | None = None
        try:
            for name, stage in staging.items():
                current = name
                rollback = f"__rollback_{name}"
                await db.db.drop_collection(rollback)
                existing = await db.db.list_collection_names()
                if name in existing:
                    await db.db[name].rename(rollback)
                await db.db[stage].rename(name)
                swapped.append(name)
                current = None
                if name == "system_settings":
                    # system_settings 本身被换：维护锁与回滚记录随旧集合
                    # 一起被换走，必须立即在新集合重写，否则写隔离失效、
                    # 崩溃恢复无据。
                    if _maint_doc:
                        await db.db["system_settings"].replace_one(
                            {"_id": _MAINT_ID}, _maint_doc, upsert=True)
                    await db.db["system_settings"].update_one(
                        {"_id": "__restore_journal__"},
                        {"$set": {"collections": sorted(staging),
                                  "phase": "swapping",
                                  "backup_file": str(path), "updated_at": now()}},
                        upsert=True)
            # 换名完成先标 indexing 并复核索引（去重活跃记录/补软索引），
            # 成功后才删 rollback；索引阶段失败仍可整库回滚，不留半成品。
            await db.db["system_settings"].update_one(
                {"_id": "__restore_journal__"},
                {"$set": {"phase": "indexing", "updated_at": now()}},
                upsert=True)
            await db.init_indexes(_skip_recover=True)
        except BaseException:
            # 回滚：含「正在换的集合」——其正式名可能已改走、staging 未改入，
            # 必须把 rollback 换回正式名，不能只回滚已完成者。
            todo = list(swapped)
            if current and current not in todo:
                todo.append(current)
            for name in todo:
                rollback = f"__rollback_{name}"
                try:
                    names_now = await db.db.list_collection_names()
                    if rollback in names_now:
                        if name in names_now:
                            await db.db.drop_collection(name)
                        await db.db[rollback].rename(name)
                except Exception:
                    logger.exception("restore rollback failed for %s", name)
            for stage in staging.values():
                try:
                    await db.db.drop_collection(stage)
                except Exception:
                    pass
            # 回滚成功（正式集合齐全）才清 journal；仍有缺失保留供启动恢复。
            # system_settings 已回滚时 journal 在旧集合里，同样清掉。
            names_now = await db.db.list_collection_names()
            if all(n in names_now for n in staging):
                try:
                    await db.db["system_settings"].delete_one(
                        {"_id": "__restore_journal__"})
                except Exception:
                    pass
            raise
        for name in swapped:
            await db.db.drop_collection(f"__rollback_{name}")
        await db.db["system_settings"].delete_one({"_id": "__restore_journal__"})
        db._settings_cache = None  # 设置已整库替换，旧缓存（含版本号）作废
        db._settings_cache_at = 0.0
        db._settings_cache_version = None
        total = sum(len(v) for v in parsed.values())
        return {"file": str(path), "collections": len(parsed),
                "documents": total, "restored_at": iso(now()),
                "preserved_api_keys": preserved_keys}


__all__ = ["Database", "COLLECTIONS", "BACKUP_COLLECTIONS", "TASK_STATES",
           "backup_database", "restore_database", "DuplicateKeyError",
           "timedelta", "acquire_maintenance", "release_maintenance",
           "maintenance_write_blocked"]
