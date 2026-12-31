"""主动市场研究：预置公开榜单、合规采集、快照解析、周期调度、报告与选题候选。

合规边界：只访问公开页面元数据；每次抓取（包括重定向目标）都先校验
robots.txt 与公网地址，不登录、不绕过验证码、不抓取小说正文。robots
禁止、不可用或页面结构无法解析时只记录原因，不编造榜单条目。
"""
from __future__ import annotations

import asyncio
import hashlib
import html as html_lib
import json
import re
from datetime import datetime, timedelta, timezone
from typing import Any, Awaitable, Callable
from urllib.parse import urljoin, urlparse
from urllib.robotparser import RobotFileParser

import httpx

from .agents import market_report_agent, topic_agent
from .db import Database, DuplicateKeyError
from .netguard import normalize_url_path, sanitize_url_for_log, validate_public_url
from .utils import new_id, now, serialize

USER_AGENT = "NovelFactoryBot/1.0 (public market research; respects robots.txt)"
MAX_COLLECT_BYTES = 2 * 1024 * 1024
MAX_ROBOTS_BYTES = 512 * 1024
SEED_MARKER_ID = "__market_sources_seeded__"

PRESET_SOURCES: list[dict[str, Any]] = [
    {
        "seed_key": "qidian_rank",
        "name": "起点人气榜",
        "url": "https://www.qidian.com/rank/",
        "ranking_name": "起点人气榜",
        "access_type": "public_web",
        "source_kind": "official",
        "trust_level": "高",
        "credibility": 0.85,
        "notes": "起点公开榜单页；仅在 robots.txt 允许时采集榜单元数据。",
    },
    {
        "seed_key": "qidian_yuepiao",
        "name": "起点月票榜",
        "url": "https://www.qidian.com/rank/yuepiao?chn=0",
        "ranking_name": "起点月票榜",
        "access_type": "public_web",
        "source_kind": "official",
        "trust_level": "高",
        "credibility": 0.85,
        "notes": "起点公开月票榜；仅在 robots.txt 允许时采集榜单元数据。",
    },
    {
        "seed_key": "fanqie_pawslice_rankings",
        "name": "番茄榜单公开快照（PawSlice）",
        "url": "https://books.pawslice.com/rankings",
        "ranking_name": "番茄榜单",
        "access_type": "public_web",
        "source_kind": "third_party",
        "trust_level": "中",
        "credibility": 0.55,
        "notes": "第三方公开快照，非番茄官方页面；可信度低于官方来源，结论需交叉验证。",
    },
    {
        "seed_key": "fanqie_rank_scout",
        "name": "番茄榜单公开快照（Rank Scout）",
        "url": "https://xiaomomini.github.io/fanqie-rank-scout/",
        "ranking_name": "番茄榜单",
        "access_type": "public_web",
        "source_kind": "third_party",
        "trust_level": "中",
        "credibility": 0.5,
        "notes": "第三方公开快照，非番茄官方页面；可信度低于官方来源，结论需交叉验证。",
    },
]


class MarketFetchError(ValueError):
    """合规抓取失败；kind 用于区分 robots 跳过与普通网络/HTTP 失败。"""

    def __init__(self, message: str, *, kind: str = "fetch"):
        super().__init__(message)
        self.kind = kind


ERROR_KIND_LABELS = {
    "robots": "robots.txt 禁止或不可用",
    "http": "HTTP 非 200 响应",
    "parse_empty": "页面可达但解析为空（JS 渲染或结构变化）",
    "login_wall": "需登录/访客验证（不登录采集）",
    "anti_bot": "被站点反爬拦截",
    "blocked": "地址被安全策略拦截",
    "network": "网络不可达",
    "empty": "页面正文为空",
    "invalid": "来源地址不合法",
    "fetch": "采集失败",
}


def classify_fetch_error(e: Exception) -> tuple[str, str]:
    """把采集异常归类成用户能看懂的原因：(kind, 中文说明)。"""
    msg = str(e)[:240]
    kind = getattr(e, "kind", "") or ""
    low = msg.lower()
    if not kind or kind == "fetch":
        if "robots" in low:
            kind = "robots"
        elif "passport" in low or "visitor" in low or "登录" in msg:
            kind = "login_wall"
        elif "unauthorized ai agent" in low or "反爬" in msg or "probe.js" in low:
            kind = "anti_bot"
        elif msg.startswith("HTTP "):
            kind = "http"
        elif "未解析" in msg or "解析为空" in msg:
            kind = "parse_empty"
        elif any(w in low for w in ("timed out", "timeout", "connect", "dns",
                                     "name resolution", "network")):
            kind = "network"
        else:
            kind = kind or "fetch"
    label = ERROR_KIND_LABELS.get(kind, ERROR_KIND_LABELS["fetch"])
    detail = msg if msg and label not in msg else label
    if detail == label:
        return kind, label
    # 详情本身已是完整人话（含具体状态码/原因）时不再拼分类前缀，避免重复绕口
    if kind in ("http", "anti_bot", "robots", "login_wall") and len(detail) >= 12:
        return kind, detail
    return kind, f"{label}：{detail}"


async def ensure_preset_sources(db: Database) -> int:
    """首次启用主动研究时种子预置来源。

    用持久化标记区分“尚未种子”和“用户已删除”：标记写入后不再复活
    被用户停用/删除的预置来源。已有手工来源时仍补齐预置来源；同名
    来源视为用户已接管，不覆盖。
    """
    marker = await db.col("system_settings").find_one({"_id": SEED_MARKER_ID})
    if marker:
        return 0
    inserted = 0
    ts = now()
    for preset in PRESET_SOURCES:
        doc = {
            "_id": f"msrc_seed_{preset['seed_key']}",
            **preset,
            "genre": "",
            "category": "榜单",
            "enabled": True,
            "is_preset": True,
            "health_status": "未采集",
            "last_collected_at": None,
            "last_attempt_at": None,
            "last_success_at": None,
            "last_error": "",
            "last_entry_count": 0,
            "created_at": ts,
            "updated_at": ts,
        }
        try:
            await db.col("market_sources").insert_one(doc)
            inserted += 1
        except DuplicateKeyError:
            continue
    await db.col("system_settings").update_one(
        {"_id": SEED_MARKER_ID},
        {"$set": {"value": True, "updated_at": now()}},
        upsert=True,
    )
    if inserted:
        await db.log("market", f"已预置 {inserted} 个公开榜单来源，主动市场研究默认开启")
    return inserted


