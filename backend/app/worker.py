"""异步任务调度器：任务领取索引、租约与心跳、断点恢复、项目级/全局并发控制、失败隔离。"""
from __future__ import annotations

import asyncio
import logging
from collections import Counter
from datetime import timedelta

from pymongo import DESCENDING, ASCENDING, ReturnDocument

from . import agents, detemplate, production, short_story
from .market_auto import maybe_run_due_market_research
from .toutiao import maybe_collect_due
from .overseas import maybe_collect_due as maybe_collect_overseas_due
from .db import Database, maintenance_write_blocked
from .publishing import prepare_publish_job
from .security import redact
from .utils import cost_match, new_id, now

logger = logging.getLogger("novelfactory.worker")
ACTIVE_STATES = ["RUNNING", "REVIEWING", "REVISING"]
# write_chapter 在 APPROVED/ARCHIVED 时执行尚未结束（memory/archive/publish_prep），
# 同样计入并发、可回收；plan_novel 的 APPROVED 是终态，不在此列。
EXECUTING_QUERY = {"$or": [
    {"status": {"$in": ACTIVE_STATES}},
    {"status": {"$in": ["APPROVED", "ARCHIVED"]}, "task_type": "write_chapter"},
]}


def _attempts_value(task: dict) -> tuple[int, int] | None:
    """attempts/max_attempts 脏值（None/字符串/NaN/bool）返回 None 表示毒任务。"""
    a, m = task.get("attempts", 0), task.get("max_attempts", 3)
    for v in (a, m):
        if isinstance(v, bool) or not isinstance(v, (int, float)):
            return None
        if v != v or v in (float("inf"), float("-inf")):
            return None
    return int(a), max(1, int(m))


def is_executing(task: dict | None) -> bool:
    if not task:
        return False
    if task.get("status") in ACTIVE_STATES:
        return True
    return task.get("status") in ("APPROVED", "ARCHIVED") and task.get("task_type") == "write_chapter"


