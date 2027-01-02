"""海外模块：KDP/Webnovel/Dreame 市场研究、套路映射、本地化再创作、
英文生成审稿、发布包与复盘。设计见 docs/10。

边界：只采集公开榜单元数据（robots 合规、不登录、失败留痕不编造）；
不直译——国内题材只借故事引擎，人物/文化/场景/钩子按欧美套路
再创作；不自动发布、不模拟登录、不代办收款与税务（仅清单提示）；
模型归属只进元数据，正文与发布包正文不带归属标记。
"""
from __future__ import annotations

import asyncio
import hashlib
import re
from datetime import timedelta
from typing import Any, Awaitable, Callable

from .attribution import attribution_from_result
from .db import Database, DuplicateKeyError
from .market_auto import (MarketFetchError, classify_fetch_error,
                          fetch_public_html, parse_ranking_html)
from .netguard import is_valid_http_url
from .utils import new_id, normalize_paragraphs, now, serialize, strip_internal_markers

PLATFORMS = ["KDP", "Webnovel", "Dreame"]
RATINGS = ["clean", "sweet", "steamy", "explicit"]
RATING_LABELS = {"clean": "清水", "sweet": "甜宠", "steamy": "火辣",
                 "explicit": "成人向"}

# 欧美网文套路库：读者期待/钩子/付费卡点/分级/关键词种子/榜单归类词
TROPE_LIBRARY: list[dict[str, Any]] = [
    {"key": "fated_mates_werewolf", "name_en": "Fated Mates Werewolf",
     "name_cn": "狼人命定伴侣", "platforms": ["Dreame", "Webnovel", "KDP"],
     "audience": "女性读者为主",
     "expectation": "Alpha 男主、命定伴侣印记、拒绝伴侣后追悔、族群权力斗争",
     "hook": "开篇被命定伴侣当众拒绝或发现伴侣身份，身份落差拉满",
     "paywall": "标记/结契前一章卡点，身份揭晓章解锁",
     "rating_hint": "steamy 起步，Dreame 常见成人向，须按平台分级标注",
     "keywords": ["fated mates", "alpha werewolf", "rejected mate",
                  "werewolf romance", "shifter romance", "luna",
                  "paranormal romance"],
     "match_words": ["alpha", "werewolf", "fated mate", "rejected mate",
                     "luna", "shifter", "wolf"]},
    {"key": "vampire_romance", "name_en": "Vampire Romance",
     "name_cn": "吸血鬼言情", "platforms": ["KDP", "Webnovel", "Dreame"],
     "audience": "女性读者为主",
     "expectation": "永生男主、血契、猎人与猎物身份反转、哥特氛围",
     "hook": "初遇即被标记或目睹不该看的秘密",
     "paywall": "血契缔结/身份暴露前卡点",
     "rating_hint": "steamy，血腥描写适度",
     "keywords": ["vampire romance", "blood bond", "vampire king",
                  "dark paranormal", "immortal lover", "gothic romance",
                  "vampire mate"],
     "match_words": ["vampire", "blood bond", "immortal", "vamp"]},
    {"key": "billionaire_contract_marriage",
     "name_en": "Billionaire Contract Marriage",
     "name_cn": "亿万富翁契约婚姻", "platforms": ["KDP", "Dreame", "Webnovel"],
     "audience": "女性读者为主",
     "expectation": "契约条款、假戏真做、豪门家庭阻力、身份反转打脸",
     "hook": "开篇签契约或被迫联姻，条款里埋雷",
     "paywall": "契约到期/真心告白/前任回归卡点",
     "rating_hint": "sweet 到 steamy 均可",
     "keywords": ["billionaire romance", "contract marriage",
                  "marriage of convenience", "fake marriage",
                  "ceo romance", "arranged marriage", "billionaire husband"],
     "match_words": ["billionaire", "contract marriage", "ceo",
                     "arranged marriage", "fake marriage"]},
    {"key": "revenge_heroine", "name_en": "Revenge Heroine",
     "name_cn": "复仇女主", "platforms": ["Webnovel", "Dreame", "KDP"],
     "audience": "女性读者为主",
     "expectation": "背叛开局、蛰伏变强、逐个清算、爽点密集",
     "hook": "开篇被最亲近的人背叛，立誓复仇",
     "paywall": "第一次反击成功前卡点，身份揭晓章解锁",
     "rating_hint": "sweet 到 steamy，暴力描写适度",
     "keywords": ["revenge romance", "betrayed heroine", "strong female lead",
                  "comeback story", "revenge drama", "second chance revenge",
                  "rags to riches"],
     "match_words": ["revenge", "betrayed", "comeback", "vengeance"]},
    {"key": "mafia_romance", "name_en": "Mafia Romance",
     "name_cn": "黑手党言情", "platforms": ["KDP", "Dreame"],
     "audience": "女性读者为主",
     "expectation": "危险男主、联姻/抵债、家族战争、占有欲与保护欲",
     "hook": "被当作交易筹码送到男主面前",
     "paywall": "家族开战/男主受伤/秘密暴露卡点",
     "rating_hint": "explicit 常见，KDP 须正确分级与关键词避讳",
     "keywords": ["mafia romance", "dark romance", "arranged marriage mafia",
                  "mafia boss", "enemies to lovers", "possessive hero",
                  "italian mafia"],
     "match_words": ["mafia", "dark romance", "mob boss", "cartel"]},
    {"key": "rebirth_revenge", "name_en": "Rebirth & Second Chance Revenge",
     "name_cn": "重生复仇", "platforms": ["Webnovel", "Dreame"],
     "audience": "女性读者为主",
     "expectation": "惨死重生、预知先机、改命打脸、换男主",
     "hook": "死亡瞬间重生回关键节点",
     "paywall": "改命第一步/前世仇人登场卡点",
     "rating_hint": "sweet 到 steamy",
     "keywords": ["rebirth romance", "second chance", "time travel revenge",
                  "reborn heroine", "revenge rebirth", "do over",
                  "second life"],
     "match_words": ["rebirth", "reborn", "second chance", "second life"]},
    {"key": "office_romance", "name_en": "Office Romance",
     "name_cn": "办公室恋情", "platforms": ["KDP", "Webnovel"],
     "audience": "女性读者为主",
     "expectation": "毒舌上司、职场交锋、地下恋情、身份差距",
     "hook": "入职第一天得罪大老板或一夜情对象变上司",
     "paywall": "恋情曝光危机/升职抉择卡点",
     "rating_hint": "sweet 到 steamy",
     "keywords": ["office romance", "boss romance", "workplace romance",
                  "enemies to lovers office", "ceo secretary",
                  "forbidden office", "grumpy boss"],
     "match_words": ["office romance", "boss", "workplace", "secretary"]},
    {"key": "secret_baby", "name_en": "Secret Baby",
     "name_cn": "秘密宝宝", "platforms": ["KDP", "Dreame"],
     "audience": "女性读者为主",
     "expectation": "多年后带娃重逢、男主追悔、亲子温情与身份拉扯",
     "hook": "重逢时孩子喊出关键称呼或被男主撞见",
     "paywall": "亲子关系确认前卡点",
     "rating_hint": "sweet 到 steamy",
     "keywords": ["secret baby", "second chance romance", "single mother",
                  "billionaire baby", "surprise baby", "reunion romance",
                  "pregnant romance"],
     "match_words": ["secret baby", "baby", "pregnant", "single mom"]},
    {"key": "academy_magic", "name_en": "Magic Academy / Chosen One",
     "name_cn": "异能学院", "platforms": ["Webnovel", "KDP"],
     "audience": "男女读者均可",
     "expectation": "天赋觉醒、学院竞争、导师与宿敌、秘境试炼",
     "hook": "测评垫底却觉醒禁忌天赋",
     "paywall": "大比/试炼生死关卡点",
     "rating_hint": "clean 到 sweet，未成年角色禁止成人内容",
     "keywords": ["magic academy", "chosen one", "litrpg academy",
                  "supernatural academy", "hidden power", "fantasy academy",
                  "progression fantasy"],
     "match_words": ["academy", "chosen one", "magic school", "litrpg"]},
    {"key": "system_progression", "name_en": "System / Progression Fantasy",
     "name_cn": "系统升级流", "platforms": ["Webnovel", "KDP"],
     "audience": "男性读者为主",
     "expectation": "系统面板、数值成长、副本与排行榜、爽点量化",
     "hook": "绝境绑定系统或重生带系统",
     "paywall": "突破大境界/副本首杀卡点",
     "rating_hint": "clean，暴力描写适度",
     "keywords": ["litrpg", "progression fantasy", "system apocalypse",
                  "cultivation", "level up", "dungeon core",
                  "weak to strong"],
     "match_words": ["litrpg", "system", "cultivation", "level up",
                     "progression"]},
]
TROPE_BY_KEY = {t["key"]: t for t in TROPE_LIBRARY}