async def _safe_fetch(url: str, *, max_bytes: int, timeout: float = 20,
                      pre_hop_check=None) -> tuple[int, str, str]:
    """SSRF 安全抓取：逐跳校验重定向、流式限大小、总时限防慢滴流。"""
    current = url
    async with asyncio.timeout(timeout * 3):
        async with httpx.AsyncClient(timeout=timeout, follow_redirects=False,
                                     trust_env=False) as client:
            for _hop in range(6):
                await validate_public_url(current)
                if pre_hop_check is not None:
                    await pre_hop_check(current)
                async with client.stream(
                        "GET", current,
                        headers={"User-Agent": USER_AGENT,
                                 "Accept": "text/html,application/xhtml+xml"}) as r:
                    if r.status_code in (301, 302, 303, 307, 308):
                        location = r.headers.get("location")
                        if not location:
                            return r.status_code, "", current
                        current = urljoin(current, location)
                        continue
                    chunks: list[bytes] = []
                    size = 0
                    async for chunk in r.aiter_bytes():
                        size += len(chunk)
                        if size > max_bytes:
                            raise MarketFetchError(
                                f"响应超过大小上限 {max_bytes} 字节，停止采集")
                        chunks.append(chunk)
                    encoding = r.encoding or "utf-8"
                    try:
                        text = b"".join(chunks).decode(encoding, errors="replace")
                    except LookupError:
                        text = b"".join(chunks).decode("utf-8", errors="replace")
                    return r.status_code, text, current
            raise MarketFetchError("重定向次数过多")


async def fetch_public_html(url: str, *,
                            robots_cache: dict[str, RobotFileParser | None] | None = None
                            ) -> tuple[str, str]:
    """合规抓取公开 HTML，返回 (html, final_url)。

    robots.txt 不可用时保守跳过；禁止路径绝不抓取。调用方可传共享
    robots_cache，在同一轮研究内对同源页面只请求一次 robots.txt。
    """
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https"):
        raise MarketFetchError("仅支持 http/https 公开页面", kind="invalid")
    try:
        await validate_public_url(url)
    except ValueError as e:
        raise MarketFetchError(str(e), kind="blocked") from e

    cache = robots_cache if robots_cache is not None else {}

    async def robots_check(target: str) -> None:
        origin = f"{urlparse(target).scheme}://{urlparse(target).netloc}"
        if origin not in cache:
            try:
                status, robots_text, _ = await _safe_fetch(
                    f"{origin}/robots.txt", max_bytes=MAX_ROBOTS_BYTES, timeout=15)
            except Exception as e:  # robots 拿不到就保守不采
                raise MarketFetchError(
                    f"robots.txt 不可用，保守起见不采集：{str(e)[:100]}",
                    kind="robots") from e
            if status == 404:
                # GitHub Pages 等项目站点发布在「origin/仓库名/」下，其 robots.txt
                # 位于该路径根而不是 origin 根；根返回 404 时尝试读取首段路径的 robots。
                first_segment = next(
                    (seg for seg in urlparse(target).path.split("/") if seg), "")
                if first_segment:
                    try:
                        alt_status, alt_text, _ = await _safe_fetch(
                            f"{origin}/{first_segment}/robots.txt",
                            max_bytes=MAX_ROBOTS_BYTES, timeout=15)
                        if alt_status == 200:
                            status, robots_text = alt_status, alt_text
                    except Exception:  # noqa: BLE001 - 回退拿不到则继续保守跳过
                        pass
            if status in (404, 410):
                # RFC 9309：robots.txt 不存在视为无限制，不得误判跳过
                # （百度热搜 top.baidu.com 即 404，此前全被跳过）。
                parser = RobotFileParser()
                parser.parse([])
                cache[origin] = parser
            elif status != 200:
                # 202 等非 200 多为反爬验证页（起点即如此），保守跳过并说明
                cache[origin] = None
                raise MarketFetchError(
                    f"robots.txt 返回 HTTP {status}（疑似反爬验证页），保守起见不采集",
                    kind="anti_bot")
            else:
                parser = RobotFileParser()
                parser.parse(robots_text.splitlines())
                cache[origin] = parser
        parser = cache[origin]
        if parser is None:
            raise MarketFetchError("robots.txt 不可用，保守起见不采集", kind="robots")
        if not parser.can_fetch(USER_AGENT, normalize_url_path(target)):
            raise MarketFetchError("robots.txt 禁止采集该路径", kind="robots")

    try:
        status, text, final_url = await _safe_fetch(
            url, max_bytes=MAX_COLLECT_BYTES, timeout=20,
            pre_hop_check=robots_check)
    except MarketFetchError:
        raise
    except Exception as e:  # noqa: BLE001 - 网络层异常统一留痕
        raise MarketFetchError(str(e)[:200] or type(e).__name__) from e
    if status != 200:
        hint = ("站点拒绝访问（反爬或地区限制）" if status in (401, 403, 429, 503)
                else "站点返回异常状态")
        raise MarketFetchError(
            f"{hint}：HTTP {status}，本次未采集到榜单", kind="http")
    if not text.strip():
        raise MarketFetchError("页面正文为空，不采集", kind="empty")
    low = text[:4000].lower()
    if "passport.weibo.com" in final_url or "sina visitor system" in low \
            or "/visitor/visitor" in final_url:
        raise MarketFetchError(
            "页面跳转到访客/登录验证（微博热搜需登录态），不登录采集",
            kind="login_wall")
    if "unauthorized ai agent" in low or "probe.js" in low \
            or "enter the characters you see below" in low \
            or "type the characters you see in this image" in low \
            or "just a moment" in low and "cloudflare" in text.lower():
        raise MarketFetchError(
            "站点返回机器人验证页（无榜单内容），不绕过采集", kind="anti_bot")
    return text, final_url