class Worker:
    def __init__(self, db: Database, worker_id: str | None = None):
        self.db = db
        self.worker_id = worker_id or new_id("worker_")
        self._loop_task: asyncio.Task | None = None
        self._stopping = False
        self.last_tick_at = None
        self._active: set[asyncio.Task] = set()  # 真并发任务池
        self._timing_out: set[str] = set()
        self._market_task: asyncio.Task | None = None
        self._last_market_check = 0.0

    # ---------- 租约回收（断点恢复） ----------
    async def recover_stale(self) -> int:
        now_dt = now()
        recovered = 0
        stale = [t async for t in self.db.col("agent_tasks").find({
            "$and": [EXECUTING_QUERY,
                     {"$or": [{"lease_expires_at": {"$lt": now_dt}},
                              {"lease_expires_at": None, "locked_by": None}]}]})]
        for t in stale:
            # CAS：仅当状态与租约仍是查到的旧值才回收，防多 worker 重复回收
            expect = {"status": t.get("status"), "lease_expires_at": t.get("lease_expires_at")}
            if t.get("cancel_requested"):
                ok = await self.db.transition_task(t, "FAILED", "用户取消任务（租约回收时确认）", extra_set={
                    "locked_by": None, "execution_token": None, "lease_expires_at": None, "error": "用户取消任务",
                    "finished_at": now()}, expect=expect)
                if ok:
                    await production.cancel_split_children(self.db, t["_id"])
                    if t.get("task_type") == "write_chapter":
                        await self._fail_chapter_side_effects(
                            t, "任务被用户取消，自动续写停止")
                    elif t.get("task_type") == "write_short_story":
                        await short_story.mark_story_failed(
                            self.db, t, "任务被用户取消")
                continue
            _att = _attempts_value(t)
            if _att is None:
                # 毒任务隔离：attempts 脏值不打崩回收循环，终结并留痕
                ok = await self.db.transition_task(
                    t, "FAILED", "任务 attempts 数据损坏，已隔离终结",
                    extra_set={"locked_by": None, "execution_token": None,
                               "lease_expires_at": None,
                               "error": "任务 attempts 数据损坏，已隔离",
                               "finished_at": now()}, expect=expect)
                if ok and t.get("task_type") == "write_chapter":
                    await self._fail_chapter_side_effects(
                        t, "任务数据损坏已隔离，自动续写停止，需人工处理")
                continue
            if _att[0] >= _att[1]:
                ok = await self.db.transition_task(t, "FAILED", "任务租约超时且已达到最大尝试次数", extra_set={
                    "locked_by": None, "execution_token": None, "lease_expires_at": None, "error": "执行中断且超过最大尝试次数",
                    "finished_at": now()}, expect=expect)
                if not ok:
                    continue
                if t.get("task_type") == "write_chapter":
                    await self._fail_chapter_side_effects(
                        t, f"第{(t.get('payload') or {}).get('chapter_number')}章执行中断且超过最大尝试次数，自动续写停止，需人工处理")
                elif t.get("task_type") == "write_short_story":
                    await short_story.mark_story_failed(
                        self.db, t, "执行中断且超过最大尝试次数")
            else:
                ok = await self.db.transition_task(t, "PENDING", "检测到执行中断（租约超时），回收任务并从断点恢复", extra_set={
                    "locked_by": None, "execution_token": None, "lease_expires_at": None,
                    "resume_count": (int(t["resume_count"])
                                     if isinstance(t.get("resume_count"), (int, float))
                                     and not isinstance(t.get("resume_count"), bool)
                                     else 0) + 1}, expect=expect)
                if ok:
                    recovered += 1
        return recovered

    # ---------- 领取任务（带全局/项目并发控制） ----------
    async def claim_one(self) -> dict | None:
        if await maintenance_write_blocked(self.db):
            return None  # 恢复维护中：不领取写任务
        settings = await self.db.get_settings()
        if not settings.get("worker_enabled", True):
            return None
        global_limit = max(1, int(settings.get("worker_concurrency", 2)))
        project_limit = max(1, int(settings.get("project_concurrency", 1)))
        lease = int(settings.get("task_lease_seconds", 300))
        now_dt = now()
        active = [t async for t in self.db.col("agent_tasks").find(
            {**EXECUTING_QUERY, "locked_by": {"$ne": None}})]
        if len(active) >= global_limit:
            return None
        per_project = Counter(t.get("project_id") for t in active)
        # 项目并发已满的项目直接在查询层排除，避免队首全是同一项目时饿死其他项目
        full_projects = [pid for pid, n in per_project.items()
                         if pid is not None and n >= project_limit]
        query: dict = {
            "status": "PENDING", "paused": False, "cancel_requested": False,
            "$or": [{"lease_expires_at": None}, {"lease_expires_at": {"$lt": now_dt}}],
        }
        if full_projects:
            query["project_id"] = {"$nin": full_projects}
        cursor = self.db.col("agent_tasks").find(query).sort(
            [("priority", DESCENDING), ("created_at", ASCENDING)]).limit(200)
        async for cand in cursor:
            pid = cand.get("project_id")
            if pid is not None and per_project.get(pid, 0) >= project_limit:
                continue
            _att = _attempts_value(cand)
            if _att is None:
                # 毒任务（attempts=None/脏值）隔离终结，继续下一候选，
                # 不让一条脏数据堵死整个领取队列
                ok = await self.db.transition_task(
                    cand, "FAILED", "任务 attempts 数据损坏，已隔离终结",
                    extra_set={"error": "任务 attempts 数据损坏，已隔离",
                               "finished_at": now(), "locked_by": None,
                               "execution_token": None, "lease_expires_at": None},
                    expect={"status": "PENDING"})
                if ok and cand.get("task_type") == "write_chapter":
                    await self._fail_chapter_side_effects(
                        cand, "任务数据损坏已隔离，自动续写停止，需人工处理")
                elif ok and cand.get("task_type") == "write_short_story":
                    await short_story.mark_story_failed(
                        self.db, cand, "任务 attempts 数据损坏，已隔离")
                continue
            # claim 前查 max_attempts：已达上限的 PENDING 直接终结，继续下一候选
            if _att[0] >= _att[1]:
                ok = await self.db.transition_task(
                    cand, "FAILED", "任务已达到最大尝试次数",
                    extra_set={"error": "已达到最大尝试次数", "finished_at": now(),
                               "locked_by": None, "execution_token": None,
                               "lease_expires_at": None},
                    expect={"status": "PENDING"})
                if ok and cand.get("task_type") == "write_chapter":
                    await self._fail_chapter_side_effects(
                        cand, "任务已达到最大尝试次数，自动续写停止，需人工处理")
                elif ok and cand.get("task_type") == "write_short_story":
                    await short_story.mark_story_failed(
                        self.db, cand, "任务已达到最大尝试次数")
                continue
            token = new_id("exec_")
            updated = await self.db.col("agent_tasks").find_one_and_update(
                {"_id": cand["_id"], "status": "PENDING", "paused": False,
                 "cancel_requested": False,
                 "$expr": {"$lt": [{"$ifNull": ["$attempts", 0]},
                                    {"$ifNull": ["$max_attempts", 3]}]}},
                {"$set": {"status": "RUNNING", "locked_by": self.worker_id,
                          "execution_token": token,
                          "lease_expires_at": now() + timedelta(seconds=lease),
                          "started_at": cand.get("started_at") or now(), "updated_at": now()},
                 "$inc": {"attempts": 1}},
                return_document=ReturnDocument.AFTER)
            if updated:
                # 多进程竞态兜底：领取后复查并发上限，超限释放回 PENDING
                recount = [t async for t in self.db.col("agent_tasks").find(
                    {**EXECUTING_QUERY, "locked_by": {"$ne": None}}, {"project_id": 1})]
                proj_n = sum(1 for t in recount if t.get("project_id") == pid) if pid else 0
                if len(recount) > global_limit or (pid and proj_n > project_limit):
                    await self.db.col("agent_tasks").update_one(
                        {"_id": updated["_id"], "locked_by": self.worker_id,
                         "execution_token": token, "status": "RUNNING"},
                        {"$set": {"status": "PENDING", "locked_by": None,
                                  "execution_token": None,
                                  "lease_expires_at": None, "updated_at": now()},
                         "$inc": {"attempts": -1}})
                    if len(recount) > global_limit:
                        return None
                    # 仅项目并发超限：释放后继续下一候选，不饿死其他项目
                    per_project[pid] = proj_n
                    continue
                try:
                    await self.db.col("task_logs").insert_one({
                        "_id": new_id("tlog_"), "task_id": updated["_id"], "project_id": pid,
                        "from_status": "PENDING", "to_status": "RUNNING",
                        "reason": "后台任务领取任务" + ("（断点恢复）" if (updated.get("checkpoint") or {}).get("stage") not in (None, "start") else ""),
                        "created_at": now()})
                except Exception:  # 日志失败不影响已领取任务执行
                    logger.exception("write claim task_log failed")
                per_project[pid] += 1
                return updated
        return None

    async def _heartbeat(self, task_id: str, token: str | None = None) -> None:
        while True:
            try:
                settings = await self.db.get_settings()
                lease = int(settings.get("task_lease_seconds", 300))
                await asyncio.sleep(max(1, lease / 3))
                query = {"_id": task_id, "locked_by": self.worker_id}
                if token:
                    query["execution_token"] = token
                res = await self.db.col("agent_tasks").update_one(
                    query, {"$set": {
                        "lease_expires_at": now() + timedelta(seconds=lease),
                        "last_heartbeat": now()}})
                if res.matched_count == 0:
                    return  # 锁已被回收/转移，不再续租
            except asyncio.CancelledError:
                raise
            except Exception:
                # 瞬时 DB/设置错误不杀心跳，退避后继续续租
                logger.exception("heartbeat error for task %s; retrying", task_id)
                await asyncio.sleep(2)

    async def execute(self, task: dict) -> dict:
        """执行单个任务，强制 task_timeout_seconds（中途重读设置，改小/改大
        对正在执行的任务在数秒内生效）。超时 FAILED 并释放锁。"""
        import time as _time
        inner = asyncio.create_task(self._execute_inner(task))
        started = _time.monotonic()
        try:
            while True:
                done, _pending = await asyncio.wait({inner}, timeout=5)
                if inner in done:
                    return inner.result()
                try:
                    settings = await self.db.get_settings()
                except Exception:
                    settings = {}
                timeout = int(settings.get("task_timeout_seconds") or 0)
                if task.get("task_type") == "detemplate_polish" and timeout > 0:
                    # 全书批量润色按章数放大超时（83章×真实模型单章数分钟），
                    # 仍有界：章数×轮次×6分钟，费用/轮次上限在执行体内兜底
                    _pl = task.get("payload") or {}
                    timeout = max(timeout, len(_pl.get("chapter_ids") or [])
                                  * int(_pl.get("max_rounds") or 2) * 360)
                if timeout > 0 and _time.monotonic() - started > timeout:
                    break
        except asyncio.CancelledError:
            inner.cancel()
            # 等内层完成停机收尾（任务回 PENDING）再向上抛，避免 stop() 返回后
            # 任务仍停在 RUNNING；shield 防二次取消打断收尾
            try:
                await asyncio.shield(inner)
            except (asyncio.CancelledError, Exception):
                pass
            raise
        # 超时：取消内层并收尾（副作用与 transition 成功绑定）
        self._timing_out.add(task["_id"])
        inner.cancel()
        try:
            await inner
        except (asyncio.CancelledError, Exception):
            pass
        finally:
            self._timing_out.discard(task["_id"])
        task_id = task["_id"]
        token = task.get("execution_token")
        fresh = await self.db.col("agent_tasks").find_one({"_id": task_id})
        transitioned = False
        if fresh and is_executing(fresh) and fresh.get("locked_by") in (None, self.worker_id) \
                and (not token or fresh.get("execution_token") == token):
            expect = {"locked_by": fresh.get("locked_by")}
            if token:
                expect["execution_token"] = token
            transitioned = await self.db.transition_task(
                fresh, "FAILED", f"任务执行超时（>{timeout}s，task_timeout_seconds）",
                extra_set={"error": f"任务执行超时（>{timeout}s）", "finished_at": now(),
                           "locked_by": None, "execution_token": None,
                           "lease_expires_at": None},
                expect=expect)
        if transitioned and task.get("task_type") == "write_chapter":
            await self._fail_chapter_side_effects(
                task, f"第{(task.get('payload') or {}).get('chapter_number')}章任务执行超时，自动续写停止，需人工处理")
        elif transitioned and task.get("task_type") == "write_short_story":
            await short_story.mark_story_failed(
                self.db, task, f"任务执行超时（>{timeout}s）")
        await self.db.col("agent_tasks").update_one(
            {"_id": task_id, "locked_by": self.worker_id,
             **({"execution_token": token} if token else {})},
            {"$set": {"locked_by": None, "execution_token": None,
                      "lease_expires_at": None, "updated_at": now()}})
        return {"failed": True, "error": f"任务执行超时（>{timeout}s）"}

    async def _fail_chapter_side_effects(self, task: dict, stop_reason: str) -> None:
        """章节 FAILED + 停自动续写。仅在任务 transition 成功后调用；
        章节已归档/待发布/已发布时不降级、不停续写。"""
        chapter = await self.db.col("chapters").find_one(
            {"project_id": task.get("project_id"),
             "chapter_number": (task.get("payload") or {}).get("chapter_number")},
            {"status": 1})
        if chapter and chapter.get("status") in ("ARCHIVED", "PUBLISH_PENDING", "PUBLISHED"):
            return
        await self.db.col("chapters").update_one(
            {"project_id": task.get("project_id"),
             "chapter_number": (task.get("payload") or {}).get("chapter_number"),
             "status": {"$nin": ["ARCHIVED", "PUBLISH_PENDING", "PUBLISHED", "QUARANTINED"]}},
            {"$set": {"status": "FAILED", "publish_status": "blocked", "updated_at": now()}})
        await production.stop_auto_continue(self.db, task.get("project_id"), stop_reason)

    async def _execute_inner(self, task: dict) -> dict:
        task_id = task["_id"]
        task_type = task["task_type"]
        project_id = task.get("project_id")
        token = task.get("execution_token")
        expect = {"locked_by": self.worker_id}
        if token:
            expect["execution_token"] = token
        hb = asyncio.create_task(self._heartbeat(task_id, token))
        try:
            if task_type == "write_chapter":
                await self.db.col("chapters").update_one(
                    {"project_id": project_id, "chapter_number": (task.get("payload") or {}).get("chapter_number"),
                     "status": {"$in": ["FAILED", "PENDING"]}},
                    {"$set": {"status": "RUNNING", "updated_at": now()}})
                result = await production.produce_chapter(self.db, task)
            elif task_type == "write_short_story":
                # 短故事独立管线：不触发长篇章节/记忆/发布副作用，
                # project_id 为 story id 仅做并发隔离与成本归属。
                result = await short_story.produce_short_story(self.db, task)
            elif task_type == "plan_novel":
                try:
                    result = await agents.plan_novel(self.db, project_id, task_id=task_id,
                                                     plan_chapters=(task.get("payload") or {}).get("plan_chapters"))
                    await self._check_pause_cancel(task_id, token)
                    await production._save_checkpoint(self.db, task_id, {"stage": "done"}, result=result,
                                                      locked_by=self.worker_id, execution_token=token)
                    fresh = await self.db.col("agent_tasks").find_one({"_id": task_id})
                    if not await self.db.transition_task(
                            fresh, "APPROVED", "小说策划完成（总编/世界观/人物/剧情/章节计划）",
                            expect=expect):
                        raise production.LeaseLost("任务租约已转移，旧执行体中止")
                except (production.TaskPaused, production.TaskCancelled, production.LeaseLost):
                    raise
                except Exception as e:  # noqa: BLE001
                    # 策划不是合规隔离对象，失败回滚为可重试
                    fresh = await self.db.col("agent_tasks").find_one({"_id": task_id})
                    _fok = await self.db.transition_task(fresh, "FAILED", f"策划失败：{redact(str(e))[:200]}",
                                                  extra_set={"error": redact(str(e))[:500],
                                                             "locked_by": None, "execution_token": None,
                                                             "lease_expires_at": None},
                                                  expect=expect)
                    if not _fok:
                        raise production.LeaseLost("任务租约已转移，旧执行体中止")
                    result = {"failed": True}
            elif task_type == "detemplate_polish":
                result = await detemplate.run_detemplate(
                    self.db, task, worker_id=self.worker_id,
                    execution_token=token)
            elif task_type == "publish_prepare":
                payload = task.get("payload") or {}
                try:
                    job = await prepare_publish_job(self.db, project_id, payload.get("chapter_ids"), task_id=task_id)
                    await self._check_pause_cancel(task_id, token)
                    result = {"job_id": job["_id"], "status": job["status"]}
                    await production._save_checkpoint(self.db, task_id, {"stage": "done"}, result=result,
                                                      locked_by=self.worker_id, execution_token=token)
                    fresh = await self.db.col("agent_tasks").find_one({"_id": task_id})
                    if not await self.db.transition_task(
                            fresh, "PUBLISH_PENDING", "发布包已生成，等待人工发布",
                            expect=expect):
                        raise production.LeaseLost("任务租约已转移，旧执行体中止")
                except (production.TaskPaused, production.TaskCancelled, production.LeaseLost):
                    raise
                except Exception as e:  # noqa: BLE001
                    fresh = await self.db.col("agent_tasks").find_one({"_id": task_id})
                    _fok = await self.db.transition_task(fresh, "FAILED", f"发布准备失败：{redact(str(e))[:200]}",
                                                  extra_set={"error": redact(str(e))[:500],
                                                             "locked_by": None, "execution_token": None,
                                                             "lease_expires_at": None},
                                                  expect=expect)
                    if not _fok:
                        raise production.LeaseLost("任务租约已转移，旧执行体中止")
                    result = {"failed": True}
            else:
                raise ValueError("未知任务类型")
            await self._update_usage(task_id, project_id, token)
            return result
        except production.TaskPaused:
            fresh = await self.db.col("agent_tasks").find_one({"_id": task_id})
            if fresh and is_executing(fresh):
                await self.db.transition_task(
                    fresh, "PENDING", "用户暂停，已保留断点",
                    extra_set={"locked_by": None, "execution_token": None,
                               "lease_expires_at": None},
                    expect=expect, inc={"attempts": -1})
            return {"paused": True}
        except production.TaskCancelled:
            fresh = await self.db.col("agent_tasks").find_one({"_id": task_id})
            if fresh and is_executing(fresh):
                ok = await self.db.transition_task(
                    fresh, "FAILED", "用户取消任务",
                    extra_set={"error": "用户取消任务", "finished_at": now(),
                               "locked_by": None, "execution_token": None,
                               "lease_expires_at": None},
                    expect=expect)
                if ok:
                    await production.cancel_split_children(self.db, task_id)
                    if task_type == "write_chapter":
                        await self._fail_chapter_side_effects(
                            task, "任务被用户取消，自动续写停止")
                    elif task_type == "write_short_story":
                        await short_story.mark_story_failed(
                            self.db, task, "任务被用户取消")
            return {"cancelled": True}
        except production.LeaseLost:
            logger.warning("task %s lease lost, aborting stale execution", task_id)
            return {"failed": True, "error": "任务租约已转移，旧执行体中止"}
        except asyncio.CancelledError:
            # 停机取消：任务回 PENDING 保留断点（超时取消由 execute 层置 FAILED）
            if self._stopping:
                try:
                    fresh = await self.db.col("agent_tasks").find_one({"_id": task_id})
                    if fresh and is_executing(fresh) and fresh.get("locked_by") == self.worker_id:
                        await self.db.transition_task(
                            fresh, "PENDING", "worker 停机，任务保留断点待恢复",
                            extra_set={"locked_by": None, "execution_token": None,
                                       "lease_expires_at": None},
                            expect=expect, inc={"attempts": -1})
                except Exception:
                    logger.exception("reset task on shutdown failed")
            raise
        except Exception as e:  # noqa: BLE001
            err = redact(str(e))[:800]
            logger.exception("task %s failed", task_id)
            fresh = await self.db.col("agent_tasks").find_one({"_id": task_id})
            transitioned = False
            if fresh and is_executing(fresh) and fresh.get("locked_by") in (None, self.worker_id) \
                    and (not token or fresh.get("execution_token") == token):
                exp = {"locked_by": fresh.get("locked_by")}
                if token:
                    exp["execution_token"] = token
                transitioned = await self.db.transition_task(
                    fresh, "FAILED", f"执行异常：{err[:200]}", extra_set={
                        "error": err, "finished_at": now(), "locked_by": None,
                        "execution_token": None, "lease_expires_at": None}, expect=exp)
            # 副作用与 transition 成功绑定；章节已待发布/已发布时通用异常
            # 不降级章节、不停自动续写
            if transitioned and task_type == "write_chapter":
                await self._fail_chapter_side_effects(
                    task,
                    f"第{(task.get('payload') or {}).get('chapter_number')}章生产失败，自动续写停止，需人工处理")
            elif transitioned and task_type == "write_short_story":
                await short_story.mark_story_failed(self.db, task, err)
            await self.db.log("task_failed", f"任务执行失败：{err[:200]}", level="ERROR", project_id=project_id,
                              task_id=task_id, task_type=task_type)
            await self._update_usage(task_id, project_id, token)
            return {"failed": True, "error": err}
        finally:
            hb.cancel()
            try:
                await hb
            except (asyncio.CancelledError, Exception):
                pass
            # 只清自己的锁（令牌匹配），不覆盖已转移给其他执行体的锁
            clear_q = {"_id": task_id, "locked_by": self.worker_id}
            if token:
                clear_q["execution_token"] = token
            await self.db.col("agent_tasks").update_one(
                clear_q, {"$set": {"locked_by": None, "execution_token": None,
                                   "lease_expires_at": None, "updated_at": now()}})

    async def _check_pause_cancel(self, task_id: str, token: str | None = None) -> None:
        fresh = await self.db.col("agent_tasks").find_one({"_id": task_id})
        if not fresh:
            return
        if fresh.get("locked_by") not in (None, self.worker_id):
            raise production.LeaseLost("任务租约已转移")
        if token and fresh.get("execution_token") != token:
            raise production.LeaseLost("任务租约已转移")
        if fresh.get("cancel_requested"):
            raise production.TaskCancelled("用户取消任务")
        if fresh.get("paused"):
            raise production.TaskPaused("用户暂停任务")

    async def _update_usage(self, task_id: str, project_id: str | None,
                            token: str | None = None) -> None:
        agg = await self.db.col("model_usage").aggregate([
            {"$match": cost_match({"task_id": task_id})},
            {"$group": {"_id": None, "cost": {"$sum": "$cost"}, "tokens": {"$sum": "$total_tokens"},
                        "calls": {"$sum": 1}}}]).to_list(1)
        if agg:
            # 本执行体仍持锁，或已由本执行体终结清锁时可写；已被他人
            # 重新领取（locked_by/token 变化）则旧执行体不得覆盖
            _q: dict = {"_id": task_id,
                        "locked_by": {"$in": [self.worker_id, None]}}
            if token:
                _q["$or"] = [{"execution_token": token},
                             {"execution_token": None}]
            await self.db.col("agent_tasks").update_one(_q, {"$set": {
                "cost": round(agg[0]["cost"], 6), "tokens": agg[0]["tokens"], "llm_calls": agg[0]["calls"]}})

    async def _maybe_market_auto(self) -> None:
        """周期检查主动市场研究；独立后台协程，不占章节生产并发池。"""
        try:
            await maybe_run_due_market_research(self.db)
            await maybe_collect_due(self.db)
            await maybe_collect_overseas_due(self.db)
        except Exception:  # noqa: BLE001 - 市场研究失败绝不打死 worker
            logger.exception("market auto research check failed")

    async def run_once(self) -> int:
        await production.process_auto_continue_pending(self.db)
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
        """真并发任务池：同时执行至多 worker_concurrency 个任务。

        claim_one 在领取时已把任务置 RUNNING 并计入 DB 活跃数，
        全局/项目并发上限由 claim 层保证；空闲时指数退避减少轮询查库。
        """
        idle_sleep = 0.2
        last_recover = 0.0
        import time as _time
        while not self._stopping:
            try:
                self.last_tick_at = now()
                if _time.monotonic() - last_recover > 5:
                    await production.process_auto_continue_pending(self.db)
                    await self.recover_stale()
                    last_recover = _time.monotonic()
                if _time.monotonic() - self._last_market_check > 60:
                    self._last_market_check = _time.monotonic()
                    if self._market_task is None or self._market_task.done():
                        self._market_task = asyncio.create_task(
                            self._maybe_market_auto(), name="novelfactory-market-auto")
                settings = await self.db.get_settings()
                global_limit = max(1, int(settings.get("worker_concurrency", 2)))
                claimed = 0
                while len(self._active) < global_limit and not self._stopping:
                    task = await self.claim_one()
                    if not task:
                        break
                    claimed += 1
                    fut = asyncio.create_task(self.execute(task))
                    self._active.add(fut)

                    def _done(f, _self=self):
                        _self._active.discard(f)
                        if not f.cancelled() and f.exception() is not None:
                            logger.exception("worker task crashed", exc_info=f.exception())

                    fut.add_done_callback(_done)
                if claimed or self._active:
                    idle_sleep = 0.2
                    await asyncio.sleep(0.2)
                else:
                    await asyncio.sleep(idle_sleep)
                    idle_sleep = min(2.0, idle_sleep * 1.5)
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
        if self._market_task and not self._market_task.done():
            self._market_task.cancel()
            await asyncio.gather(self._market_task, return_exceptions=True)
            self._market_task = None
        if self._active:
            for fut in list(self._active):
                fut.cancel()
            await asyncio.gather(*self._active, return_exceptions=True)
            self._active.clear()
