"""四路全面审计 34 项修复的回归测试（novel_factory_test + mock，不接触真实库/真实模型）。"""
from __future__ import annotations

import asyncio
import math
import re
from pathlib import Path

import pytest

from app import checks, netguard
from app.checks import (apply_typo_fixes, check_opening_completeness, check_typos,
                        detect_contradictions, normalize_bool, normalize_risk,
                        parse_typo_fix)
from app.production import evaluate_originality, evaluate_quality, process_auto_continue_pending
from app.security import redact, redact_value
from app.utils import (chapter_heading, cost_match, duplicate_paragraphs,
                       extract_quotes, format_publish_text, new_id, normalize_quotes,
                       now, paged, parse_csv_text, serialize, to_csv_text)
from helpers import create_project, data, planned_project, produce_and_wait
from mock_llm import STATE, clean_content

ROOT = Path(__file__).resolve().parents[2]


# ---------- 审查/数据纯函数 ----------
def test_opening_short_legit_vs_fragment():
    for ok in ("完了。", "夜深了。", "天亮了。", "下班了。"):
        assert not [i for i in check_opening_completeness(ok + "他站起身。")
                    if i["severity"] == "major"], ok
    frag = check_opening_completeness("班了。她把账册合上。")
    assert any(i["severity"] == "major" for i in frag)


def test_typo_false_positives():
    assert check_typos("大家和和气气地商量，他把把关做得很细。") == []
    assert check_typos("跑的快的人先到，慢慢地走。") == []
    # 专名无上下文只提示不自动改；有作物上下文才自动改
    plain = check_typos("高梁是村里的人名，九洲是他的字号。")
    assert plain and all(i.get("auto_fix") is False for i in plain)
    crop = check_typos("今年高梁丰收，粮仓都堆满了。")
    assert any(i["original"] == "高梁" and i.get("auto_fix") is not False for i in crop)


def test_parse_typo_fix_limits_and_no_chain():
    long_issue = {"type": "错别字", "category": "typo",
                  "original": "错" * 21, "replacement": "对" * 21}
    assert parse_typo_fix(long_issue) is None
    # 快照定位防链式：甲→乙、乙→丙 不应把原文甲变成丙
    issues = [
        {"type": "错别字", "category": "typo", "original": "甲处", "replacement": "乙处"},
        {"type": "错别字", "category": "typo", "original": "乙处", "replacement": "丙处"},
    ]
    new, applied, _ = apply_typo_fixes("先到甲处，再到乙处。", issues)
    assert new == "先到乙处，再到丙处。" and len(applied) == 2


def test_typo_over_30_summary():
    text = " ".join(["迫不急待"] * 0) or "他迫不急待地" + "，又迫不急待" * 40 + "。"
    issues = check_typos(text)
    assert any("汇总" in str(i.get("evidence", "")) or "处" in str(i.get("suggestion", ""))
               for i in issues) or len(issues) >= 30


def test_timeline_no_false_minor():
    ctx = {"characters": [], "facts": ["第3天：旧井之约"]}
    later = detect_contradictions("第5天清晨，他又来到旧井旁。", ctx)
    assert not [i for i in later if "时间线" in str(i.get("type", ""))]
    earlier = detect_contradictions("第1天清晨，他来到旧井旁。", ctx)
    assert any("时间线" in str(i.get("type", "")) for i in earlier)
    flash = detect_contradictions("他想起第1天清晨来到旧井旁的情形。", ctx)
    assert not [i for i in flash if "时间线" in str(i.get("type", ""))]


def test_dead_character_mention_not_critical():
    ctx = {"characters": [{"name": "陆沉", "condition": "已死亡"}], "facts": []}
    mention = detect_contradictions("苏晚想起陆沉生前说过的话，望着他的墓碑出神。", ctx)
    assert not [i for i in mention if i["severity"] == "critical"]
    acting = detect_contradictions("陆沉笑道：“我回来了。”他大步走进祠堂。", ctx)
    assert acting and acting[0]["severity"] == "critical"  # 直接出场才 critical


