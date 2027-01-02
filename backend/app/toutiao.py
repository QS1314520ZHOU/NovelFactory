"""头条创作模块：热榜采集、领域热度、热点选题、文章/微头条发布包。

合规边界：只采集公开榜单元数据，robots 合规、不登录、不绕验证码；
采集失败留痕不编造。创作只生成发布包供人工发布，不接自动发布 API、
不模拟登录。新闻合规：来源标注、事实核查提示、敏感/造谣拦截。
"""
from __future__ import annotations

import asyncio
import hashlib
import html as _html
import re
from datetime import timedelta
from typing import Any, Awaitable, Callable

from . import checks as _checks
from .db import Database, DuplicateKeyError
from .market_auto import (MarketFetchError, classify_fetch_error,
                          fetch_public_html, parse_ranking_html)
from .netguard import is_valid_http_url, validate_http_url
from .utils import new_id, normalize_paragraphs, now, serialize, strip_internal_markers

DOMAINS = ["社会", "科技", "财经", "娱乐", "体育", "军事", "国际", "综合"]
# Qin 定版：新闻热点只写微头条/文章，绝不写短故事/长篇；热点选题
# 只生成微头条观点+资讯解读两类。短故事选题只来自小说市场/题材候选。
TOPIC_TYPES = {
    "news_analysis": "资讯解读", "micro_opinion": "微头条观点",
}
# 存量旧类型（不再生成）：仅用于识别/拦截/迁移已落池的热点候选与误建稿
LEGACY_TOPIC_TYPES = {
    "short_story_material": "短故事素材", "long_novel_topic": "长篇题材",
}
_EXPANDABILITY = {"news_analysis": 55, "micro_opinion": 30}

# 热点标题前缀（含存量旧类型）→ 类型键
HOTSPOT_TITLE_TYPES = {label: key for key, label in
                       {**TOPIC_TYPES, **LEGACY_TOPIC_TYPES}.items()}
_HOTSPOT_TITLE_RE = re.compile(
    r"^【(" + "|".join(HOTSPOT_TITLE_TYPES) + r")】\s*")


def hotspot_title_type(title) -> str:
    """标题带热点类型前缀时返回类型键，否则空串。"""
    m = _HOTSPOT_TITLE_RE.match(str(title or "").strip())
    return HOTSPOT_TITLE_TYPES[m.group(1)] if m else ""


def strip_hotspot_title(title) -> tuple[str, str]:
    """返回 (类型键, 去前缀标题)；无前缀时类型键为空串。"""
    text = str(title or "").strip()
    m = _HOTSPOT_TITLE_RE.match(text)
    if not m:
        return "", text
    return HOTSPOT_TITLE_TYPES[m.group(1)], text[m.end():].strip()


def is_hotspot_candidate(cand: dict | None) -> bool:
    """候选是否为新闻热点（任一可判定信号命中即热点，绝不进短故事/长篇）。

    信号：toutiao_type 非空、头条去重键、来源含头条/热点、标题带热点
    类型前缀、evidence.event_title 存在。小说市场/题材候选无这些信号。
    """
    if not isinstance(cand, dict) or not cand:
        return False
    if str(cand.get("toutiao_type") or "").strip():
        return True
    if str(cand.get("toutiao_dedupe_key") or "").strip():
        return True
    source = str(cand.get("source") or "")
    if "头条" in source or "热点" in source \
            or "toutiao" in source.lower():
        return True
    if hotspot_title_type(cand.get("title")):
        return True
    evidence = cand.get("evidence")
    if isinstance(evidence, dict) \
            and str(evidence.get("event_title") or "").strip():
        return True
    return False
SEED_MARKER_ID = "__toutiao_sources_seeded__"
# 头条领域频道页是 JS 渲染壳（/ch/news_*/ 实测 404/空壳），领域榜改从
# 热榜接口 InterestCategory 过滤；无该领域条目时如实显示不编造。
DOMAIN_CATEGORY = {
    "社会": ("society", "social"), "科技": ("technology", "tech"),
    "财经": ("finance",), "娱乐": ("entertainment",),
    "体育": ("sports",), "军事": ("military",),
    "国际": ("international", "world"),
}

