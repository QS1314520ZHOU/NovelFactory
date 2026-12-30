"""按目标章数重规划长篇分卷（AI 生成 → 校验 1..N 连续覆盖 → 写回大纲与项目分卷）。

解决目标章数调大（如 1558 章）后旧大纲/分卷只覆盖到 300 章、以及项目被标记
人工分卷导致无法自动同步的问题。只改大纲的分卷/节奏/主线/支线字段与项目分卷，
不改已写章节正文、版本、记忆与发布状态。

用法：
  python scripts/replan_long_volumes.py --project-id proj_xxx --target-chapters 1558 [--apply]
"""
from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app import config  # noqa: E402
from app.db import Database  # noqa: E402
from app.llm import call_json  # noqa: E402
from app.utils import now, safe_json_dumps  # noqa: E402
from app.volumes import parse_chapter_range, validate_volumes, volumes_from_plan  # noqa: E402


def _validate_volume_plan(raw, target: int) -> tuple[list[dict], list[str]]:
    errors: list[str] = []
    if not isinstance(raw, list):
        return [], ["volume_plan 必须是数组"]
    if len(raw) < 18 or len(raw) > 40:
        errors.append(f"volume_plan 卷数应 18-40 卷，当前 {len(raw)} 卷")
    out: list[dict] = []
    expected_start = 1
    for idx, entry in enumerate(raw):
        if not isinstance(entry, dict):
            errors.append(f"第{idx + 1}项不是对象")
            continue
        title = str(entry.get("title") or "").strip()
        summary = str(entry.get("summary") or "").strip()
        if not title:
            errors.append(f"第{idx + 1}卷缺少卷名")
        if len(summary) < 20:
            errors.append(f"第{idx + 1}卷简介过短（需>=20字，当前{len(summary)}）")
        start, end = parse_chapter_range(entry.get("chapters"))
        if start is None or end is None:
            errors.append(f"第{idx + 1}卷章节范围无法解析：{entry.get('chapters')!r}")
            continue
        if start != expected_start:
            errors.append(f"第{idx + 1}卷应从第{expected_start}章开始，实际 {entry.get('chapters')}")
        if end < start:
            errors.append(f"第{idx + 1}卷结束章小于起始章")
        span = end - start + 1
        if span < 28 or span > 90:
            errors.append(f"第{idx + 1}卷跨度 {span} 章，应在 28-90 章之间")
        out.append({"volume": idx + 1, "title": title, "chapters": f"{start}-{end}",
                    "summary": summary})
        expected_start = end + 1
    if expected_start != target + 1:
        errors.append(f"分卷未连续覆盖到第{target}章，最后结束于第{expected_start - 1}章")
    if out and out[-1]["chapters"].split("-")[1] != str(target):
        errors.append(f"最后一卷必须结束于第{target}章")
    return out, errors


def _validate_main_arc(raw, target: int) -> tuple[dict, list[str]]:
    errors: list[str] = []
    if not isinstance(raw, dict):
        return {}, ["main_arc 必须是对象"]
    stages = raw.get("stages")
    if not isinstance(stages, list) or len(stages) < 3:
        errors.append("main_arc.stages 至少 3 个阶段")
        return raw, errors
    prev_end = 0
    for i, st in enumerate(stages):
        if not isinstance(st, dict):
            errors.append(f"main_arc 第{i + 1}阶段格式错误")
            continue
        start, end = parse_chapter_range(st.get("chapters"))
        if start is None or end is None:
            errors.append(f"main_arc 第{i + 1}阶段章节范围无法解析：{st.get('chapters')!r}")
            continue
        if start != prev_end + 1:
            errors.append(f"main_arc 第{i + 1}阶段应从第{prev_end + 1}章开始")
        prev_end = end
    if prev_end != target:
        errors.append(f"main_arc.stages 应覆盖到第{target}章，当前到第{prev_end}章")
    return raw, errors


