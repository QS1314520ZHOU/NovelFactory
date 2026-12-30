"""异步任务调度器：任务领取索引、租约与心跳、断点恢复、项目级/全局并发控制、失败隔离。"""
from __future__ import annotations

import asyncio
import logging
from collections import Counter
from datetime import timedelta

from pymongo import DESCENDING, ASCENDING, ReturnDocument

from . import agents, production
from .db import Database
from .publishing import prepare_publish_job
from .security import redact
from .utils import new_id, now

logger = logging.getLogger("novelfactory.worker")
ACTIVE_STATES = ["RUNNING", "REVIEWING", "REVISING"]


class Worker:
    def __init__(self, db: Database, worker_id: str | None = None):
        self.db = db
        self.worker_id = worker_id or new_id("worker_")
        self._loop_task: asyncio.Task | None = None
        self._stopping = False
        self.last_tick_at = None

    # ---------- 租约回收（断点恢复） ----------
    async def recover_stale(self) -> int:
        now_dt = now()
        recovered = 0
        stale = [t async for t in self.db.col("agent_tasks").find({
            "status": {"$in": ACTIVE_STATES}, "lease_expires_at": {"$lt": now_dt}})]
        for t in stale:
            if int(t.get("attempts", 0)) >= int(t.get("max_attempts", 3)):
                await self.db.transition_task(t, "FAILED", "任务租约超时且已达到最大尝试次数", extra_set={
                    "locked_by": None, "lease_expires_at": None, "error": "执行中断且超过最大尝试次数",
                    "finished_at": now()})
                if t.get("task_type") == "write_chapter":
                    await self.db.col("chapters").update_one(
                        {"project_id": t.get("project_id"), "chapter_number": (t.get("payload") or {}).get("chapter_number"),
                         "status": {"$nin": ["ARCHIVED", "PUBLISH_PENDING", "PUBLISHED", "QUARANTINED"]}},
                        {"$set": {"status": "FAILED", "publish_status": "blocked", "updated_at": now()}})
            else:
                await self.db.transition_task(t, "PENDING", "检测到执行中断（租约超时），回收任务并从断点恢复", extra_set={
                    "locked_by": None, "lease_expires_at": None,
                    "resume_count": int(t.get("resume_count", 0)) + 1})
                recovered += 1
        return recovered

    # ---------- 领取任务（带全局/项目并发控制） ----------
    async def claim_one(self) -> dict | None:
        settings = await self.db.get_settings()
        if not settings.get("worker_enabled", True):
            return None
        global_limit = max(1, int(settings.get("worker_concurrency", 2)))
        project_limit = max(1, int(settings.get("project_concurrency", 1)))
        lease = int(settings.get("task_lease_seconds", 300))
        now_dt = now()
        active = [t async for t in self.db.col("agent_tasks").find(
            {"status": {"$in": ACTIVE_STATES}, "locked_by": {"$ne": None}})]
        if len(active) >= global_limit:
            return None
        per_project = Counter(t.get("project_id") for t in active)
        cursor = self.db.col("agent_tasks").find({
            "status": "PENDING", "paused": False, "cancel_requested": False,
            "$or": [{"lease_expires_at": None}, {"lease_expires_at": {"$lt": now_dt}}],
        }).sort([("priority", DESCENDING), ("created_at", ASCENDING)]).limit(30)
        async for cand in cursor:
            pid = cand.get("project_id")
            if pid is not None and per_project.get(pid, 0) >= project_limit:
                continue
            updated = await self.db.col("agent_tasks").find_one_and_update(
                {"_id": cand["_id"], "status": "PENDING", "paused": False},
                {"$set": {"status": "RUNNING", "locked_by": self.worker_id,
                          "lease_expires_at": now() + timedelta(seconds=lease),
                          "started_at": cand.get("started_at") or now(), "updated_at": now()},
                 "$inc": {"attempts": 1}},
                return_document=ReturnDocument.AFTER)
            if updated:
                await self.db.col("task_logs").insert_one({
                    "_id": new_id("tlog_"), "task_id": updated["_id"], "project_id": pid,
                    "from_status": "PENDING", "to_status": "RUNNING",
                    "reason": f"worker {self.worker_id} 领取任务" + ("（断点恢复）" if (updated.get("checkpoint") or {}).get("stage") not in (None, "start") else ""),
                    "created_at": now()})
                per_project[pid] += 1
                return updated
        return None

    async def _heartbeat(self, task_id: str) -> None:
        while True:
            settings = await self.db.get_settings()
            lease = int(settings.get("task_lease_seconds", 300))
            await asyncio.sleep(max(1, lease / 3))
            await self.db.col("agent_tasks").update_one({"_id": task_id}, {"$set": {
                "lease_expires_at": now() + timedelta(seconds=lease), "last_heartbeat": now()}})

    async def execute(self, task: dict) -> dict:
        task_id = task["_id"]
        task_type = task["task_type"]
        project_id = task.get("project_id")
        hb = asyncio.create_task(self._heartbeat(task_id))
        try:
            if task_type == "write_chapter":
                await self.db.col("chapters").update_one(
                    {"project_id": project_id, "chapter_number": (task.get("payload") or {}).get("chapter_number"),
                     "status": {"$in": ["FAILED", "PENDING"]}},
                    {"$set": {"status": "RUNNING", "updated_at": now()}})
                result = await production.produce_chapter(self.db, task)
            elif task_type == "plan_novel":
                try:
                    result = await agents.plan_novel(self.db, project_id, task_id=task_id,
                                                     plan_chapters=(task.get("payload") or {}).get("plan_chapters"))
                    await production._save_checkpoint(self.db, task_id, {"stage": "done"}, result=result)
                    fresh = await self.db.col("agent_tasks").find_one({"_id": task_id})
                    await self.db.transition_task(fresh, "APPROVED", "小说策划完成（总编/世界观/人物/剧情/章节计划）")
                except Exception as e:  # noqa: BLE001
                    # 策划不是合规隔离对象，失败回滚为可重试
                    fresh = await self.db.col("agent_tasks").find_one({"_id": task_id})
                    await self.db.transition_task(fresh, "FAILED", f"策划失败：{redact(str(e))[:200]}",
                                                  extra_set={"error": redact(str(e))[:500]})
                    result = {"failed": True}
            elif task_type == "publish_prepare":
                payload = task.get("payload") or {}
                try:
                    job = await prepare_publish_job(self.db, project_id, payload.get("chapter_ids"), task_id=task_id)
                    result = {"job_id": job["_id"], "status": job["status"]}
                    await production._save_checkpoint(self.db, task_id, {"stage": "done"}, result=result)
                    fresh = await self.db.col("agent_tasks").find_one({"_id": task_id})
                    await self.db.transition_task(fresh, "PUBLISH_PENDING", "发布包已生成，等待人工发布")
                except Exception as e:  # noqa: BLE001
                    fresh = await self.db.col("agent_tasks").find_one({"_id": task_id})
                    await self.db.transition_task(fresh, "FAILED", f"发布准备失败：{redact(str(e))[:200]}",
                                                  extra_set={"error": redact(str(e))[:500]})
                    result = {"failed": True}
            else:
                raise ValueError(f"未知任务类型：{task_type}")
            await self._update_usage(task_id, project_id)
            return result
        except Exception as e:  # noqa: BLE001
            err = redact(str(e))[:800]
            logger.exception("task %s failed", task_id)
            fresh = await self.db.col("agent_tasks").find_one({"_id": task_id})
            if fresh and fresh.get("status") in ACTIVE_STATES:
                await self.db.transition_task(fresh, "FAILED", f"执行异常：{err[:200]}", extra_set={
                    "error": err, "finished_at": now()})
            if task_type == "write_chapter":
                await self.db.col("chapters").update_one(
                    {"project_id": project_id, "chapter_number": (task.get("payload") or {}).get("chapter_number"),
                     "status": {"$nin": ["ARCHIVED", "PUBLISH_PENDING", "PUBLISHED", "QUARANTINED"]}},
                    {"$set": {"status": "FAILED", "publish_status": "blocked", "updated_at": now()}})
            await self.db.log("task_failed", f"任务执行失败：{err[:200]}", level="ERROR", project_id=project_id,
                              task_id=task_id, task_type=task_type)
            await self._update_usage(task_id, project_id)
            return {"failed": True, "error": err}
        finally:
            hb.cancel()
            await self.db.col("agent_tasks").update_one({"_id": task_id}, {"$set": {
                "locked_by": None, "lease_expires_at": None, "updated_at": now()}})

    async def _update_usage(self, task_id: str, project_id: str | None) -> None:
        agg = await self.db.col("model_usage").aggregate([
            {"$match": {"task_id": task_id, "success": True}},
            {"$group": {"_id": None, "cost": {"$sum": "$cost"}, "tokens": {"$sum": "$total_tokens"},
                        "calls": {"$sum": 1}}}]).to_list(1)
        if agg:
            await self.db.col("agent_tasks").update_one({"_id": task_id}, {"$set": {
                "cost": round(agg[0]["cost"], 6), "tokens": agg[0]["tokens"], "llm_calls": agg[0]["calls"]}})

    async def run_once(self) -> int:
        await self.recover_stale()
        task = await self.claim_one()
        if not task:
            return 0
        await self.execute(task)
        return 1

    async def run_until_idle(self, max_tasks: int = 100) -> int:
        processed = 0
        while processed < max_tasks:
            n = await self.run_once()
            if n == 0:
                break
            processed += n
        return processed

    async def _loop(self) -> None:
        while not self._stopping:
            try:
                self.last_tick_at = now()
                n = await self.run_once()
                await asyncio.sleep(0.2 if n else 0.6)
            except asyncio.CancelledError:
                break
            except Exception:  # noqa: BLE001
                logger.exception("worker loop error")
                await asyncio.sleep(2)

    def start(self) -> None:
        if self._loop_task is None or self._loop_task.done():
            self._stopping = False
            self._loop_task = asyncio.create_task(self._loop(), name="novelfactory-worker")

    async def stop(self) -> None:
        self._stopping = True
        if self._loop_task:
            self._loop_task.cancel()
            try:
                await self._loop_task
            except (asyncio.CancelledError, Exception):
                pass
            self._loop_task = None