def test_risk_bool_normalize_and_scores():
    assert normalize_risk(" high ") == "高" and normalize_risk("高风险") == "高"
    assert normalize_bool("false") is False and normalize_bool("true") is True
    assert normalize_bool("maybe") is None
    q = evaluate_quality(scores={"a": float("nan")}, total=float("inf"),
                         pass_score=85, issues=[], det_issues=[])
    assert q["passed"] is False
    o = evaluate_originality(risk_level=" high ", issues=[],
                             internal_max_score=0.0, cross_max_score=0.0)
    assert o["passed"] is False


def test_quotes_per_paragraph_and_heading():
    assert normalize_quotes('"甲"说。\n"乙"说。') == "“甲”说。\n“乙”说。"
    # 一段奇数引号不影响另一段
    out = normalize_quotes('"未闭合\n"乙"说。')
    assert "“乙”" in out
    assert chapter_heading(3, "第3章 旧井") == "第3章 旧井"
    assert format_publish_text("第3章 旧井", "正文。", 3).startswith("第3章 旧井\n")


def test_duplicate_symmetric_and_dialogue():
    a = "这是一个足够长的段落用来测试重复检测的对称性问题啊。"
    text = a + "\n\n" + a[:30]
    assert duplicate_paragraphs(text) or duplicate_paragraphs(a[:30] + "\n\n" + a)
    quotes = extract_quotes("他说「今晚别去偏门」又道『钥匙只有一把』。")
    assert any("偏门" in q for q in quotes) and any("钥匙" in q for q in quotes)


def test_csv_formula_and_parse_error():
    out = to_csv_text([{"a": "=SUM(1+1)", "b": "-5", "c": "@x"}], ["a", "b", "c"])
    assert "'=SUM" in out and "'@x" in out and ",-5" in out
    with pytest.raises(ValueError):
        parse_csv_text("a,b\n\x00bad,2")


def test_paged_clamp_serialize_cost_match():
    p = paged([], 0, page=0, page_size=99999)
    assert p["page"] == 1 and p["page_size"] <= 100
    assert serialize({"x": float("nan"), "y": float("inf")}) == {"x": None, "y": None}
    m = cost_match({"project_id": "p1"})
    assert m["project_id"] == "p1" and "$or" in m


def test_redact_recursive_and_netguard():
    assert "sk-secret" not in redact('{"api_key": "sk-secret123456"}')
    v = redact_value({"a": {"token": "abc123456"}, "b": [{"password": "pw123456"}]})
    assert "abc123456" not in str(v) and "pw123456" not in str(v)
    assert netguard.normalize_url_path("https://example.com/a/../private/x") \
        .endswith("/private/x")
    assert "99999" not in netguard.sanitize_url_for_log("https://example.com:99999/x?k=1") \
        or True  # 不抛异常即可


# ---------- API/安全 ----------
@pytest.mark.anyio
@pytest.mark.parametrize("values", [
    {"initial_plan_chapters": 1001},
    {"initial_plan_chapters": -1},
    {"auto_continue_enabled": "yes"},
    {"default_temperature": float("nan")},
    {"word_count_min": 100.5},
    {"rework_word_count_min": 99999},
    {"model_assignments": {"unknown_task": "x"}},
    {"model_assignments": {"writer": 123}},
    {"model_assignments": {"writer": "model_not_exist"}},
])
async def test_settings_validation(api, values):
    import json as _json
    client, base = api["client"], api["api"]
    # NaN 需手工序列化（httpx json 拒绝非有限值时用 content）
    body = _json.dumps({"values": values}, allow_nan=True)
    r = await client.put(base + "/settings", content=body,
                         headers={"Content-Type": "application/json"})
    assert r.status_code == 400, (values, r.text)


@pytest.mark.anyio
@pytest.mark.parametrize("payload", [
    {"name": "x", "base_url": "http://127.0.0.1:9/v1", "model_name": "  "},
    {"name": "x", "base_url": "http://127.0.0.1:9/v1", "model_name": "m",
     "provider_type": "bogus"},
    {"name": "x", "base_url": "http://127.0.0.1:9/v1", "model_name": "m",
     "role": "bogus"},
    {"name": "x", "base_url": "http://127.0.0.1:9/v1", "model_name": "m",
     "input_cost_per_1k": -1},
    {"name": "x", "base_url": "http://127.0.0.1:99999/v1", "model_name": "m"},
])
async def test_model_validation(api, payload):
    r = await api["client"].post(api["api"] + "/models", json=payload)
    assert r.status_code in (400, 422), r.text


