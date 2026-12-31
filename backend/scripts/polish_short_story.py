"""为已有短故事逐章润色并生成章标题，保留原版本。用法：python scripts/polish_short_story.py STORY_ID"""
import asyncio
import hashlib
import json
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app import config
from app.db import Database
from app.llm import call_llm
from app.short_story import (_add_short_version, _next_version_number,
                             build_chapter_directory, build_submission_package,
                             clean_chapter_title)
from app.utils import chapter_heading, count_cjk_words, now, shingle_hashes


async def main(story_id):
    db = Database(config.MONGODB_URI, config.DB_NAME)
    try:
        story = await db.col("short_stories").find_one({"_id": story_id})
        if not story or not story.get("content"):
            raise SystemExit("故事不存在或正文为空")
        if story.get("active_task_id"):
            raise SystemExit("故事有活动任务，请待任务结束")
        source = story["content"]
        digest = hashlib.sha256(source.encode()).hexdigest()
        cache = config.DATA_DIR / ("targeted-revision-" + story_id + "-" + digest[:12] + ".json")
        saved = json.loads(cache.read_text(encoding="utf-8")) if cache.exists() else []
        directory = build_chapter_directory(story, source)
        blocks = re.split(r"(?m)^第[0-9]+章[^\n]*\n", directory["copy_text"])
        bodies = [b.strip() for b in blocks if b.strip()]
        if len(bodies) != len(directory["chapters"]):
            raise ValueError("章节划分异常，未修改原稿")
        polished = []
        reviews = story.get("reviews") or []
        latest = reviews[-1] if reviews else {}
        issues = (latest.get("quality") or {}).get("issues") or []
        feedback = json.dumps([
            {k: item.get(k) for k in ("type", "category", "location", "suggestion")}
            for item in issues if isinstance(item, dict)
        ], ensure_ascii=False)[:7000]
        for i, body in enumerate(bodies, 1):
            if len(saved) >= i:
                polished.append(saved[i - 1])
                continue
            for attempt in range(2):
                result = await call_llm(
                    db, task_type="chapter_revise", agent="writer", project_id=story_id,
                    temperature=0.7, max_tokens=8192,
                    messages=[
                        {"role": "system", "content": "你是中文小说责任编辑，负责实质性改稿。保留核心人物、谜底和故事结局。统一时间线和期限，删除重复发生的事件，统一证物去向，补足人物行动动机和因果衔接。第一章尽早呈现核心困境和悬念，控制冗余描写。参考全篇定位本章，勿重复其他章节内容。只改用户标为本章待改正文的部分。第一行输出第1章 标题这样的阿拉伯数字章号格式，随后空行输出本章完整正文。只输出标题与正文。"},
                        {"role": "user", "content": f"作品《{story.get('title', '')}》，当前第{i}章。只输出本章，正文约{count_cjk_words(body)}字。\n【审查意见】\n{feedback}\n【前章改后结尾，仅供参考】\n{polished[-1]['body'][-600:] if polished else '无'}\n【本章待改正文】\n{body}\n【下一章开头，仅供参考】\n{bodies[i][:400] if i < len(bodies) else '无'}"}])
                output = (result.get("content") or "").strip()
                output = re.sub(r"^#+\s*", "", output).strip()
                lines = output.splitlines()
                title = clean_chapter_title(lines[0], "") if lines and re.match(r"^第\s*\d+\s*章", lines[0]) else ""
                revised = "\n".join(lines[1:]).strip() if title else ""
                ratio = count_cjk_words(revised) / max(1, count_cjk_words(body))
                if title and 0.75 <= ratio <= 1.20 and result.get("finish_reason") != "length":
                    break
                (config.DATA_DIR / f"revision-rejected-{story_id}-{i}.txt").write_text(
                    output, encoding="utf-8")
                print(f"第{i}章重试：标题={bool(title)} 比例={ratio:.2f} 结束={result.get('finish_reason')}", flush=True)
            else:
                raise ValueError(f"第{i}章输出不完整，已保留此前润色缓存")
            entry = {"title": title, "body": revised}
            polished.append(entry)
            saved.append(entry)
            cache.write_text(json.dumps(saved, ensure_ascii=False), encoding="utf-8")
            print(f"第{i}章完成", flush=True)
        text = "\n\n".join(f"{chapter_heading(i, p['title'])}\n\n{p['body']}"
                             for i, p in enumerate(polished, 1))
        fresh = await db.col("short_stories").find_one({"_id": story_id})
        if fresh.get("content") != source or fresh.get("active_task_id"):
            raise ValueError("原稿已变化，未覆盖")
        number = await _next_version_number(db, story_id)
        version = await _add_short_version(db, story_id, number, story.get("title") or "",
                                           text, "editorial_polish", None,
                                           {"source_version": story.get("current_version_number")})
        if version.get("content") != text:
            raise ValueError("版本冲突，未覆盖")
        flags = list(story.get("risk_flags") or []) + ["润色后需重新审查"]
        package = build_submission_package({**story, "risk_flags": flags,
                                            "submission_quality": {}}, text)
        update = await db.col("short_stories").update_one(
            {"_id": story_id, "content": source},
            {"$set": {"content": text, "actual_words": count_cjk_words(text),
                      "current_version_id": version["_id"], "current_version_number": number,
                      "version_count": number, "shingle_hashes": shingle_hashes(text),
                      "submission_quality": {}, "submission_package": package,
                      "risk_flags": flags, "updated_at": now()}})
        if not update.matched_count:
            raise ValueError("原稿已变化，未覆盖")
        print(f"已保存版本 {number}，共 {len(polished)} 章，需重新审查")
    finally:
        await db.close()


if __name__ == "__main__":
    asyncio.run(main(sys.argv[1]))
