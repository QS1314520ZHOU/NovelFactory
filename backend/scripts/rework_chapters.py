# -*- coding: utf-8 -*-
"""按新审计规则返工已归档章节：应用修订稿 -> 三路复审（返工口径）-> 通过后落新版本/记忆/归档。

- 不自动放宽任何审查规则；复用 rereview_chapters.review_text（与生产审查同口径）。
- 只有三路审查全部通过才提交新版本、更新章节指针与记忆、写入归档 md；
  失败只写审查记录与结果 JSON，不改正文/版本/记忆。
- 返工审查额外确定性检查：上一轮 major 证据原文仍留在新稿（返工未关闭）、
  新旧稿 Jaccard >= 0.985（返工无效）。

用法：
  python scripts/rework_chapters.py --project-id proj_xxx --chapters 8,11,12,13 \
      --drafts-dir <dir> --batch rw_stage2_20261230 --apply
drafts-dir 下 ch{n}.txt 为完整修订正文，ch{n}.title.txt 为标题。
"""
from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import rereview_chapters  # noqa: E402
from app import config, production  # noqa: E402
from app.agents import memory_agent  # noqa: E402
from app.context import build_chapter_context  # noqa: E402
from app.db import Database  # noqa: E402
from app.utils import count_cjk_words, now, shingle_hashes  # noqa: E402


async def _old_major_issues(db: Database, chapter_id: str) -> list[dict]:
    rev = await db.col("reviews").find_one(
        {"chapter_id": chapter_id, "review_kind": "rereview"},
        sort=[("created_at", -1)])
    if not rev:
        return []
    return [i for i in (rev.get("issues") or [])
            if i.get("severity") in ("critical", "major")]


def _rework_det_issues(old_text: str, new_text: str, old_issues: list[dict]) -> list[dict]:
    det: list[dict] = []
    old_h = set(shingle_hashes(old_text))
    new_h = set(shingle_hashes(new_text))
    sim = len(old_h & new_h) / len(old_h | new_h) if (old_h | new_h) else 1.0
    if sim >= 0.985:
        det.append({"type": "返工无效", "severity": "major",
                    "evidence": f"修订稿与返工前正文相似度 {sim:.3f}，几乎未修改",
                    "location": "全章", "evidence_verified": True, "source": "deterministic",
                    "suggestion": "请实质修改审稿指出的问题，不要原样交回"})
    for it in old_issues:
        probe = str(it.get("evidence") or "").strip()
        if len(probe) >= 6 and probe in new_text:
            det.append({"type": "返工未关闭", "severity": "major",
                        "evidence": probe[:100], "location": it.get("location", ""),
                        "evidence_verified": True, "source": "deterministic",
                        "suggestion": f"上一轮问题（{it.get('type')}）原文仍在修订稿中，请逐条关闭：{it.get('suggestion', '')}"})
    return det[:10]