# ---------------- 榜单解析 ----------------
_KNOWN_GENRES = (
    "玄幻", "奇幻", "武侠", "仙侠", "都市", "现实", "军事", "历史", "游戏", "体育",
    "科幻", "悬疑", "灵异", "言情", "轻小说", "短篇", "脑洞", "异能", "重生",
    "穿越", "系统", "修仙", "洪荒", "末世", "规则怪谈", "年代", "种田", "快穿",
    "无限流", "诸天", "高武", "东方玄幻", "都市日常", "都市修真", "都市异能",
)
_NAV_TITLES = {
    "首页", "排行榜", "榜单", "分类", "书库", "完本", "免费", "登录", "注册",
    "更多", "下一页", "上一页", "全部", "男频", "女频", "出版", "漫画", "听书",
    "作家专区", "我的书架", "搜索", "详情", "开始阅读", "加入书架", "立即阅读",
    "Home", "Ranking", "Become a Writer", "Writer Benefits", "Start Reading",
    "Search", "Login", "Sign Up", "More", "Read Now",
    "Moon Ticket", "Best Sellers", "Rising Stars", "Completed", "Ongoing",
    "New Releases", "Popular", "Trending", "Categories", "Library",
    "Must Reads", "Previous", "Next", "About us", "Contact us", "Help",
    "Privacy Policy", "Terms of Use", "Copyright Complaint",
}


def _clean_text(value: Any) -> str:
    text = html_lib.unescape(str(value or ""))
    text = re.sub(r"(?is)<(script|style)[^>]*>.*?</\1>", " ", text)
    text = re.sub(r"(?s)<[^>]+>", " ", text)
    return re.sub(r"\s+", " ", text).strip()


def _clean_title(value: Any) -> str:
    title = _clean_text(value).strip(" 《》〈〉\"'“”‘’")
    title = re.sub(r"^(?:第\s*)?\d{1,3}\s*(?:名|[.、:：\-—])\s*", "", title)
    return title.strip(" 《》〈〉\"'“”‘’")[:80]


def _valid_title(title: str) -> bool:
    if not (2 <= len(title) <= 60) or title in _NAV_TITLES:
        return False
    if re.fullmatch(r"[\d\s.,，。:：\-—_/]+", title):
        return False
    if any(word in title for word in ("登录", "注册", "下一页", "上一页", "加入书架")):
        return False
    return True


def _extract_metadata(text: str) -> dict[str, Any]:
    out: dict[str, Any] = {}
    rank_match = (re.search(r"^\s*(?:第\s*)?(\d{1,3})\s*(?:名|[.、])?\s+", text)
                  or re.search(r"(?:^|\s)第\s*(\d{1,3})\s*名(?:\s|$)", text))
    if rank_match:
        out["rank"] = int(rank_match.group(1))
        out["rank_source"] = "explicit"
    author_match = re.search(
        r"(?:作者|著)\s*[:：]?\s*([\u4e00-\u9fffA-Za-z0-9_·]{2,24})", text)
    if author_match:
        out["author"] = author_match.group(1).strip()
    bracket = re.search(r"[【\[]\s*([\u4e00-\u9fff]{2,10})\s*[】\]]", text)
    if bracket and bracket.group(1) in _KNOWN_GENRES:
        out["genre"] = bracket.group(1)
    else:
        for genre in sorted(_KNOWN_GENRES, key=len, reverse=True):
            if genre in text:
                out["genre"] = genre
                break
    heat_match = re.search(
        r"(热度|月票|推荐票|收藏|人气|点击)\s*[:：]?\s*([\d,.]+\s*[万亿]?)", text)
    if heat_match:
        out["heat"] = f"{heat_match.group(1)} {heat_match.group(2).strip()}"
    score_match = re.search(r"(?:评分|得分)\s*[:：]?\s*(\d+(?:\.\d+)?)", text)
    if score_match:
        out["score"] = score_match.group(1)
    word_match = re.search(r"([\d,.]+\s*[万亿]?)\s*字", text)
    if word_match:
        out["word_count"] = word_match.group(1).replace(" ", "") + "字"
    if "完本" in text or "已完结" in text:
        out["status"] = "完本"
    elif "连载" in text:
        out["status"] = "连载中"
    return out


def _candidate(title: Any, context: str = "", *, author: Any = "",
               genre: Any = "", rank: Any = None, href: str = "",
               heat: Any = "", score: Any = "", word_count: Any = "",
               status: Any = "") -> dict[str, Any] | None:
    clean_title = _clean_title(title)
    if not _valid_title(clean_title):
        return None
    meta = _extract_metadata(context)
    item: dict[str, Any] = {
        "title": clean_title,
        "author": _clean_text(author)[:40] or meta.get("author", ""),
        "genre": _clean_text(genre)[:30] or meta.get("genre", ""),
        "rank": None,
        "rank_source": "",
        "heat": _clean_text(heat) or meta.get("heat", ""),
        "score": _clean_text(score) or meta.get("score", ""),
        "word_count": _clean_text(word_count) or meta.get("word_count", ""),
        "status": _clean_text(status) or meta.get("status", ""),
        "source_url": href,
    }
    try:
        if rank not in (None, ""):
            item["rank"] = int(float(rank))
            item["rank_source"] = "explicit"
    except (TypeError, ValueError):
        pass
    if item["rank"] is None and meta.get("rank") is not None:
        item["rank"] = meta["rank"]
        item["rank_source"] = meta.get("rank_source", "explicit")
    return item


def _json_candidates(value: Any, out: list[dict[str, Any]], depth: int = 0) -> None:
    if depth > 8 or len(out) >= 150:
        return
    if isinstance(value, dict):
        title = (value.get("title") or value.get("Title") or value.get("word")
                 or value.get("bookName") or value.get("book_name")
                 or value.get("name") or value.get("novelName"))
        # name 太泛，只有同时带作者/排名/分类等榜单字段时才当作品。
        has_book_meta = any(k in value for k in (
            "author", "authorName", "artistName", "writer", "rank", "ranking", "category",
            "genre", "bookId", "book_id", "novelId",
            "HotValue", "hotScore", "hot_score", "ClusterId", "index"))
        if title and has_book_meta and not isinstance(value.get("results"), list):
            item = _candidate(
                title,
                " ".join(str(value.get(k) or "") for k in
                         ("category", "genre", "status", "heat", "score")),
                author=next((v for v in (value.get("author"),
                                         value.get("authorName"),
                                         value.get("artistName"),
                                         value.get("writer"))
                             if isinstance(v, str) and v), ""),
                genre=(value.get("genre") or value.get("category")
                       or value.get("categoryName")
                       or value.get("InterestCategory")
                       or next((g.get("name") for g in value.get("genres") or []
                                if isinstance(g, dict) and g.get("name")
                                and g.get("name") != "Books"), "")),
                rank=(value.get("rank") or value.get("ranking")
                      or value.get("rankNum")
                      or (int(value["index"]) + 1
                          if str(value.get("index", "")).isdigit() else None)),
                heat=(value.get("heat") or value.get("hot")
                      or value.get("popularity") or value.get("HotValue")
                      or value.get("hotScore") or value.get("hot_score")),
                href=str(value.get("Url") or value.get("url")
                         or value.get("appUrl") or ""),
                score=value.get("score") or value.get("rating"),
                word_count=value.get("wordCount") or value.get("word_count"),
                status=value.get("status"),
            )
            if item:
                out.append(item)
        for child in value.values():
            _json_candidates(child, out, depth + 1)
    elif isinstance(value, list):
        for child in value:
            _json_candidates(child, out, depth + 1)