# 国内题材 -> 海外套路映射（故事引擎可迁移，表层全部换）
GENRE_MAPPING: list[dict[str, Any]] = [
    {"domestic": "豪门总裁/契约婚姻",
     "tropes": ["billionaire_contract_marriage", "office_romance"],
     "rationale": "契约条款与假戏真做是欧美言情硬通货，换西式豪门与律师条款即可"},
    {"domestic": "重生复仇/打脸爽文",
     "tropes": ["rebirth_revenge", "revenge_heroine"],
     "rationale": "背叛-蛰伏-清算节奏与 Webnovel/Dreame 付费解锁天然契合"},
    {"domestic": "追妻火葬场",
     "tropes": ["secret_baby", "billionaire_contract_marriage"],
     "rationale": "追悔型男主在欧美对应 grovel/second chance，带娃重逢放大情绪"},
    {"domestic": "宫斗宅斗",
     "tropes": ["mafia_romance", "revenge_heroine"],
     "rationale": "家族权力斗争平移为黑手党家族或豪门继承战，去掉宫廷称谓体系"},
    {"domestic": "玄幻修仙/升级流",
     "tropes": ["system_progression", "academy_magic"],
     "rationale": "修炼体系换系统面板/学院天赋，数值爽点保留、术语全换"},
    {"domestic": "都市异能/灵异",
     "tropes": ["fated_mates_werewolf", "vampire_romance"],
     "rationale": "超自然设定平移狼人/吸血鬼族群，命定伴侣替代姻缘线"},
    {"domestic": "职场逆袭",
     "tropes": ["office_romance", "revenge_heroine"],
     "rationale": "职场交锋加恋情线，欧美办公室恋情货架成熟"},
    {"domestic": "年代言情/种田",
     "tropes": ["secret_baby", "rebirth_revenge"],
     "rationale": "年代背景难平移，抽取重生改命与家庭温情引擎换现代小镇背景"},
]

SEED_MARKER_ID = "__overseas_sources_seeded__"
# 换源迁移标记：旧预置源（Amazon KDP 榜单页返回机器人验证/非 200、
# Webnovel 排行页被 Cloudflare 403）实测不可达，换成可达且 robots
# 允许的公开来源；存量库拉新版后自动删除旧预置行、补齐新源。
SOURCE_MIGRATION_ID = "__overseas_sources_v2__"
RETIRED_SEED_KEYS = ["kdp_bestsellers", "kdp_romance", "webnovel_ranking"]
PRESET_SOURCES: list[dict[str, Any]] = [
    {"seed_key": "apple_books_paid", "name": "Apple Books 付费畅销榜",
     "platform": "Apple Books",
     "url": "https://rss.marketingtools.apple.com/api/v2/us/books/top-paid/50/books.json"},
    {"seed_key": "apple_books_free", "name": "Apple Books 免费畅销榜",
     "platform": "Apple Books",
     "url": "https://rss.marketingtools.apple.com/api/v2/us/books/top-free/50/books.json"},
    {"seed_key": "wattpad_romance", "name": "Wattpad 言情热门",
     "platform": "Wattpad", "url": "https://www.wattpad.com/stories/romance"},
    {"seed_key": "wuxiaworld_novels", "name": "Wuxiaworld 热门小说",
     "platform": "Wuxiaworld", "url": "https://www.wuxiaworld.com/novels"},
    {"seed_key": "alphanovel_hot", "name": "AlphaNovel 热门言情",
     "platform": "AlphaNovel", "url": "https://alphanovel.io/"},
    {"seed_key": "dreame_ranking", "name": "Dreame 热门榜",
     "platform": "Dreame", "url": "https://www.dreame.com/ranking"},
]


def classify_trope(title: str) -> str | None:
    """榜单书名按套路关键词归类；无命中返回 None，不硬凑。"""
    low = f" {(title or '').lower()} "
    best, best_hits = None, 0
    for trope in TROPE_LIBRARY:
        hits = sum(1 for w in trope["match_words"] if w in low)
        if hits > best_hits:
            best, best_hits = trope["key"], hits
    return best


