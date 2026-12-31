"""存量去模板化批量润色。

Qin 2026-12-31 定版：所有有问题的章节都改、追求完美——默认全书全改
（含已发布章：系统内落新版本，标记待去平台后台替换），逐章结构变体
轮换确保相邻章不同构、章首句式全书不雷同；润后重跑预检，目标就绪度
绿灯，未达标自动第二轮针对性润色（有界轮次 + 费用上限）。进度落
任务 checkpoint，可暂停/续跑，单章失败跳过不停批。
"""
from __future__ import annotations

import asyncio
import logging
import time

from . import platform_precheck
from .agents import detemplate_agent
from .db import Database
from .llm import resolve_chain
from .production import LeaseLost, TaskCancelled, TaskPaused, _add_version, enqueue_task
from .publishing import publish_precheck
from .utils import count_cjk_words, now

logger = logging.getLogger("novelfactory.detemplate")

VARIANTS = [
    {"name": "冲突现场切入", "structure": "开场即冲突现场，中段对手反扑，结尾代价落地",
     "payoff": "当场揭穿打脸"},
    {"name": "倒叙钩子", "structure": "先给结果一角，再倒回起因，结尾回到结果并推进一格",
     "payoff": "悬念揭露"},
    {"name": "对白推进", "structure": "以关键对白交锋推进，叙述只补动作与细节",
     "payoff": "谈判博弈占上风"},
    {"name": "误会错位", "structure": "信息错位制造误会，中段误会加深，结尾真相露头",
     "payoff": "误会解开的反转"},
    {"name": "险境脱困", "structure": "主角被逼入险境，靠细节与人情脱困，留新威胁",
     "payoff": "险胜脱困"},
    {"name": "日常经营", "structure": "日常场景里埋账目/人情细节，小事滚成大事",
     "payoff": "经营收获与口碑"},
    {"name": "代价抉择", "structure": "两难抉择贯穿全章，选一边付代价，结尾代价兑现",
     "payoff": "抉择后的情感兑现"},
    {"name": "证据链推进", "structure": "逐个证据出现、逐个被质疑，最后证据闭环",
     "payoff": "证据闭环定局"},
]
OPENING_STYLES = [
    "冲突现场第一句出事", "一句对白开场", "具体数字/账目开场",
    "结果前置再倒叙", "人物小动作特写开场", "反常细节开场",
    "期限倒计时开场", "旁人议论切入",
]
SCOPES = ("all", "first3", "first10", "unpublished")
MAX_ROUNDS_LIMIT = 3
# 单章硬超时：模型链重试/续写再长也不能无限卡住整批，超时跳过该章
CHAPTER_TIMEOUT_SECONDS = 600
PROGRESS_HEARTBEAT_SECONDS = 10


def select_scope(chapters: list[dict], scope: str) -> list[dict]:
    usable = [c for c in chapters if (c.get("content") or "").strip()]
    usable.sort(key=lambda c: c.get("chapter_number") or 0)
    if scope == "first3":
        return usable[:3]
    if scope == "first10":
        return usable[:10]
    if scope == "unpublished":
        return [c for c in usable if c.get("status") != "PUBLISHED"]
    return usable  # all：全书全改（含已发布）


def assign_variants(chapters: list[dict], round_no: int = 1) -> list[dict]:
    """逐章分配结构变体：相邻章不同构，轮次间错位避免第二轮同骨架。"""
    out = []
    prev = -1
    for i, c in enumerate(chapters):
        idx = (i * 3 + (round_no - 1) * 5) % len(VARIANTS)  # 步长3与8互质，全变体轮换
        if idx == prev:
            idx = (idx + 1) % len(VARIANTS)
        prev = idx
        out.append({"chapter_id": c["_id"],
                    "chapter_number": c.get("chapter_number"),
                    "variant": VARIANTS[idx],
                    "opening_style": OPENING_STYLES[
                        (i + (round_no - 1) * 3) % len(OPENING_STYLES)]})
    return out


async def _project_chapters(db: Database, project_id: str) -> list[dict]:
    return [c async for c in db.col("chapters").find(
        {"project_id": project_id}).sort("chapter_number", 1)]


FAST_HINTS = ("flash", "mini", "turbo", "fast", "haiku", "lite", "small",
              "8b", "7b", "14b", "32b")
SLOW_HINTS = ("pro", "max", "opus", "ultra", "thinking", "397b", "235b",
              "671b", "reasoner", "o1", "o3")