def _normalize_status(value: str) -> str:
    if value in ("连载", "连载中"):
        return "连载中"
    if value in ("完结", "已完结", "完本"):
        return "完本"
    return value


def _table_candidates(page_html: str, base_url: str) -> list[dict[str, Any]]:
    """按表头含义解析榜单表格（如 书名/作者/在读/评分/状态），不按固定列号硬编码。"""
    out: list[dict[str, Any]] = []
    for table in re.findall(r"(?is)<table\b[^>]*>(.*?)</table>", page_html):
        thead = re.search(r"(?is)<thead\b[^>]*>(.*?)</thead>", table)
        if not thead:
            continue
        headers = [_clean_text(th) for th in
                   re.findall(r"(?is)<th\b[^>]*>(.*?)</th>", thead.group(1))]
        if not headers:
            continue

        def find_col(*keywords: str) -> int:
            for idx, head in enumerate(headers):
                if any(k in head for k in keywords):
                    return idx
            return -1

        title_i = find_col("书名", "作品", "小说名", "标题")
        if title_i < 0:
            continue
        author_i = find_col("作者", "作家")
        genre_i = find_col("分类", "类型", "题材", "标签")
        heat_i = find_col("热度", "在读", "人气", "月票", "推荐票",
                          "收藏", "点击", "阅读")
        score_i = find_col("评分", "得分")
        word_i = find_col("万字", "字数")
        status_i = find_col("状态", "连载")
        rank_i = next((i for i, h in enumerate(headers)
                       if h in ("#", "排名", "排行", "名次")), -1)

        body = re.search(r"(?is)<tbody\b[^>]*>(.*?)</tbody>", table)
        rows = re.findall(r"(?is)<tr\b[^>]*>(.*?)</tr>",
                          body.group(1) if body else table)

        def cell(cells: list[str], idx: int) -> str:
            if idx < 0 or idx >= len(cells):
                return ""
            val = _clean_text(cells[idx])
            return "" if val in ("-", "—", "–") else val

        for row in rows:
            cells = re.findall(r"(?is)<t[dh]\b[^>]*>(.*?)</t[dh]>", row)
            if len(cells) <= title_i:
                continue
            title_cell = cells[title_i]
            anchor = re.search(r"(?is)<a\b([^>]*)>(.*?)</a>", title_cell)
            href = ""
            if anchor:
                attrs, inner = anchor.group(1), anchor.group(2)
                title_attr = re.search(
                    r"(?is)\btitle\s*=\s*[\"']([^\"']+)[\"']", attrs)
                href_match = re.search(
                    r"(?is)\bhref\s*=\s*[\"']([^\"']+)[\"']", attrs)
                if href_match:
                    href = urljoin(base_url,
                                   html_lib.unescape(href_match.group(1)))
                title = title_attr.group(1) if title_attr else _clean_text(inner)
            else:
                title = _clean_text(title_cell)

            rank_raw = cell(cells, rank_i).lstrip("#").strip()
            rank = int(rank_raw) if rank_raw.isdigit() else None
            word_val = cell(cells, word_i)
            if word_val:
                header = headers[word_i]
                if "万" in header and "字" not in word_val:
                    word_val = f"{word_val}万字"
                elif "字" not in word_val and "万" not in word_val:
                    word_val = f"{word_val}字"
            heat_val = cell(cells, heat_i)
            heat = f"{headers[heat_i]} {heat_val}" if heat_val else ""
            status_val = _normalize_status(cell(cells, status_i))

            item = _candidate(
                title, "", href=href,
                author=cell(cells, author_i),
                genre=cell(cells, genre_i),
                rank=rank, heat=heat,
                score=cell(cells, score_i),
                word_count=word_val,
                status=status_val,
            )
            if item:
                out.append(item)
    return out


