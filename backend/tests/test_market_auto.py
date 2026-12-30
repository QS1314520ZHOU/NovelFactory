"""主动市场研究回归：预置来源、榜单解析、robots 跳过、快照去重、
周期调度、立即研究全流程与选题候选落池。HTTP 全部 mock/本地模拟，
只用 novel_factory_test，不真连外网。"""
from __future__ import annotations

from datetime import timedelta

import pytest

from app import market_auto
from app.market_auto import (ensure_preset_sources, maybe_run_due_market_research,
                             parse_ranking_html, run_market_research)
from app.utils import new_id, now
from helpers import data


def _ranking_html(prefix: str = "样本") -> str:
    return f"""
    <html><head><title>公开榜单</title></head><body>
      <ul>
        <li><span>1</span><a href="/book/101" title="{prefix}玄幻书">《{prefix}玄幻书》</a>
            <span>作者：作者甲</span><span>【玄幻】</span><span>热度：12.3万</span></li>
        <li><span>2</span><a href="/book/102">{prefix}都市书</a>
            <span>作者：作者乙</span><span>都市异能</span><span>月票：4567</span></li>
        <li><a href="/login">登录</a></li>
      </ul>
      <script type="application/json">
        {{"books":[{{"bookName":"{prefix}悬疑书","authorName":"作者丙",
                     "categoryName":"悬疑","rank":3,"heat":"8万"}}]}}
      </script>
    </body></html>
    """


def test_parse_ranking_html_extracts_metadata_without_fabrication():
    items = parse_ranking_html(_ranking_html(), base_url="https://example.com/rank/")
    by_title = {item["title"]: item for item in items}
    assert by_title["样本玄幻书"]["author"] == "作者甲"
    assert by_title["样本玄幻书"]["genre"] == "玄幻"
    assert by_title["样本玄幻书"]["rank"] == 1
    assert "12.3万" in by_title["样本玄幻书"]["heat"]
    assert by_title["样本都市书"]["author"] == "作者乙"
    assert by_title["样本悬疑书"]["author"] == "作者丙"
    assert by_title["样本悬疑书"]["rank"] == 3
    assert "登录" not in by_title


def test_parse_ranking_table_by_header_mapping():
    page = """
    <html><body>
      <table>
        <thead><tr><th>#</th><th>书名</th><th>作者</th><th>14天在读</th>
          <th>万字</th><th>评分</th><th>状态</th></tr></thead>
        <tbody>
          <tr><td class=n>1</td>
              <td class=t><a href="https://fanqienovel.com/page/101">请活到天明时分</a></td>
              <td class=a>阿一不是阿二</td><td class=r>3,464,725</td>
              <td class=r>88.7</td><td class=r>9.6</td><td class=s>连载</td></tr>
          <tr><td class=n>2</td>
              <td class=t><a href="/book/102">让你读高三，你把悬案全破了</a></td>
              <td class=a>高山煮茶</td><td class=r>630,957</td>
              <td class=r>45.7</td><td class=r>9.2</td><td class=s>完结</td></tr>
        </tbody>
      </table>
    </body></html>
    """
    items = parse_ranking_html(page, base_url="https://example.com/rank/")
    by_title = {item["title"]: item for item in items}
    first = by_title["请活到天明时分"]
    assert first["rank"] == 1 and first["author"] == "阿一不是阿二"
    assert "3,464,725" in first["heat"] and first["score"] == "9.6"
    assert first["word_count"] == "88.7万字" and first["status"] == "连载中"
    assert first["source_url"] == "https://fanqienovel.com/page/101"
    second = by_title["让你读高三，你把悬案全破了"]
    assert second["rank"] == 2 and second["status"] == "完本"
    assert second["source_url"] == "https://example.com/book/102"


@pytest.mark.anyio
async def test_preset_sources_seed_once_and_deleted_not_resurrected(api):
    client, base, db = api["client"], api["api"], api["db"]
    first = data(await client.get(base + "/market/sources"))["items"]
    presets = [s for s in first if s.get("is_preset")]
    assert len(presets) == 4
    assert {s["url"] for s in presets} == {
        "https://www.qidian.com/rank/",
        "https://www.qidian.com/rank/yuepiao?chn=0",
        "https://books.pawslice.com/rankings",
        "https://xiaomomini.github.io/fanqie-rank-scout/",
    }
    assert {s["source_kind"] for s in presets} == {"official", "third_party"}
    assert await ensure_preset_sources(db) == 0

    victim = presets[0]
    data(await client.delete(base + f"/market/sources/{victim['id']}"))
    again = data(await client.get(base + "/market/sources"))["items"]
    assert len([s for s in again if s.get("is_preset")]) == 3
    assert all(s["id"] != victim["id"] for s in again)


