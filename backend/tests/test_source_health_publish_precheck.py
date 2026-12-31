"""来源健康真实结构解析/异常分类 + 重复标题/情节重复/发布预检。"""
from __future__ import annotations

import pytest

from app import checks, toutiao as tt
from app.market_auto import (MarketFetchError, classify_fetch_error,
                             parse_ranking_html)
from app.publishing import (auto_fix_duplicate_titles, precheck_report_markdown,
                            publish_precheck, rename_chapter_title)
from helpers import data

pytestmark = pytest.mark.anyio

TOUTIAO_JSON = """{"data":[
 {"Title":"国产芯片取得新突破","HotValue":"1234567",
  "InterestCategory":"['technology']","Url":"https://www.toutiao.com/trending/1/"},
 {"Title":"某地出台新政策","HotValue":"987654",
  "InterestCategory":"['society']","Url":"https://www.toutiao.com/trending/2/"}],
 "status":"success"}"""

BAIDU_HTML = """<html><body><!--s-data:{"data":{"cards":[{"content":[
 {"word":"热点事件甲","hotScore":"7904186","index":0},
 {"word":"热点事件乙","hotScore":"7809405","index":0}]}]}}--></body></html>"""

DREAME_HTML = """<html><body>
<ul><li class="RankNav_item"><a href="/ranking/1.html">Best Sellers</a></li></ul>
<div><h3><a href="/story/123-the-silver-wolf">The Silver Wolf</a></h3></div>
<div><h3><a href="/story/456-billionaire">The Billionaire Intern</a></h3></div>
</body></html>"""


def test_parse_real_structures():
    items = parse_ranking_html(TOUTIAO_JSON, limit=50)
    assert [i["title"] for i in items] == ["国产芯片取得新突破", "某地出台新政策"]
    assert items[0]["heat"] == "1234567"
    assert "technology" in items[0]["genre"]
    items = parse_ranking_html(BAIDU_HTML, limit=50)
    assert [i["title"] for i in items] == ["热点事件甲", "热点事件乙"]
    assert [i["rank"] for i in items] == [1, 2]  # index 重号按顺序重排
    items = parse_ranking_html(DREAME_HTML, base_url="https://www.dreame.com/ranking")
    assert [i["title"] for i in items] == ["The Silver Wolf",
                                           "The Billionaire Intern"]


def test_classify_fetch_error_kinds():
    cases = [
        (MarketFetchError("robots.txt 禁止采集该路径", kind="robots"), "robots"),
        (MarketFetchError("HTTP 403（非 200 响应不采集）", kind="http"), "http"),
        (MarketFetchError("页面已获取但未解析到榜单条目", kind="parse_empty"),
         "parse_empty"),
        (MarketFetchError("页面跳转到访客/登录验证", kind="login_wall"),
         "login_wall"),
        (MarketFetchError("站点返回反爬验证页", kind="anti_bot"), "anti_bot"),
        (Exception("connect timeout"), "network"),
    ]
    for exc, kind in cases:
        got_kind, detail = classify_fetch_error(exc)
        assert got_kind == kind
        assert detail and detail != "异常"


async def test_toutiao_domain_filter_and_health_reason(api):
    db = api["db"]
    await tt.ensure_preset_sources(db)
    await db.col("toutiao_sources").update_many({}, {"$set": {"enabled": False}})
    await db.col("toutiao_sources").update_many(
        {"seed_key": {"$in": ["toutiao_hot", "toutiao_tech", "toutiao_sports",
                              "weibo_hot"]}},
        {"$set": {"enabled": True}})

    async def fetcher(url):
        if "weibo" in url:
            raise MarketFetchError("页面跳转到访客/登录验证（微博热搜需登录态）",
                                   kind="login_wall")
        return TOUTIAO_JSON, url

    res = await tt.collect(db, fetcher=fetcher)
    by_name = {r["source"]: r for r in res["results"]}
    assert by_name["头条热榜"]["parsed"] == 2
    assert by_name["头条科技榜"]["parsed"] == 1
    assert by_name["头条体育榜"]["status"] == "empty"
    assert "无「体育」领域条目" in by_name["头条体育榜"]["error"]
    assert by_name["微博热搜"]["error_kind"] == "login_wall"
    weibo = await db.col("toutiao_sources").find_one({"seed_key": "weibo_hot"})
    assert weibo["health_status"] == "已跳过"
    assert "登录" in weibo["last_error"]