def _speed_score(cfg: dict) -> int:
    name = f"{cfg.get('name') or ''} {cfg.get('model_name') or ''}".lower()
    score = 0
    score += 10 * sum(h in name for h in FAST_HINTS)
    score -= 10 * sum(h in name for h in SLOW_HINTS)
    if cfg.get("thinking_mode") == "enabled":
        score -= 5
    return score


async def pick_detemplate_model(db: Database, project_id: str,
                                model_id: str | None = None) -> dict:
    """润色模型选择：界面显式选 > 润色任务分配 > 返工分配 > 快模型优先。

    83章批量润色是量产活，默认不走慢 Pro：名称含 flash/mini/turbo
    等优先，pro/max/大参数模型靠后（仍作备用链）。
    """
    chain = await resolve_chain(db, "detemplate_polish", project_id,
                                model_id=model_id)
    if model_id:
        chosen = next((c for c in chain if c["_id"] == model_id), chain[0])
        return {"model_id": chosen["_id"], "cfg": chosen, "source": "手动选择"}
    settings = await db.get_settings()
    assign = settings.get("model_assignments") or {}
    for key, label in (("detemplate_polish", "润色任务分配"),
                       ("chapter_revise", "返工任务分配")):
        mid = assign.get(key)
        chosen = next((c for c in chain if c["_id"] == mid), None)
        if chosen:
            return {"model_id": chosen["_id"], "cfg": chosen, "source": label}
    chosen = max(chain, key=lambda c: (_speed_score(c),
                                       -int(c.get("priority", 100))))
    return {"model_id": chosen["_id"], "cfg": chosen,
            "source": "自动优先快模型"}


async def _avg_latency_seconds(db: Database, model_id: str) -> float | None:
    agg = await db.col("model_usage").aggregate([
        {"$match": {"model_config_id": model_id, "success": True,
                    "latency_ms": {"$gt": 0}}},
        {"$group": {"_id": None, "avg": {"$avg": "$latency_ms"},
                    "n": {"$sum": 1}}}]).to_list(1)
    if agg and agg[0].get("avg"):
        return round(agg[0]["avg"] / 1000, 1)
    return None


async def estimate_detemplate(db: Database, project_id: str, scope: str = "all",
                              max_rounds: int = 2,
                              model_id: str | None = None) -> dict:
    chapters = select_scope(await _project_chapters(db, project_id), scope)
    total_chars = sum(len(c.get("content") or "") for c in chapters)
    est_cost, model_name, priced = 0.0, "", False
    picked = {}
    try:
        picked = await pick_detemplate_model(db, project_id, model_id)
        cfg = picked["cfg"]
        model_name = cfg.get("name") or cfg.get("model_name") or ""
        in_p = float(cfg.get("input_cost_per_1k") or 0)
        out_p = float(cfg.get("output_cost_per_1k") or 0)
        priced = bool(in_p or out_p)
        # 每章每轮：输入≈原文+提示，输出≈原文；第二轮只改问题章按 50% 估
        rounds_factor = 1 + 0.5 * max(0, max_rounds - 1)
        est_cost = round((total_chars * 1.2 / 1000 * in_p
                          + total_chars / 1000 * out_p) * rounds_factor, 4)
    except Exception as e:  # 无可用模型时如实标注估不出
        logger.warning("detemplate estimate no model: %s", e)
    settings = await db.get_settings()
    concurrency = max(1, min(6, int(settings.get("worker_concurrency") or 2)))
    avg_seconds = (await _avg_latency_seconds(db, picked["model_id"])
                   if picked else None)
    eta_seconds = (round(avg_seconds * len(chapters)
                         * (1 + 0.5 * max(0, max_rounds - 1)) / concurrency)
                   if avg_seconds else None)
    return {"scope": scope, "chapter_count": len(chapters),
            "model_id": picked.get("model_id"), "model_source": picked.get("source"),
            "concurrency": concurrency, "avg_chapter_seconds": avg_seconds,
            "eta_seconds": eta_seconds,
            "published_count": sum(1 for c in chapters
                                   if c.get("status") == "PUBLISHED"),
            "total_chars": total_chars, "max_rounds": max_rounds,
            "estimated_calls": int(len(chapters) * (1 + 0.5 * max(0, max_rounds - 1))),
            "estimated_cost": est_cost, "priced": priced,
            "model_name": model_name,
            "note": ("按首选模型单价粗估，第二轮只改问题章按半数估；"
                     "实际以模型用量记录为准" if priced else
                     "模型未配置单价，估不出金额；可在启动时设费用上限，"
                     "单价为 0 时金额上限不生效")}