def heat_score(*, rank: int | None, rank_delta: int | None = None,
               cross_platforms: int = 1, age_hours: float = 0) -> float:
    base = max(0.0, 100.0 - (rank or 50) * 1.2)
    delta = max(-15.0, min(15.0, float(rank_delta or 0) * 1.5))
    cross = min(20.0, max(0, cross_platforms - 1) * 10.0)
    score = base + delta + cross
    if age_hours > 24 * 14:
        score *= 0.25
    elif age_hours > 24 * 7:
        score *= 0.5
    elif age_hours > 24 * 3:
        score *= 0.75
    return round(score, 1)


async def ensure_preset_sources(db: Database) -> int:
    """种子新预置源并迁移存量：旧 KDP/Webnovel 预置行自动删除
    （只删系统预置行，用户自建来源不动），新源缺失才补齐；
    用户已停用的新源不复活（行还在就不重插）。"""
    if await db.col("system_settings").find_one({"_id": SOURCE_MIGRATION_ID}):
        return 0
    inserted, ts = 0, now()
    await db.col("overseas_sources").delete_many(
        {"seed_key": {"$in": RETIRED_SEED_KEYS}, "is_preset": True})
    for preset in PRESET_SOURCES:
        try:
            await db.col("overseas_sources").insert_one({
                "_id": f"ovsrc_seed_{preset['seed_key']}", **preset,
                "enabled": True, "is_preset": True, "health_status": "未采集",
                "last_collected_at": None, "last_error": "",
                "last_entry_count": 0, "created_at": ts, "updated_at": ts})
            inserted += 1
        except DuplicateKeyError:
            continue
    for marker in (SEED_MARKER_ID, SOURCE_MIGRATION_ID):
        try:
            await db.col("system_settings").insert_one(
                {"_id": marker, "seeded_at": ts})
        except DuplicateKeyError:
            pass  # 并发首启另一进程已落标记，不崩
    return inserted


_collect_lock = asyncio.Lock()


Fetcher = Callable[[str], Awaitable[tuple[str, str]]]


async def collect(db: Database, *, fetcher: Fetcher | None = None) -> dict:
    """采集启用来源公开榜单；单来源失败留痕不编造、不打死整体。

    采集互斥：已有采集在跑时返回 already_running，不并发重复抓。
    """
    if _collect_lock.locked():
        return {"results": [], "inserted": 0, "already_running": True,
                "collected_at": serialize(now())}
    async with _collect_lock:
        return await _collect_locked(db, fetcher=fetcher)


async def _collect_locked(db: Database, *,
                          fetcher: Fetcher | None = None) -> dict:
    await ensure_preset_sources(db)
    fetch = fetcher or (lambda url: fetch_public_html(url))
    sources = [s async for s in db.col("overseas_sources").find(
        {"enabled": True}).sort("created_at", 1)]
    ts = now()
    results, inserted_total = [], 0
    parsed: list[tuple[dict, list[dict]]] = []
    title_platforms: dict[str, set] = {}
    for source in sources:
        try:
            page_html, final_url = await fetch(source["url"])
            items = parse_ranking_html(page_html, base_url=final_url, limit=50)
            if not items:
                raise MarketFetchError(
                    "页面已获取但未解析到榜单条目（JS 渲染、结构变化或反爬拦截）",
                    kind="parse_empty")
            parsed.append((source, items))
            for it in items:
                title_platforms.setdefault(it["title"].lower(), set()).add(
                    source["platform"])
            results.append({"source": source["name"], "status": "success",
                            "parsed": len(items), "error": ""})
        except Exception as e:  # noqa: BLE001
            kind, detail = classify_fetch_error(e)
            results.append({"source": source["name"], "status": "failed",
                            "parsed": 0, "error": detail[:240],
                            "error_kind": kind})
            await db.col("overseas_sources").update_one(
                {"_id": source["_id"]},
                {"$set": {"health_status": "已跳过" if kind in (
                              "robots", "login_wall", "anti_bot") else "异常",
                          "last_error": detail[:240],
                          "last_error_kind": kind,
                          "last_collected_at": ts, "updated_at": ts}})
    for source, items in parsed:
        inserted = 0
        for it in items:
            prev = await db.col("overseas_entries").find_one(
                {"platform": source["platform"], "title": it["title"]},
                sort=[("collected_at", -1)])
            rank_delta = (prev["rank"] - it["rank"]) if prev and prev.get("rank") \
                and it.get("rank") else None
            cross = len(title_platforms.get(it["title"].lower(),
                                            {source["platform"]}))
            dedupe = hashlib.sha1(
                f"{source['platform']}|{it['title']}|{ts:%Y-%m-%d}".encode()
            ).hexdigest()
            try:
                await db.col("overseas_entries").insert_one({
                    "_id": new_id("ov_"), "dedupe_key": dedupe,
                    "platform": source["platform"],
                    "source_name": source["name"], "title": it["title"],
                    "author": it.get("author") or "", "rank": it.get("rank"),
                    "rank_delta": rank_delta,
                    "trope_key": classify_trope(it["title"]),
                    "cross_platforms": cross,
                    "heat_score": heat_score(rank=it.get("rank"),
                                             rank_delta=rank_delta,
                                             cross_platforms=cross),
                    "source_url": it.get("source_url")
                    if is_valid_http_url(it.get("source_url") or "") else "",
                    "collected_at": ts, "created_at": ts, "updated_at": ts})
                inserted += 1
            except DuplicateKeyError:
                continue
        inserted_total += inserted
        await db.col("overseas_sources").update_one(
            {"_id": source["_id"]},
            {"$set": {"health_status": "正常", "last_error": "",
                      "last_entry_count": len(items),
                      "last_collected_at": ts, "updated_at": ts}})
    await db.log("overseas",
                 f"海外榜单采集完成：成功 "
                 f"{sum(r['status'] == 'success' for r in results)}/{len(results)} "
                 f"个来源，新增 {inserted_total} 条")
    return {"results": results, "inserted": inserted_total,
            "collected_at": serialize(ts)}


def trope_heat(entries: list[dict]) -> list[dict]:
    """套路热度排行：条目数/热度合计/平均涨跌/平台分布/头部书名。"""
    by: dict[str, list[dict]] = {}
    for e in entries:
        if e.get("trope_key"):
            by.setdefault(e["trope_key"], []).append(e)
    rows = []
    for key, items in by.items():
        deltas = [i["rank_delta"] for i in items if i.get("rank_delta") is not None]
        top = max(items, key=lambda i: i.get("heat_score") or 0)
        rows.append({
            "trope_key": key, "name_cn": TROPE_BY_KEY[key]["name_cn"],
            "name_en": TROPE_BY_KEY[key]["name_en"], "count": len(items),
            "heat": round(sum(i.get("heat_score") or 0 for i in items), 1),
            "avg_rank_delta": round(sum(deltas) / len(deltas), 1) if deltas else None,
            "platforms": sorted({i["platform"] for i in items}),
            "top_title": top["title"]})
    return sorted(rows, key=lambda r: -r["heat"])