PRESET_SOURCES: list[dict[str, Any]] = [
    {"seed_key": "toutiao_hot", "name": "头条热榜", "platform": "头条",
     "domain": "综合", "url": "https://www.toutiao.com/hot-event/hot-board/?origin=toutiao_pc"},
    {"seed_key": "toutiao_society", "name": "头条社会榜", "platform": "头条",
     "domain": "社会", "url": "https://www.toutiao.com/hot-event/hot-board/?origin=toutiao_pc"},
    {"seed_key": "toutiao_tech", "name": "头条科技榜", "platform": "头条",
     "domain": "科技", "url": "https://www.toutiao.com/hot-event/hot-board/?origin=toutiao_pc"},
    {"seed_key": "toutiao_finance", "name": "头条财经榜", "platform": "头条",
     "domain": "财经", "url": "https://www.toutiao.com/hot-event/hot-board/?origin=toutiao_pc"},
    {"seed_key": "toutiao_entertainment", "name": "头条娱乐榜", "platform": "头条",
     "domain": "娱乐", "url": "https://www.toutiao.com/hot-event/hot-board/?origin=toutiao_pc"},
    {"seed_key": "toutiao_sports", "name": "头条体育榜", "platform": "头条",
     "domain": "体育", "url": "https://www.toutiao.com/hot-event/hot-board/?origin=toutiao_pc"},
    {"seed_key": "toutiao_military", "name": "头条军事榜", "platform": "头条",
     "domain": "军事", "url": "https://www.toutiao.com/hot-event/hot-board/?origin=toutiao_pc"},
    {"seed_key": "toutiao_world", "name": "头条国际榜", "platform": "头条",
     "domain": "国际", "url": "https://www.toutiao.com/hot-event/hot-board/?origin=toutiao_pc"},
    {"seed_key": "weibo_hot", "name": "微博热搜", "platform": "微博",
     "domain": "综合", "url": "https://s.weibo.com/top/summary"},
    {"seed_key": "baidu_hot", "name": "百度热搜", "platform": "百度",
     "domain": "综合", "url": "https://top.baidu.com/board?tab=realtime"},
]

# 新闻合规确定性拦截：造谣式断言与高敏感表述（命中即拦截发布包）
_BLOCK_PATTERNS = [
    (r"内部消息证实|独家爆料证实|百分之百确定|绝对是真的", "未经核实的确定性断言"),
    (r"官方隐瞒|掩盖真相|不让说|全网封杀", "煽动性未经证实表述"),
    (r"稳赚不赔|保本高收益|内幕消息.*买入", "违规金融承诺"),
]


def compliance_check(text: str) -> dict:
    hits = []
    for pat, label in _BLOCK_PATTERNS:
        m = re.search(pat, text or "")
        if m:
            hits.append({"label": label, "evidence": m.group(0)})
    return {"passed": not hits, "hits": hits,
            "note": "发布前请核对事实与来源，热点信息以官方通报为准，不造谣、不传谣。"}


def heat_score(*, rank: int | None, rank_delta: int | None = None,
               hours_on_board: float = 0, cross_platforms: int = 1,
               focus: bool = False, age_hours: float = 0) -> float:
    """热度分：排名/涨跌/在榜时长/跨平台重合；关注领域权重加倍；过期降权。"""
    base = max(0.0, 100.0 - (rank or 50) * 1.5)
    delta = max(-15.0, min(15.0, float(rank_delta or 0) * 1.5))
    duration = min(10.0, max(0.0, hours_on_board) * 0.5)
    cross = min(20.0, max(0, cross_platforms - 1) * 10.0)
    score = base + delta + duration + cross
    if focus:
        score *= 2
    if age_hours > 72:
        score *= 0.25
    elif age_hours > 48:
        score *= 0.5
    elif age_hours > 24:
        score *= 0.75
    return round(score, 1)


async def ensure_preset_sources(db: Database) -> int:
    # 存量预置来源迁移：旧频道页 URL 已失效，更新为热榜接口（用户改过的保留）
    for preset in PRESET_SOURCES:
        await db.col("toutiao_sources").update_one(
            {"seed_key": preset["seed_key"], "is_preset": True,
             "url": {"$regex": r"toutiao\.com/(ch/news_|hot-event/hot-board/$)"}},
            {"$set": {"url": preset["url"], "updated_at": now()}})
    if await db.col("system_settings").find_one({"_id": SEED_MARKER_ID}):
        return 0
    inserted, ts = 0, now()
    for preset in PRESET_SOURCES:
        try:
            await db.col("toutiao_sources").insert_one({
                "_id": f"ttsrc_seed_{preset['seed_key']}", **preset,
                "enabled": True, "is_preset": True, "health_status": "未采集",
                "last_collected_at": None, "last_error": "",
                "last_entry_count": 0, "created_at": ts, "updated_at": ts})
            inserted += 1
        except DuplicateKeyError:
            continue
    try:
        await db.col("system_settings").insert_one(
            {"_id": SEED_MARKER_ID, "seeded_at": ts})
    except DuplicateKeyError:
        pass  # 并发首启另一进程已落标记，不崩
    return inserted