async def start_detemplate(db: Database, project_id: str, scope: str = "all",
                           max_rounds: int = 2, cost_cap: float = 0,
                           model_id: str | None = None) -> dict:
    if scope not in SCOPES:
        raise ValueError(f"润色范围不合法：{scope}")
    max_rounds = max(1, min(MAX_ROUNDS_LIMIT, int(max_rounds or 2)))
    cost_cap = max(0.0, float(cost_cap or 0))
    project = await db.col("projects").find_one({"_id": project_id})
    if not project:
        raise ValueError("项目不存在")
    chapters = select_scope(await _project_chapters(db, project_id), scope)
    if not chapters:
        raise ValueError("没有可润色的章节（正文为空）")
    active = await db.col("agent_tasks").find_one({
        "project_id": project_id, "task_type": "detemplate_polish",
        "status": {"$in": ["PENDING", "RUNNING", "REVIEWING", "REVISING"]}})
    if active:
        # 已有活跃/暂停任务时点「开始」= 按当前设置续跑（换模型生效），
        # 绝不静默返回旧任务让用户以为按钮坏了。
        return await resume_detemplate(
            db, project_id, scope, max_rounds, cost_cap, model_id=model_id)
    est = await estimate_detemplate(db, project_id, scope, max_rounds,
                                    model_id=model_id)
    task, _created = await enqueue_task(
        db, project_id, "detemplate_polish",
        {"scope": scope, "max_rounds": max_rounds, "cost_cap": cost_cap,
         "model_id": est.get("model_id"), "model_name": est.get("model_name"),
         "model_source": est.get("model_source"),
         "estimate": est, "chapter_ids": [c["_id"] for c in chapters]},
        agent="writer")
    return task


def _executor_live(task: dict) -> bool:
    lease = task.get("lease_expires_at")
    return bool(task.get("locked_by") and lease and lease > now())


async def resume_detemplate(db: Database, project_id: str, scope: str = "all",
                            max_rounds: int = 2, cost_cap: float = 0,
                            model_id: str | None = None) -> dict:
    """续跑暂停/失败/僵尸润色任务，并应用当前界面设置（尤其换模型）。

    旧逻辑续跑只清 paused：后端重启后 RUNNING+paused+旧租约无人执行，
    点续跑毫无反应；payload.model_id 还是旧模型（小米不可用也切不掉）。
    这里按状态机处理：活执行体只解暂停（逐章重读 payload 换模型）；
    无活执行体一律回 PENDING 清锁清陈旧 active，worker 重新领取。
    """
    if scope not in SCOPES:
        raise ValueError(f"润色范围不合法：{scope}")
    max_rounds = max(1, min(MAX_ROUNDS_LIMIT, int(max_rounds or 2)))
    cost_cap = max(0.0, float(cost_cap or 0))
    task = await db.col("agent_tasks").find_one(
        {"project_id": project_id, "task_type": "detemplate_polish",
         "status": {"$in": ["PENDING", "RUNNING", "REVIEWING", "REVISING",
                            "FAILED"]}},
        sort=[("created_at", -1)])
    if not task:
        return await start_detemplate(db, project_id, scope, max_rounds,
                                      cost_cap, model_id=model_id)
    est = await estimate_detemplate(db, project_id, scope, max_rounds,
                                    model_id=model_id)
    payload = {**(task.get("payload") or {}), "scope": scope,
               "max_rounds": max_rounds, "cost_cap": cost_cap,
               "model_id": est.get("model_id"),
               "model_name": est.get("model_name"),
               "model_source": est.get("model_source"), "estimate": est}
    update: dict = {"payload": payload, "paused": False,
                    "cancel_requested": False, "updated_at": now()}
    live = task["status"] in ("RUNNING", "REVIEWING", "REVISING") \
        and _executor_live(task)
    if not live:
        # 无活执行体（已暂停落 PENDING / 重启后僵尸 RUNNING / FAILED）：
        # 回队列清旧锁，attempts 归零防 max_attempts 把续跑直接终结。
        update.update({"status": "PENDING", "locked_by": None,
                       "execution_token": None, "lease_expires_at": None,
                       "attempts": 0, "error": None, "finished_at": None})
        detail = dict(((task.get("checkpoint") or {})
                       .get("progress_detail") or {}))
        if detail:
            detail["active_chapters"] = []
            detail["current_chapter_number"] = None
            update["checkpoint.progress_detail"] = detail
    res = await db.col("agent_tasks").update_one(
        {"_id": task["_id"], "status": task["status"]}, {"$set": update})
    if res.matched_count == 0:  # 状态刚变化，返回最新让前端刷新
        return await latest_detemplate(db, project_id)
    await db.log("去模板化润色",
                 f"润色任务续跑（模型：{est.get('model_name') or '自动'}，"
                 f"{'活执行体解暂停' if live else '回队列重新领取'}）",
                 project_id=project_id, task_id=task["_id"])
    fresh = await db.col("agent_tasks").find_one({"_id": task["_id"]})
    fresh["_resumed"] = True
    fresh["_executor_live"] = live
    return fresh


