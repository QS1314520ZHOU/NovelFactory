"""项目完整导出：全部章节、人物档案、世界观、大纲、记忆、审查与发布记录，输出 JSON + Markdown 并打包 zip。"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import zipfile
from pathlib import Path

from . import config
from .db import Database
from .utils import (iso, new_id, normalize_paragraphs, now, relativize_path,
                    safe_json_dumps, serialize, write_text_lf)
from .volumes import chapter_volume_fields, enrich_project, project_volumes, volume_display_name


def _dir_size(path: Path) -> int:
    total = 0
    for f in path.rglob("*"):
        try:
            if f.is_file() and not f.is_symlink():
                total += f.stat().st_size
        except OSError:
            continue
    return total


def prune_exports(keep_dir: Path | None = None) -> int:
    """导出配额清理：保留最近 NF_EXPORT_KEEP 份（默认30）且总字节
    不超 NF_EXPORT_MAX_BYTES（默认2GB），超额删最旧（目录+zip 成对）。
    只删带 manifest.json 的导出目录、跳过符号链接、永不删本次导出。"""
    try:
        keep = max(1, int(os.environ.get("NF_EXPORT_KEEP", "30")))
    except ValueError:
        keep = 30
    try:
        max_bytes = max(1, int(os.environ.get(
            "NF_EXPORT_MAX_BYTES", str(2 * 1024 ** 3))))
    except ValueError:
        max_bytes = 2 * 1024 ** 3
    base = config.EXPORT_DIR
    if not base.exists():
        return 0
    pairs = []
    for d in base.iterdir():
        if d.is_symlink() or not d.is_dir() \
                or not (d / "manifest.json").is_file():
            continue
        zip_path = d.with_suffix(".zip")
        size = _dir_size(d) + (zip_path.stat().st_size
                               if zip_path.is_file()
                               and not zip_path.is_symlink() else 0)
        pairs.append((d.stat().st_mtime, d, zip_path, size))
    pairs.sort(key=lambda x: -x[0])
    removed, total = 0, 0
    for idx, (_mtime, d, zip_path, size) in enumerate(pairs):
        total += size
        if keep_dir is not None and d == keep_dir:
            continue
        if idx < keep and total <= max_bytes:
            continue
        shutil.rmtree(d, ignore_errors=True)
        try:
            if zip_path.is_file() and not zip_path.is_symlink():
                zip_path.unlink()
        except OSError:
            pass
        removed += 1
        total -= size
    return removed


async def export_project(db: Database, project_id: str) -> dict:
    project = await db.col("projects").find_one({"_id": project_id})
    if not project:
        raise ValueError("项目不存在")
    stamp = now().strftime("%Y%m%d_%H%M%S")
    safe_name = "".join(ch for ch in (project.get("name") or project_id) if ch not in '\\/:*?"<>|')[:30] or project_id
    out_dir = config.EXPORT_DIR / f"{safe_name}_{project_id[:8]}_{stamp}_{new_id()[:8]}"
    (out_dir / "chapters").mkdir(parents=True)
    (out_dir / "story_bible").mkdir()

    async def docs(name: str, query: dict, sort: list | None = None) -> list[dict]:
        cur = db.col(name).find(query)
        if sort:
            cur = cur.sort(sort)
        return [d async for d in cur]

    bible = await db.col("story_bibles").find_one({"project_id": project_id}) or {}
    characters = await docs("characters", {"project_id": project_id}, [("importance", -1)])
    relations = await docs("character_relations", {"project_id": project_id})
    arcs = await docs("plot_arcs", {"project_id": project_id})
    plans_list = await docs("chapter_plans", {"project_id": project_id}, [("chapter_number", 1)])
    chapters = await docs("chapters", {"project_id": project_id}, [("chapter_number", 1)])
    versions = await docs("chapter_versions", {"project_id": project_id}, [("chapter_number", 1), ("version_number", 1)])
    memories = await docs("story_memories", {"project_id": project_id}, [("chapter_number", 1), ("version", 1)])
    foreshadows = await docs("foreshadows", {"project_id": project_id})
    events = await docs("story_events", {"project_id": project_id}, [("chapter_number", 1)])
    reviews = await docs("reviews", {"project_id": project_id}, [("created_at", 1)])
    originality = await docs("originality_checks", {"project_id": project_id}, [("created_at", 1)])
    compliance = await docs("compliance_checks", {"project_id": project_id}, [("created_at", 1)])
    jobs = await docs("publishing_jobs", {"project_id": project_id})
    records = await docs("publishing_records", {"project_id": project_id})
    metrics = await docs("performance_metrics", {"project_id": project_id})
    topics = await docs("topic_candidates", {"project_id": project_id})
    guard_events = await docs("score_guard_events", {"project_id": project_id},
                              [("created_at", 1)])

    def dump(path: Path, data) -> None:
        path.write_text(safe_json_dumps(serialize(data), ensure_ascii=False, indent=2), encoding="utf-8")

    volumes = project_volumes(project)
    dump(out_dir / "project.json", enrich_project(dict(project)))
    dump(out_dir / "volumes.json", volumes)
    dump(out_dir / "story_bible" / "story_bible.json", bible)
    dump(out_dir / "story_bible" / "characters.json", characters)
    dump(out_dir / "story_bible" / "character_relations.json", relations)
    dump(out_dir / "story_bible" / "plot_arcs.json", arcs)
    dump(out_dir / "story_bible" / "chapter_plans.json", plans_list)
    dump(out_dir / "story_bible" / "foreshadows.json", foreshadows)
    dump(out_dir / "story_bible" / "story_events.json", events)
    dump(out_dir / "story_bible" / "story_memories.json", memories)
    dump(out_dir / "chapters.json", chapters)
    dump(out_dir / "chapter_versions.json", versions)
    dump(out_dir / "reviews.json", reviews)
    dump(out_dir / "originality_checks.json", originality)
    dump(out_dir / "compliance_checks.json", compliance)
    dump(out_dir / "publishing.json", {"jobs": jobs, "records": records})
    dump(out_dir / "performance_metrics.json", metrics)
    dump(out_dir / "topic_candidates.json", topics)
    dump(out_dir / "score_guard_events.json", guard_events)

    # Markdown：大纲 + 世界观
    outline_lines = [f"# 《{project.get('name')}》总体大纲", "",
                     f"- 题材：{project.get('genre', '')}", f"- 目标读者：{project.get('target_audience', '')}",
                     f"- 创作状态：{project.get('status', '')}", "", "## 简介", "", project.get("description") or "", "",
                     "## 核心定位", "", project.get("core_positioning") or "", "", "## 核心冲突", "",
                     project.get("core_conflict") or "", "", "## 开篇卖点", "", project.get("opening_hook") or "", "",
                     "## 总体大纲", "", project.get("total_outline") or "", "", "## 分卷/阶段", ""]
    plan = bible.get("plan") or {}
    for v in volumes:
        rng = f"第{v['start_chapter']}-{v['end_chapter'] or '…'}章" if v.get("start_chapter") else "范围待补"
        outline_lines.append(f"- **{volume_display_name(v)}**（{rng}）：{v.get('summary', '')}")
    for st in (plan.get("main_arc") or {}).get("stages", []) or []:
        outline_lines.append(f"- **{st.get('name', '')}**（{st.get('chapters', '')}）：{st.get('summary', '')}")
    for sa in plan.get("sub_arcs", []) or []:
        outline_lines.append(f"- 支线《{sa.get('title', '')}》（{sa.get('chapters', '')}）：{sa.get('description', '')}")
    (out_dir / "outline.md").write_text("\n".join(outline_lines) + "\n", encoding="utf-8")

    wb_lines = [f"# 《{project.get('name')}》世界观", "", "## 世界背景", "", bible.get("world_background") or "", "",
                "## 力量/规则体系", "", bible.get("power_system") or "", "", "## 规则"]
    for r in bible.get("rules", []) or []:
        wb_lines.append(f"- **{r.get('name', '')}**：{r.get('description', '')}（限制：{r.get('limits', '')}）")
    wb_lines += ["", "## 地点"]
    for l in bible.get("locations", []) or []:
        wb_lines.append(f"- **{l.get('name', '')}**：{l.get('description', '')}（意义：{l.get('significance', '')}）")
    wb_lines += ["", "## 组织与势力"]
    for o in bible.get("organizations", []) or []:
        wb_lines.append(f"- **{o.get('name', '')}**：{o.get('description', '')}（立场：{o.get('stance', '')}）")
    wb_lines += ["", "## 历史"]
    for h in bible.get("history", []) or []:
        wb_lines.append(f"- {h.get('time', '')}：{h.get('event', '')}（影响：{h.get('impact', '')}）")
    (out_dir / "story_bible" / "world.md").write_text("\n".join(wb_lines) + "\n", encoding="utf-8")

    ch_lines = [f"# 《{project.get('name')}》人物档案", ""]
    for c in characters:
        st = c.get("current_state") or {}
        ch_lines += [f"## {c.get('name')}（{c.get('role', '')}）", "",
                     f"- 身份：{c.get('identity', '')}", f"- 性格：{c.get('personality', '')}",
                     f"- 动机：{c.get('motivation', '')}", f"- 语言风格：{c.get('speech_style', '')}",
                     f"- 能力：{c.get('abilities', '')}", f"- 弱点：{c.get('flaws', '')}",
                     f"- 成长线：{c.get('growth_arc', '')}", f"- 当前位置：{st.get('location', '')}",
                     f"- 当前状态：{st.get('condition', '')}（更新至第{c.get('last_updated_chapter', 0)}章）", ""]
    ch_lines += ["## 人物关系", ""]
    for r in relations:
        ch_lines.append(f"- {r.get('from_name')} → {r.get('to_name')}：{r.get('relation', '')}（{r.get('description', '')}）")
    (out_dir / "story_bible" / "characters.md").write_text("\n".join(ch_lines) + "\n", encoding="utf-8")

    book_lines = [f"# 《{project.get('name')}》", ""]
    current_volume = object()
    for c in chapters:
        n = int(c.get("chapter_number", 0))
        vf = chapter_volume_fields(volumes, n)
        if vf["volume_number"] != current_volume:
            current_volume = vf["volume_number"]
            book_lines += [f"## {vf['volume_display_name']}", ""]
        book_lines += [f"### 第{n}章 {c.get('title', '')}", "",
                       normalize_paragraphs(c.get("content", "")), ""]
        write_text_lf(out_dir / "chapters" / f"chapter_{n:04d}.md",
                      f"# 第{n}章 {c.get('title', '')}\n\n> {vf['volume_display_name']} | 状态：{c.get('status')} | 字数：{c.get('word_count')} | 版本：v{c.get('version_count')}\n\n"
                      f"{normalize_paragraphs(c.get('content', ''))}\n")
    write_text_lf(out_dir / "book.md", "\n".join(book_lines))

    manifest = {
        "project_id": project_id, "project_name": project.get("name"), "exported_at": iso(now()),
        "counts": {"chapters": len(chapters), "chapter_versions": len(versions), "characters": len(characters),
                   "character_relations": len(relations), "plot_arcs": len(arcs), "chapter_plans": len(plans_list),
                   "story_memories": len(memories), "foreshadows": len(foreshadows), "story_events": len(events),
                   "reviews": len(reviews), "originality_checks": len(originality), "compliance_checks": len(compliance),
                   "publishing_jobs": len(jobs), "publishing_records": len(records),
                   "score_guard_events": len(guard_events)},
        "volumes": [{**v, "display_name": volume_display_name(v)} for v in volumes],
        "chapters": [{"chapter_number": c.get("chapter_number"), "title": c.get("title"), "status": c.get("status"),
                      **chapter_volume_fields(volumes, c.get("chapter_number")),
                      "word_count": c.get("word_count"), "version_count": c.get("version_count"),
                      "has_content": bool(c.get("content")), "summary": bool(c.get("summary")),
                      "archive_path": relativize_path(
                          c.get("archive_path"))} for c in chapters],
        "has_bible": bool(bible), "has_outline": bool(project.get("total_outline")),
        "files": sorted([str(p.relative_to(out_dir)).replace("\\", "/") for p in out_dir.rglob("*") if p.is_file()] + ["manifest.json"]),
        # 完整性：每文件 SHA-256（manifest 自身除外），导入/核对时可验
        "file_sha256": {
            str(p.relative_to(out_dir)).replace("\\", "/"):
                hashlib.sha256(p.read_bytes()).hexdigest()
            for p in sorted(out_dir.rglob("*")) if p.is_file()},
    }
    dump(out_dir / "manifest.json", manifest)
    zip_path = out_dir.with_suffix(".zip")
    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zf:
        for f in out_dir.rglob("*"):
            if f.is_file():
                zf.write(f, f.relative_to(out_dir))
    pruned = prune_exports(keep_dir=out_dir)
    await db.log("export", f"导出项目完整数据（{len(chapters)}章）",
                 project_id=project_id, zip=relativize_path(str(zip_path)),
                 pruned_exports=pruned)
    # 本机工具：dir/zip_path 保留绝对路径供用户定位文件（前端展示），
    # 同时给相对路径字段；manifest/日志内路径已相对化
    return {"dir": str(out_dir), "zip_path": str(zip_path),
            "dir_relative": relativize_path(str(out_dir)),
            "zip_relative": relativize_path(str(zip_path)),
            "manifest": manifest, "pruned_exports": pruned}