async def ensure_indexes(db: Database) -> None:
    """模块内安全建唯一索引（db.py 未含头条集合）：先清存量重复再建。

    - toutiao_entries.dedupe_key 唯一（同小时同榜单条目防重复落）
    - topic_candidates.toutiao_dedupe_key 唯一 sparse（头条选题防重复落池；
      存量按 type+event_title 回填去重，保留已转作品/最早一条）
    主线合并时可移入 db.init_indexes。
    """
    if getattr(db, "_nf_toutiao_index_ready", False):
        return
    entries = db.col("toutiao_entries")
    seen: dict[str, str] = {}
    async for doc in entries.find(
            {"dedupe_key": {"$type": "string"}},
            {"dedupe_key": 1}).sort("created_at", 1):
        if doc["dedupe_key"] in seen:
            await entries.delete_one({"_id": doc["_id"]})
        else:
            seen[doc["dedupe_key"]] = doc["_id"]
    await entries.create_index([("dedupe_key", 1)], unique=True,
                               sparse=True, name="uq_toutiao_entry_dedupe")
    cands = db.col("topic_candidates")
    groups: dict[str, list[dict]] = {}
    async for doc in cands.find({"source": "头条热点"}):
        key = doc.get("toutiao_dedupe_key") or _topic_dedupe_key(
            doc.get("toutiao_type") or "",
            (doc.get("evidence") or {}).get("event_title") or "")
        groups.setdefault(key, []).append(doc)
    for key, docs in groups.items():
        docs.sort(key=lambda d: (0 if d.get("short_story_id") else 1,
                                 str(d.get("created_at") or "")))
        keeper = docs[0]
        if not keeper.get("toutiao_dedupe_key"):
            await cands.update_one(
                {"_id": keeper["_id"]},
                {"$set": {"toutiao_dedupe_key": key}})
        for doc in docs[1:]:
            await cands.delete_one({"_id": doc["_id"]})
    await cands.create_index([("toutiao_dedupe_key", 1)], unique=True,
                             sparse=True, name="uq_topic_toutiao_dedupe")
    db._nf_toutiao_index_ready = True  # type: ignore[attr-defined]


def _topic_dedupe_key(type_key: str, event_title: str) -> str:
    return hashlib.sha1(
        f"toutiao|{type_key}|{event_title}".encode()).hexdigest()


_collect_lock = asyncio.Lock()


Fetcher = Callable[[str], Awaitable[tuple[str, str]]]


async def collect(db: Database, *, fetcher: Fetcher | None = None) -> dict:
    """采集互斥：已有采集在跑时直接返回 already_running，不并发重复抓。"""
    if _collect_lock.locked():
        return {"results": [], "inserted": 0, "already_running": True,
                "collected_at": serialize(now())}
    async with _collect_lock:
        return await _collect_locked(db, fetcher=fetcher)