def mapping_suggestions(entries: list[dict] | None = None) -> list[dict]:
    """国内题材映射建议，附当前榜单证据（该套路条目数）。"""
    heat = {r["trope_key"]: r for r in trope_heat(entries or [])}
    out = []
    for m in GENRE_MAPPING:
        tropes = []
        for key in m["tropes"]:
            t = TROPE_BY_KEY[key]
            tropes.append({"trope_key": key, "name_cn": t["name_cn"],
                           "name_en": t["name_en"], "platforms": t["platforms"],
                           "evidence_count": (heat.get(key) or {}).get("count", 0),
                           "evidence_heat": (heat.get(key) or {}).get("heat", 0)})
        out.append({"domestic": m["domestic"], "rationale": m["rationale"],
                    "tropes": tropes})
    return out


# ---------- 英文校对 / 质量 / 合规（确定性） ----------

_CJK = re.compile(r"[\u4e00-\u9fff]")
_CLICHES = ["heart skipped a beat", "breath she didn't know she was holding",
            "orbs", "ministrations", "let out a breath she didn't realize"]
_EXPLICIT_WORDS = ["cock", "pussy", "cum ", "fucked", "moaned loudly"]
_MINOR_SEXUAL = re.compile(
    r"(underage|minor|sixteen|seventeen|15-year|16-year|17-year|"
    r"high school girl|schoolgirl)[^.]{0,80}"
    r"(sex|naked|bed|kissed passionately|moan)", re.I)


def english_proof_check(text: str) -> dict:
    """母语级校对的确定性层：抓机械问题与直译残留，不替代母语编辑。"""
    text = text or ""
    issues: list[dict] = []
    words = re.findall(r"[A-Za-z']+", text)
    if _CJK.search(text):
        issues.append({"label": "中文残留（直译痕迹）", "severity": "major",
                       "evidence": "".join(_CJK.findall(text)[:10])})
    for m in re.finditer(r"\b(\w+)\s+\1\b", text, re.I):
        if m.group(1).lower() not in ("had", "that"):
            issues.append({"label": "重复词", "severity": "minor",
                           "evidence": m.group(0)})
            break
    if re.search(r"\s[,.!?;:]", text):
        issues.append({"label": "标点前多余空格", "severity": "minor",
                       "evidence": re.search(r".{0,20}\s[,.!?;:].{0,10}",
                                             text).group(0).strip()})
    if re.search(r"(?<=[.!?]\s)[a-z]", text):
        issues.append({"label": "句首未大写", "severity": "minor",
                       "evidence": ""})
    if text.count('"') % 2 == 1:
        issues.append({"label": "对话引号不成对", "severity": "major",
                       "evidence": f"双引号 {text.count(chr(34))} 个"})
    sentences = [s for s in re.split(r"[.!?]+", text) if s.strip()]
    avg_len = (len(words) / len(sentences)) if sentences else 0
    if avg_len > 28:
        issues.append({"label": "平均句长过长，节奏拖沓", "severity": "minor",
                       "evidence": f"平均 {avg_len:.0f} 词/句"})
    adverbs = [w for w in words if w.lower().endswith("ly") and len(w) > 4]
    adv_ratio = len(adverbs) / max(1, len(words))
    if adv_ratio > 0.04:
        issues.append({"label": "副词密度过高", "severity": "minor",
                       "evidence": f"{adv_ratio:.1%}"})
    low = text.lower()
    for c in _CLICHES:
        if c in low:
            issues.append({"label": "言情套话词", "severity": "minor",
                           "evidence": c})
    dialogue = sum(len(m) for m in re.findall(r'"[^"]*"', text))
    return {"issues": issues, "word_count": len(words),
            "avg_sentence_words": round(avg_len, 1),
            "dialogue_ratio": round(dialogue / max(1, len(text)), 3),
            "note": "确定性校对只抓机械问题，习语与对话自然度须真实模型审稿+人工抽查。"}


def english_quality_score(text: str, *, target_words: int = 1500) -> dict:
    """海外连载质量评分：开篇钩子/对话/章末钩子/字数/可读性。"""
    proof = english_proof_check(text)
    words = proof["word_count"]
    head = " ".join((text or "").split()[:300]).lower()
    tail = " ".join((text or "").split()[-120:]).lower()
    hook_words = ["but", "suddenly", "secret", "never", "dead", "marry",
                  "contract", "mate", "blood", "revenge", "billionaire",
                  "alpha", "betray", "pregnant", "kill"]
    dims = {}
    dims["opening_hook"] = min(100, 55 + 9 * sum(w in head for w in hook_words))
    dims["dialogue"] = 90 if 0.15 <= proof["dialogue_ratio"] <= 0.6 else \
        65 if proof["dialogue_ratio"] > 0 else 40
    dims["cliffhanger"] = 90 if any(w in tail for w in
                                    ["but", "suddenly", "?", "secret",
                                     "tomorrow", "never", "door"]) else 55
    ratio = words / max(1, target_words)
    dims["length"] = 95 if 0.8 <= ratio <= 1.3 else 70 if ratio >= 0.5 else 40
    dims["readability"] = 90 if 10 <= proof["avg_sentence_words"] <= 22 else 65
    penalty = sum(12 if i["severity"] == "major" else 4
                  for i in proof["issues"])
    total = max(0, round(sum(dims.values()) / len(dims) - penalty, 1))
    return {"total_score": total, "dimensions": dims, "proof": proof}


def overseas_compliance_check(text: str, *, rating: str = "sweet") -> dict:
    """海外平台合规：未成年性内容硬拦截；成人描写与分级匹配；AI 披露必填。"""
    low = (text or "").lower()
    hits, blocked = [], False
    if _MINOR_SEXUAL.search(text or ""):
        blocked = True
        hits.append({"label": "疑似未成年性内容（全平台零容忍，硬拦截）",
                     "severity": "critical"})
    explicit = [w for w in _EXPLICIT_WORDS if w in low]
    if explicit and rating in ("clean", "sweet"):
        hits.append({"label": f"成人描写与分级「{RATING_LABELS[rating]}」不匹配，"
                              "须提高分级或删改", "severity": "major",
                     "evidence": "、".join(explicit[:3])})
    return {"passed": not blocked and not any(
                h["severity"] in ("critical", "major") for h in hits),
            "blocked": blocked, "hits": hits, "rating": rating,
            "ai_disclosure_required": True,
            "note": "KDP 须在后台如实披露 AI 生成内容；Webnovel/Dreame "
                    "以签约合同与平台最新规则为准。"}