def parse_ranking_html(page_html: str, *, base_url: str = "",
                       limit: int = 100) -> list[dict[str, Any]]:
    """从公开榜单 HTML 提取元数据；取不到的字段留空，绝不补造。"""
    candidates: list[dict[str, Any]] = []

    # 0) 百度热搜 s-data 数据岛：<!--s-data:{...}-->
    for raw in re.findall(r"<!--s-data:(.*?)-->", page_html, flags=re.S):
        try:
            _json_candidates(json.loads(html_lib.unescape(raw)), candidates)
        except Exception:
            continue
    # 0b) 整页 JSON（头条热榜接口 origin=toutiao_pc 返回 data[].Title/HotValue）
    stripped = page_html.strip()
    if stripped.startswith(("{", "[")):
        try:
            _json_candidates(json.loads(stripped), candidates)
        except Exception:
            pass
    # 1) 页面内嵌 JSON（常见于榜单快照/前端数据岛）
    for script in re.findall(r"(?is)<script[^>]*>(.*?)</script>", page_html):
        script = html_lib.unescape(script).strip()
        payloads: list[Any] = []
        if script.startswith(("{", "[")):
            try:
                payloads.append(json.loads(script))
            except Exception:
                pass
        for match in re.finditer(r"=\s*(\{.*\}|\[.*\])\s*;?\s*$", script, flags=re.S):
            try:
                payloads.append(json.loads(match.group(1)))
            except Exception:
                continue
        for payload in payloads:
            _json_candidates(payload, candidates)

    # 2) 语义化表格（带表头）：按表头映射书名/作者/在读/评分/状态等字段
    candidates.extend(_table_candidates(page_html, base_url))

    # 3) 表格行 / 列表项 / 文章卡片：首个作品链接作书名，整块作元数据上下文
    block_pattern = re.compile(
        r"(?is)<(li|tr|article)\b([^>]*)>(.*?)</\1>")
    for _tag, _attrs, block in block_pattern.findall(page_html):
        if re.search(r"nav|menu|header|footer|breadcrumb", _attrs, flags=re.I):
            continue  # 导航/页脚列表不是榜单条目（Dreame RankNav 等）
        anchors = re.findall(
            r"(?is)<a\b([^>]*)>(.*?)</a>", block)
        context = _clean_text(block)
        chosen = None
        anchors = sorted(anchors, key=lambda a: 0 if re.search(
            r"/(?:book|info|detail|novel|story)/", a[0], flags=re.I) else 1)
        for attrs, inner in anchors:
            title_attr = re.search(r"(?is)\btitle\s*=\s*[\"']([^\"']+)[\"']", attrs)
            href_match = re.search(r"(?is)\bhref\s*=\s*[\"']([^\"']+)[\"']", attrs)
            href = urljoin(base_url, html_lib.unescape(href_match.group(1))) if href_match else ""
            title = title_attr.group(1) if title_attr else _clean_text(inner)
            item = _candidate(title, context, href=href)
            if item:
                chosen = item
                # 明确的作品详情链接优先；普通链接先留作候选继续找。
                if re.search(r"/(?:book|info|detail|novel|story)/", href, flags=re.I):
                    break
        if chosen:
            candidates.append(chosen)

    # 3) 独立作品链接（部分榜单只用 div + a 排版）
    for attrs, inner in re.findall(r"(?is)<a\b([^>]*)>(.*?)</a>", page_html):
        href_match = re.search(r"(?is)\bhref\s*=\s*[\"']([^\"']+)[\"']", attrs)
        if not href_match:
            continue
        href = urljoin(base_url, html_lib.unescape(href_match.group(1)))
        if not re.search(r"/(?:book|info|detail|novel|story)/", href, flags=re.I):
            continue
        title_attr = re.search(r"(?is)\btitle\s*=\s*[\"']([^\"']+)[\"']", attrs)
        title = title_attr.group(1) if title_attr else _clean_text(inner)
        item = _candidate(title, href=href)
        if item:
            candidates.append(item)

    deduped: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    for item in candidates:
        key = (item["title"], item.get("author") or "")
        # 同名但作者一空一有仍视为同一榜单条目，优先保留信息更全者。
        same_title = next((x for x in deduped if x["title"] == item["title"]
                           and (not x.get("author") or not item.get("author")
                                or x.get("author") == item.get("author"))), None)
        if same_title is not None:
            for field in ("author", "genre", "heat", "score", "word_count",
                          "status", "source_url"):
                if not same_title.get(field) and item.get(field):
                    same_title[field] = item[field]
            if same_title.get("rank") is None and item.get("rank") is not None:
                same_title["rank"] = item["rank"]
                same_title["rank_source"] = item.get("rank_source", "")
            continue
        if key in seen:
            continue
        seen.add(key)
        deduped.append(item)
        if len(deduped) >= limit:
            break

    ranks = [i.get("rank") for i in deduped if i.get("rank") is not None]
    if len(ranks) != len(set(ranks)):
        # 多榜单卡片 index 各自从 0 起会重号；列表顺序才是真实排名
        for index, item in enumerate(deduped, start=1):
            item["rank"] = index
            item["rank_source"] = "order"
        return deduped
    # 列表顺序本身就是排名信号；仅给尚无显式排名者按出现顺序编号并标注来源。
    for index, item in enumerate(deduped, start=1):
        if item.get("rank") is None:
            item["rank"] = index
            item["rank_source"] = "order"
    return deduped


# ---------------- 采集与快照 ----------------
Fetcher = Callable[[str], Awaitable[tuple[str, str]]]
_HEARTBEAT_SECONDS = 30.0


def _focus_keywords(settings: dict) -> list[str]:
    raw = settings.get("market_focus_keywords") or []
    if isinstance(raw, str):
        raw = re.split(r"[,，;；\s]+", raw)
    return [str(x).strip() for x in raw if str(x).strip()][:20]