async def _collect_locked(db: Database, *,
                          fetcher: Fetcher | None = None) -> dict:
    await ensure_preset_sources(db)
    await ensure_indexes(db)
    settings = await db.get_settings()
    focus = set(settings.get("toutiao_focus_domains") or [])
    _raw_fetch = fetcher or (lambda url: fetch_public_html(url))
    _cache: dict[str, Any] = {}

    async def fetch(url: str):
        # 领域榜共用同一热榜接口，一轮只请求一次
        if url not in _cache:
            try:
                _cache[url] = await _raw_fetch(url)
            except Exception as e:  # noqa: BLE001 - 缓存异常同轮复用
                _cache[url] = e
        if isinstance(_cache[url], Exception):
            raise _cache[url]
        return _cache[url]
    sources = [s async for s in db.col("toutiao_sources").find(
        {"enabled": True}).sort("created_at", 1)]
    ts = now()
    results, inserted_total = [], 0
    # 跨平台重合：先全量解析再统一算热度
    parsed_by_source: list[tuple[dict, list[dict]]] = []
    title_platforms: dict[str, set] = {}
    for source in sources:
        try:
            page_html, final_url = await fetch(source["url"])
            items = parse_ranking_html(page_html, base_url=final_url, limit=50)
            if source["platform"] == "头条" and source["domain"] != "综合":
                cats = DOMAIN_CATEGORY.get(source["domain"], ())
                if any(it.get("genre") for it in items):
                    items = [it for it in items
                             if any(c in str(it.get("genre") or "")
                                    for c in cats)]
                if not items:
                    results.append({
                        "source": source["name"], "status": "empty",
                        "parsed": 0,
                        "error": f"本轮头条热榜无「{source['domain']}」领域条目"
                                 "（热榜接口可达，非采集异常）"})
                    await db.col("toutiao_sources").update_one(
                        {"_id": source["_id"]},
                        {"$set": {"health_status": "正常",
                                  "last_error": f"本轮热榜无{source['domain']}领域条目",
                                  "last_error_kind": "empty_domain",
                                  "last_entry_count": 0,
                                  "last_collected_at": ts, "updated_at": ts}})
                    continue
            if not items:
                raise MarketFetchError(
                    "页面已获取但未解析到榜单条目（JS 渲染或结构变化）",
                    kind="parse_empty")
            parsed_by_source.append((source, items))
            for it in items:
                title_platforms.setdefault(it["title"], set()).add(source["platform"])
            results.append({"source": source["name"], "status": "success",
                            "parsed": len(items), "error": ""})
        except Exception as e:  # noqa: BLE001 - 单来源失败留痕不编造
            kind, detail = classify_fetch_error(e)
            results.append({"source": source["name"], "status": "failed",
                            "parsed": 0, "error": detail[:240],
                            "error_kind": kind})
            await db.col("toutiao_sources").update_one(
                {"_id": source["_id"]},
                {"$set": {"health_status": "已跳过" if kind in (
                              "robots", "login_wall", "anti_bot") else "异常",
                          "last_error": detail[:240],
                          "last_error_kind": kind,
                          "last_collected_at": ts, "updated_at": ts}})
    for source, items in parsed_by_source:
        inserted = 0
        for it in items:
            prev = await db.col("toutiao_entries").find_one(
                {"platform": source["platform"], "domain": source["domain"],
                 "title": it["title"]}, sort=[("collected_at", -1)])
            rank_delta = (prev["rank"] - it["rank"]) if prev and prev.get("rank") \
                and it.get("rank") else None
            first_seen = (prev or {}).get("first_seen_at") or ts
            hours = max(0.0, (ts - first_seen).total_seconds() / 3600) \
                if hasattr(first_seen, "timestamp") else 0
            cross = len(title_platforms.get(it["title"], {source["platform"]}))
            score = heat_score(rank=it.get("rank"), rank_delta=rank_delta,
                               hours_on_board=hours, cross_platforms=cross,
                               focus=source["domain"] in focus)
            dedupe = hashlib.sha1(
                f"{source['platform']}|{source['domain']}|{it['title']}|"
                f"{ts:%Y-%m-%d-%H}".encode()).hexdigest()
            try:
                await db.col("toutiao_entries").insert_one({
                    "_id": new_id("tt_"), "dedupe_key": dedupe,
                    "platform": source["platform"], "domain": source["domain"],
                    "source_name": source["name"], "title": it["title"],
                    "rank": it.get("rank"), "rank_delta": rank_delta,
                    "heat": it.get("heat"),
                    "source_url": it.get("source_url")
                    if is_valid_http_url(it.get("source_url") or "") else "",
                    "cross_platforms": cross, "heat_score": score,
                    "first_seen_at": first_seen, "collected_at": ts,
                    "created_at": ts, "updated_at": ts})
                inserted += 1
            except DuplicateKeyError:
                continue
        inserted_total += inserted
        await db.col("toutiao_sources").update_one(
            {"_id": source["_id"]},
            {"$set": {"health_status": "正常", "last_error": "",
                      "last_error_kind": "",
                      "last_entry_count": len(items),
                      "last_collected_at": ts, "updated_at": ts}})
    await db.log("toutiao",
                 f"头条热点采集完成：成功 {sum(r['status'] == 'success' for r in results)}"
                 f"/{len(results)} 个来源，新增 {inserted_total} 条")
    return {"results": results, "inserted": inserted_total,
            "collected_at": serialize(ts)}