async def latest_detemplate(db: Database, project_id: str) -> dict | None:
    task = await db.col("agent_tasks").find_one(
        {"project_id": project_id, "task_type": "detemplate_polish"},
        sort=[("created_at", -1)])
    if task and task.get("paused"):
        # 状态文案一致：已暂停就不能还显示「并发润色中」陈旧 active。
        detail = ((task.get("checkpoint") or {}).get("progress_detail")
                  or {})
        if detail.get("active_chapters") and not _executor_live(task):
            task = {**task, "checkpoint": {**(task.get("checkpoint") or {}),
                    "progress_detail": {**detail, "active_chapters": [],
                                        "current_chapter_number": None}}}
    return task


async def _task_spent(db: Database, task_id: str) -> float:
    agg = await db.col("model_usage").aggregate([
        {"$match": {"task_id": task_id}},
        {"$group": {"_id": None, "cost": {"$sum": "$cost"}}}]).to_list(1)
    return round(agg[0]["cost"], 6) if agg else 0.0


def _opening_sample(content: str) -> str:
    sents = platform_precheck._sentences(content or "")
    return sents[0][:30] if sents else ""


def _problem_chapter_ids(chapters: list[dict], readiness: dict) -> set:
    """第二轮针对性名单：AI味最重 + 同构骨架章 + 章首雷同章。"""
    ids: set = set()
    by_number = {c.get("chapter_number"): c["_id"] for c in chapters}
    for w in (readiness.get("worst_chapters") or []):
        if (w.get("risk_score") or 0) >= 40 and w.get("chapter_number") in by_number:
            ids.add(by_number[w["chapter_number"]])
    fp = readiness.get("structure_fingerprint") or {}
    if (fp.get("same_structure_ratio") or 0) >= 0.4:
        for row in fp.get("chapters") or []:
            if row.get("full_skeleton") == fp.get("dominant_skeleton") \
                    and row.get("chapter_number") in by_number:
                ids.add(by_number[row["chapter_number"]])
    for g in (readiness.get("structure") or {}).get("opening_duplicates") or []:
        for n in g.get("chapters") or []:
            if n in by_number:
                ids.add(by_number[n])
    return ids


def _progress_percent(round_no: int, max_rounds: int, done: int,
                      total: int) -> float:
    """百分比保留一位小数：83章两轮时完成1章=0.5%，不再整数截断成0。"""
    frac = ((round_no - 1) + done / max(1, total)) / max(1, max_rounds)
    return round(min(99.0, 90 * frac), 1)


async def _heartbeat_progress(db: Database, task_id: str, detail: dict, *,
                              worker_id: str | None,
                              execution_token: str | None,
                              started_monotonic: float) -> None:
    """模型长调用期间每10秒刷新当前章已耗时，证明没卡死。"""
    try:
        while True:
            await asyncio.sleep(PROGRESS_HEARTBEAT_SECONDS)
            live = {**detail,
                    "current_elapsed_seconds": round(
                        time.monotonic() - started_monotonic, 1),
                    "heartbeat_at": now().isoformat()}
            query: dict = {"_id": task_id}
            if worker_id:
                query["locked_by"] = worker_id
            if execution_token:
                query["execution_token"] = execution_token
            await db.col("agent_tasks").update_one(
                query, {"$set": {"checkpoint.progress_detail": live,
                                 "updated_at": now()}})
    except asyncio.CancelledError:
        raise
    except Exception:  # 心跳失败不杀润色主流程
        logger.exception("detemplate progress heartbeat failed")