# ---------- 作品：本地化再创作 / 英文生成 / 发布包 / 复盘 ----------

_CJK_RE = re.compile(r"[\u4e00-\u9fff]")


def _clean_cn(value: Any, *, limit: int = 240) -> str:
    """只接受确有中文的展示文案，避免把英文简介冒充中文梗概。"""
    text = re.sub(r"\s+", " ", str(value or "")).strip()
    return text[:limit] if _CJK_RE.search(text) else ""


def _work_title_cn(work: dict) -> str:
    outline = work.get("outline") or {}
    return (_clean_cn(work.get("title_cn"), limit=80)
            or _clean_cn(outline.get("title_cn"), limit=80)
            or _clean_cn(work.get("source_title"), limit=80)
            or f"{work.get('trope_name_cn') or '海外言情'}（中文暂定）")


def _work_summary_cn(work: dict) -> tuple[str, str]:
    outline = work.get("outline") or {}
    for value, source in (
            (work.get("summary_cn"), "已生成中文梗概"),
            (outline.get("summary_cn"), "大纲中文梗概"),
            (work.get("premise_cn"), "创作时填写的中文梗概")):
        summary = _clean_cn(value, limit=360)
        if summary:
            return summary, source
    return "", "尚未生成中文梗概"


def _chapter_summary_cn(work: dict, chapter: dict) -> str:
    summary = _clean_cn(chapter.get("summary_cn"), limit=240)
    if summary:
        return summary
    beats = (work.get("outline") or {}).get("chapters") or []
    beat = next((b for b in beats
                 if b.get("number") == chapter.get("number")), {})
    return (_clean_cn(beat.get("summary_cn"), limit=240)
            or _clean_cn(beat.get("hook"), limit=240))


def work_display_state(work: dict) -> dict:
    """给作品卡片的中文展示层：状态、下一步与四步进度。

    只根据已落库事实推导；中文梗概缺失时明确标缺失，不拿英文简介
    或套路说明冒充本作品梗概。
    """
    chapters = sorted(work.get("chapters") or [],
                      key=lambda c: c.get("number") or 0)
    chapter_count = len(chapters)
    target = max(1, int(work.get("target_chapters") or 1))
    has_performance = bool(work.get("performance"))
    summary_cn, summary_source = _work_summary_cn(work)

    if has_performance:
        status_cn = "已发布并回填数据"
        next_step = "继续回填阅读、销量和收益，观察这本书是否值得续写"
        current = "feedback"
    elif chapter_count >= target:
        status_cn = f"章节已写满 {chapter_count}/{target} 章，可准备发布"
        next_step = "打开发布包，核对书名、简介、关键词和合规提示后人工发布"
        current = "package"
    elif chapter_count:
        status_cn = f"已生成 {chapter_count}/{target} 章"
        next_step = (f"继续生成第 {chapter_count + 1} 章；也可以先打开"
                     "发布包检查当前成稿")
        current = "chapters"
    elif work.get("outline"):
        status_cn = "英文大纲完成，尚未生成正文"
        next_step = "点击“生成第 1 章英文正文”，先看开篇钩子是否成立"
        current = "chapters"
    else:
        status_cn = "尚未生成大纲"
        next_step = "先生成英文大纲，再逐章生成正文"
        current = "outline"

    order = ["outline", "chapters", "package", "feedback"]
    labels = {"outline": "大纲", "chapters": "章节",
              "package": "发布包", "feedback": "回填"}
    current_index = order.index(current)
    progress = []
    for index, key in enumerate(order):
        if has_performance and key == "feedback":
            state = "done"
        elif index < current_index:
            state = "done"
        elif index == current_index:
            state = "current"
        else:
            state = "todo"
        progress.append({"key": key, "label": labels[key], "state": state})

    return {
        "title_cn": _work_title_cn(work),
        "summary_cn": summary_cn,
        "summary_source": summary_source,
        "status_cn": status_cn,
        "next_step": next_step,
        "progress": progress,
        "chapter_summaries": [{
            "number": c.get("number"),
            "title": c.get("title") or f"Chapter {c.get('number')}",
            "summary_cn": _chapter_summary_cn(work, c),
            "word_count": c.get("word_count") or 0,
            "quality_score": (c.get("quality") or {}).get("total_score"),
            "compliance_blocked": bool(
                (c.get("compliance") or {}).get("blocked")),
            "model_name": (c.get("attribution") or {}).get("model_name") or "",
        } for c in chapters],
    }


def _fallback_outline(trope: dict, premise: str) -> dict:
    return {
        "title_candidates": [f"The {trope['name_en']} Secret",
                             f"Bound by the {trope['name_en']}"],
        "title_cn": f"{trope['name_cn']}（中文暂定）",
        "summary_cn": _clean_cn(premise, limit=360),
        "subtitle": "A steamy second-chance romance",
        "blurb": (f"She swore she would never go back. He swore she was "
                  f"already his. {premise[:160]}"),
        "characters": [{"name": "Elena Hart", "role": "heroine"},
                       {"name": "Damian Cole", "role": "hero"}],
        "setting": "A modern American city; family empire, contracts, secrets.",
        "chapters": [
            {"number": i + 1, "title": f"Chapter {i + 1}",
             "beat": beat, "summary_cn": "",
             "hook": trope["hook"] if i == 0 else "章末反转钩子",
             "paywall": i in (4, 9)}
            for i, beat in enumerate([
                "Inciting incident and first clash", "Forced proximity",
                "Secret surfaces", "First surrender", "Betrayal reveal",
                "Separation", "Truth about the past", "Allies turn",
                "Climax confrontation", "Confession and choice",
                "Final threat", "Resolution and epilogue hook"])],
        "generated_by": "template"}


async def _source_premise(db: Database, source_type: str,
                          source_id: str) -> dict:
    """改编来源只取故事引擎层（题材/冲突/梗概），不取正文逐句翻译。"""
    if source_type == "adapt_project" and source_id:
        p = await db.col("projects").find_one({"_id": source_id})
        if p:
            return {"title": p.get("title") or "", "genre": p.get("genre") or "",
                    "premise": p.get("premise") or p.get("summary") or ""}
    if source_type == "adapt_short" and source_id:
        s = await db.col("short_stories").find_one({"_id": source_id})
        if s:
            return {"title": s.get("title") or "", "genre": s.get("genre") or "",
                    "premise": s.get("premise") or s.get("summary") or ""}
    return {"title": "", "genre": "", "premise": ""}