async def overview(db: Database, *, limit: int = 60) -> dict:
    await ensure_preset_sources(db)
    settings = await db.get_settings()
    focus = list(settings.get("toutiao_focus_domains") or [])
    since = now() - timedelta(days=3)
    entries = [e async for e in db.col("toutiao_entries").find(
        {"collected_at": {"$gte": since}}).sort("collected_at", -1).limit(500)]
    # 同标题同平台只保留最新快照，热度按当前年龄重算过期降权
    latest: dict[tuple, dict] = {}
    for e in entries:
        key = (e["platform"], e["domain"], e["title"])
        if key not in latest:
            age = max(0.0, (now() - e["collected_at"]).total_seconds() / 3600)
            hours = max(0.0, (e["collected_at"] - e.get("first_seen_at", e["collected_at"]))
                        .total_seconds() / 3600)
            e = {**e, "heat_score": heat_score(
                rank=e.get("rank"), rank_delta=e.get("rank_delta"),
                hours_on_board=hours, cross_platforms=e.get("cross_platforms", 1),
                focus=e["domain"] in focus, age_hours=age)}
            latest[key] = e
    ranked = sorted(latest.values(), key=lambda e: -e["heat_score"])[:limit]
    domains = []
    for domain in DOMAINS:
        rows = [e for e in latest.values() if e["domain"] == domain]
        if rows:
            domains.append({
                "domain": domain, "count": len(rows),
                "heat": round(sum(e["heat_score"] for e in rows[:10]), 1),
                "top_title": max(rows, key=lambda e: e["heat_score"])["title"],
                "focused": domain in focus})
    domains.sort(key=lambda d: -d["heat"])
    sources = [s async for s in db.col("toutiao_sources").find({})
               .sort("created_at", 1)]
    works = [w async for w in db.col("toutiao_works").find({})
             .sort("created_at", -1).limit(20)]
    for w in works:  # 存量发布包读时自愈：剥标签，空洞文不再冒充可发布
        if isinstance(w.get("package"), dict):
            w["package"] = clean_package(
                w["package"], work_type=w.get("work_type") or "article",
                facts=w.get("facts") or "")
            q = w["package"].get("quality")
            if w.get("status") == "ready" and q and not q["passed"]:
                w["status"] = "blocked"
                w["blocked_reasons"] = q["reasons"]
                w["package"]["body"] = w["package"]["copy_body"] = ""
    # 存量短故事素材/长篇题材热点候选不再展示为可操作选题（方向已定版：
    # 热点只写微头条/文章）；它们仍在库中，auto_create 不碰、
    # create_short_story 硬拦，误建稿走短故事页迁移到头条。
    candidates = [c async for c in db.col("topic_candidates").find(
        {"source": "头条热点"}).sort("created_at", -1).limit(80)
        if c.get("toutiao_type") not in LEGACY_TOPIC_TYPES
        and hotspot_title_type(c.get("title")) not in LEGACY_TOPIC_TYPES][:40]
    return {"domains": domains, "entries": serialize(ranked),
            "sources": serialize(sources), "focus_domains": focus,
            "all_domains": DOMAINS, "works": serialize(works),
            "candidates": serialize(candidates),
            "auto_create_enabled": bool(settings.get("auto_create_from_topics")),
            "note": "仅采集公开榜单元数据，robots 合规；真实榜单解析召回以本机联网结果为准。"}


async def generate_topics(db: Database, *, top_n: int = 5) -> dict:
    """热门事件转微头条观点+资讯解读两类选题落现有选题池，带热度证据与
    时间戳，不过期重复落。热点绝不生成短故事素材/长篇题材。"""
    await ensure_indexes(db)
    data = await overview(db, limit=max(top_n * 4, 20))
    seen_titles, events = set(), []
    for e in data["entries"]:
        if e["title"] in seen_titles:
            continue
        seen_titles.add(e["title"])
        events.append(e)
        if len(events) >= top_n:
            break
    created = []
    for e in events:
        for type_key, type_label in TOPIC_TYPES.items():
            dedupe_key = _topic_dedupe_key(type_key, e["title"])
            exists = await db.col("topic_candidates").find_one(
                {"$or": [{"toutiao_dedupe_key": dedupe_key},
                         {"source": "头条热点", "toutiao_type": type_key,
                          "evidence.event_title": e["title"]}]})
            if exists:
                continue
            score = max(0.0, min(100.0, e["heat_score"] / 2))
            doc = {
                "_id": new_id("topic_"), "batch_id": new_id("batch_"),
                "project_id": None,
                "title": f"【{type_label}】{e['title']}"[:60],
                "genre": e["domain"],
                "premise": f"围绕热点事件「{e['title']}」做{type_label}，"
                           f"以公开榜单信息为据，发布前核对事实与来源。",
                "core_conflict": "", "protagonist": "", "hook": e["title"],
                "originality_notes": "热点素材须原创表达，不复制原文。",
                "target_audience": "头条读者",
                "scores": {"expandability": _EXPANDABILITY[type_key],
                           "market_heat": score},
                "total_score": round(score, 1),
                "rationale": f"热度分 {e['heat_score']}，{e['platform']}第{e.get('rank')}名",
                "source": "头条热点", "toutiao_type": type_key,
                "toutiao_dedupe_key": dedupe_key,
                "evidence": {"event_title": e["title"], "platform": e["platform"],
                             "domain": e["domain"], "rank": e.get("rank"),
                             "heat_score": e["heat_score"],
                             "cross_platforms": e.get("cross_platforms"),
                             "source_url": e.get("source_url")
                             if is_valid_http_url(e.get("source_url") or "")
                             else "",
                             "collected_at": e.get("collected_at")},
                "status": "candidate", "created_at": now(), "updated_at": now(),
            }
            from .feedback import apply_genre_weight, current_genre_weights
            apply_genre_weight(doc, await current_genre_weights(db))
            try:
                await db.col("topic_candidates").insert_one(doc)
            except DuplicateKeyError:
                continue  # 并发生成选题唯一键兜底，不重复落池
            created.append(doc)
    if created:
        from .auto_create import maybe_auto_create
        await maybe_auto_create(db, [c["_id"] for c in created])
    await db.log("toutiao", f"头条热点生成选题候选 {len(created)} 个（微头条观点/资讯解读）")
    return {"created": len(created), "candidates": serialize(created)}