async def generate_plan(db: Database, project: dict, bible: dict, target: int) -> dict:
    plan = bible.get("plan") or {}
    chars = [{"name": c.get("name"), "role": c.get("role"),
              "motivation": c.get("motivation") or "", "identity": c.get("identity") or ""}
             async for c in db.col("characters").find({"project_id": project["_id"]})]
    old_volumes = plan.get("volume_plan") or []
    context = (
        f"作品名：{project.get('name')}\n题材：{project.get('genre')}\n简介：{project.get('description')}\n"
        f"目标章数：{target}\n"
        f"核心定位：{plan.get('core_positioning', '')}\n"
        f"核心冲突：{plan.get('core_conflict', '')}\n"
        f"故事方向：{plan.get('story_direction', '')}\n"
        f"开篇钩子：{plan.get('opening_hook', '')}\n"
        f"主要人物：{safe_json_dumps(chars, ensure_ascii=False)}\n"
        f"世界观：{safe_json_dumps({k: bible.get(k) for k in ('world_background', 'power_system', 'organizations', 'locations')}, ensure_ascii=False)[:1800]}\n"
        f"旧分卷（仅覆盖 300 章，需大幅扩写，不要照搬结局）：{safe_json_dumps(old_volumes, ensure_ascii=False)}\n"
        f"已写章节提示：第1-14章已完成，包括飞剑维修抽成、外门贪腐、前任掌门沈清和旧账等早期情节，"
        f"第一卷 1-60 章《账房崛起》保持这一阶段方向。"
    )

    sys1 = (
        "你是长篇网文总编，负责为一部 1558 章的超长篇连载重做分卷规划。"
        "只输出一个严格合法的 JSON 对象，字段："
        '{"pacing_strategy":str,"total_outline":str,'
        '"volume_plan":[{"volume":int,"title":str,"chapters":"a-b","summary":str}]}。'
        f"硬性要求：\n"
        f"1) 必须规划 24-32 卷，所有卷的章节范围从 1 到 {target} 严格连续、无缺口、无重叠、无颠倒；"
        f"每卷 40-70 章（第一卷固定 1-60 章《账房崛起》）。\n"
        "2) 每卷是一个完整的小阶段：有自己的核心事件、冲突升级、阶段高潮和结尾钩子；"
        "卷名 2-8 字有记忆点，简介 60-120 字写清本卷主线与推进，不要空话套话。\n"
        "3) 这是 1558 章长篇，绝不能烂尾、不能提前收束："
        "前 1/4 立足青云宗与周边修真界，稳扎稳打开拓经营与规则；"
        "中段升级到修真界商会/财阀战争、正魔博弈、上古天道账簿与因果规矩之谜、跨界/上古遗迹与更高层势力；"
        "后 1/5 才逐步揭开系统与天道真相、直面终局大敌、重塑天地灵石与因果规则；"
        "最后 3 卷集中收束所有主线伏笔并给出完整、热血、有余韵的结局，最终卷至少 60 章，不得仓促。\n"
        "4) 冲突与地图逐卷升级，避免同一套路反复（贪腐→经营→规则→势力博弈→因果天道），"
        "不要引入后立刻丢弃的临时设定；新人物/新势力要服务于长线主线。\n"
        "5) 保留原有主角林知遥、青云宗、报销系统、苏鹧鸪、裴砚秋、燕小满、闻人策、谷满仓、金万枢、"
        "万宝阁、魔尊慕长夜、天道账簿等核心设定。\n"
        "6) pacing_strategy 必须明确写出针对 1558 章的节奏安排（每卷/每阶段爽点频率、升级曲线、"
        "伏笔回收与结局分配），total_outline 300-600 字概述全书各阶段。"
    )
    user1 = context + "\n请直接输出 JSON。"

    volumes: list[dict] = []
    first: dict = {}
    last_err = ""
    for attempt in range(3):
        prompt = user1
        if last_err:
            prompt += f"\n上一次方案未通过校验，问题：{last_err}\n请完整重新输出修正后的合法 JSON，不要解释。"
        res = await call_json(db, task_type="plan_novel", agent="chief_editor_replan",
                              system=sys1, user=prompt, project_id=project["_id"],
                              temperature=0.7, max_tokens=7000)
        parsed = res["parsed"]
        first = parsed
        volumes, errs = _validate_volume_plan(parsed.get("volume_plan"), target)
        if not errs:
            last_err = ""
            break
        last_err = "；".join(errs[:8])
        print(f"[规划] 第{attempt + 1}次分卷校验失败：{last_err}", flush=True)
    if last_err:
        raise RuntimeError(f"分卷方案校验失败：{last_err}")

    pacing = str(first.get("pacing_strategy") or "").strip()
    total_outline = str(first.get("total_outline") or "").strip()
    if len(total_outline) < 200:
        total_outline = total_outline + (
            f"\n全书共 {target} 章，分 {len(volumes)} 卷展开，遵循阶段递进、伏笔逐卷回收、"
            "终局集中收束不烂尾的长篇结构。")

    # 第二路：基于已确定分卷生成主线阶段与支线（不改变分卷）
    sys2 = (
        "你是长篇网文总编。基于已确定的 1558 章分卷方案，输出主线阶段与支线规划。"
        "只输出严格合法 JSON："
        '{"main_arc":{"title":str,"description":str,'
        '"stages":[{"name":str,"chapters":"a-b","summary":str}]},'
        '"sub_arcs":[{"title":str,"description":str,"chapters":"a-b"}]}。'
        f"要求：main_arc.stages 5-8 个阶段，章节范围从 1 到 {target} 严格连续无重叠；"
        "sub_arcs 16-26 条，分布在全书中段并服务于长线主线，每条写清事件与作用，范围在 1-"
        f"{target} 内。不要提前写大结局，不要改分卷。"
    )
    user2 = f"作品：{project.get('name')}，目标 {target} 章。\n分卷方案：{safe_json_dumps(volumes, ensure_ascii=False)}"
    main_arc: dict = {}
    sub_arcs: list = []
    last_err = ""
    for attempt in range(3):
        prompt = user2
        if last_err:
            prompt += f"\n上一次未通过校验：{last_err}\n请修正后只输出合法 JSON。"
        res2 = await call_json(db, task_type="plan_novel", agent="chief_editor_replan",
                               system=sys2, user=prompt, project_id=project["_id"],
                               temperature=0.6, max_tokens=5000)
        parsed2 = res2["parsed"]
        main_arc, errs = _validate_main_arc(parsed2.get("main_arc"), target)
        subs = parsed2.get("sub_arcs")
        if not isinstance(subs, list) or len(subs) < 8:
            errs.append("sub_arcs 数量不足")
        if errs:
            last_err = "；".join(errs[:6])
            print(f"[规划] 第{attempt + 1}次主线校验失败：{last_err}", flush=True)
            continue
        sub_arcs = []
        for item in subs[:26]:
            if not isinstance(item, dict):
                continue
            start, end = parse_chapter_range(item.get("chapters"))
            if start is None or end is None or start > end:
                continue
            sub_arcs.append({"title": str(item.get("title") or "").strip(),
                             "description": str(item.get("description") or item.get("summary") or "").strip(),
                             "chapters": f"{start}-{end}"})
        last_err = ""
        break
    if last_err:
        raise RuntimeError(f"主线方案校验失败：{last_err}")

    return {"pacing_strategy": pacing, "total_outline": total_outline,
            "main_arc": main_arc, "sub_arcs": sub_arcs, "volume_plan": volumes}