async def create_work(db: Database, *, trope_key: str, platform: str = "KDP",
                      source_type: str = "original", source_id: str = "",
                      premise_cn: str = "", rating: str = "steamy",
                      target_chapters: int = 60, chapter_words: int = 1500,
                      llm_caller=None) -> dict:
    if trope_key not in TROPE_BY_KEY:
        raise ValueError("套路不存在，请从套路库选择")
    if platform not in PLATFORMS:
        raise ValueError("目标平台只能是 KDP / Webnovel / Dreame")
    if rating not in RATINGS:
        raise ValueError("内容分级不合法")
    trope = TROPE_BY_KEY[trope_key]
    src = await _source_premise(db, source_type, source_id)
    premise = premise_cn or src["premise"]
    outline, attribution = None, None
    caller = llm_caller
    if caller is None:
        from .llm import call_json
        caller = call_json
    try:
        res = await caller(
            db, task_type="plan_novel", agent="chief_editor",
            system=("You are a US web-fiction editor. Re-create (never "
                    "translate) the story engine into a Western trope novel. "
                    "Western names, settings, cultural references. Output "
                    "JSON only: {\"title_candidates\":[str,str,str],"
                    "\"title_cn\":str,\"summary_cn\":str,"
                    "\"subtitle\":str,\"blurb\":str,\"characters\":"
                    "[{\"name\":str,\"role\":str,\"trait\":str}],\"setting\":str,"
                    "\"chapters\":[{\"number\":int,\"title\":str,\"beat\":str,"
                    "\"summary_cn\":str,\"hook\":str,\"paywall\":bool}]}. "
                    "title_cn is a provisional Chinese title for the author; "
                    "summary_cn is one clear Chinese sentence explaining the "
                    "story; each chapter summary_cn is a short Chinese "
                    "summary for the author. These Chinese fields are UI "
                    "metadata only, never manuscript text. First chapter must "
                    "open with the trope hook; mark paywall cliffhangers."),
            user=(f"Trope: {trope['name_en']} ({trope['expectation']})\n"
                  f"Platform: {platform}; rating: {rating}; "
                  f"chapters: {target_chapters}; words/chapter: {chapter_words}\n"
                  f"Story engine (Chinese premise, re-create do not "
                  f"translate): {premise or 'invent an original premise'}"),
            temperature=0.8, max_tokens=6000)
        parsed = res.get("parsed") or {}
        if parsed.get("chapters"):
            outline = {**parsed, "generated_by": "llm"}
            attribution = attribution_from_result(
                res, agent="chief_editor", task_type="plan_novel",
                stage="overseas_outline")
    except Exception:  # noqa: BLE001 - 模型失败降级骨架并明示，不造稿
        outline = None
    if outline is None:
        outline = _fallback_outline(trope, premise)
    outline["title_cn"] = (
        _clean_cn(outline.get("title_cn"), limit=80)
        or _clean_cn(src["title"], limit=80)
        or f"{trope['name_cn']}（中文暂定）")
    outline["summary_cn"] = (
        _clean_cn(outline.get("summary_cn"), limit=360)
        or _clean_cn(premise, limit=360))
    for beat in outline.get("chapters") or []:
        if isinstance(beat, dict):
            beat["summary_cn"] = _clean_cn(
                beat.get("summary_cn"), limit=240)
    doc = {
        "_id": new_id("ovwork_"), "trope_key": trope_key,
        "trope_name_cn": trope["name_cn"], "platform": platform,
        "title_cn": outline["title_cn"],
        "summary_cn": outline["summary_cn"],
        "source_type": source_type, "source_id": source_id,
        "source_title": src["title"], "premise_cn": premise,
        "rating": rating, "target_chapters": target_chapters,
        "chapter_words": chapter_words, "status": "outlined",
        "outline": outline, "outline_attribution": attribution,
        "chapters": [], "performance": [],
        "created_at": now(), "updated_at": now(),
    }
    await db.col("overseas_works").insert_one(doc)
    await db.log("overseas",
                 f"海外作品大纲已生成：{trope['name_cn']} / {platform}"
                 f"（{'模型' if outline['generated_by'] == 'llm' else '模板骨架'}）")
    return serialize({**doc, **work_display_state(doc)})


async def generate_chapter(db: Database, work_id: str, *,
                           chapter_number: int, llm_caller=None) -> dict:
    """生成英文正文章节并三轨审稿；模型失败如实报错不造稿。"""
    work = await db.col("overseas_works").find_one({"_id": work_id})
    if not work:
        raise ValueError("海外作品不存在")
    trope = TROPE_BY_KEY[work["trope_key"]]
    beats = (work.get("outline") or {}).get("chapters") or []
    beat = next((b for b in beats if b.get("number") == chapter_number),
                {"title": f"Chapter {chapter_number}", "beat": "",
                 "hook": trope["hook"], "paywall": False})
    prev = sorted((c for c in work.get("chapters") or []
                   if c["number"] < chapter_number),
                  key=lambda c: c["number"])
    prev_tail = (prev[-1]["text"][-600:] if prev else "")
    caller = llm_caller
    if caller is None:
        from .llm import call_llm
        caller = call_llm
    res = await caller(
        db, task_type="chapter_draft", agent="writer",
        messages=[
            {"role": "system", "content": (
                "You are a native-English web-fiction author writing for "
                f"{work['platform']} readers. Trope: {trope['name_en']}. "
                f"Rating: {work['rating']}. Write in natural American "
                "English, short paragraphs, dialogue-heavy, end on a "
                "cliffhanger. Never include Chinese or meta commentary.")},
            {"role": "user", "content": (
                f"Chapter {chapter_number}: {beat.get('title')}\n"
                f"Beat: {beat.get('beat')}\nHook: {beat.get('hook')}\n"
                f"Target words: {work['chapter_words']}\n"
                f"Characters: {(work.get('outline') or {}).get('characters')}\n"
                f"Previous chapter ending: {prev_tail}")}],
        temperature=0.85, max_tokens=6000)
    text = (res.get("content") or "").strip()
    if not text:
        raise ValueError("模型返回空正文，未落稿")
    quality = english_quality_score(text, target_words=work["chapter_words"])
    compliance = overseas_compliance_check(text, rating=work["rating"])
    chapter = {
        "number": chapter_number, "title": beat.get("title") or
        f"Chapter {chapter_number}", "text": text,
        "summary_cn": _clean_cn(beat.get("summary_cn"), limit=240),
        "word_count": quality["proof"]["word_count"],
        "paywall": bool(beat.get("paywall")),
        "quality": {k: quality[k] for k in ("total_score", "dimensions")},
        "proof_issues": quality["proof"]["issues"],
        "compliance": compliance,
        "attribution": attribution_from_result(
            res, agent="writer", task_type="chapter_draft",
            stage="overseas_chapter"),
        "created_at": now(),
    }
    # 原子写章：新章号 $push、已有章号定位替换，并发生成不同章不互丢；
    # 两步都未命中说明作品已被删除，如实报错不假成功
    col = db.col("overseas_works")
    res = await col.update_one(
        {"_id": work_id, "chapters.number": {"$ne": chapter_number}},
        {"$push": {"chapters": chapter},
         "$set": {"status": "writing", "updated_at": now()}})
    if not res.matched_count:
        res = await col.update_one(
            {"_id": work_id, "chapters.number": chapter_number},
            {"$set": {"chapters.$": chapter, "status": "writing",
                      "updated_at": now()}})
    if not res.matched_count:
        raise ValueError("海外作品不存在（生成期间已被删除），章节未落稿")
    return serialize(chapter)


