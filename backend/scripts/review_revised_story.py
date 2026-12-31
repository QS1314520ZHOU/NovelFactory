"""复审定稿版本。用法 python scripts/review_revised_story.py STORY_ID"""
import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app import config, checks
from app.db import Database
from app.short_story import (quality_review_short, originality_review_short,
    compliance_review_short, _originality_for_short, compute_quality_metrics,
    build_submission_package, normalize_review_entry)
from app.production import evaluate_quality, evaluate_originality
from app.utils import now


async def main(sid):
    db = Database(config.MONGODB_URI, config.DB_NAME)
    try:
        s = await db.col("short_stories").find_one({"_id": sid})
        if not s or s.get("active_task_id"):
            raise ValueError("故事不存在或正在运行")
        text, ver = s["content"], s["current_version_number"]
        settings = await db.get_settings()
        outline, card = s.get("outline") or [], s.get("setting_card") or {}
        orig = await _originality_for_short(db, s, text, settings)
        hits = checks.compliance_prefilter(text)
        q, o, c = await asyncio.gather(
            quality_review_short(db, s, outline, card, text, task_id=None,
                                 round_no=1, version_number=ver),
            originality_review_short(db, s, outline, card, text, task_id=None,
                round_no=1, version_number=ver, compare_docs=orig["compare_docs"]),
            compliance_review_short(db, s, outline, card, text, task_id=None,
                round_no=1, version_number=ver, prefilter_hits=hits))
        issues = checks.verify_evidence(q["issues"], text)
        score = float(settings.get("short_story_pass_score") or 88)
        qe = evaluate_quality(scores=q["scores"], total=q["llm_total"],
            pass_score=score, issues=issues, det_issues=[],
            dimension_floor=float(settings.get("quality_dimension_floor") or 50))
        oi = checks.merge_issues(orig["issues"], checks.verify_evidence(o["issues"], text))
        op = evaluate_originality(risk_level=o.get("risk_level", "低"), issues=oi,
            internal_max_score=orig["story_similarity"]["max_score"],
            cross_max_score=orig["chapter_similarity"]["max_score"],
            internal_threshold=float(settings.get("originality_internal_threshold", .55)),
            cross_threshold=float(settings.get("originality_cross_threshold", .55)))["passed"]
        violations = checks.merge_issues(checks.verify_evidence(c["violations"], text), hits)
        cp = checks.normalize_risk(c.get("risk_level")) != "高" and not any(
            x.get("severity") in ("critical", "major") and
            x.get("evidence_verified") is not False for x in violations if x not in hits)
        metrics = compute_quality_metrics(text, outline, q["scores"], [], all_issues=issues,
            originality_issues=oi, violations=violations, target_tier=s.get("target_tier"),
            target_words=int(s.get("target_words") or 12000), compliance_passed=cp,
            originality_passed=op, pass_score=score)
        passed = bool(qe["passed"] and op and cp and metrics["passed_submission_line"])
        review = normalize_review_entry({"task_id": None, "round": 1,
            "version_number": ver, "source": "llm+deterministic", "passed": passed,
            "quality": {"scores": q["scores"], "total": q["llm_total"],
                        "passed": qe["passed"], "issues": issues, "summary": q["summary"]},
            "originality": {"passed": op, "issues": oi, "risk_level": o.get("risk_level")},
            "compliance": {"passed": cp, "violations": violations,
                           "risk_level": c.get("risk_level")},
            "metrics": metrics, "submission_quality": metrics, "created_at": now()})
        status = "ready" if passed else "eliminated"
        flags = [] if passed else ["复审未通过，需继续修改"]
        package = build_submission_package({**s, "status": status,
            "submission_quality": metrics, "risk_flags": flags}, text)
        result = await db.col("short_stories").update_one(
            {"_id": sid, "current_version_number": ver, "content": text,
             "active_task_id": {"$in": [None, ""]}},
            {"$set": {"status": status, "submission_quality": metrics,
                      "submission_package": package, "risk_flags": flags,
                      "updated_at": now()}, "$push": {"reviews": review}})
        if not result.matched_count:
            raise ValueError("故事已变更，未写入复审结果")
        print("复审", metrics["submission_score"], "状态", status)
    finally:
        await db.close()


if __name__ == "__main__":
    asyncio.run(main(sys.argv[1]))