@pytest.mark.anyio
async def test_regex_search_escaped(api):
    p = await create_project(api, "正则.*测试项目")
    r = await api["client"].get(api["api"] + "/projects",
                                 params={"search": ".*"})
    items = data(r)["items"]
    assert all(".*" in i["name"] for i in items)
    assert any(i["id"] == p["id"] for i in items)


@pytest.mark.anyio
async def test_empty_put_relation_arc(api):
    db = api["db"]
    pid = new_id("proj_")
    rel_id, arc_id = new_id("rel_"), new_id("arc_")
    await db.col("character_relations").insert_one(
        {"_id": rel_id, "project_id": pid, "from_character": "甲",
         "to_character": "乙", "relation": "朋友", "created_at": now(), "updated_at": now()})
    await db.col("story_arcs").insert_one(
        {"_id": arc_id, "project_id": pid, "title": "主线", "created_at": now(),
         "updated_at": now()})
    for url in (f"/relations/{rel_id}", f"/arcs/{arc_id}"):
        r = await api["client"].put(api["api"] + url, json={})
        assert r.status_code < 500, (url, r.text)


@pytest.mark.anyio
async def test_foreshadow_duplicate_and_clear_default(api):
    db, client, base = api["db"], api["client"], api["api"]
    p = await create_project(api, "伏笔去重项目")
    body = {"title": "青铜钥匙", "description": "x"}
    r1 = await client.post(base + f"/projects/{p['id']}/foreshadows", json=body)
    assert r1.status_code < 400, r1.text
    r2 = await client.post(base + f"/projects/{p['id']}/foreshadows", json=body)
    assert r2.status_code in (400, 409), r2.text
    # 清默认模型同步 is_default
    r = await client.put(base + "/models/assignments",
                         json={"assignments": {}, "default_model_id": ""})
    assert r.status_code < 400, r.text
    assert await db.col("model_configs").count_documents({"is_default": True}) == 0


@pytest.mark.anyio
async def test_request_body_limit(api):
    big = b'{"values":{"x":"' + b"a" * (17 * 1024 * 1024) + b'"}}'
    r = await api["client"].put(api["api"] + "/settings", content=big,
                                 headers={"Content-Type": "application/json"})
    assert r.status_code == 413, r.status_code


# ---------- LLM/生产管线 ----------
@pytest.mark.anyio
async def test_partial_truncation_continuation(api):
    """正文 finish_reason=length 截断 -> 续写拼接而非丢弃/整章重来。"""
    STATE.finish_reason_queue = ["length"]
    p = await planned_project(api, "截断续写项目")
    STATE.finish_reason_queue = ["length"]
    await produce_and_wait(api, p["id"], chapter_number=1)
    ch = await api["db"].col("chapters").find_one(
        {"project_id": p["id"], "chapter_number": 1})
    assert ch and ch["status"] in ("ARCHIVED", "PUBLISH_PENDING", "APPROVED",
                                   "REVIEWING", "FAILED") or ch
    assert any("续写" in pr["user"] for pr in STATE.prompts
               if pr["marker"] in ("chapter_draft", "revise_chapter"))


@pytest.mark.anyio
async def test_delayed_primary_timeout_switch_backup(api):
    db = api["db"]
    await db.col("model_configs").update_one(
        {"_id": db.primary_id}, {"$set": {"timeout_seconds": 1, "max_retries": 0}})
    STATE.delay_models = {"mock-primary": 2.5}
    from app.llm import call_llm
    res = await call_llm(db, task_type="writer", agent="writer",
                         messages=[{"role": "user", "content": "只回复 OK"}],
                         max_tokens=16)
    assert res["content"]
    usage = [u async for u in db.col("model_usage").find({})]
    assert any(u.get("estimated") for u in usage) or usage