async def generate_summary_cn(db: Database, work_id: str, *,
                              llm_caller=None) -> dict:
    """为存量作品补中文暂定名、中文梗概和已有章节中文摘要。

    模型不可用或返回非中文时如实报错，不用英文简介硬凑中文说明。
    """
    work = await db.col("overseas_works").find_one({"_id": work_id})
    if not work:
        raise ValueError("海外作品不存在")
    outline = work.get("outline") or {}
    chapters = sorted(work.get("chapters") or [],
                      key=lambda c: c.get("number") or 0)
    chapter_briefs = [{
        "number": c.get("number"), "title": c.get("title"),
        "excerpt": (c.get("text") or "")[:900],
    } for c in chapters[:80]]
    caller = llm_caller
    if caller is None:
        from .llm import call_json
        caller = call_json
    try:
        res = await caller(
            db, task_type="plan_novel", agent="chief_editor",
            system=("你是给中文作者看的海外小说编辑。只根据提供的英文"
                    "大纲、简介和章节片段，写中文暂定名、一句话中文"
                    "梗概和每章中文摘要。不要翻译正文，不要补写材料里"
                    "没有的情节。只输出 JSON：{\"title_cn\":str,"
                    "\"summary_cn\":str,\"chapters\":[{\"number\":int,"
                    "\"summary_cn\":str}]}。"),
            user=(f"套路：{work.get('trope_name_cn')}\n"
                  f"英文书名候选：{outline.get('title_candidates') or []}\n"
                  f"英文简介：{outline.get('blurb') or ''}\n"
                  f"人物：{outline.get('characters') or []}\n"
                  f"设定：{outline.get('setting') or ''}\n"
                  f"已有章节：{chapter_briefs}"),
            temperature=0.3, max_tokens=4000)
    except Exception as e:  # noqa: BLE001 - 明确失败，不编造中文梗概
        raise ValueError(f"中文梗概生成失败：{e}") from e
    parsed = res.get("parsed") or {}
    title_cn = _clean_cn(parsed.get("title_cn"), limit=80)
    summary_cn = _clean_cn(parsed.get("summary_cn"), limit=360)
    if not title_cn or not summary_cn:
        raise ValueError("模型未返回合格中文标题或梗概，未保存")
    chapter_summaries = {}
    for item in parsed.get("chapters") or []:
        if not isinstance(item, dict):
            continue
        try:
            number = int(item.get("number"))
        except (TypeError, ValueError):
            continue
        text = _clean_cn(item.get("summary_cn"), limit=240)
        if text:
            chapter_summaries[number] = text
    attribution = attribution_from_result(
        res, agent="chief_editor", task_type="plan_novel",
        stage="overseas_summary_cn")
    col = db.col("overseas_works")
    result = await col.update_one(
        {"_id": work_id},
        {"$set": {"title_cn": title_cn, "summary_cn": summary_cn,
                  "summary_attribution": attribution,
                  "outline.title_cn": title_cn,
                  "outline.summary_cn": summary_cn,
                  "updated_at": now()}})
    if not result.matched_count:
        raise ValueError("海外作品不存在（生成期间已被删除），中文梗概未保存")
    for number, text in chapter_summaries.items():
        await col.update_one(
            {"_id": work_id},
            {"$set": {"chapters.$[chapter].summary_cn": text}},
            array_filters=[{"chapter.number": number}])
    saved = await col.find_one({"_id": work_id})
    return serialize({**saved, **work_display_state(saved)})


AI_DISCLOSURE = (
    "AI disclosure: This book was created with the assistance of AI "
    "writing tools. The story, characters, and final editorial decisions "
    "were directed and reviewed by the author. (Disclose AI-generated "
    "content in the KDP dashboard as required; check the platform's "
    "latest policy before publishing.)")

PAYMENT_CHECKLIST = [
    "收款（仅提示，系统不代办）：自行开通 Payoneer 或万里汇，绑定 KDP/"
    "平台收款账户",
    "税务（仅提示）：在 KDP 后台完成税务访谈（如 W-8BEN），以官方要求为准",
    "不向任何第三方提供账户密码；平台后台只本人登录操作",
]