def _chapters():
    body = "断剑维修局的骗局被识破，账房先生露出马脚。" * 120
    return [
        {"_id": "c14", "chapter_number": 14, "title": "断剑维修局的杀猪盘",
         "content": body, "summary": "识破维修骗局", "status": "PUBLISHED"},
        {"_id": "c56", "chapter_number": 56, "title": "断剑维修局的杀猪盘",
         "content": body + "追查幕后。", "summary": "追查幕后账房",
         "status": "ARCHIVED"},
        {"_id": "c57", "chapter_number": 57,
         "title": "第57章 断剑维修局的杀猪盘",
         "content": "夜探仓库发现新线索。" * 120, "summary": "夜探仓库",
         "status": "ARCHIVED"},
    ]


def test_duplicate_titles_and_plot_repeat():
    groups = checks.duplicate_title_groups(_chapters())
    assert len(groups) == 1
    assert groups[0]["keep_chapter"] == 14
    sugs = groups[0]["rename_suggestions"]
    assert [s["chapter_number"] for s in sugs] == [56, 57]
    assert all(s["suggested_title"] != "断剑维修局的杀猪盘" for s in sugs)
    pairs = checks.plot_repeat_pairs(_chapters())
    assert pairs and pairs[0]["chapter_a"] == 14
    assert pairs[0]["chapter_b"] == 56
    assert pairs[0]["similarity"] >= 0.5 and pairs[0]["same_title"]


async def test_precheck_autofix_and_report(api):
    db = api["db"]
    pid = "proj_precheck"
    await db.col("projects").insert_one(
        {"_id": pid, "name": "测试书", "genre": "玄幻", "description": "x" * 30})
    for c in _chapters():
        await db.col("chapters").insert_one(
            {**c, "project_id": pid, "version_count": 1,
             "word_count": 2000})
    report = await publish_precheck(db, pid)
    assert not report["all_passed"]
    # 签约就绪度置顶，不被表格滚动藏住；结论标题与就绪度一致
    assert report["items"][0]["key"] == "signing_readiness"
    assert report["conclusion_title"] == report["conclusion"]["title"]
    assert not report["conclusion_title"].startswith("预检通过")
    keys = {i["key"]: i for i in report["items"]}
    assert not keys["duplicate_titles"]["ok"]
    assert "第14章保留" in keys["duplicate_titles"]["detail"]
    assert not keys["chapter_numbers_continuous"]["ok"]  # 15-55 跳号警告
    assert keys["chapter_numbers_continuous"]["level"] == "warning"
    assert report["repair_suggestions"]
    assert any("保留第14章" in r["detail"]
               for r in report["repair_suggestions"])
    md = precheck_report_markdown(report, "测试书")
    assert "存量全书扫描报告" in md and "修复提示" in md

    fixed = await auto_fix_duplicate_titles(db, pid)
    assert [f["chapter_number"] for f in fixed] == [56, 57]
    titles = [c["title"] async for c in db.col("chapters").find(
        {"project_id": pid}).sort("chapter_number", 1)]
    assert len({checks.normalize_chapter_title(t) for t in titles}) == 3
    c56 = await db.col("chapters").find_one({"_id": "c56"})
    assert c56["title_rename_history"][0]["old_title"] == "断剑维修局的杀猪盘"
    # 已发布章不改名
    with pytest.raises(ValueError, match="番茄|已发布"):
        await rename_chapter_title(db, "c14", "新标题测试")
    # 接口：预检与报告导出
    client, base = api["client"], api["api"]
    got = data(await client.get(base + f"/publishing/projects/{pid}/precheck"))
    assert got["items"]
    resp = await client.get(
        base + f"/publishing/projects/{pid}/precheck/report.md")
    assert resp.status_code == 200 and "扫描报告" in resp.text