async def _collect_source(db: Database, source: dict, *, run_id: str,
                          collected_at: datetime, focus_keywords: list[str],
                          fetcher: Fetcher) -> dict[str, Any]:
    source_id = source["_id"]
    result: dict[str, Any] = {
        "source_id": source_id,
        "source_name": source.get("name") or "",
        "url": sanitize_url_for_log(source.get("url") or ""),
        "status": "failed",
        "parsed": 0,
        "inserted": 0,
        "skipped_duplicates": 0,
        "error": "",
    }
    await db.col("market_sources").update_one(
        {"_id": source_id},
        {"$set": {"last_attempt_at": collected_at, "updated_at": now()}})
    try:
        page_html, final_url = await fetcher(source.get("url") or "")
        items = parse_ranking_html(page_html, base_url=final_url)
        result["parsed"] = len(items)
        if not items:
            raise MarketFetchError(
                "页面可访问，但未解析到榜单条目（页面结构可能已变化）",
                kind="parse_empty")
        snapshot_date = collected_at.date().isoformat()
        ranking_name = source.get("ranking_name") or source.get("name") or "公开榜单"
        for item in items:
            previous = await db.col("market_entries").find_one(
                {"source_id": source_id, "ranking_name": ranking_name,
                 "title": item["title"], "snapshot_date": {"$lt": snapshot_date}},
                sort=[("snapshot_date", -1), ("collected_at", -1)])
            previous_rank = previous.get("rank") if previous else None
            rank_delta = (previous_rank - item["rank"]
                          if isinstance(previous_rank, int)
                          and isinstance(item.get("rank"), int) else None)
            matched = [kw for kw in focus_keywords
                       if kw in item["title"] or kw in (item.get("genre") or "")]
            tags = ["自动研究", "公开榜单"]
            if source.get("source_kind") == "third_party":
                tags.append("第三方快照")
            if matched:
                tags.append("关注题材")
            dedupe = hashlib.sha1("|".join([
                str(source_id), ranking_name, item["title"],
                item.get("author") or "", snapshot_date,
            ]).encode()).hexdigest()
            doc = {
                "_id": new_id("mentry_"),
                "batch_id": run_id,
                "source_id": source_id,
                "source_name": source.get("name") or "",
                "source_kind": source.get("source_kind") or "manual",
                "collected_at": collected_at,
                "snapshot_date": snapshot_date,
                "category": source.get("category") or "榜单",
                "genre": item.get("genre") or source.get("genre") or "综合榜单",
                "title": item["title"],
                "author": item.get("author") or "",
                "public_info": {
                    "word_count": item.get("word_count") or "",
                    "status": item.get("status") or "",
                    "score": item.get("score") or "",
                    "heat": item.get("heat") or "",
                    "robots": "robots.txt 允许",
                    "rank_source": item.get("rank_source") or "",
                },
                "rank": item.get("rank"),
                "previous_rank": previous_rank,
                "rank_delta": rank_delta,
                "ranking_name": ranking_name,
                "reader_feedback": "",
                "credibility": float(source.get("credibility")
                                     if source.get("credibility") is not None else 0.5),
                "source_url": sanitize_url_for_log(item.get("source_url") or final_url),
                "tags": tags,
                "focus_keywords": matched,
                "dedupe_key": dedupe,
                "imported_at": now(),
                "created_at": now(),
            }
            try:
                await db.col("market_entries").insert_one(doc)
                result["inserted"] += 1
            except DuplicateKeyError:
                result["skipped_duplicates"] += 1
        result["status"] = "success"
        await db.col("market_sources").update_one(
            {"_id": source_id},
            {"$set": {
                "health_status": "正常",
                "last_collected_at": collected_at,
                "last_success_at": collected_at,
                "last_error": "",
                "last_entry_count": len(items),
                "updated_at": now(),
            }})
    except MarketFetchError as e:
        result["status"] = "skipped" if e.kind in ("robots", "login_wall",
                                                   "anti_bot") else "failed"
        result["error_kind"], result["error"] = classify_fetch_error(e)
        result["error"] = result["error"][:300]
        await db.col("market_sources").update_one(
            {"_id": source_id},
            {"$set": {
                "health_status": "已跳过" if e.kind in (
                    "robots", "login_wall", "anti_bot") else "异常",
                "last_error": result["error"],
                "last_error_kind": result.get("error_kind", e.kind),
                "last_entry_count": result["parsed"],
                "updated_at": now(),
            }})
        await db.log(
            "market_collect",
            f"自动市场研究{'跳过' if e.kind == 'robots' else '采集失败'} "
            f"{source.get('name')}：{result['error']}",
            level="WARNING", source_id=source_id, run_id=run_id)
    except Exception as e:  # noqa: BLE001 - 单来源失败不打死整轮
        result["error"] = str(e)[:300] or type(e).__name__
        await db.col("market_sources").update_one(
            {"_id": source_id},
            {"$set": {"health_status": "异常", "last_error": result["error"],
                      "updated_at": now()}})
        await db.log("market_collect",
                     f"自动市场研究采集失败 {source.get('name')}：{result['error']}",
                     level="WARNING", source_id=source_id, run_id=run_id)
    return result


async def _create_report(db: Database, entries: list[dict], *,
                         focus_keywords: list[str],
                         run_id: str) -> dict:
    from .keenable import market_search
    report_entries = [serialize(e) for e in entries]
    try:
        search_text = await market_search(focus_keywords)
        if search_text:
            report_entries.insert(0, {"source_name": "Keenable 公开网页搜索",
                                      "evidence": search_text})
    except Exception:
        # 搜索失败时继续使用已采集的榜单。
        import logging
        logging.getLogger(__name__).warning("Keenable 搜索失败，本轮使用已有榜单")
    report = await market_report_agent(
        db, entries=report_entries,
        focus_keywords=focus_keywords)
    doc = {
        "_id": new_id("mrep_"),
        "model_attribution": report.pop("_model_attribution", None),
        "title": report.get("title") or "自动市场研究报告",
        "period": report.get("period", ""),
        "summary": report.get("summary", ""),
        "hot_genres": report.get("hot_genres", []),
        "reader_preferences": report.get("reader_preferences", []),
        "competition_analysis": report.get("competition_analysis", {}),
        "homogenization_risks": report.get("homogenization_risks", []),
        "topic_suggestions": report.get("topic_suggestions", []),
        "confidence": report.get("confidence", 0),
        "sources": sorted({e.get("source_name") for e in report_entries if e.get("source_name")}),
        "data_snapshot": {
            "entry_count": len(entries),
            "batch_ids": sorted({e.get("batch_id") for e in entries if e.get("batch_id")}),
            "collected_from": min((e.get("collected_at") for e in entries
                                   if e.get("collected_at")), default=None),
            "collected_to": max((e.get("collected_at") for e in entries
                                 if e.get("collected_at")), default=None),
            "run_id": run_id,
            "focus_keywords": focus_keywords,
        },
        "report": report,
        "auto_generated": True,
        "created_at": now(),
    }
    await db.col("market_reports").insert_one(doc)
    return doc


def _next_run_at(last_attempt: datetime | None, interval_hours: int,
                 *, enabled: bool) -> datetime | None:
    if not enabled:
        return None
    if last_attempt is None:
        return now()
    return last_attempt + timedelta(hours=max(1, interval_hours))