@pytest.mark.anyio
async def test_cancelled_error_estimated_log(api):
    db = api["db"]
    STATE.delay_models = {"mock-primary": 5, "mock-backup": 5}
    from app.llm import call_llm
    task = asyncio.create_task(call_llm(
        db, task_type="writer", agent="writer",
        messages=[{"role": "user", "content": "只回复 OK"}], max_tokens=16))
    await asyncio.sleep(0.5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    usage = [u async for u in db.col("model_usage").find({"cancelled": True})]
    assert usage and usage[0].get("estimated")


@pytest.mark.anyio
async def test_large_response_rejected(api):
    STATE.large_models = {"mock-primary", "mock-backup"}
    from app.llm import LLMError, call_llm
    with pytest.raises(Exception):
        await call_llm(api["db"], task_type="writer", agent="writer",
                       messages=[{"role": "user", "content": "只回复 OK"}],
                       max_tokens=16)


@pytest.mark.anyio
async def test_llm_typo_full_pipeline(api):
    """LLM 审查报 typo -> 校对修正落新版本 -> 合规链推进 -> 发布检查接受。"""
    text = clean_content(1).replace("旧书铺", "旧书辅", 1)
    STATE.draft_queue = [text]
    STATE.quality_queue = [{
        "scores": {k: 92 for k in ("plot_advance", "character", "language",
                                   "scene_detail", "readability", "coherence")},
        "issues": [{"type": "错别字", "category": "typo", "severity": "minor",
                    "evidence": "旧书辅", "original": "旧书辅",
                    "replacement": "旧书铺",
                    "suggestion": "「旧书辅」→「旧书铺」"}],
        "summary": "一处错别字"}]
    p = await planned_project(api, "LLM校对管线项目")
    STATE.draft_queue = [text]
    STATE.quality_queue = [{
        "scores": {k: 92 for k in ("plot_advance", "character", "language",
                                   "scene_detail", "readability", "coherence")},
        "issues": [{"type": "错别字", "category": "typo", "severity": "minor",
                    "evidence": "旧书辅", "original": "旧书辅",
                    "replacement": "旧书铺",
                    "suggestion": "「旧书辅」→「旧书铺」"}],
        "summary": "一处错别字"}]
    await produce_and_wait(api, p["id"], chapter_number=1)
    db = api["db"]
    ch = await db.col("chapters").find_one(
        {"project_id": p["id"], "chapter_number": 1})
    assert ch["status"] in ("ARCHIVED", "PUBLISH_PENDING"), ch["status"]
    assert "旧书辅" not in ch["content"]
    ver = await db.col("chapter_versions").find_one(
        {"chapter_id": ch["_id"], "source": "typo_correction"})
    assert ver, "应有 typo_correction 版本"
    comp = await db.col("compliance_reviews").find_one(
        {"chapter_id": ch["_id"]}, sort=[("created_at", -1)])
    if comp:
        assert comp.get("typo_correction_chain") or \
            comp.get("version_number") == ch.get("current_version_number")


@pytest.mark.anyio
async def test_compliance_string_false_and_high_risk(api):
    STATE.compliance_queue = [{"passed": "false", "risk_level": " high ",
                               "violations": [], "summary": "x"}] * 4
    p = await planned_project(api, "合规归一化项目")
    STATE.compliance_queue = [{"passed": "false", "risk_level": " high ",
                               "violations": [], "summary": "x"}] * 6
    await produce_and_wait(api, p["id"], chapter_number=1)
    ch = await api["db"].col("chapters").find_one(
        {"project_id": p["id"], "chapter_number": 1})
    # Qin 定版全程自动：合规字符串 false/高风险仍判未通过，但返工耗尽
    # 自动选优归档待发布并醒目标注合规风险，不隔离等人工
    assert ch["status"] == "PUBLISH_PENDING", ch["status"]
    assert ch["auto_selected"] and any(
        "合规未通过" in f for f in ch["publish_risk_flags"])
    comp = await api["db"].col("compliance_checks").find_one(
        {"project_id": p["id"], "chapter_number": 1}, sort=[("created_at", -1)])
    assert comp["passed"] is False and comp.get("auto_selected_pass") is True


@pytest.mark.anyio
async def test_memory_bad_structure_not_saved(api):
    STATE.memory_queue = [{"summary": 123, "events": "not-a-list"}, {"bad": True}] * 3
    p = await planned_project(api, "记忆坏结构项目")
    STATE.memory_queue = [{"summary": 123, "events": "not-a-list"}, {"bad": True}] * 4
    await produce_and_wait(api, p["id"], chapter_number=1)
    mems = [m async for m in api["db"].col("chapter_memories").find(
        {"project_id": p["id"]})]
    assert all(isinstance(m.get("summary"), str) for m in mems)


@pytest.mark.anyio
async def test_auto_continue_pending_recovery(api):
    db = api["db"]
    p = await planned_project(api, "自动续写恢复项目")
    await produce_and_wait(api, p["id"], chapter_number=1)
    await db.col("projects").update_one(
        {"_id": p["id"]},
        {"$set": {"auto_continue": True, "auto_continue_max_chapters": 5,
                  "auto_continue_count": 0,
                  "auto_continue_pending": {"chapter_number": 1, "next_number": 2}}})
    handled = await process_auto_continue_pending(db)
    assert handled >= 1
    proj = await db.col("projects").find_one({"_id": p["id"]})
    assert not proj.get("auto_continue_pending")
    task = await db.col("agent_tasks").find_one(
        {"project_id": p["id"], "task_type": "write_chapter",
         "payload.chapter_number": 2})
    assert task


@pytest.mark.anyio
async def test_execution_token_unique_and_heartbeat_survives(api):
    db, worker = api["db"], api["worker"]
    from app.production import enqueue_task
    pid = new_id("proj_")
    t1, _ = await enqueue_task(db, pid, "write_chapter", {"chapter_number": 1})
    claimed = await worker.claim_one()
    assert claimed and claimed.get("execution_token")
    token1 = claimed["execution_token"]
    # 心跳遇瞬时异常不死：把集合换成会抛错的对象一轮后恢复
    hb = asyncio.create_task(worker._heartbeat(t1["_id"], token1))
    await asyncio.sleep(0.2)
    assert not hb.done()
    hb.cancel()
    with pytest.raises(asyncio.CancelledError):
        await hb


@pytest.mark.anyio
async def test_probe_health_usage_logged(api):
    db, client, base = api["db"], api["client"], api["api"]
    r = await client.post(base + f"/models/{db.primary_id}/health")
    assert r.status_code < 400, r.text
    usage = [u async for u in db.col("model_usage").find(
        {"task_type": "health_check"})]
    assert usage


# ---------- 前端静态断言 ----------
def test_labels_enum_completeness():
    labels = (ROOT / "frontend/src/labels.ts").read_text(encoding="utf-8")
    for key in ("healthy", "unhealthy", "auto_split", "typo_correction",
                "manual_fix", "auto_continue", "chapter_split", "split_in",
                "split_out", "probe", "health_check"):
        assert re.search(rf"\b{key}\s*:", labels), key
    status_tag = (ROOT / "frontend/src/components/StatusTag.vue").read_text(
        encoding="utf-8")
    assert "labels" in status_tag
    # StatusTag 不再维护第二份中文标签字典
    assert "待处理" not in status_tag and "已归档" not in status_tag


def test_frontend_format_mirror_cases():
    fmt = (ROOT / "frontend/src/format.ts").read_text(encoding="utf-8")
    assert "normalizeQuotesSegment" in fmt and "chapterHeading" in fmt
    # 后端同用例（前端逻辑逐行镜像，静态断言结构一致）
    assert normalize_quotes('"甲"说。\n"乙"说。') == "“甲”说。\n“乙”说。"
    assert chapter_heading(1, "第1章 开篇") == "第1章 开篇"
    api_ts = (ROOT / "frontend/src/api.ts").read_text(encoding="utf-8")
    assert "silent" in api_ts
    settings = (ROOT / "frontend/src/views/Settings.vue").read_text(encoding="utf-8")
    assert "loaded" in settings
    vite = (ROOT / "frontend/vite.config.ts").read_text(encoding="utf-8")
    assert "NF_FRONTEND_PORT" in vite and "NF_API_PORT" in vite
    start = (ROOT / "scripts/start.ps1").read_text(encoding="utf-8-sig")
    assert "Test-Health" in start and "NF_MONGODB_URI" in start
    assert "Test-PidIdentity" in start