# 空话套话：无信息量句式。占比过高=空洞文，质量门禁拦截不给可复制正文。
_FILLER_PHRASES = [
    "尚待核实", "有待核实", "等待公布", "等待官方", "进一步公布",
    "释放信号", "释放出信号", "引发关注", "引起关注", "成为焦点",
    "公众讨论的焦点", "切身利益", "关系每个人", "究竟意味着什么",
    "到底怎么回事", "值得关注", "不确定处", "具体细节", "拭目以待",
    "后续发展", "我们将持续关注", "有待观察", "仍需等待", "尚不明确",
    "目前尚不清楚", "具体情况不明", "引发热议", "网友热议",
]


def _sentences(text: str) -> list[str]:
    return [x.strip() for x in re.split(r"[。！？!?\n]+", text or "")
            if len(x.strip()) >= 6]


def _fact_anchors(facts: str) -> list[str]:
    """来源事实里的具体锚点：数字/日期/金额/比例/引号内专名。"""
    anchors = re.findall(
        r"\d{4}年\d{1,2}月(?:\d{1,2}日)?|\d{1,2}月\d{1,2}日|"
        r"\d+(?:\.\d+)?\s*(?:%|％|元|万元|亿元|人|例|岁|天|小时|分钟|"
        r"公里|米|吨|公斤|斤|次|起|家|所|名|倍|万|亿)", facts or "")
    anchors += re.findall(r"[“《]([^”》]{2,16})[”》]", facts or "")
    seen, out = set(), []
    for a in anchors:
        a = a.strip()
        if a and a not in seen:
            seen.add(a); out.append(a)
    return out


def empty_talk_check(body: str, facts: str = "", *, work_type: str = "article") -> dict:
    """空洞文门禁：空话句占比 + 具体事实锚点是否真写进正文。"""
    sents = _sentences(body)
    if not sents:
        return {"passed": False, "filler_ratio": 1.0, "filler_hits": [],
                "anchors_used": [], "reasons": ["正文为空"]}
    hits = [ph for ph in _FILLER_PHRASES if ph in (body or "")]
    filler_sents = sum(1 for x in sents
                       if any(ph in x for ph in _FILLER_PHRASES))
    ratio = round(filler_sents / len(sents), 3)
    anchors = _fact_anchors(facts)
    used = [a for a in anchors if a.replace(" ", "") in (body or "").replace(" ", "")]
    reasons = []
    if ratio > 0.3 or len(hits) >= 3:
        reasons.append(f"空话套话过多（{filler_sents}/{len(sents)}句，"
                       f"命中：{'、'.join(hits[:5])}），没有具体信息")
    need = 1 if work_type == "micro" else 2
    if anchors and len(used) < min(need, len(anchors)):
        reasons.append("正文没写进来来源里的具体事实（时间/地点/数字），"
                       "只有泛泛议论")
    if len(body or "") < (60 if work_type == "micro" else 120):
        reasons.append("正文太短，信息量不足")
    return {"passed": not reasons, "filler_ratio": ratio,
            "filler_hits": hits, "anchors_used": used, "reasons": reasons}


def facts_sufficient(facts: str) -> tuple[bool, str]:
    """来源事实是否够写：只有热点标题不够，必须有具体内容。"""
    text = re.sub(r"\s+", "", facts or "")
    if len(text) < 80 and len(_fact_anchors(facts)) < 2:
        return False, ("来源事实不足：只有热点标题写不出具体文章。"
                       "请填来源链接（自动抓取正文）或粘贴来源事实"
                       "（谁、何时、何地、发生了什么、关键数字）再生成。")
    if not _fact_anchors(facts) and len(_sentences(facts)) < 3:
        return False, ("来源事实太笼统：缺时间/地点/数字等具体信息，"
                       "请补充来源原文关键段落再生成。")
    return True, ""