async def run_market_research(
        db: Database, *, trigger: str = "manual",
        fetcher: Fetcher | None = None,
        current_time: datetime | None = None,
        source_delay_seconds: float = 1.0,
        force_generate: bool = False) -> dict[str, Any]:
    """执行一轮主动研究：采集启用来源 → 趋势条目 → 报告 → 选题候选。

    同一时间只允许一轮运行（market_research_runs.active_key 唯一稀疏索引）。
    单来源失败只留痕；报告/选题模型失败时保留已采集快照并记 partial。
    """
    await ensure_preset_sources(db)
    settings = await db.get_settings()
    interval = max(1, int(settings.get("market_auto_interval_hours") or 24))
    focus = _focus_keywords(settings)
    started = current_time or now()
    if started.tzinfo is None:
        started = started.replace(tzinfo=timezone.utc)

    # 清理崩溃遗留的僵尸锁：心跳超过 30 分钟未更新（或无心跳且启动超 2 小时）
    stale_hb = started - timedelta(minutes=30)
    stale_before = started - timedelta(hours=2)
    await db.col("market_research_runs").update_many(
        {"status": "running",
         "$or": [{"heartbeat_at": {"$lt": stale_hb}},
                 {"heartbeat_at": None, "started_at": {"$lt": stale_before}},
                 {"heartbeat_at": {"$exists": False},
                  "started_at": {"$lt": stale_before}}]},
        {"$set": {"status": "failed", "error": "运行超时中断（心跳停止），已释放研究锁",
                  "finished_at": started, "updated_at": now()},
         "$unset": {"active_key": ""}})

    run_id = new_id("mrun_")
    run_doc = {
        "_id": run_id,
        "active_key": "market_auto",
        "trigger": trigger,
        "status": "running",
        "started_at": started,
        "finished_at": None,
        "next_run_at": _next_run_at(started, interval,
                                    enabled=bool(settings.get("market_auto_enabled", True))),
        "focus_keywords": focus,
        "source_results": [],
        "parsed": 0,
        "inserted": 0,
        "skipped_duplicates": 0,
        "report_id": None,
        "topic_batch_id": None,
        "topic_candidate_ids": [],
        "error": "",
        "heartbeat_at": started,
        "created_at": now(),
        "updated_at": now(),
    }
    try:
        await db.col("market_research_runs").insert_one(run_doc)
    except DuplicateKeyError:
        active = await db.col("market_research_runs").find_one(
            {"active_key": "market_auto", "status": "running"})
        return {"already_running": True, "run": serialize(active)}

    # 长阶段心跳：采集/报告/选题/自动创建任一阶段再长也持续续心跳，
    # 不被其他进程误判僵尸锁清掉后双跑
    async def _heartbeat():
        while True:
            await asyncio.sleep(_HEARTBEAT_SECONDS)
            try:
                await db.col("market_research_runs").update_one(
                    {"_id": run_id, "status": "running"},
                    {"$set": {"heartbeat_at": now(), "updated_at": now()}})
            except Exception:
                pass
    _hb_task = asyncio.create_task(_heartbeat())
    robots_cache: dict[str, RobotFileParser | None] = {}

    async def default_fetcher(url: str) -> tuple[str, str]:
        return await fetch_public_html(url, robots_cache=robots_cache)

    fetch = fetcher or default_fetcher
    source_results: list[dict[str, Any]] = []
    errors: list[str] = []
    report_id = None
    topic_batch_id = None
    candidate_ids: list[str] = []
    try:
        sources = [s async for s in db.col("market_sources").find(
            {"enabled": True, "access_type": "public_web",
             "url": {"$nin": ["", None]}}).sort("created_at", 1)]
        for index, source in enumerate(sources):
            if index and source_delay_seconds > 0:
                await asyncio.sleep(source_delay_seconds)  # 来源间限速
            await db.col("market_research_runs").update_one(
                {"_id": run_id, "status": "running"},
                {"$set": {"heartbeat_at": now(), "updated_at": now()}})
            source_results.append(await _collect_source(
                db, source, run_id=run_id, collected_at=started,
                focus_keywords=focus, fetcher=fetch))

        parsed = sum(r["parsed"] for r in source_results)
        inserted = sum(r["inserted"] for r in source_results)
        skipped = sum(r["skipped_duplicates"] for r in source_results)
        successful = [r for r in source_results if r["status"] == "success"]

        # 报告样本优先本轮快照；同日重复运行无新条目时用近 7 天快照，
        # 但定时轮次不为同一批数据重复烧模型费用。
        entries = [e async for e in db.col("market_entries").find(
            {"batch_id": run_id}).sort([("rank", 1), ("collected_at", -1)]).limit(80)]
        if not entries:
            since = started - timedelta(days=7)
            entries = [e async for e in db.col("market_entries").find(
                {"collected_at": {"$gte": since}, "rank": {"$ne": None}}
            ).sort([("collected_at", -1), ("rank", 1)]).limit(80)]
        if focus:
            entries.sort(key=lambda e: (
                0 if e.get("focus_keywords") else 1,
                e.get("rank") if isinstance(e.get("rank"), int) else 9999))
        has_report = await db.col("market_reports").count_documents({}) > 0
        should_generate = bool(entries) and (
            force_generate or inserted > 0 or not has_report)
        if should_generate:
            try:
                await db.col("market_research_runs").update_one(
                    {"_id": run_id, "status": "running"},
                    {"$set": {"heartbeat_at": now(), "updated_at": now()}})
                report_doc = await _create_report(
                    db, entries, focus_keywords=focus, run_id=run_id)
                report_id = report_doc["_id"]
                avoid = [c["title"] async for c in db.col("topic_candidates").find(
                    {}, {"title": 1}).sort("created_at", -1).limit(30)]
                evidence = {
                    "rankings": sorted({e.get("ranking_name") for e in entries
                                        if e.get("ranking_name")}),
                    "sources": sorted({e.get("source_name") for e in entries
                                       if e.get("source_name")}),
                    "focus_keywords": focus,
                    "top_entries": [
                        {"title": e.get("title"), "genre": e.get("genre"),
                         "rank": e.get("rank"), "ranking_name": e.get("ranking_name"),
                         "rank_delta": e.get("rank_delta")}
                        for e in entries[:12]
                    ],
                    "hot_genres": report_doc.get("hot_genres") or [],
                }
                topic_result = await topic_agent(
                    db, project_id=None, market_report=report_doc.get("report") or report_doc,
                    task_id=None, round_no=1, avoid_titles=avoid,
                    source="市场研究", market_report_id=report_id,
                    evidence=evidence, candidate_status="candidate")
                topic_batch_id = topic_result["batch_id"]
                candidate_ids = [c["_id"] for c in topic_result["candidates"]]
                from .auto_create import maybe_auto_create
                await maybe_auto_create(db, candidate_ids)
            except Exception as e:  # noqa: BLE001 - 采集成果保留，模型失败留痕
                errors.append(f"报告/选题生成失败：{str(e)[:240]}")
                await db.log("market", errors[-1], level="WARNING", run_id=run_id)

        if not successful and not entries:
            status = "failed"
            if not errors:
                errors.append("全部启用来源均未取得可用榜单条目")
        elif errors or len(successful) < len(source_results):
            status = "partial"
        else:
            status = "success"
        finished = now()
        update = {
            "status": status,
            "finished_at": finished,
            "source_results": source_results,
            "parsed": parsed,
            "inserted": inserted,
            "skipped_duplicates": skipped,
            "report_id": report_id,
            "topic_batch_id": topic_batch_id,
            "topic_candidate_ids": candidate_ids,
            "error": "；".join(errors)[:1000],
            "updated_at": finished,
        }
        _fin = await db.col("market_research_runs").update_one(
            {"_id": run_id, "status": "running"},
            {"$set": update, "$unset": {"active_key": ""}})
        if _fin.matched_count == 0:
            # 已被判僵尸/终结：不覆盖终局状态
            return {"already_running": False,
                    "run": serialize(await db.col("market_research_runs").find_one({"_id": run_id}))}
        await db.log(
            "market",
            f"主动市场研究完成：解析 {parsed} 条，新增 {inserted} 条，"
            f"重复跳过 {skipped} 条，报告 {'已生成' if report_id else '未生成'}，"
            f"选题候选 {len(candidate_ids)} 个",
            level="WARNING" if status != "success" else "INFO", run_id=run_id)
        return {"already_running": False,
                "run": serialize(await db.col("market_research_runs").find_one({"_id": run_id}))}
    except asyncio.CancelledError:
        # 取消必须释放 active_key 并留终局，不能吞取消也不能留僵尸锁
        try:
            await db.col("market_research_runs").update_one(
                {"_id": run_id, "status": "running"},
                {"$set": {"status": "failed", "error": "运行被取消",
                          "finished_at": now(),
                          "source_results": source_results,
                          "updated_at": now()},
                 "$unset": {"active_key": ""}})
        except Exception:
            pass
        raise
    except Exception as e:  # noqa: BLE001 - 调度层兜底，绝不打死 worker
        error = str(e)[:500] or type(e).__name__
        await db.col("market_research_runs").update_one(
            {"_id": run_id, "status": "running"},
            {"$set": {"status": "failed", "error": error,
                      "finished_at": now(), "source_results": source_results,
                      "updated_at": now()},
             "$unset": {"active_key": ""}})
        await db.log("market", f"主动市场研究失败：{error}",
                     level="ERROR", run_id=run_id)
        return {"already_running": False,
                "run": serialize(await db.col("market_research_runs").find_one({"_id": run_id}))}
    finally:
        _hb_task.cancel()
        try:
            await _hb_task
        except (asyncio.CancelledError, Exception):
            pass


