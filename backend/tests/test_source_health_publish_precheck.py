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