async def _commit(db: Database, project: dict, chapter: dict, *, title: str, text: str,
                  next_ver: int, old_ver: int, task_id: str, batch_id: str,
                  round_no: int, res: dict, old_issues: list[dict],
                  project_id: str, chapter_number: int) -> dict:
    chapter_id = chapter["_id"]
    ver = await production._add_version(
        db, chapter_id, project_id, chapter_number, next_ver, title, text,
        "final", task_id,
        extra={"round": round_no, "rework_batch": batch_id,
               "rework_from_version": old_ver,
               "addressed_issues": [{"type": i.get("type"), "severity": i.get("severity"),
                                      "evidence": i.get("evidence"),
                                      "suggestion": i.get("suggestion")}
                                     for i in old_issues],
               "review_ids": res.get("review_ids") or {}})
    if ver.get("content") != text:
        raise RuntimeError(f"v{next_ver} 已存在且内容不一致，拒绝冒充")
    await db.col("chapter_versions").update_one(
        {"_id": ver["_id"]},
        {"$set": {"is_final": True, "final_at": now()}})
    await db.col("chapter_versions").update_many(
        {"chapter_id": chapter_id, "version_number": {"$ne": next_ver}},
        {"$set": {"is_final": False}})
    archive_path = production._archive_markdown(
        config.ARCHIVE_DIR, project, chapter_number, next_ver, title, text)

    # 记忆更新：新版本单独提取，保留旧记忆，后续章节上下文取最新版本
    ctx = await build_chapter_context(db, project_id, chapter_number)
    mem = await memory_agent(db, ctx, text, title, task_id=task_id)
    latest_mem = await db.col("story_memories").find_one(
        {"project_id": project_id, "chapter_number": chapter_number},
        sort=[("version", -1)])
    mem_version = int((latest_mem or {}).get("version") or 0) + 1
    mem_doc = {
        "_id": production._det_id("mem_", project_id, chapter_number, next_ver),
        "project_id": project_id, "chapter_id": chapter_id,
        "chapter_number": chapter_number, "version": mem_version,
        "source_chapter": chapter_number, "source_version": next_ver,
        "task_id": task_id, "rework_batch": batch_id,
        "summary": mem.get("summary", ""), "facts": mem.get("facts", []),
        "characters_appearing": mem.get("characters_appearing", []),
        "events": mem.get("events", []),
        "character_changes": mem.get("character_changes", []),
        "timeline": mem.get("timeline", []),
        "foreshadow_changes": mem.get("foreshadow_changes", []),
        "new_characters": mem.get("new_characters", []),
        "unresolved_conflicts": mem.get("unresolved_conflicts", []),
        "coverage": mem.get("coverage"), "created_at": now(),
    }
    await db.col("story_memories").insert_one(mem_doc)
    fact_recs = [{"fact": str(f), "chapter": chapter_number}
                 for f in mem.get("facts", []) or [] if str(f).strip()]
    if fact_recs:
        await db.col("story_bibles").update_one(
            {"project_id": project_id},
            {"$addToSet": {"facts": {"$each": [r["fact"] for r in fact_recs]},
                           "fact_records": {"$each": fact_recs}},
             "$set": {"updated_at": now()}})

    created_at = now()
    review_ids = [r["_id"] async for r in db.col("reviews").find(
        {"chapter_id": chapter_id}).sort("created_at", 1)]
    update_set = {
        "title": title, "content": text, "summary": mem.get("summary", ""),
        "word_count": count_cjk_words(text),
        "current_version_id": ver["_id"], "version_count": next_ver,
        "characters": mem.get("characters_appearing", []),
        "events": mem.get("events", []),
        "character_changes": mem.get("character_changes", []),
        "timeline_changes": mem.get("timeline", []),
        "foreshadow_changes": mem.get("foreshadow_changes", []),
        "review_ids": review_ids,
        "originality_check_id": (res.get("review_ids") or {}).get("originality"),
        "compliance_check_id": (res.get("review_ids") or {}).get("compliance"),
        "shingle_hashes": shingle_hashes(text), "shingle_backfilled": True,
        "archive_path": archive_path, "archived_at": created_at,
        "rereview_batch": batch_id, "rereview_at": created_at,
        "rereview_rules": "stage2-audit",
        "rereview_passed": True,
        "rereview_quality_score": res["quality"]["total"],
        "rework_batch": batch_id, "rework_round": round_no,
        "rework_passed": True, "rework_quality_score": res["quality"]["total"],
        "stats": {"total_score": res["quality"]["total"],
                  "scores": res["quality"].get("scores"),
                  "rework_count": round_no, "rounds": round_no},
        "updated_at": created_at,
    }
    await db.col("chapters").update_one({"_id": chapter_id}, {"$set": update_set})
    await db.log(
        "章节返工",
        f"第{chapter_number}章按新审计规则返工复审通过（v{old_ver}→v{next_ver}，"
        f"质量 {res['quality']['total']} 分，原创性/合规通过），已归档并更新记忆",
        level="INFO", project_id=project_id, chapter_number=chapter_number,
        batch_id=batch_id)
    return {"version_number": next_ver, "version_id": ver["_id"],
            "archive_path": archive_path, "memory_version": mem_version,
            "review_ids": res.get("review_ids")}