async def maybe_run_due_market_research(
        db: Database, *, fetcher: Fetcher | None = None,
        current_time: datetime | None = None,
        source_delay_seconds: float = 1.0) -> dict[str, Any] | None:
    """到期才运行；未到期/已关闭返回 None。"""
    settings = await db.get_settings()
    if not settings.get("market_auto_enabled", True):
        return None
    if not settings.get("worker_enabled", True):
        return None
    await ensure_preset_sources(db)
    current = current_time or now()
    if current.tzinfo is None:
        current = current.replace(tzinfo=timezone.utc)
    interval = max(1, int(settings.get("market_auto_interval_hours") or 24))
    latest = await db.col("market_research_runs").find_one(
        {}, sort=[("started_at", -1)])
    if latest and latest.get("status") == "running":
        hb = latest.get("heartbeat_at") or latest.get("started_at")
        if isinstance(hb, datetime):
            if hb.tzinfo is None:
                hb = hb.replace(tzinfo=timezone.utc)
            if current - hb <= timedelta(minutes=30):
                return None  # 仍在正常运行
        # 僵尸锁：交给 run_market_research 清理后重新运行，不永久停摆
    last_attempt = latest.get("started_at") if latest else None
    if isinstance(last_attempt, datetime):
        if last_attempt.tzinfo is None:
            last_attempt = last_attempt.replace(tzinfo=timezone.utc)
        if current < last_attempt + timedelta(hours=interval):
            return None
    return await run_market_research(
        db, trigger="scheduled", fetcher=fetcher, current_time=current,
        source_delay_seconds=source_delay_seconds)


async def market_auto_status(db: Database) -> dict[str, Any]:
    await ensure_preset_sources(db)
    settings = await db.get_settings()
    enabled = bool(settings.get("market_auto_enabled", True))
    interval = max(1, int(settings.get("market_auto_interval_hours") or 24))
    latest_run = await db.col("market_research_runs").find_one(
        {}, sort=[("started_at", -1)])
    latest_report = await db.col("market_reports").find_one(
        {}, sort=[("created_at", -1)])
    sources = [s async for s in db.col("market_sources").find({}).sort("created_at", 1)]
    candidates = [c async for c in db.col("topic_candidates").find(
        {"source": "市场研究"}).sort([("created_at", -1), ("ranking", 1)]).limit(10)]
    last_attempt = latest_run.get("started_at") if latest_run else None
    next_run = None
    if enabled:
        if latest_run and latest_run.get("status") == "running":
            next_run = latest_run.get("next_run_at")
        elif isinstance(last_attempt, datetime):
            base = last_attempt if last_attempt.tzinfo else last_attempt.replace(
                tzinfo=timezone.utc)
            next_run = base + timedelta(hours=interval)
        else:
            next_run = now()
    movements = [e async for e in db.col("market_entries").find(
        {"rank_delta": {"$ne": None}}).sort(
            [("collected_at", -1), ("rank_delta", -1)]).limit(10)]
    return {
        "enabled": enabled,
        "interval_hours": interval,
        "focus_keywords": _focus_keywords(settings),
        "last_run_at": serialize(last_attempt),
        "next_run_at": serialize(next_run),
        "running": bool(latest_run and latest_run.get("status") == "running"),
        "latest_run": serialize(latest_run),
        "latest_report": serialize(latest_report),
        "sources": serialize(sources),
        "candidates": serialize(candidates),
        "rank_movements": serialize(movements),
        "compliance_note": (
            "仅采集 robots.txt 允许的公开榜单元数据，不登录、不绕过验证码、"
            "不抓取正文；第三方快照可信度低于官方来源。"),
    }