@pytest.mark.anyio
async def test_immediate_research_full_flow_and_same_day_dedupe(api, monkeypatch):
    client, base, db = api["client"], api["api"], api["db"]
    data(await client.put(base + "/settings", json={"values": {
        "market_auto_enabled": True,
        "market_auto_interval_hours": 24,
        "market_focus_keywords": ["玄幻"],
    }}))
    status = data(await client.get(base + "/market/auto/status"))
    assert status["enabled"] is True
    assert status["interval_hours"] == 24
    assert status["focus_keywords"] == ["玄幻"]
    assert len([s for s in status["sources"] if s.get("is_preset")]) == 4

    # 昨日快照：同一来源同一书昨日第 5 名，今日应算出上升 4 名。
    yesterday = now() - timedelta(days=1)
    await db.col("market_entries").insert_one({
        "_id": new_id("mentry_"), "batch_id": "yesterday",
        "source_id": "msrc_seed_qidian_rank", "source_name": "起点人气榜",
        "collected_at": yesterday, "snapshot_date": yesterday.date().isoformat(),
        "category": "榜单", "genre": "玄幻", "title": "样本玄幻书",
        "author": "作者甲", "rank": 5, "ranking_name": "起点人气榜",
        "credibility": 0.85, "dedupe_key": "yesterday-qidian-sample",
        "created_at": yesterday,
    })

    async def fake_fetch(url: str, *, robots_cache=None):
        return _ranking_html(), url

    monkeypatch.setattr(market_auto, "fetch_public_html", fake_fetch)
    result = data(await client.post(base + "/market/auto/run", json={}))
    run = result["run"]
    assert run["status"] == "success"
    assert run["parsed"] == 12
    assert run["inserted"] == 12
    assert run["report_id"]
    assert len(run["topic_candidate_ids"]) == 10

    entries = [e async for e in db.col("market_entries").find(
        {"batch_id": run["id"]})]
    assert len(entries) == 12
    assert all(e["snapshot_date"] == now().date().isoformat() for e in entries)
    moved = next(e for e in entries
                 if e["source_id"] == "msrc_seed_qidian_rank"
                 and e["title"] == "样本玄幻书")
    assert moved["previous_rank"] == 5
    assert moved["rank_delta"] == 4
    assert "关注题材" in moved["tags"]

    report = await db.col("market_reports").find_one({"_id": run["report_id"]})
    assert report["auto_generated"] is True
    assert report["data_snapshot"]["focus_keywords"] == ["玄幻"]

    candidates = [c async for c in db.col("topic_candidates").find(
        {"batch_id": run["topic_batch_id"]})]
    assert len(candidates) == 10
    assert all(c["status"] == "candidate" for c in candidates)
    assert all(c["source"] == "市场研究" for c in candidates)
    assert all(c["market_report_id"] == run["report_id"] for c in candidates)
    assert all(c["evidence"]["rankings"] for c in candidates)
    assert await db.col("projects").count_documents({}) == 0  # 不自动采用/建项目

    # 同日重复研究：快照去重，不重复落条目；定时口径不重复烧报告/选题。
    second = await run_market_research(
        db, trigger="scheduled", fetcher=lambda url: fake_fetch(url),
        source_delay_seconds=0)
    assert second["run"]["inserted"] == 0
    assert second["run"]["skipped_duplicates"] == 12
    assert second["run"]["report_id"] is None
    assert await db.col("market_entries").count_documents(
        {"snapshot_date": now().date().isoformat()}) == 12


@pytest.mark.anyio
async def test_robots_disallowed_source_is_skipped(api):
    client, base, db = api["client"], api["api"], api["db"]
    await ensure_preset_sources(db)
    await db.col("market_sources").update_many(
        {"is_preset": True}, {"$set": {"enabled": False}})
    source_id = new_id("msrc_")
    await db.col("market_sources").insert_one({
        "_id": source_id, "name": "模拟禁止采集榜单",
        "url": api["mock_base"] + "/private/page",
        "access_type": "public_web", "trust_level": "中", "enabled": True,
        "ranking_name": "模拟榜单", "genre": "", "category": "榜单",
        "credibility": 0.5, "source_kind": "manual", "is_preset": False,
        "health_status": "未采集", "created_at": now(), "updated_at": now(),
    })
    result = await run_market_research(db, source_delay_seconds=0)
    run = result["run"]
    assert run["status"] == "failed"
    assert run["source_results"][0]["status"] == "skipped"
    assert "robots.txt 禁止" in run["source_results"][0]["error"]
    source = await db.col("market_sources").find_one({"_id": source_id})
    assert source["health_status"] == "已跳过"
    assert await db.col("market_entries").count_documents(
        {"source_id": source_id}) == 0
    logs = data(await client.get(
        base + "/logs", params={"category": "market_collect", "level": "WARNING"}))
    assert logs["total"] >= 1


@pytest.mark.anyio
async def test_schedule_due_not_due_and_disabled(api):
    _client, _base, db = api["client"], api["api"], api["db"]
    await ensure_preset_sources(db)
    current = now()

    async def fake_fetch(url: str):
        return _ranking_html("调度"), url

    first = await maybe_run_due_market_research(
        db, fetcher=fake_fetch, current_time=current, source_delay_seconds=0)
    assert first is not None
    assert first["run"]["trigger"] == "scheduled"
    assert first["run"]["inserted"] > 0

    not_due = await maybe_run_due_market_research(
        db, fetcher=fake_fetch,
        current_time=current + timedelta(hours=1), source_delay_seconds=0)
    assert not_due is None

    await db.set_setting("market_auto_enabled", False)
    disabled = await maybe_run_due_market_research(
        db, fetcher=fake_fetch,
        current_time=current + timedelta(days=2), source_delay_seconds=0)
    assert disabled is None


@pytest.mark.anyio
async def test_market_settings_validation_and_source_toggle_preserves_fields(api):
    client, base = api["client"], api["api"]
    bad_interval = await client.put(base + "/settings", json={"values": {
        "market_auto_interval_hours": 0}})
    assert bad_interval.status_code == 400
    bad_keywords = await client.put(base + "/settings", json={"values": {
        "market_focus_keywords": ["都市", 123]}})
    assert bad_keywords.status_code == 400

    sources = data(await client.get(base + "/market/sources"))["items"]
    preset = next(s for s in sources if s.get("seed_key") == "qidian_rank")
    updated = data(await client.put(
        base + f"/market/sources/{preset['id']}",
        json={"name": preset["name"], "enabled": False}))
    assert updated["enabled"] is False
    assert updated["ranking_name"] == "起点人气榜"
    assert updated["credibility"] == 0.85
    assert updated["source_kind"] == "official"
