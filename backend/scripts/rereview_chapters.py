"""按最新审计规则复审 / 返工复审已完成章节（复用生产管线三路审查口径）。

- review_text: 对给定正文执行三路审查（质量 LLM+确定性、原创性 LLM+相似度、
  合规 LLM+初筛），写入 reviews / originality_checks / compliance_checks 并
  可选更新章节最新审查指针，不修改正文与章节状态。
- rereview_chapter: 读取章节当前版本正文复审（只读正文，不改版本/状态）。
- rework_chapters.py 复用它作为返工后的复审判定。

用法：
  python scripts/rereview_chapters.py --project-id proj_xxx --from-chapter 6 --to-chapter 14
"""
from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app import checks, config, production  # noqa: E402
from app.agents import (compliance_review_agent,  # noqa: E402
                        originality_review_agent, quality_review_agent)
from app.checks import normalize_risk  # noqa: E402
from app.context import build_chapter_context  # noqa: E402
from app.db import Database  # noqa: E402
from app.utils import count_cjk_words, now, shingle_hashes  # noqa: E402


async def _upsert_review_doc(db: Database, col: str, doc: dict) -> None:
    set_doc = {k: v for k, v in doc.items() if k not in ("_id", "created_at")}
    on_insert = {"_id": doc["_id"], "created_at": doc.get("created_at") or now()}
    await db.col(col).update_one(
        {"_id": doc["_id"]},
        {"$set": set_doc, "$setOnInsert": on_insert},
        upsert=True)


def _severity_counts(items: list[dict]) -> dict:
    counts = {"critical": 0, "major": 0, "minor": 0}
    for it in items or []:
        sev = it.get("severity")
        if sev in counts:
            counts[sev] += 1
    return counts