def html_to_facts(page_html: str, *, limit: int = 4000) -> str:
    """公开页面 HTML → 纯文本事实素材（去脚本/样式/标签）。"""
    text = re.sub(r"(?is)<(script|style|noscript)[^>]*>.*?</\1>", " ",
                  page_html or "")
    text = re.sub(r"(?s)<[^>]+>", "\n", text)
    text = _html.unescape(text)
    lines = [ln.strip() for ln in text.splitlines() if len(ln.strip()) >= 12]
    return "\n".join(lines)[:limit]


def clean_package(pkg: dict, *, work_type: str = "article",
                  facts: str = "") -> dict:
    """存量发布包自愈：剥结构标签、标题单独成段、空洞文降级阻断。"""
    pkg = dict(pkg or {})
    titles = []
    for t in pkg.get("titles") or []:
        t = strip_internal_markers(str(t), aggressive=True).strip()[:30]
        if t and t not in titles:
            titles.append(t)
    body = normalize_paragraphs(strip_internal_markers(
        str(pkg.get("body") or ""), aggressive=True))
    # 正文首段若就是标题，删掉（标题在后台单独填）
    paras = body.split("\n\n") if body else []
    if paras and titles and paras[0].strip() in titles:
        paras = paras[1:]
        body = "\n\n".join(paras)
    quality = empty_talk_check(body, facts, work_type=work_type) if body else None
    # 头条子集门禁：英文整句/金额尺度硬伤阻断复制；标题金融词与
    # 对白过载是小说口径，财经新闻标题合法，不套用
    gate_hard = [i for i in (_checks.check_foreign_language(body)
                             + _checks.check_amount_scale(body))
                 if i.get("severity") in ("major", "critical")] if body else []
    pkg.update({"titles": titles, "title": titles[0] if titles else "",
                "copy_title": titles[0] if titles else "",
                "body": "" if gate_hard else body,
                "copy_body": "" if gate_hard else body,
                "quality": quality,
                "gate_blocked_reasons": [
                    f"{i['type']}：{i['evidence']}" for i in gate_hard]})
    return pkg