def test_rename_suffix_is_colon_progress_not_ordinal():
    # Qin 定版：原标题+冒号+本章差异化后缀，禁止（二）/序号敷衍后缀
    ch = {"title": "断剑维修局的杀猪盘", "chapter_number": 56,
          "summary": "追查幕后账房，并将其逮捕，维修局当场被封。"}
    assert checks.suggest_unique_title(
        ch, ["断剑维修局的杀猪盘"]) == "断剑维修局的杀猪盘：并将其逮捕"
    ch66 = {"title": "反向并购：万宝阁的毒丸计划", "chapter_number": 66,
            "key_events": ["利用系统推演揭露其陷阱"],
            "summary": "识破毒丸条款"}
    assert checks.suggest_unique_title(
        ch66, [ch66["title"]]) == \
        "反向并购：万宝阁的毒丸计划：利用系统推演揭露其陷阱"
    # 无摘要时从正文结尾提取实际进展，不加序号
    ch57 = {"title": "断剑维修局的杀猪盘", "chapter_number": 57,
            "content": "夜探仓库。仓库深处藏着第二本账册，守夜人被当场拿下。"}
    sug = checks.suggest_unique_title(ch57, ["断剑维修局的杀猪盘"])
    assert sug.startswith("断剑维修局的杀猪盘：") and "拿下" in sug
    for bad in ("（二）", "（续", "（第57章）"):
        assert bad not in sug


def test_rename_suggestions_unique_and_published_flagged():
    rows = [
        {"_id": "a", "chapter_number": 14, "title": "杀猪盘",
         "status": "PUBLISHED", "summary": "识破骗局"},
        {"_id": "b", "chapter_number": 56, "title": "杀猪盘",
         "status": "ARCHIVED", "summary": "并将其逮捕",
         "content": "账房被带走，维修局封门。"},
        {"_id": "c", "chapter_number": 74, "title": "杀猪盘",
         "status": "ARCHIVED", "summary": "并将其逮捕",
         "content": "幕后金主现身，毒丸条款被曝光。"},
        {"_id": "d", "chapter_number": 76, "title": "杀猪盘",
         "status": "PUBLISHED", "summary": "清算旧账，讨回欠款"},
    ]
    groups = checks.duplicate_title_groups(rows)
    sugs = groups[0]["rename_suggestions"]
    titles = [s["suggested_title"] for s in sugs]
    # 建议彼此唯一、全书唯一、均为冒号差异化后缀、无序号后缀
    assert len({checks.normalize_chapter_title(t) for t in titles}) == 3
    assert all(t.startswith("杀猪盘：") for t in titles)
    assert not any("（" in t for t in titles)
    # 已发布章只给建议并标记，前端提示去后台改
    assert sugs[-1]["published"] is True
    assert sugs[0]["published"] is False


async def test_precheck_report_suggestion_format(api):
    db = api["db"]
    pid = "proj_rename_fmt"
    await db.col("projects").insert_one(
        {"_id": pid, "name": "测试书", "genre": "玄幻",
         "description": "x" * 30})
    for c in _chapters():
        await db.col("chapters").insert_one(
            {**c, "project_id": pid, "version_count": 1,
             "word_count": 2000})
    # 计划补关键事件：章节摘要为空时后缀仍写实际进展
    await db.col("chapters").update_one(
        {"_id": "c56"}, {"$set": {"summary": "", "content": ""}})
    await db.col("chapter_plans").insert_one(
        {"_id": "plan56", "project_id": pid, "chapter_number": 56,
         "goal": "收网", "key_events": ["并将其逮捕"]})
    report = await publish_precheck(db, pid)
    sugs = report["duplicate_title_groups"][0]["rename_suggestions"]
    by_num = {s["chapter_number"]: s["suggested_title"] for s in sugs}
    assert by_num[56] == "断剑维修局的杀猪盘：并将其逮捕"
    assert all("：" in t and "（" not in t for t in by_num.values())
    md = precheck_report_markdown(report, "测试书")
    assert "断剑维修局的杀猪盘：并将其逮捕" in md