async def run_detemplate(db: Database, task: dict, *,
                         worker_id: str | None = None,
                         execution_token: str | None = None) -> dict:
    """批量润色执行体：checkpoint 断点续跑，暂停/取消在章间生效。"""
    from .production import _pause_if_requested, _save_checkpoint
    task_id, project_id = task["_id"], task.get("project_id")
    payload = task.get("payload") or {}
    scope = payload.get("scope") or "all"
    max_rounds = max(1, min(MAX_ROUNDS_LIMIT, int(payload.get("max_rounds") or 2)))
    cost_cap = max(0.0, float(payload.get("cost_cap") or 0))
    cp = dict(task.get("checkpoint") or {})
    cp.setdefault("stage", "detemplate")
    cp.setdefault("round", 1)
    cp.setdefault("done", {})          # {round: [chapter_id]}
    cp.setdefault("results", [])       # 每章结果留痕
    cp.setdefault("before", None)
    cp.setdefault("after_rounds", [])
    if cp["before"] is None:
        pre = await publish_precheck(db, project_id)
        cp["before"] = {"score": pre["signing_readiness"]["score"],
                        "level": pre["signing_readiness"]["level"],
                        "label": pre["signing_readiness"]["label"],
                        "score_breakdown": pre["signing_readiness"].get(
                            "score_breakdown") or []}
    call_budget = max(60, len(payload.get("chapter_ids") or []) * max_rounds * 2 + 20)
    cost_capped = False
    cp.setdefault("retry_done", False)
    while cp["round"] <= max_rounds or (
            cp["round"] == max_rounds + 1 and cp.get("retry_active")):
        round_no = cp["round"]
        chapters = select_scope(await _project_chapters(db, project_id), scope)
        if cp.get("retry_active") and round_no > max_rounds:
            failed_ids = {r["chapter_id"] for r in cp["results"]
                          if not r.get("ok")}
            ok_ids = {r["chapter_id"] for r in cp["results"] if r.get("ok")}
            chapters = [c for c in chapters
                        if c["_id"] in failed_ids - ok_ids]
            if not chapters:
                break
        elif round_no > 1:
            pre = await publish_precheck(db, project_id)
            readiness = pre["signing_readiness"]
            if readiness["level"] == "green":
                break
            problem_ids = _problem_chapter_ids(chapters, readiness)
            ok_ids = {r["chapter_id"] for r in cp["results"] if r.get("ok")}
            problem_ids |= {r["chapter_id"] for r in cp["results"]
                            if not r.get("ok")} - ok_ids
            if problem_ids:
                chapters = [c for c in chapters if c["_id"] in problem_ids]
        assignments = {a["chapter_id"]: a
                       for a in assign_variants(chapters, round_no)}
        done_ids = set(cp["done"].get(str(round_no)) or [])
        total = len(chapters)
        # 章首禁用句式预分配：并发下不靠完成顺序，每章预先拿到同开场
        # 风格组内其他章的原章首 + 已完成章章首，保证不雷同。
        done_openings = [_opening_sample(c.get("content") or "")
                         for c in chapters if c["_id"] in done_ids]
        forbidden_by_id: dict[str, list[str]] = {}
        for c in chapters:
            style = assignments[c["_id"]]["opening_style"]
            same_style = [_opening_sample(o.get("content") or "")
                          for o in chapters
                          if o["_id"] != c["_id"]
                          and assignments[o["_id"]]["opening_style"] == style]
            forbidden_by_id[c["_id"]] = (done_openings + same_style)[:12]
        # 并发受全局 worker_concurrency 约束，并封顶防模型限流
        settings = await db.get_settings()
        concurrency = max(1, min(6, int(
            settings.get("worker_concurrency") or 2)))
        semaphore = asyncio.Semaphore(concurrency)
        state_lock = asyncio.Lock()
        active: dict[str, dict] = {}
        stop_new = {"cost": False, "pause": False}

        async def _pause_requested() -> bool:
            fresh = await db.col("agent_tasks").find_one(
                {"_id": task_id},
                {"paused": 1, "cancel_requested": 1, "locked_by": 1,
                 "execution_token": 1})
            if not fresh:
                return False
            if worker_id and fresh.get("locked_by") not in (None, worker_id):
                raise LeaseLost("任务租约已转移，旧执行体中止")
            if execution_token and fresh.get("execution_token") != execution_token:
                raise LeaseLost("任务租约已转移，旧执行体中止")
            if fresh.get("cancel_requested"):
                raise TaskCancelled("用户取消任务")
            return bool(fresh.get("paused"))

        async def _save_progress(current=None, last=None):
            durations = [r["duration_seconds"] for r in cp["results"]
                         if r.get("duration_seconds")]
            avg = (round(sum(durations) / len(durations), 1)
                   if durations else None)
            remaining = total - len(done_ids)
            percent = _progress_percent(round_no, max_rounds,
                                        len(done_ids), total)
            detail = {
                "round": round_no, "max_rounds": max_rounds,
                "done_in_round": len(done_ids), "total_in_round": total,
                "remaining_in_round": remaining,
                "concurrency": concurrency,
                "active_chapters": sorted(
                    active.values(), key=lambda x: x["chapter_number"] or 0),
                "current_chapter_number": (
                    current.get("chapter_number") if current else
                    (sorted(active.values(),
                            key=lambda x: x["chapter_number"] or 0)[0]
                     ["chapter_number"] if active else None)),
                "current_chapter_title": (
                    current.get("title") or "" if current else ""),
                "current_started_at": (
                    current.get("started_at") if current else None),
                "last_chapter_number": (
                    last.get("chapter_number") if last else None),
                "last_chapter_seconds": (
                    last.get("duration_seconds") if last else None),
                "avg_chapter_seconds": avg,
                "eta_seconds": (round(avg * remaining / concurrency)
                                if avg else None),
                "percent": percent, "scope": scope, "cost_cap": cost_cap,
                "spent": await _task_spent(db, task_id),
                "before": cp["before"], "heartbeat_at": now().isoformat()}
            cp["progress_detail"] = detail
            await _save_checkpoint(
                db, task_id, cp, locked_by=worker_id,
                execution_token=execution_token, progress=percent)
            return detail

        async def _one(idx: int, chapter: dict):
            nonlocal cost_capped
            # 优雅暂停：不再在 gather 里抛 TaskPaused 取消在途 6 章，
            # 等待章直接返回、在途章跑完落版本，然后整批停在断点。
            if chapter["_id"] in done_ids or stop_new["cost"] \
                    or stop_new["pause"]:
                return
            if await _pause_requested():
                stop_new["pause"] = True
                return
            async with semaphore:
                if chapter["_id"] in done_ids or stop_new["cost"] \
                        or stop_new["pause"]:
                    return
                if await _pause_requested():
                    stop_new["pause"] = True
                    return
                if cost_cap > 0 and await _task_spent(db, task_id) >= cost_cap:
                    stop_new["cost"] = True
                    cost_capped = True
                    return
                assign = assignments[chapter["_id"]]
                neighbors = [assignments[c["_id"]]["variant"]["name"]
                             for c in chapters[max(0, idx - 1):idx + 2]
                             if c["_id"] != chapter["_id"]]
                result_row = {
                    "chapter_id": chapter["_id"],
                    "chapter_number": chapter.get("chapter_number"),
                    "round": round_no, "variant": assign["variant"]["name"],
                    "published": chapter.get("status") == "PUBLISHED"}
                started = time.monotonic()
                current = {"chapter_number": chapter.get("chapter_number"),
                           "title": chapter.get("title") or "",
                           "started_at": now().isoformat()}
                async with state_lock:
                    active[chapter["_id"]] = current
                    await _save_progress(current=current)
                heartbeat = asyncio.create_task(_heartbeat_progress(
                    db, task_id, dict(cp["progress_detail"]),
                    worker_id=worker_id, execution_token=execution_token,
                    started_monotonic=started))
                try:
                    fresh = await db.col("chapters").find_one(
                        {"_id": chapter["_id"]})
                    # 逐章重读 payload：暂停换模型后续跑/解暂停即生效，
                    # 不再被启动时快照的旧模型（如不可用的小米）锁死。
                    _t = await db.col("agent_tasks").find_one(
                        {"_id": task_id}, {"payload": 1})
                    live_model_id = ((_t or {}).get("payload") or {}).get(
                        "model_id", payload.get("model_id"))
                    attempt_no = 1
                    if cp.get("retry_active") and round_no > max_rounds:
                        attempt_no = 2
                        chain = await resolve_chain(
                            db, "detemplate_polish", project_id)
                        alternates = [c["_id"] for c in chain
                                      if c["_id"] != live_model_id]
                        if alternates:
                            live_model_id = alternates[0]
                            result_row["retry_model_id"] = live_model_id
                    try:
                        out = await asyncio.wait_for(
                            detemplate_agent(
                                db, project_id=project_id, chapter=fresh,
                                variant=assign["variant"],
                                opening_style=assign["opening_style"],
                                forbidden_openings=forbidden_by_id[chapter["_id"]],
                                neighbor_variants=neighbors, round_no=round_no,
                                task_id=task_id,
                                call_limit_override=call_budget,
                                model_id=live_model_id,
                                attempt=attempt_no),
                            timeout=CHAPTER_TIMEOUT_SECONDS)
                    except asyncio.TimeoutError:
                        raise ValueError(
                            f"单章润色超时（>{CHAPTER_TIMEOUT_SECONDS}秒），"
                            "已跳过本章继续下一章")
                    new_text = (out.get("content") or "").strip()
                    orig_words = count_cjk_words(fresh.get("content") or "")
                    new_words = count_cjk_words(new_text)
                    if not new_text or new_words < orig_words * 0.6 \
                            or new_words > orig_words * 1.45:
                        raise ValueError(
                            f"润色稿字数异常（{orig_words}→{new_words}），保留原稿")
                    before_risk = platform_precheck.analyze_ai_flavor(
                        fresh.get("content") or "")["risk_score"]
                    after_risk = platform_precheck.analyze_ai_flavor(
                        new_text)["risk_score"]
                    if after_risk > before_risk + 15:
                        raise ValueError(
                            f"润色后AI味反而升高（{before_risk}→{after_risk}），保留原稿")
                    latest = await db.col("chapter_versions").find_one(
                        {"chapter_id": chapter["_id"]},
                        sort=[("version_number", -1)])
                    new_ver_no = int((latest or {}).get("version_number")
                                     or fresh.get("version_count") or 0) + 1
                    ver = await _add_version(
                        db, chapter["_id"], project_id,
                        chapter.get("chapter_number"), new_ver_no,
                        fresh.get("title") or out.get("title") or "", new_text,
                        "detemplate_polish", task_id,
                        extra={"detemplate_round": round_no,
                               "variant": assign["variant"]["name"],
                               "opening_style": assign["opening_style"],
                               "ai_risk_before": before_risk,
                               "ai_risk_after": after_risk,
                               "source_version": fresh.get("version_count"),
                               "model_attribution": out.get("model_attribution")})
                    if ver.get("content") != new_text:
                        raise ValueError("版本号被占用，润色稿未落库，保留原稿")
                    update = {"content": new_text, "word_count": new_words,
                              "current_version_id": ver["_id"],
                              "version_count": new_ver_no,
                              "updated_at": now()}
                    if fresh.get("status") == "PUBLISHED":
                        update["platform_replace_pending"] = True
                        update["platform_replace_version"] = new_ver_no
                        result_row["needs_platform_replace"] = True
                    await db.col("chapters").update_one(
                        {"_id": chapter["_id"]}, {"$set": update})
                    result_row.update({"ok": True,
                                       "version_number": new_ver_no,
                                       "ai_risk_before": before_risk,
                                       "ai_risk_after": after_risk})
                except (TaskPaused, TaskCancelled, LeaseLost):
                    raise
                except Exception as e:  # 单章失败跳过不停批
                    logger.warning("detemplate chapter %s failed: %s",
                                   chapter.get("chapter_number"), e)
                    result_row.update({"ok": False, "error": str(e)[:300]})
                finally:
                    heartbeat.cancel()
                    try:
                        await heartbeat
                    except (asyncio.CancelledError, Exception):
                        pass
                result_row["duration_seconds"] = round(
                    time.monotonic() - started, 1)
                async with state_lock:
                    active.pop(chapter["_id"], None)
                    cp["results"].append(result_row)
                    done_ids.add(chapter["_id"])
                    cp["done"][str(round_no)] = sorted(done_ids)
                    await _save_progress(last=result_row)

        while True:
            pending = [c for c in chapters if c["_id"] not in done_ids]
            if not pending or stop_new["cost"]:
                break
            stop_new["pause"] = False
            tasks = [asyncio.create_task(_one(chapters.index(c), c))
                     for c in pending]
            try:
                await asyncio.gather(*tasks)
            except BaseException:
                for t in tasks:
                    t.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
                raise
            if not stop_new["pause"]:
                break
            if await _pause_requested():
                # 真暂停：清陈旧 active 后停断点，状态文案与实际一致
                active.clear()
                await _save_progress()
                raise TaskPaused("用户暂停任务")
            # 暂停期间已被续跑解开：继续跑剩余章，不退出执行体
        cost_capped = cost_capped or stop_new["cost"]
        # 本轮结束重跑预检对比
        pre = await publish_precheck(db, project_id)
        readiness = pre["signing_readiness"]
        cp["after_rounds"].append(
            {"round": round_no, "score": readiness["score"],
             "level": readiness["level"], "label": readiness["label"],
             "score_breakdown": readiness.get("score_breakdown") or [],
             "score_delta_breakdown": platform_precheck.compare_readiness(
                 cp["before"], readiness)})
        await _save_checkpoint(db, task_id, cp, locked_by=worker_id,
                               execution_token=execution_token)
        if cost_capped or readiness["level"] == "green":
            break
        if round_no >= max_rounds:
            # 失败章自动重试一轮并换模型（实证失败跳过7章无人再管）
            ok_ids = {r["chapter_id"] for r in cp["results"] if r.get("ok")}
            failed_ids = {r["chapter_id"] for r in cp["results"]
                          if not r.get("ok")} - ok_ids
            if failed_ids and not cp.get("retry_done"):
                cp["retry_done"] = True
                cp["retry_active"] = True
                cp["round"] = round_no + 1
                continue
            break
        cp["round"] = round_no + 1
    final = await publish_precheck(db, project_id)
    readiness = final["signing_readiness"]
    ok_rows = [r for r in cp["results"] if r.get("ok")]
    result = {
        "scope": scope, "rounds_run": len(cp["after_rounds"]),
        "before": cp["before"],
        "after": {"score": readiness["score"], "level": readiness["level"],
                  "label": readiness["label"]},
        "after_rounds": cp["after_rounds"],
        "polished_count": len({r["chapter_id"] for r in ok_rows}),
        "failed_count": len({r["chapter_id"] for r in cp["results"]
                              if not r.get("ok")}
                             - {r["chapter_id"] for r in ok_rows}),
        "recovered_count": len(
            {r["chapter_id"] for r in cp["results"] if not r.get("ok")}
            & {r["chapter_id"] for r in ok_rows}),
        "score_delta_breakdown": platform_precheck.compare_readiness(
            cp["before"], readiness),
        "needs_platform_replace": sorted({
            r["chapter_number"] for r in ok_rows
            if r.get("needs_platform_replace")}),
        "spent": await _task_spent(db, task_id), "cost_cap": cost_cap,
        "cost_capped": cost_capped,
        "reached_green": readiness["level"] == "green",
        "note": ("就绪度已绿灯（预检不承诺平台过审）"
                 if readiness["level"] == "green" else
                 "未达绿灯：已达轮次/费用上限，剩余问题见发布预检修改清单"
                 if cost_capped or len(cp["after_rounds"]) >= max_rounds else
                 "未达绿灯，见发布预检修改清单"),
    }
    cp["stage"] = "done"
    cp["result"] = result
    await _save_checkpoint(db, task_id, cp, locked_by=worker_id,
                           execution_token=execution_token,
                           progress=100, result=result)
    fresh = await db.col("agent_tasks").find_one({"_id": task_id})
    expect = {}
    if worker_id:
        expect["locked_by"] = worker_id
    if execution_token:
        expect["execution_token"] = execution_token
    if fresh and fresh.get("status") not in ("APPROVED", "FAILED"):
        await db.transition_task(
            fresh, "APPROVED",
            f"去模板化批量润色完成：就绪度 {cp['before']['score']}→"
            f"{readiness['score']}分（{readiness['label']}）",
            expect=expect or None)
    return result


async def rollback_chapter_version(db: Database, chapter_id: str,
                                   version_number: int) -> dict:
    """回滚到指定历史版本（润色不满意时恢复，历史版本不删）。"""
    chapter = await db.col("chapters").find_one({"_id": chapter_id})
    if not chapter:
        raise ValueError("章节不存在")
    ver = await db.col("chapter_versions").find_one(
        {"chapter_id": chapter_id, "version_number": int(version_number)})
    if not ver:
        raise ValueError(f"第{version_number}版不存在")
    update = {"content": ver.get("content") or "",
              "title": ver.get("title") or chapter.get("title"),
              "word_count": count_cjk_words(ver.get("content") or ""),
              "current_version_id": ver["_id"],
              "version_count": int(version_number),
              "updated_at": now()}
    if chapter.get("status") == "PUBLISHED":
        update["platform_replace_pending"] = True
        update["platform_replace_version"] = int(version_number)
    await db.col("chapters").update_one({"_id": chapter_id}, {"$set": update})
    await db.log("去模板化润色",
                 f"第{chapter.get('chapter_number')}章回滚到 v{version_number}",
                 project_id=chapter.get("project_id"))
    return await db.col("chapters").find_one({"_id": chapter_id})