async def main_async(args) -> int:
    db = Database(config.MONGODB_URI, config.DB_NAME)
    if not await db.ping():
        print("MongoDB 不可用", file=sys.stderr)
        await db.close()
        return 2
    project = await db.col("projects").find_one({"_id": args.project_id})
    if not project:
        print("项目不存在", file=sys.stderr)
        await db.close()
        return 2
    draft_dir = Path(args.drafts_dir)
    batch_id = args.batch or f"rw_{now().strftime('%Y%m%d_%H%M%S')}"
    task_id = f"rework_{batch_id}"
    out_path = Path(args.output) if args.output else (
        config.DATA_DIR / f"rework_{batch_id}.json")
    chapters = [int(x) for x in str(args.chapters).split(",") if x.strip()]
    results = []
    try:
        for n in chapters:
            chapter = await db.col("chapters").find_one(
                {"project_id": args.project_id, "chapter_number": n})
            if not chapter:
                results.append({"chapter_number": n, "error": "章节不存在"})
                continue
            old_ver = int(chapter.get("version_count") or 1)
            next_ver = old_ver + 1
            existing_ver = await db.col("chapter_versions").find_one(
                {"chapter_id": chapter["_id"], "version_number": next_ver})
            if existing_ver:
                results.append({"chapter_number": n, "error": f"v{next_ver} 已存在，需人工核对"})
                continue
            old_v = await db.col("chapter_versions").find_one(
                {"chapter_id": chapter["_id"], "version_number": old_ver})
            old_text = (old_v or {}).get("content") or ""
            text = (draft_dir / f"ch{n}.txt").read_text(encoding="utf-8")
            title = (draft_dir / f"ch{n}.title.txt").read_text(encoding="utf-8").strip() \
                or (old_v or {}).get("title") or f"第{n}章"
            if not text.strip():
                results.append({"chapter_number": n, "error": "修订稿为空"})
                continue
            print(f"[返工] 第{n}章开始复审（v{old_ver}→v{next_ver}，batch={batch_id}）...", flush=True)
            old_issues = await _old_major_issues(db, chapter["_id"])
            extra = _rework_det_issues(old_text, text, old_issues)
            try:
                res = await rereview_chapters.review_text(
                    db, args.project_id, chapter, text=text, title=title,
                    version_number=next_ver, batch_id=batch_id, task_id=task_id,
                    round_no=args.round, review_kind="rework",
                    extra_det_issues=extra, update_pointer=False)
            except Exception as e:  # noqa: BLE001
                res = {"chapter_number": n, "error": f"{type(e).__name__}: {e}"}
            if res.get("error"):
                print(f"[返工] 第{n}章复审失败：{res['error']}", flush=True)
            else:
                print(
                    f"[返工] 第{n}章复审：质量 {res['quality']['total']} 分/"
                    f"{'通过' if res['quality']['passed'] else '不通过'}，"
                    f"原创性 {'通过' if res['originality']['passed'] else '不通过'}，"
                    f"合规 {'通过' if res['compliance']['passed'] else '不通过'}，"
                    f"总结论 {'通过' if res['all_passed'] else '不通过'}", flush=True)
                if res["all_passed"] and args.apply:
                    commit = await _commit(
                        db, project, chapter, title=title, text=text,
                        next_ver=next_ver, old_ver=old_ver, task_id=task_id,
                        batch_id=batch_id, round_no=args.round, res=res,
                        old_issues=old_issues, project_id=args.project_id,
                        chapter_number=n)
                    res["committed"] = commit
                    print(f"[返工] 第{n}章已提交 v{next_ver}，归档：{commit['archive_path']}", flush=True)
                elif not res["all_passed"]:
                    for i in (res["quality"].get("issues") or []):
                        if i.get("severity") in ("critical", "major"):
                            print(f"   - {i.get('type')} :: {str(i.get('evidence'))[:90]}", flush=True)
            results.append(res)
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_text(json.dumps({
                "batch_id": batch_id, "project_id": args.project_id,
                "chapters": chapters, "apply": bool(args.apply),
                "generated_at": str(now()), "results": results,
            }, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
    finally:
        await db.close()
    print(f"[返工] 完成，结果文件：{out_path}", flush=True)
    return 0


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--project-id", required=True)
    parser.add_argument("--chapters", required=True)
    parser.add_argument("--drafts-dir", required=True)
    parser.add_argument("--batch", default="")
    parser.add_argument("--output", default="")
    parser.add_argument("--round", type=int, default=1)
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    return asyncio.run(main_async(args))


if __name__ == "__main__":
    raise SystemExit(main())