def build_publish_package(work: dict) -> dict:
    """KDP 发布包 + Webnovel/Dreame 差异；正文不带模型归属。"""
    trope = TROPE_BY_KEY[work["trope_key"]]
    outline = work.get("outline") or {}
    chapters = sorted(work.get("chapters") or [],
                      key=lambda c: c.get("number") or 0)
    blocked = []
    blocked_reasons = {}
    for c in chapters:
        comp = c.get("compliance") or {}
        reasons = []
        if comp.get("blocked") or comp.get("passed") is False:
            reasons.append("合规未通过")
        # 发布时重跑英文确定性校对：存量结论不覆盖现正文硬伤
        proof = english_proof_check(c.get("text") or "")
        reasons += [i["label"] for i in proof["issues"]
                    if i.get("severity") == "major"]
        first = next((ln.strip() for ln in (c.get("text") or "").splitlines()
                      if ln.strip()), "")
        if first and first.lower().strip("# ") == \
                str(c.get("title") or "").strip().lower():
            reasons.append("正文首行重复章节标题")
        if proof["dialogue_ratio"] >= 0.85:
            reasons.append("对白过载")
        if reasons:
            blocked.append(c["number"])
            blocked_reasons[str(c["number"])] = reasons
    # 阻断章绝不进发布包正文（只在 blocked_chapters 明示）
    publishable = [c for c in chapters if c["number"] not in blocked]
    manuscript = "\n\n".join(
        f"{strip_internal_markers(c['title'])}\n\n"
        f"{normalize_paragraphs(strip_internal_markers(c['text'] or ''))}"
        for c in publishable)
    pkg = {
        "platform": work["platform"],
        "title_candidates": outline.get("title_candidates") or [],
        "subtitle": outline.get("subtitle") or "",
        "blurb": outline.get("blurb") or "",
        "keywords": trope["keywords"][:7],
        "categories": [f"Fiction > Romance > {trope['name_en']}",
                       "Fiction > Romance > Contemporary",
                       "Fiction > Genre Fiction"],
        "ai_disclosure": AI_DISCLOSURE,
        "cover_spec": "2560 x 1600 px (1.6:1), JPG/TIFF, RGB; "
                      "title readable at thumbnail size",
        "pricing_notes": ("KDP: $2.99-$9.99 享 70% 版税区间（以官方为准）；"
                          "Kindle Unlimited 需 KDP Select 独家 90 天，"
                          "按 KENP 页数分成，独家期间不得在其他平台上架电子版"),
        "manuscript": manuscript,
        "chapter_count": len(publishable),
        "total_chapter_count": len(chapters),
        "word_count": sum(c.get("word_count") or 0 for c in publishable),
        "blocked_chapters": blocked,
        "blocked_reasons": blocked_reasons,
        "checklist": [
            "人工核对书名/简介/关键词与正文一致，不堆砌无关热词",
            "KDP 后台如实披露 AI 生成内容",
            "封面按规格制作，图片须自有或已授权",
            "定价与 KU 独家条款确认后再勾选",
            "人工在平台后台提交，系统不自动发布、不模拟登录",
            *PAYMENT_CHECKLIST,
        ],
        "platform_differences": {
            "KDP": "整本/分卷上架；KU 独家与按页分成；7 关键词+分类决定货架",
            "Webnovel": "连载付费解锁：章长约 1000-1500 词、日更稳定、"
                        "付费卡点章前免费引流；签约多为独家，签前看清条款",
            "Dreame": "连载付费解锁：狼人/黑手党等套路强势；"
                      "成人向分级标注严格，签约独家条款须人工核对",
        },
        "serial_notes": {
            "chapter_words": work.get("chapter_words"),
            "paywall_chapters": [c["number"] for c in publishable
                                 if c.get("paywall")],
            "cadence": "连载平台建议日更 1 章、固定时间更新，存稿 10 章再开书",
        },
    }
    return pkg


async def record_performance(db: Database, work_id: str, *,
                             date: str, sales: int = 0, reads: int = 0,
                             revenue_usd: float = 0.0) -> dict:
    work = await db.col("overseas_works").find_one({"_id": work_id})
    if not work:
        raise ValueError("海外作品不存在")
    entry = {"date": date, "sales": int(sales), "reads": int(reads),
             "revenue_usd": round(float(revenue_usd), 2),
             "recorded_at": now()}
    res = await db.col("overseas_works").update_one(
        {"_id": work_id},
        {"$push": {"performance": entry}, "$set": {"updated_at": now()}})
    if not res.matched_count:
        raise ValueError("海外作品不存在（回填期间已被删除）")
    return serialize(entry)


def performance_by_trope(works: list[dict]) -> list[dict]:
    by: dict[str, dict] = {}
    for w in works:
        row = by.setdefault(w["trope_key"], {
            "trope_key": w["trope_key"],
            "name_cn": TROPE_BY_KEY[w["trope_key"]]["name_cn"],
            "works": 0, "sales": 0, "reads": 0, "revenue_usd": 0.0})
        row["works"] += 1
        for p in w.get("performance") or []:
            row["sales"] += int(p.get("sales") or 0)
            row["reads"] += int(p.get("reads") or 0)
            row["revenue_usd"] = round(
                row["revenue_usd"] + float(p.get("revenue_usd") or 0), 2)
    return sorted(by.values(), key=lambda r: -r["revenue_usd"])


async def overview(db: Database, *, limit: int = 60) -> dict:
    await ensure_preset_sources(db)
    since = now() - timedelta(days=30)
    entries = [e async for e in db.col("overseas_entries").find(
        {"collected_at": {"$gte": since}}).sort("collected_at", -1).limit(500)]
    latest: dict[tuple, dict] = {}
    for e in entries:
        key = (e["platform"], e["title"])
        if key not in latest:
            age = max(0.0, (now() - e["collected_at"]).total_seconds() / 3600)
            e = {**e, "heat_score": heat_score(
                rank=e.get("rank"), rank_delta=e.get("rank_delta"),
                cross_platforms=e.get("cross_platforms", 1), age_hours=age)}
            latest[key] = e
    ranked = sorted(latest.values(), key=lambda e: -e["heat_score"])[:limit]
    sources = [s async for s in db.col("overseas_sources").find({})
               .sort("created_at", 1)]
    works = [w async for w in db.col("overseas_works").find({})
             .sort("created_at", -1).limit(50)]
    # 列表不回正文全文，详情接口再取
    work_rows = [{k: v for k, v in w.items() if k != "chapters"} | {
        "chapter_count": len(w.get("chapters") or []),
        "word_count": sum(c.get("word_count") or 0
                          for c in w.get("chapters") or []),
        **work_display_state(w)}
        for w in works]
    return {
        "entries": serialize(ranked), "sources": serialize(sources),
        "trope_heat": trope_heat(list(latest.values())),
        "tropes": TROPE_LIBRARY,
        "mapping": mapping_suggestions(list(latest.values())),
        "works": serialize(work_rows),
        "performance_by_trope": performance_by_trope(works),
        "platforms": PLATFORMS, "ratings": RATING_LABELS,
        "note": "仅采集公开榜单元数据，robots 合规；真实榜单解析召回以"
                "本机联网结果为准。发布与收款人工办理，系统不代办。",
    }


async def maybe_collect_due(db: Database, *, fetcher: Fetcher | None = None):
    settings = await db.get_settings()
    if not settings.get("overseas_auto_enabled", True):
        return None
    if not settings.get("worker_enabled", True):
        return None
    await ensure_preset_sources(db)
    interval = max(1, int(settings.get("overseas_collect_interval_hours") or 24))
    latest = await db.col("overseas_entries").find_one(
        {}, sort=[("collected_at", -1)])
    if latest and latest.get("collected_at"):
        if now() < latest["collected_at"] + timedelta(hours=interval):
            return None
    return await collect(db, fetcher=fetcher)