async def create_work(db: Database, *, title: str, domain: str = "综合",
                      work_type: str = "article", event_title: str = "",
                      source_url: str = "", facts: str = "",
                      llm_caller=None, fetcher=None) -> dict:
    """生成头条文章/微头条发布包（人工发布）。

    必须有来源具体事实（手填 facts 或 source_url 抓取正文），只有热点
    标题不生成空洞文；正文剥一切结构标签，标题单独成段可复制；
    合规/空话门禁拦截时不给可复制正文，写明原因。
    """
    if work_type not in ("article", "micro"):
        raise ValueError("作品类型只能是头条文章或微头条")
    source_url = validate_http_url(source_url)  # 入库前校验，防 javascript: 等
    event = strip_internal_markers(event_title or title, aggressive=True)
    facts = (facts or "").strip()
    fetch_error = ""
    if not facts_sufficient(facts)[0] and source_url:
        try:
            page_html, _ = await (fetcher or fetch_public_html)(source_url)
            fetched = html_to_facts(page_html)
            if len(fetched) > len(facts):
                facts = fetched
        except Exception as e:  # noqa: BLE001 - 抓不到留痕，不编造事实
            fetch_error = str(e)[:160]
    ok_facts, facts_reason = facts_sufficient(facts)
    titles, body, image_tips, quality = [], "", [], None
    blocked_reasons: list[str] = []
    if not ok_facts:
        blocked_reasons.append(facts_reason + (
            f"（来源抓取失败：{fetch_error}）" if fetch_error else ""))
    else:
        caller = llm_caller
        if caller is None:
            from .llm import call_json
            caller = call_json
        length = "300字内" if work_type == "micro" else "600-1000字"
        feedback = ""
        for _attempt in range(2):  # 空话门禁不过带原因返工一次
            try:
                res = await caller(
                    db, task_type="publishing_meta", agent="publishing_manager",
                    system="你是头条创作者。只能依据给定的来源事实写作，"
                           "把谁、何时、何地、发生了什么、关键数字写具体；"
                           "事实里没有的绝不编造，也不许用尚待核实/释放信号/"
                           "引发关注等空话凑字。正文是能直接粘贴发布的成稿："
                           "禁止出现【标题钩子】【事件脉络】等任何结构标签，"
                           "禁止把标题写进正文。标题单独给，2-30字。"
                           '输出 JSON：{"titles":[str,str,str],"body":str,'
                           '"image_tips":[str]}',
                    user=f"热点事件：{event}\n领域：{domain}\n"
                         f"类型：{'微头条' if work_type == 'micro' else '头条文章'}"
                         f"（{length}）\n来源事实（只能用这些）：\n{facts[:4000]}"
                         + (f"\n\n上一稿不合格：{feedback}，请重写，"
                            "逐条写进来来源里的具体时间/地点/数字。"
                            if feedback else ""),
                    temperature=0.7, max_tokens=3000)
                parsed = res.get("parsed") or {}
            except Exception:  # noqa: BLE001 - 模型失败不拿模板骨架冒充成稿
                parsed = {}
                blocked_reasons.append("模型生成失败，未生成正文，请重试")
                break
            titles = [strip_internal_markers(str(t), aggressive=True)[:30]
                      for t in parsed.get("titles") or []]
            titles = [t for t in titles if len(t) >= 2][:3]
            body = normalize_paragraphs(strip_internal_markers(
                str(parsed.get("body") or ""), aggressive=True))
            paras = body.split("\n\n") if body else []
            if paras and paras[0].strip() in titles:
                body = "\n\n".join(paras[1:])
            image_tips = [str(t)[:120] for t in parsed.get("image_tips") or []][:5]
            quality = empty_talk_check(body, facts, work_type=work_type)
            if quality["passed"] and titles:
                blocked_reasons = []
                break
            feedback = "；".join(quality["reasons"] or ["缺标题"])
            blocked_reasons = quality["reasons"] or ["模型没给出可用标题"]
    if not image_tips:
        image_tips = ["配图建议：使用自有或已授权图片，避免盗用新闻原图",
                      "封面大字不超过两行，突出事件关键词"]
    compliance = compliance_check(body + " ".join(titles))
    if not compliance["passed"]:
        blocked_reasons += [h["label"] for h in compliance["hits"]]
    gate_hard = [i for i in (_checks.check_foreign_language(body)
                             + _checks.check_amount_scale(body))
                 if i.get("severity") in ("major", "critical")]
    blocked_reasons += [f"{i['type']}：{i['evidence']}" for i in gate_hard]
    ready = not blocked_reasons and bool(body) and bool(titles)
    package = {
        "title": titles[0] if titles else "",
        "copy_title": titles[0] if titles else "",
        "titles": titles,
        "body": body if ready else "",
        "copy_body": body if ready else "",
        "quality": quality,
        "image_tips": image_tips,
        "source_note": f"热点来源：{source_url or '手工填写的来源事实'}；"
                       "发布前核对事实，以官方通报为准。",
        "fact_check_note": compliance["note"],
        "publish_checklist": ["标题单独粘贴到标题栏（2-30字）",
                              "正文粘贴到正文区，不带结构标签",
                              "核对事实与来源", "配图版权确认",
                              "人工在头条后台发布", "发布后回填数据复盘"],
    }
    doc = {
        "_id": new_id("ttwork_"), "title": (titles[0] if titles else title)[:80],
        "domain": domain, "work_type": work_type, "event_title": event,
        "source_url": source_url, "facts": facts[:4000],
        "status": "ready" if ready else "blocked",
        "blocked_reasons": blocked_reasons,
        "package": package, "compliance": compliance,
        "created_at": now(), "updated_at": now(),
    }
    await db.col("toutiao_works").insert_one(doc)
    await db.log("toutiao",
                 f"头条{'文章' if work_type == 'article' else '微头条'}发布包"
                 f"《{doc['title']}》{'已生成' if ready else '被拦截：' + '；'.join(blocked_reasons)}")
    return serialize(doc)

async def maybe_collect_due(db: Database, *, fetcher: Fetcher | None = None):
    """到期主动采集；关闭/未到期返回 None，失败留痕不打死 worker。"""
    settings = await db.get_settings()
    if not settings.get("toutiao_auto_enabled", True):
        return None
    if not settings.get("worker_enabled", True):
        return None
    await ensure_preset_sources(db)
    interval = max(1, int(settings.get("toutiao_collect_interval_hours") or 6))
    latest = await db.col("toutiao_entries").find_one(
        {}, sort=[("collected_at", -1)])
    if latest and latest.get("collected_at"):
        if now() < latest["collected_at"] + timedelta(hours=interval):
            return None
    return await collect(db, fetcher=fetcher)