async def review_text(db: Database, project_id: str, chapter: dict, *,
                      text: str, title: str, version_number: int,
                      batch_id: str, task_id: str, round_no: int = 1,
                      review_kind: str = "rereview",
                      extra_det_issues: list[dict] | None = None,
                      update_pointer: bool = True,
                      ctx: dict | None = None, settings: dict | None = None,
                      project: dict | None = None) -> dict:
    """三路审查给定正文并落审查文档；返回判定结果。"""
    chapter_id = chapter["_id"]
    chapter_number = int(chapter.get("chapter_number") or 0)
    if not text.strip():
        return {"chapter_number": chapter_number, "chapter_id": chapter_id,
                "title": title, "error": "正文为空，无法复审"}
    if settings is None:
        settings = await db.get_settings(refresh=True)
    if project is None:
        project = await db.col("projects").find_one({"_id": project_id})
    if not project:
        return {"chapter_number": chapter_number, "chapter_id": chapter_id,
                "title": title, "error": "项目不存在"}
    if ctx is None:
        ctx = await build_chapter_context(db, project_id, chapter_number)

    pass_score = float(settings.get("quality_pass_score", 85))
    wc_min = int(settings.get("word_count_min", 2000))
    wc_max = int(settings.get("word_count_max", 6000) or 0)
    dimension_floor = float(settings["quality_dimension_floor"]
                           if settings.get("quality_dimension_floor") is not None else 50)

    # ---------- 确定性检查（与生产管线相同规则） ----------
    protected = production._protected_terms(ctx)
    heur = checks.quality_heuristics(
        text, word_count_min=wc_min, word_count_max=wc_max,
        word_count_tolerance_ratio=float(settings.get("word_count_tolerance_ratio") or 1.15),
        protected_terms=protected,
        protagonist_names=production._protagonist_names(ctx),
        include_reader_checks=True)
    dup_open = checks.check_duplicate_opening(
        text, ctx.get("previous_chapter_tail", ""),
        prev_opening=ctx.get("previous_chapter_opening", ""))
    contradictions = checks.detect_contradictions(text, ctx)
    extra_det = [dict(i) for i in (extra_det_issues or [])]
    det_issues = heur["issues"] + dup_open + contradictions + extra_det
    for _di in det_issues:
        _di.setdefault("evidence_verified", True)
        _di.setdefault("source", "deterministic")

    current_hashes = shingle_hashes(text)
    own_docs, other_docs = await production._originality_candidates(
        db, project_id, chapter_number, current_hashes)
    internal_sim = checks.originality_similarity(text, own_docs, current_hashes)
    cross_sim = checks.originality_similarity(text, other_docs, current_hashes)

    local_issues: list[dict] = []
    for _docs, _kind in ((own_docs, "项目内局部相似"), (other_docs, "跨项目局部相似")):
        for _cand in sorted(_docs, key=lambda d: -(d.get("overlap_count") or 0))[:3]:
            if not _cand.get("overlap_count"):
                continue
            _other = await db.col("chapters").find_one(
                {"_id": _cand.get("chapter_id")}, {"content": 1})
            if not _other or not _other.get("content"):
                continue
            _loc = checks.local_similarity(text, _other["content"])
            if _loc["longest_run"] >= 120 or _loc["window_peak"] >= 0.8:
                local_issues.append({
                    "type": _kind, "severity": "major",
                    "evidence": (f"与第{_cand.get('chapter_number')}章局部高度相似："
                                 f"最长连续重合 {_loc['longest_run']} 字，"
                                 f"滑窗峰值 {_loc['window_peak']}"),
                    "location": "局部段落", "evidence_verified": True,
                    "source": "deterministic",
                    "suggestion": "改写局部照抄/高度相似段落"})
    pre_hits = checks.compliance_prefilter(text)

    # ---------- 三路 LLM 审查并行 ----------
    leg_timeout = max(60, int(settings.get("task_timeout_seconds") or 3600) * 4 // 5)

    async def _leg(coro):
        return await asyncio.wait_for(coro, timeout=leg_timeout)

    q_res, o_res, c_res = await asyncio.gather(
        _leg(quality_review_agent(
            db, ctx, text, title, task_id=task_id, round_no=round_no,
            version_number=version_number)),
        _leg(originality_review_agent(
            db, ctx, text, task_id=task_id, round_no=round_no,
            version_number=version_number,
            compare_docs=internal_sim["top"] + cross_sim["top"])),
        _leg(compliance_review_agent(
            db, ctx, text, task_id=task_id, round_no=round_no,
            version_number=version_number, prefilter_hits=pre_hits)),
        return_exceptions=True)

    errors = []
    if isinstance(q_res, Exception):
        errors.append(f"质量审查失败：{q_res}")
    if isinstance(o_res, Exception):
        errors.append(f"原创性审查失败：{o_res}")
    if isinstance(c_res, Exception):
        errors.append(f"合规审查失败：{c_res}")
    if errors:
        return {"chapter_number": chapter_number, "chapter_id": chapter_id,
                "title": title, "version_number": version_number,
                "word_count": count_cjk_words(text), "error": "；".join(errors)}

    created_at = now()
    prefix = "【新审计规则返工复审】" if review_kind == "rework" else "【新审计规则复审】"
    common = {
        "project_id": project_id, "chapter_id": chapter_id,
        "chapter_number": chapter_number, "task_id": task_id,
        "version_number": version_number, "round": round_no,
        "review_kind": review_kind, "rereview_batch": batch_id,
        "rereview_rules": "stage2-audit",
    }

    # ---------- 质量 ----------
    q = q_res
    issues = checks.merge_issues(
        det_issues, checks.verify_evidence(q["issues"], text))
    q_eval = production.evaluate_quality(
        scores=q["scores"], total=q["llm_total"], pass_score=pass_score,
        issues=issues, det_issues=det_issues, dimension_floor=dimension_floor)
    if q_eval["passed"] and hasattr(production, "downgrade_passed_majors"):
        # 与生产管线同口径：总分达标且无 critical 时 LLM major 降 minor 留痕
        issues = production.downgrade_passed_majors(issues, det_issues)
    rev_id = production._det_id("rev_rr_", batch_id, chapter_number, version_number)
    review_doc = {
        "_id": rev_id,
        **common,
        "source": "llm+deterministic",
        "scores": q["scores"], "total": q["llm_total"], "passed": q_eval["passed"],
        "issues": issues, "deterministic_issues": det_issues,
        "hard_rule_failed": q_eval["hard_rule_failed"],
        "downgraded_major_count": sum(1 for i in issues if i.get("downgraded")),
        "rule_evaluation": q_eval,
        "summary": prefix + (q["summary"] or ""),
        "coverage": q.get("coverage"),
        "dimension_floor": q_eval["dimension_floor"],
        "low_dimensions": q_eval["low_dimensions"],
        "model": {"model_config_id": (q.get("llm") or {}).get("model_config_id"),
                  "model_name": (q.get("llm") or {}).get("model_name"),
                  "call_id": (q.get("llm") or {}).get("call_id")},
        "created_at": created_at,
    }
    await _upsert_review_doc(db, "reviews", review_doc)

    # ---------- 原创性 ----------
    o = o_res
    o_issues = checks.verify_evidence(list(o["issues"]), text)
    o_issues.extend(local_issues)
    for d in heur["duplicate_paragraphs"]:
        o_issues.append({"type": "项目内重复", "severity": "major",
                         "evidence": d["evidence"], "evidence_verified": True,
                         "source": "deterministic",
                         "suggestion": "删除或改写重复段落"})
    for s_ in internal_sim["top"][:2]:
        if s_["score"] >= float(settings.get("originality_internal_threshold", 0.55)):
            o_issues.append({"type": "项目内章节相似", "severity": "major",
                             "evidence": f"与第{s_['chapter_number']}章《{s_['title']}》8-gram 重合度 {s_['score']}",
                             "suggestion": "改写高度相似片段"})
    for s_ in cross_sim["top"][:2]:
        if s_["score"] >= float(settings.get("originality_cross_threshold", 0.55)):
            o_issues.append({"type": "跨项目相似", "severity": "major",
                             "evidence": f"与其他项目章节 8-gram 重合度 {s_['score']}",
                             "suggestion": "核实是否为过度借鉴并改写"})
    o_eval = production.evaluate_originality(
        risk_level=o.get("risk_level", "低"), issues=o_issues,
        internal_max_score=internal_sim["max_score"],
        cross_max_score=cross_sim["max_score"],
        internal_threshold=float(settings.get("originality_internal_threshold", 0.55)),
        cross_threshold=float(settings.get("originality_cross_threshold", 0.55)))
    orig_id = production._det_id("orig_rr_", batch_id, chapter_number, version_number)
    orig_doc = {
        "_id": orig_id,
        **common,
        "internal_similarity": internal_sim, "cross_similarity": cross_sim,
        "duplicate_paragraphs": heur["duplicate_paragraphs"],
        "risk_level": o.get("risk_level", "低"),
        "issues": o_issues, "similarities": o.get("similarities", []),
        "passed": o_eval["passed"], "rule_evaluation": o_eval,
        "coverage": o.get("coverage"),
        "notes": "本检测基于 8-gram 片段重合与模型审查，仅用于风险提示，不构成绝对原创证明。",
        "summary": prefix + (o.get("summary") or ""),
        "created_at": created_at,
    }
    await _upsert_review_doc(db, "originality_checks", orig_doc)

    # ---------- 合规 ----------
    c = c_res
    violations = checks.merge_issues(
        checks.verify_evidence(c["violations"], text), pre_hits)
    c_hard = (not c["passed"]) or normalize_risk(c.get("risk_level")) == "高" or any(
        v.get("severity") in ("critical", "major")
        and v.get("evidence_verified") is not False
        for v in violations if v not in pre_hits)
    c_passed = not c_hard
    comp_id = production._det_id("comp_rr_", batch_id, chapter_number, version_number)
    comp_doc = {
        "_id": comp_id,
        **common,
        "passed": c_passed, "risk_level": c.get("risk_level", "低"),
        "violations": violations, "prefilter_hits": pre_hits,
        "summary": prefix + (c.get("summary") or ""),
        "coverage": c.get("coverage"),
        "resolution": None, "created_at": created_at,
    }
    await _upsert_review_doc(db, "compliance_checks", comp_doc)

    all_passed = bool(q_eval["passed"] and o_eval["passed"] and c_passed)
    if update_pointer:
        review_ids = [r["_id"] async for r in db.col("reviews").find(
            {"chapter_id": chapter_id}).sort("created_at", 1)]
        await db.col("chapters").update_one(
            {"_id": chapter_id},
            {"$set": {
                "review_ids": review_ids,
                "originality_check_id": orig_id,
                "compliance_check_id": comp_id,
                "rereview_batch": batch_id,
                "rereview_at": created_at,
                "rereview_rules": "stage2-audit",
                "rereview_passed": all_passed,
                "rereview_quality_score": q["llm_total"],
                "updated_at": created_at,
            }})
        await db.log(
            "rereview",
            (f"第{chapter_number}章新规则复审完成：质量 {q['llm_total']} 分"
             f"（{'通过' if q_eval['passed'] else '不通过'}）、原创性"
             f"{'通过' if o_eval['passed'] else '不通过'}、合规"
             f"{'通过' if c_passed else '不通过'}"),
            level="INFO" if all_passed else "WARNING",
            project_id=project_id, chapter_number=chapter_number,
            batch_id=batch_id)

    return {
        "chapter_number": chapter_number,
        "chapter_id": chapter_id,
        "title": title,
        "version_number": version_number,
        "word_count": count_cjk_words(text),
        "all_passed": all_passed,
        "quality": {
            "passed": q_eval["passed"],
            "total": q["llm_total"],
            "scores": q["scores"],
            "hard_rule_failed": q_eval["hard_rule_failed"],
            "major_cap_fail": q_eval.get("major_cap_fail"),
            "minor_cap_fail": q_eval.get("minor_cap_fail"),
            "low_dimensions": q_eval.get("low_dimensions"),
            "evidenced_major_count": q_eval.get("evidenced_major_count"),
            "minor_count": q_eval.get("minor_count"),
            "severity_counts": _severity_counts(issues),
            "issues": issues,
            "summary": q.get("summary", ""),
        },
        "originality": {
            "passed": o_eval["passed"],
            "risk_level": o.get("risk_level"),
            "internal_max_score": internal_sim["max_score"],
            "cross_max_score": cross_sim["max_score"],
            "rule_evaluation": o_eval,
            "severity_counts": _severity_counts(o_issues),
            "issues": o_issues,
            "summary": o.get("summary", ""),
        },
        "compliance": {
            "passed": c_passed,
            "risk_level": c.get("risk_level"),
            "severity_counts": _severity_counts(violations),
            "violations": violations,
            "summary": c.get("summary", ""),
        },
        "review_ids": {"review": rev_id, "originality": orig_id, "compliance": comp_id},
    }


async def rereview_chapter(db: Database, project_id: str, chapter_number: int,
                           batch_id: str, task_id: str) -> dict:
    chapter = await db.col("chapters").find_one(
        {"project_id": project_id, "chapter_number": chapter_number})
    if not chapter:
        return {"chapter_number": chapter_number, "error": "章节不存在"}
    ver_no = int(chapter.get("version_count") or 1)
    ver = await db.col("chapter_versions").find_one(
        {"chapter_id": chapter["_id"], "version_number": ver_no})
    text = (ver or {}).get("content") or chapter.get("content") or ""
    title = (ver or {}).get("title") or chapter.get("title") or f"第{chapter_number}章"
    if not text.strip():
        return {"chapter_number": chapter_number, "chapter_id": chapter["_id"],
                "title": title, "error": "正文为空，无法复审"}
    return await review_text(
        db, project_id, chapter, text=text, title=title, version_number=ver_no,
        batch_id=batch_id, task_id=task_id, round_no=1,
        review_kind="rereview", update_pointer=True)


async def main_async(args) -> int:
    db = Database(config.MONGODB_URI, config.DB_NAME)
    if not await db.ping():
        print("MongoDB 不可用", file=sys.stderr)
        await db.close()
        return 2
    batch_id = args.batch or f"rr_{now().strftime('%Y%m%d_%H%M%S')}"
    task_id = f"rereview_{batch_id}"
    out_path = Path(args.output) if args.output else (
        config.DATA_DIR / f"rereview_{batch_id}.json")
    results = []
    try:
        for n in range(args.from_chapter, args.to_chapter + 1):
            print(f"[复审] 第{n}章开始（batch={batch_id}）...", flush=True)
            try:
                res = await rereview_chapter(db, args.project_id, n, batch_id, task_id)
            except Exception as e:  # noqa: BLE001 - 单章失败不阻断其余章节
                res = {"chapter_number": n, "error": f"{type(e).__name__}: {e}"}
            results.append(res)
            if res.get("error"):
                print(f"[复审] 第{n}章失败：{res['error']}", flush=True)
            else:
                print(
                    f"[复审] 第{n}章完成：质量 {res['quality']['total']} 分/"
                    f"{'通过' if res['quality']['passed'] else '不通过'}，"
                    f"原创性 {'通过' if res['originality']['passed'] else '不通过'}，"
                    f"合规 {'通过' if res['compliance']['passed'] else '不通过'}，"
                    f"总结论 {'通过' if res['all_passed'] else '不通过'}", flush=True)
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_text(json.dumps({
                "batch_id": batch_id, "project_id": args.project_id,
                "from_chapter": args.from_chapter, "to_chapter": args.to_chapter,
                "generated_at": str(now()), "results": results,
            }, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
    finally:
        await db.close()
    print(f"[复审] 完成，结果文件：{out_path}", flush=True)
    return 0


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--project-id", required=True)
    parser.add_argument("--from-chapter", type=int, default=6)
    parser.add_argument("--to-chapter", type=int, default=14)
    parser.add_argument("--batch", default="")
    parser.add_argument("--output", default="")
    args = parser.parse_args()
    return asyncio.run(main_async(args))


if __name__ == "__main__":
    raise SystemExit(main())