async def main_async(args) -> int:
    db = Database(config.MONGODB_URI, config.DB_NAME)
    if not await db.ping():
        print("MongoDB 不可用", file=sys.stderr)
        await db.close()
        return 2
    try:
        project = await db.col("projects").find_one({"_id": args.project_id})
        bible = await db.col("story_bibles").find_one({"project_id": args.project_id})
        if not project or not bible:
            print("项目或大纲不存在", file=sys.stderr)
            return 2
        target = int(args.target_chapters or project.get("target_chapters") or 0)
        if target < 100:
            print("目标章数无效", file=sys.stderr)
            return 2
        plan = await generate_plan(db, project, bible, target)
        volumes, errs = _validate_volume_plan(plan["volume_plan"], target)
        if errs:
            print("分卷校验失败：" + "；".join(errs), file=sys.stderr)
            return 1
        normalized = volumes_from_plan(volumes)
        try:
            validate_volumes(normalized)
        except ValueError as e:
            print(f"分卷规范化失败：{e}", file=sys.stderr)
            return 1
        out_path = config.DATA_DIR / f"replan_long_{target}.json"
        out_path.parent.mkdir(parents=True, exist_ok=True)
        payload = {"project_id": args.project_id, "target_chapters": target,
                   "generated_at": str(now()), "plan": plan, "volumes": normalized}
        out_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"[规划] 已生成并校验通过：{len(normalized)} 卷覆盖 1-{target} 章，方案文件 {out_path}")
        for v in normalized:
            print(f"  第{v['number']}卷《{v['title']}》{v['start_chapter']}-{v['end_chapter']}章：{v['summary'][:60]}")
        if not args.apply:
            print("[规划] 未加 --apply，仅生成方案，不写库。")
            return 0

        # 备份旧大纲项目分卷
        backup_path = config.DATA_DIR / "backups" / f"replan_backup_{now().strftime('%Y%m%d_%H%M%S')}.json"
        backup_path.parent.mkdir(parents=True, exist_ok=True)
        backup_path.write_text(json.dumps({
            "project": {"_id": project["_id"], "target_chapters": project.get("target_chapters"),
                        "volumes": project.get("volumes"), "volumes_manual": project.get("volumes_manual"),
                        "volumes_source": project.get("volumes_source"),
                        "total_outline": project.get("total_outline")},
            "bible_plan": bible.get("plan")}, ensure_ascii=False, indent=2, default=str), encoding="utf-8")

        plan_update = {
            "pacing_strategy": plan["pacing_strategy"],
            "total_outline": plan["total_outline"],
            "main_arc": plan["main_arc"],
            "sub_arcs": plan["sub_arcs"],
            "volume_plan": normalized,
            "target_chapters": target,
        }
        await db.col("story_bibles").update_one(
            {"project_id": args.project_id},
            {"$set": {**{f"plan.{k}": v for k, v in plan_update.items()}, "updated_at": now()}})
        await db.col("projects").update_one({"_id": args.project_id}, {"$set": {
            "target_chapters": target,
            "total_outline": plan["total_outline"],
            "volumes": normalized,
            "volumes_manual": False,
            "volumes_source": "volume_plan",
            "volumes_replanned_at": now(),
            "updated_at": now(),
        }})
        await db.log(
            "project",
            f"按 {target} 章重规划全书分卷（{len(normalized)} 卷，1-{target} 章），已取消人工分卷并同步大纲分卷",
            project_id=args.project_id, volumes=len(normalized), target_chapters=target)
        print(f"[规划] 已写回大纲与项目分卷（人工分卷标记已取消），备份：{backup_path}")
        return 0
    finally:
        await db.close()


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--project-id", required=True)
    parser.add_argument("--target-chapters", type=int, default=0)
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    return asyncio.run(main_async(args))


if __name__ == "__main__":
    raise SystemExit(main())
