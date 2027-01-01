"""第二阶段审计 P0/P1 回归测试。

覆盖：审稿审稿 evidence 验真与封顶/下限、
原创局部相似、专名保护、发布复检、长篇上下文与记忆、后端可靠性
（僵尸锁/预算/fencing/备份恢复/密钥轮换/脱敏/载荷校验等）、读者体验。
全部在 novel_factory_test + 本地 mock 模型上，不碰真实数据与外部服务。
"""
from __future__ import annotations

import asyncio
import json
import os
import stat
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from bson import ObjectId

from app import checks, config, llm, production, security
from app.checks import (ReviewValidationError, apply_typo_fixes, check_typos,
                        detect_contradictions, local_similarity, merge_issues,
                        quality_heuristics, reader_experience_checks,
                        strict_risk, strict_severity, validate_review_issues,
                        verify_evidence)
from app.context import build_chapter_context as build_context, context_as_prompt
from app.netguard import validate_model_base_url
from app.production import (LeaseLost, _add_version, enqueue_task,
                            evaluate_originality, evaluate_quality,
                            validate_task_payload)
from app.publishing import mark_published, prepare_publish_job, zip_package
from app.utils import new_id, now, serialize
from helpers import create_project, data, planned_project, produce_and_wait
from mock_llm import STATE, _scores, clean_content


# ================= 安全 =================
@pytest.mark.anyio
async def test_model_domain_change_keeps_existing_key(api):
    # Qin 决定取消「改域名须重填 Key」限制：改地址保留原 Key，不强制重填。
    client, base, db = api["client"], api["api"], api["db"]
    models = data(await client.get(base + "/models"))["items"]
    m = models[0]
    before = await db.col("model_configs").find_one({"_id": m["id"]})
    r = await client.put(base + f"/models/{m['id']}",
                         json={"base_url": "https://8.8.8.8/v1"})
    assert r.status_code == 200, r.text
    fresh = await db.col("model_configs").find_one({"_id": m["id"]})
    assert fresh["api_key_enc"] == before["api_key_enc"]


def test_public_model_http_allowed_and_proxy_env_restored():
    # Qin 决定取消公网强制 https 与禁环境代理：恢复原行为，
    # SSRF 私网拦截等既有防护不变（见 test_p0_p1）。
    validate_model_base_url("http://8.8.8.8/v1")
    validate_model_base_url("http://127.0.0.1:11434/v1")
    assert llm._client_kwargs("https://8.8.8.8/v1", 5)["trust_env"] is True
    assert llm._client_kwargs("http://127.0.0.1:11434/v1", 5)["trust_env"] is False


def test_redaction_basic_cookie_uri_and_filter():
    s = security.redact(
        "Authorization: Basic dXNlcjpwYXNz Cookie: session=abc123; x=1 "
        "mongodb://admin:s3cret@db.internal:27017/nf "
        "api_key_enc=gAAAAABsecretvalue sk-1234567890abcdef")
    for leaked in ("dXNlcjpwYXNz", "abc123", "s3cret", "gAAAAABsecretvalue",
                   "sk-1234567890abcdef"):
        assert leaked not in s, s
    import logging
    security.install_log_redaction()
    rec = logging.LogRecord("t", logging.INFO, __file__, 1,
                            "key sk-1234567890abcdef", (), None)
    assert security.RedactingLogFilter().filter(rec)
    assert "sk-1234567890abcdef" not in rec.getMessage()


def test_multifernet_rotation_and_o_excl_keyfile(tmp_path, monkeypatch):
    from cryptography.fernet import Fernet
    k1, k2 = Fernet.generate_key().decode(), Fernet.generate_key().decode()
    monkeypatch.delenv("NF_SECRET_KEY", raising=False)
    key_file = tmp_path / "secret.key"
    monkeypatch.setattr(config, "SECRET_KEY_FILE", key_file)
    monkeypatch.setenv("NF_SECRET_KEY", k1)
    enc = security.encrypt_secret("sk-old")
    # 轮换：新 key 在前、旧 key 在后，旧密文仍可解，rotate 后新 key 可解
    monkeypatch.setenv("NF_SECRET_KEY", f"{k2},{k1}")
    assert security.decrypt_secret(enc) == "sk-old"
    rotated = security.rotate_secret_value(enc)
    monkeypatch.setenv("NF_SECRET_KEY", k2)
    assert security.decrypt_secret(rotated) == "sk-old"
    security.validate_secret_key()
    # 密钥文件 O_EXCL 原子创建 + 0600；已存在时复用不覆盖
    monkeypatch.delenv("NF_SECRET_KEY")
    first = security._load_keys()
    assert key_file.exists()
    assert stat.S_IMODE(key_file.stat().st_mode) == 0o600
    assert security._load_keys() == first


def test_serialize_hides_token_and_checkpoint_body():
    out = serialize({"_id": "t1", "execution_token": "tok",
                     "api_key_enc": "enc", "payload": {"chapter_number": 3},
                     "checkpoint": {"stage": "review", "current_content": "正文全文",
                                    "pending_issues": [1]}})
    assert "execution_token" not in out and "api_key_enc" not in out
    assert out["payload"] == {"chapter_number": 3}
    assert out["checkpoint"] == {"stage": "review"}


# ================= 审稿 P0 =================
def test_evidence_verification_offsets():
    text = "林砚推开门。\n\n苏晚站在雨里，手里攥着短刃。"
    issues = [{"type": "x", "severity": "major", "evidence": "苏晚站在雨里"},
              {"type": "y", "severity": "major", "evidence": "不存在的句子"},
              {"type": "错别字", "severity": "minor", "evidence": "攥着短刃",
               "original": "攥着短刃"}]
    out = verify_evidence(issues, text)
    assert out[0]["evidence_verified"] and out[0]["evidence_offset"] == text.index("苏晚")
    assert out[1]["evidence_verified"] is False
    assert out[2]["evidence_verified"]


def test_strict_severity_risk_and_malformed_fail_closed():
    assert strict_severity("major") == "major"
    assert strict_severity("严重") == "critical" and strict_severity(None) is None
    assert strict_risk("高") == "高" and strict_risk("极高") is None
    with pytest.raises(ReviewValidationError):
        validate_review_issues([{"severity": "blocker", "evidence": "x"}])
    with pytest.raises(ReviewValidationError):
        validate_review_issues("不是列表")
    with pytest.raises(ReviewValidationError):
        validate_review_issues([{"severity": "major", "evidence": 123}])
    with pytest.raises(ReviewValidationError):
        validate_review_issues(None)  # 缺失也 fail-closed


def test_major_minor_caps_and_dimension_floors():
    # Qin 2026-12-30 定版取代二阶段封顶规则：达标无 critical 时
    # LLM major/minor 数量不阻断（原 major>=2/minor>=12 不过已取消，
    # 第8章 89.3 分卡 2 条铺垫 major 即旧封顶所致）。
    scores = _scores(95)
    one = [{"type": "a", "severity": "major", "evidence": "e",
            "evidence_verified": True}]
    r = evaluate_quality(scores=scores, total=95, pass_score=85,
                         issues=one, det_issues=[])
    assert r["passed"] is True
    two = one + [{"type": "b", "severity": "major", "evidence": "e2",
                  "evidence_verified": True}]
    r = evaluate_quality(scores=_scores(89.3), total=89.3, pass_score=85,
                         issues=two, det_issues=[])
    assert r["passed"] is True and r["evidenced_major_count"] == 2
    # 未验真 major 不硬阻断（模型编造证据不误杀）
    fake = [dict(x, evidence_verified=False) for x in two]
    assert evaluate_quality(scores=scores, total=95, pass_score=85,
                            issues=fake, det_issues=[])["passed"] is True
    # minor 数量再多也不阻断达标章节
    minors = [{"type": "m", "severity": "minor", "evidence": f"e{i}"}
              for i in range(12)]
    r = evaluate_quality(scores=scores, total=95, pass_score=85,
                         issues=minors, det_issues=[])
    assert r["passed"] is True and r["minor_count"] == 12
    # 未达标 + major 仍不通过（随分数返工）
    r = evaluate_quality(scores=_scores(80), total=80, pass_score=85,
                         issues=two, det_issues=[])
    assert r["passed"] is False
    # 达标 + 确定性 major / critical 仍阻断
    det = [{"type": "字数", "severity": "major", "evidence": "超容忍带"}]
    assert evaluate_quality(scores=scores, total=95, pass_score=85,
                            issues=det, det_issues=det)["passed"] is False
    crit = [{"type": "a", "severity": "critical", "evidence": "e",
             "evidence_verified": True}]
    assert evaluate_quality(scores=scores, total=95, pass_score=85,
                            issues=crit, det_issues=[])["passed"] is False
    # 降级留痕：LLM major 降 minor 并保留原严重度，确定性不降
    from app.production import downgrade_passed_majors
    out = downgrade_passed_majors(two + det, det)
    assert [i["severity"] for i in out] == ["minor", "minor", "major"]
    assert out[0]["original_severity"] == "major" and out[0]["downgraded"] is True
    assert two[0]["severity"] == "major"  # 不改原对象
    # Qin 续定：连续性 major 高分也不降级（时间倒流/与前章重复是硬伤），
    # 普通铺垫 major 仍通过；关键词兜底不误报铺垫。
    from app.checks import is_continuity_issue
    from app.production import select_best_candidate
    timeline = {"type": "时间线矛盾", "category": "continuity",
                "severity": "major", "evidence": "午后的蝉声正密",
                "suggestion": "上一章深夜结尾，本章开篇午后属时间倒流，须衔接",
                "evidence_verified": True}
    r = evaluate_quality(scores=_scores(89), total=89, pass_score=85,
                         issues=[timeline], det_issues=[])
    assert r["passed"] is False and r["continuity_fail"] is True
    assert r["continuity_major_count"] == 1
    # 无结构化 category 时关键词兜底同样识别
    kw = {k: v for k, v in timeline.items() if k != "category"}
    assert is_continuity_issue(kw) is True
    assert evaluate_quality(scores=_scores(89), total=89, pass_score=85,
                            issues=[kw], det_issues=[])["passed"] is False
    foreshadow = {"type": "剧情逻辑", "category": "other", "severity": "major",
                  "evidence": "伏笔铺垫略显仓促", "suggestion": "前文再埋一处铺垫",
                  "evidence_verified": True}
    assert is_continuity_issue(foreshadow) is False
    assert evaluate_quality(scores=_scores(89), total=89, pass_score=85,
                            issues=[foreshadow], det_issues=[])["passed"] is True
    # 降级不碰连续性 major；选优优先连续性问题少的版本
    out = downgrade_passed_majors([timeline, foreshadow], [])
    assert out[0]["severity"] == "major" and not out[0].get("downgraded")
    assert out[1]["severity"] == "minor" and out[1]["downgraded"] is True
    best = select_best_candidate([
        {"version_number": 1, "total": 92, "critical_count": 0,
         "continuity_major_count": 1},
        {"version_number": 2, "total": 88, "critical_count": 0,
         "continuity_major_count": 0}])
    assert best["version_number"] == 2
    # 情节/连贯下限 65
    for dim in ("plot_advance", "coherence"):
        s = _scores(95); s[dim] = 64
        r = evaluate_quality(scores=s, total=90, pass_score=85,
                             issues=[], det_issues=[])
        assert r["passed"] is False and r["dimension_fail"] is True


def test_local_similarity_blocks_copied_segment():
    para = "林砚把账册翻到最后一页，指尖停在那个被墨水涂掉的名字上，窗外的雨声忽然停了。"
    mine = clean_content(3) + "\n\n" + para * 4
    other = clean_content(9) + "\n\n" + para * 4
    sim = local_similarity(mine, other)
    assert sim["longest_run"] >= 120
    r = evaluate_originality(
        risk_level="低", internal_max_score=0.1, cross_max_score=0.1,
        issues=[{"type": "项目内局部相似", "severity": "major",
                 "evidence": para, "evidence_verified": True}])
    assert r["passed"] is False
    # 正常不同章节不误伤
    assert local_similarity(clean_content(3), clean_content(9))["longest_run"] < 120


def test_typo_protected_terms_not_auto_fixed():
    # 「方胜」是人名时，专名区间内的别字命中不报、不自动改
    text = "方胜推开门，方胜笑着说折成方胜也没关系。"
    unprotected = check_typos(text)
    assert unprotected  # 无保护时会命中
    protected = check_typos(text, protected_terms=["方胜"])
    assert not [i for i in protected if "方胜" in (i.get("original") or "")]
    fixed, applied, skipped = apply_typo_fixes(text, unprotected,
                                               protected_terms=["方胜"])
    assert "方胜" in fixed and skipped


def test_merge_issues_keeps_distinct_and_contradiction_same_sentence():
    merged = merge_issues(
        [{"type": "重复", "severity": "minor", "evidence": "甲"}],
        [{"type": "重复", "severity": "minor", "evidence": "乙"},
         {"type": "重复", "severity": "minor", "evidence": "甲"}])
    assert len(merged) == 2  # 同类不同证据不丢，完全相同才去重
    ctx = {"characters": [{"name": "林砚", "condition": "死亡",
                           "state_summary": "已死亡"}],
           "facts": []}
    # 回忆标记在邻句不能豁免本句死者行动
    issues = detect_contradictions("他想起往事。林砚笑道：我回来了。", ctx)
    assert any(i["type"] == "人物一致性" for i in issues)
    # 同句回忆豁免
    issues = detect_contradictions("他回忆起林砚笑道：等我回来。", ctx)
    assert not any(i["type"] == "人物一致性" for i in issues)


def test_duplicate_opening_uses_previous_opening():
    prev_opening = "雨下了一整夜，青石镇的石板路泛着冷光，林砚站在桥头。"
    text = prev_opening + "\n\n" + clean_content(5)
    from app.checks import check_duplicate_opening
    heur = {"issues": check_duplicate_opening(text, clean_content(4),
                                              prev_opening=prev_opening)}
    assert any("上一章开头" in i["evidence"] for i in heur["issues"])


def test_reader_experience_checks():
    good = reader_experience_checks(clean_content(1), ["林砚"])
    assert not [i for i in good if i["severity"] in ("major", "critical")], good
    bad_text = "\n\n".join(["他想了想，觉得没什么要做的。"] * 200)
    bad = reader_experience_checks(bad_text, ["林砚"])
    assert any(i["severity"] == "major" for i in bad), bad
    types = {i["evidence"][:6] for i in bad}
    assert len(bad) >= 3
    assert reader_experience_checks("太短。", ["林砚"]) == []


async def _archived_chapter(db, pid, n, *, reviews=True, typo=None):
    cid = new_id("chap_")
    comp_id = new_id("comp_")
    await db.col("compliance_checks").insert_one({
        "_id": comp_id, "project_id": pid, "chapter_id": cid, "passed": True,
        "version_number": 1, "created_at": now(), "updated_at": now()})
    if reviews:
        await db.col("reviews").insert_one({
            "_id": new_id("rev_"), "project_id": pid, "chapter_id": cid,
            "chapter_number": n, "passed": True, "version_number": 1,
            "total": 90, "issues": [],
            "typo_unresolved": typo or [], "created_at": now()})
        await db.col("originality_checks").insert_one({
            "_id": new_id("orig_"), "project_id": pid, "chapter_id": cid,
            "chapter_number": n, "passed": True, "version_number": 1,
            "risk_level": "低", "issues": [], "created_at": now()})
    await db.col("chapters").insert_one({
        "_id": cid, "project_id": pid, "chapter_number": n,
        "title": f"标题{n}",
        "content": "\n\n".join(f"第{n}章段{i}" + chr(0x4e00 + n * 100 + i) * 380
                               for i in range(6)),
        "word_count": 2400, "status": "ARCHIVED", "version_count": 1,
        "compliance_check_id": comp_id, "summary": "摘要",
        "created_at": now(), "updated_at": now()})
    return cid


@pytest.mark.anyio
async def test_publish_recheck_three_legs_and_typo(api):
    db = api["db"]
    p = await create_project(api, "发布复检", genre="仙侠",
                             description="简介足够长足够长足够长。")
    pid = p["id"]
    await _archived_chapter(db, pid, 1, reviews=False)  # 缺质量/原创记录
    with pytest.raises(ValueError, match="缺少质量审查"):
        await prepare_publish_job(db, pid)
    # 补齐三路但留未解决错别字：仍阻断
    cid = (await db.col("chapters").find_one({"project_id": pid}))["_id"]
    await db.col("reviews").insert_one({
        "_id": new_id("rev_"), "project_id": pid, "chapter_id": cid,
        "chapter_number": 1, "passed": True, "version_number": 1, "total": 90,
        "issues": [], "typo_unresolved": [{"original": "折成方胜"}],
        "created_at": now()})
    await db.col("originality_checks").insert_one({
        "_id": new_id("orig_"), "project_id": pid, "chapter_id": cid,
        "chapter_number": 1, "passed": True, "version_number": 1,
        "risk_level": "低", "issues": [], "created_at": now()})
    with pytest.raises(ValueError, match="未解决错别字"):
        await prepare_publish_job(db, pid)
    await db.col("reviews").update_one({"chapter_id": cid},
                                       {"$set": {"typo_unresolved": []}})
    job = await prepare_publish_job(db, pid)
    assert job["status"] in ("prepared", "PUBLISH_PENDING")
    # 指纹命中也复检：审查记录被改失败后，重复生成不得直接复用旧包
    await db.col("reviews").update_one({"chapter_id": cid},
                                       {"$set": {"passed": False}})
    with pytest.raises(ValueError, match="质量审查"):
        await prepare_publish_job(db, pid)
    # mark_published 同样复检
    rec_id = new_id("pub_")
    await db.col("publishing_records").insert_one({
        "_id": rec_id, "project_id": pid, "chapter_id": cid,
        "chapter_number": 1, "status": "PUBLISH_PENDING",
        "created_at": now()})
    with pytest.raises(ValueError, match="质量审查"):
        await mark_published(db, rec_id, {})
    await db.col("reviews").update_one({"chapter_id": cid},
                                       {"$set": {"passed": True}})
    out = await mark_published(db, rec_id, {})
    assert out["status"] == "PUBLISHED"


@pytest.mark.anyio
async def test_publish_symlink_rejected_and_concurrent_lock(api, tmp_path):
    db = api["db"]
    p = await create_project(api, "发布锁", genre="仙侠",
                             description="简介足够长足够长足够长。")
    pid = p["id"]
    await _archived_chapter(db, pid, 1)
    j1, j2 = await asyncio.gather(prepare_publish_job(db, pid),
                                  prepare_publish_job(db, pid))
    assert j1["_id"] == j2["_id"]  # 并发串行 + 指纹复用同一包
    link = tmp_path / "pkg_link"
    link.symlink_to(Path(j1["package_path"]), target_is_directory=True)
    with pytest.raises(ValueError, match="符号链接"):
        zip_package({"package_path": str(link)})


@pytest.mark.anyio
async def test_malformed_originality_fails_closed(api):
    p = await planned_project(api, "原创坏结构")
    bad = {"risk_level": "不存在的等级", "issues": [], "similarities": []}
    STATE.originality_queue = [bad, dict(bad), dict(bad), dict(bad)]
    await produce_and_wait(api, p["id"], chapter_number=1)
    ch = await api["db"].col("chapters").find_one({"project_id": p["id"]})
    assert ch["status"] != "PUBLISH_PENDING"


@pytest.mark.anyio
async def test_reviser_gets_all_issues_and_invalid_revision_flagged(api):
    p = await planned_project(api, "返工逐条")
    many = [{"type": "剧情逻辑", "severity": "major",
             "evidence": f"问题证据编号{i}号句子", "location": "中段",
             "suggestion": f"修复第{i}个问题"} for i in range(30)]
    STATE.quality_queue = [{"scores": _scores(70), "issues": many,
                            "summary": "问题很多"}]
    STATE.prompts.clear()
    await produce_and_wait(api, p["id"], chapter_number=1)
    revise_prompts = [x for x in STATE.prompts if x["marker"] == "revise_chapter"]
    assert revise_prompts
    user = revise_prompts[0]["user"]
    assert "问题证据编号0号" in user and "问题证据编号29号" in user  # 不截断


# ================= 长篇 P0 =================
@pytest.mark.anyio
async def test_context_long_novel_sections_and_truncation(api):
    db = api["db"]
    p = await create_project(api, "长篇上下文", genre="仙侠",
                             description="简介足够长足够长足够长。")
    pid = p["id"]
    await db.col("story_bibles").insert_one({
        "_id": new_id("bible_"), "project_id": pid,
        "world_background": "青石镇", "power_system": "账房九品到一品",
        "rules": [{"name": "账册不可涂改"}], "locations": [{"name": "旧井"}],
        "facts": ["存量事实甲"],
        "fact_records": [
            {"chapter": 2, "fact": "林砚得知身世秘密"},
            {"chapter": 99, "fact": "未来事实不应出现"}],
        "unresolved_conflicts": ["账册最后一页是谁涂的"],
        })
    await db.col("projects").update_one({"_id": pid}, {"$set": {"volumes": [
        {"number": 1, "title": "外门", "start_chapter": 1,
         "end_chapter": 50, "summary": "第一卷摘要内容"}]}})
    await db.col("characters").insert_many([
        {"_id": new_id("char_"), "project_id": pid, "name": "林砚",
         "role": "主角", "importance": 10,
         "current_state": {"condition": "正常", "age": "十九岁",
                           "identity": "账房弟子", "abilities": "过目不忘",
                           "inventory": "旧账册", "injury": "左臂轻伤",
                           "knowledge": ["旧知识", "最新知识"]}},
        {"_id": new_id("char_"), "project_id": pid, "name": "老周",
         "role": "配角", "importance": 5,
         "current_state": {"condition": "死亡", "summary": "第3章已死"}}])
    await db.col("plot_arcs").insert_one({
        "_id": new_id("arc_"), "project_id": pid, "title": "查账主线",
        "arc_type": "main", "status": "active", "summary": "追查烂账"})
    await db.col("story_events").insert_one({
        "_id": new_id("ev_"), "project_id": pid, "chapter_number": 3,
        "event": "食堂烂账曝光"})
    await db.col("story_events").insert_one({
        "_id": new_id("ev_"), "project_id": pid, "chapter_number": 99,
        "event": "未来事件不应出现"})
    # 伏笔：最旧 + 最新混合，超期标记
    for i in range(1, 16):
        await db.col("foreshadows").insert_one({
            "_id": new_id("fs_"), "project_id": pid, "title": f"伏笔{i}",
            "description": f"伏笔{i}",
            "planted_chapter": i, "status": "planted",
            "planned_payoff_chapter": 5 if i == 1 else None})
    # 未来章节记忆按章号截断
    await db.col("story_memories").insert_one({
        "_id": new_id("mem_"), "project_id": pid, "chapter_number": 99,
        "summary": "未来记忆不应出现"})
    await db.col("chapter_plans").insert_one({
        "_id": new_id("plan_"), "project_id": pid, "chapter_number": 10,
        "title": "第十章", "character_focus": ["林砚"]})
    ctx = await build_context(db, pid, 10)
    assert ctx["bible"]["power_system"] == "账房九品到一品"
    assert "存量事实甲" in ctx["facts"]
    assert "林砚得知身世秘密" in ctx["key_facts"]
    assert not any("未来事实" in f for f in ctx["facts"] + ctx["key_facts"])
    assert ctx["unresolved_conflicts"] and ctx["arcs"] and ctx["recent_events"]
    assert not any("未来事件" in e["event"] for e in ctx["recent_events"])
    assert ctx["volume_summaries"] and ctx["memories"] == []
    fs = ctx["foreshadows"]
    assert any(f["description"] == "伏笔1" and f["overdue"] for f in fs)
    assert any(f["description"] == "伏笔9" for f in fs)  # 最新一批（<10章）
    prompt = context_as_prompt(ctx)
    for needle in ("账房九品到一品", "查账主线", "食堂烂账曝光",
                   "账册最后一页是谁涂的", "林砚得知身世秘密", "第一卷摘要内容",
                   "过目不忘", "十九岁", "账房弟子", "老周", "死亡",
                   "已超期", "最新知识"):
        assert needle in prompt, needle
    assert "未来事实不应出现" not in prompt
    assert prompt.index("最新知识") < prompt.index("旧知识")  # knowledge 最新优先


@pytest.mark.anyio
async def test_memory_new_character_and_change_fields(api):
    db = api["db"]
    p = await planned_project(api, "记忆建档")
    STATE.memory_queue = [{
        "summary": "第1章摘要", "characters_appearing": ["林砚", "新面孔阿青"],
        "new_characters": [{"name": "阿青", "role": "配角",
                            "description": "食堂帮工"}],
        "character_changes": [
            {"character": "林砚", "field": "condition", "to": "重伤；中毒"},
            {"character": "林砚", "field": "ability", "to": "夜视"},
            {"character": "林砚", "field": "inventory", "to": "获得铜钥匙"},
            {"character": "林砚", "field": "injury", "to": "肋骨骨折"},
            {"character": "林砚", "field": "age", "to": "二十岁"},
            {"character": "林砚", "field": "identity", "to": "内门弟子"},
            {"character": "林砚", "field": "knowledge", "to": "知道暗格位置"}],
        "foreshadow_changes": [{"title": "旧井下的铜铃铛",
                                "description": "旧井下的铜铃铛",
                                "action": "plant"}],
        "events": [{"event": "夜探旧井"}], "timeline": [],
        "facts": ["铜铃铛来历不明"]}]
    await produce_and_wait(api, p["id"], chapter_number=1)
    chars = {c["name"]: c async for c in db.col("characters").find(
        {"project_id": p["id"]})}
    assert "阿青" in chars and chars["阿青"].get("auto_created")
    st = chars["林砚"]["current_state"]
    assert st["condition"] == "重伤" and "中毒" in st.get("injury", "") \
        and "肋骨骨折" in st.get("injury", "")
    assert "夜视" in st.get("abilities", "")
    assert "铜钥匙" in "；".join(st.get("inventory") or [])
    assert st.get("age") == "二十岁" and st.get("identity") == "内门弟子"
    bible = await db.col("story_bibles").find_one({"project_id": p["id"]})
    assert any(r["fact"] == "铜铃铛来历不明" and r["chapter"] == 1
               for r in bible.get("fact_records", []))
    # 伏笔模糊匹配回收（措辞略不同应命中同一伏笔）
    STATE.memory_queue = [{
        "summary": "第2章摘要", "characters_appearing": ["林砚"],
        "character_changes": [], "events": [], "timeline": [],
        "facts": [], "foreshadow_changes": [
            {"title": "旧井下那只铜铃铛", "description": "旧井下那只铜铃铛",
             "action": "resolve"}]}]
    await produce_and_wait(api, p["id"], chapter_number=2)
    fs = [f async for f in db.col("foreshadows").find({"project_id": p["id"]})]
    assert len(fs) == 1 and fs[0]["status"] == "resolved", fs


# ================= 后端 P1 =================
def test_task_payload_validation():
    with pytest.raises(ValueError):
        validate_task_payload("write_chapter", {"chapter_number": 0})
    with pytest.raises(ValueError):
        validate_task_payload("write_chapter", {"chapter_number": "1"})
    validate_task_payload("write_chapter", {"chapter_number": 1})
    with pytest.raises(ValueError):
        validate_task_payload("prepare_publish", {"chapter_ids": "x"})


@pytest.mark.anyio
async def test_same_chapter_double_task_dedup(api):
    db = api["db"]
    t1, c1 = await enqueue_task(db, "proj_dedup", "write_chapter",
                                {"chapter_number": 5})
    t2, c2 = await enqueue_task(db, "proj_dedup", "write_chapter",
                                {"chapter_number": 5})  # 不同幂等键也防重
    assert c1 and not c2 and t1["_id"] == t2["_id"]


@pytest.mark.anyio
async def test_transition_expect_terminal_and_logs(api):
    db = api["db"]
    t, _ = await enqueue_task(db, "proj_trans", "write_chapter",
                              {"chapter_number": 1})
    assert await db.transition_task(t, "RUNNING", expect={"status": "PENDING"})
    assert not await db.transition_task(t, "APPROVED", expect={"status": "PENDING"})
    logs = [x async for x in db.col("task_logs").find({"task_id": t["_id"]})]
    assert [x["to_status"] for x in logs] == ["PENDING", "RUNNING"]
    assert logs[1]["from_status"] == "PENDING"
    await db.col("agent_tasks").update_one({"_id": t["_id"]},
                                           {"$set": {"status": "PUBLISHED"}})
    assert not await db.transition_task(t, "FAILED")  # 终态不流转


@pytest.mark.anyio
async def test_checkpoint_done_is_terminal(api):
    db = api["db"]
    p = await planned_project(api, "done终态")
    await produce_and_wait(api, p["id"], chapter_number=1)
    task = await db.col("agent_tasks").find_one(
        {"project_id": p["id"], "task_type": "write_chapter"})
    assert task["checkpoint"]["stage"] == "done"
    # 模拟崩溃后重跑 done 检查点：直接补齐终态，不重跑生产
    await db.col("agent_tasks").update_one(
        {"_id": task["_id"]},
        {"$set": {"status": "RUNNING", "locked_by": "w1",
                  "execution_token": "tok1"}})
    task = await db.col("agent_tasks").find_one({"_id": task["_id"]})
    out = await production.produce_chapter(db, task)
    assert out.get("skipped") or out.get("already_done")
    fresh = await db.col("agent_tasks").find_one({"_id": task["_id"]})
    assert fresh["status"] == "PUBLISH_PENDING"


@pytest.mark.anyio
async def test_claim_max_attempts_and_recover_tail(api):
    from app.worker import Worker
    db = api["db"]
    t, _ = await enqueue_task(db, "proj_claim", "write_chapter",
                              {"chapter_number": 1})
    await db.col("agent_tasks").update_one(
        {"_id": t["_id"]}, {"$set": {"attempts": 5, "max_attempts": 5}})
    worker = Worker(db, worker_id="w-claim")
    assert await worker.claim_one() is None
    fresh = await db.col("agent_tasks").find_one({"_id": t["_id"]})
    assert fresh["status"] == "FAILED"
    # 回收取消分支统一收尾：章节置 FAILED
    cid = new_id("chap_")
    await db.col("chapters").insert_one({
        "_id": cid, "project_id": "proj_claim", "chapter_number": 2,
        "status": "WRITING", "title": "x", "content": "", "word_count": 0})
    t2, _ = await enqueue_task(db, "proj_claim", "write_chapter",
                               {"chapter_number": 2})
    old = datetime.now(timezone.utc) - timedelta(hours=2)
    await db.col("agent_tasks").update_one(
        {"_id": t2["_id"]},
        {"$set": {"status": "RUNNING", "locked_by": "dead",
                  "lease_expires_at": old, "cancel_requested": True}})
    await worker.recover_stale()
    ch = await db.col("chapters").find_one({"_id": cid})
    assert ch["status"] == "FAILED"


@pytest.mark.anyio
async def test_add_version_fencing(api):
    db = api["db"]
    cid = new_id("chap_")
    await db.col("chapters").insert_one({
        "_id": cid, "project_id": "proj_fence", "chapter_number": 1,
        "status": "WRITING", "title": "x", "content": "", "word_count": 0,
        "version_count": 0})
    t, _ = await enqueue_task(db, "proj_fence", "write_chapter",
                              {"chapter_number": 1})
    await db.col("agent_tasks").update_one(
        {"_id": t["_id"]},
        {"$set": {"status": "RUNNING", "locked_by": "w1",
                  "execution_token": "tok-real"}})
    with pytest.raises(LeaseLost):
        await _add_version(db, cid, "proj_fence", 1, 1, "标题", "正文", "draft", t["_id"],
                           fencing={"task_id": t["_id"], "worker_id": "w1",
                                    "execution_token": "tok-stale"})
    v = await _add_version(db, cid, "proj_fence", 1, 1, "标题", "正文", "draft", t["_id"],
                           fencing={"task_id": t["_id"], "worker_id": "w1",
                                    "execution_token": "tok-real"})
    assert v["version_number"] == 1


@pytest.mark.anyio
async def test_market_zombie_lock_cleanup(api):
    from app.market_auto import run_market_research
    db = api["db"]
    stale = datetime.now(timezone.utc) - timedelta(hours=3)
    await db.col("market_research_runs").insert_one({
        "_id": "market_auto_singleton", "status": "running",
        "active_key": "market_auto",
        "started_at": stale, "heartbeat_at": stale, "trigger": "auto"})
    async def fake_fetch(url):
        raise RuntimeError("离线测试不采集")
    out = await run_market_research(db, trigger="manual",
                                    fetcher=fake_fetch, source_delay_seconds=0)
    assert out["already_running"] is False
    doc = await db.col("market_research_runs").find_one(
        {"_id": "market_auto_singleton"})
    assert doc["status"] == "failed"  # 僵尸锁已清理释放


@pytest.mark.anyio
async def test_budget_checked_every_attempt_and_probe(api, monkeypatch):
    db = api["db"]
    calls = {"n": 0}
    orig = llm.reserve_budget

    async def counting(db_, project_id, estimate_cost, ttl_seconds=900):
        calls["n"] += 1
        return await orig(db_, project_id, estimate_cost, ttl_seconds)
    monkeypatch.setattr(llm, "reserve_budget", counting)
    STATE.fail_models = {"mock-primary": 500}
    res = await llm.call_llm(
        db, task_type="chapter_draft", agent="writer",
        messages=[{"role": "user", "content": "写"}],
        task_id="budget_attempt_test", max_tokens=32)
    assert res["content"] and calls["n"] >= 2  # 主模型失败后备用 attempt 复查
    # probe 计入预算口径：超限不执行
    await db.set_setting("global_cost_limit", 0.000001)
    await db.col("llm_calls").insert_one({
        "_id": new_id("call_"), "status": "success", "cost": 1.0,
        "created_at": now()})
    cfg = await db.col("model_configs").find_one({})
    probe = await llm.probe_model(db, cfg)
    assert probe["reachable"] is False and "预算" in (probe["error"] or "")


def test_usage_null_safe():
    u = llm._usage_from_payload({"usage": {"prompt_tokens": None,
                                           "completion_tokens": "12",
                                           "total_tokens": True}})
    assert u == {"prompt_tokens": 0, "completion_tokens": 12}
    assert llm._usage_from_payload({}) is None
    assert llm._usage_from_payload({"usage": None}) is None


@pytest.mark.anyio
async def test_auto_plan_failed_requeue_and_delete_cascade(api):
    client, base, db = api["client"], api["api"], api["db"]
    p = await create_project(api, "重排与级联", genre="仙侠",
                             description="简介足够长足够长足够长。")
    pid = p["id"]
    data(await client.post(base + f"/projects/{pid}/auto-plan"))
    await db.col("agent_tasks").update_one(
        {"project_id": pid, "task_type": "plan_novel"},
        {"$set": {"status": "FAILED", "attempts": 3, "error": "模型挂了"}})
    out = data(await client.post(base + f"/projects/{pid}/auto-plan"))
    assert out["task"]["status"] == "PENDING"  # 失败可重排，不被幂等挡住
    # 删除项目级联清理关联数据
    await db.col("characters").insert_one({
        "_id": new_id("char_"), "project_id": pid, "name": "孤儿人物"})
    await db.col("agent_tasks").update_many(
        {"project_id": pid}, {"$set": {"status": "FAILED"}})
    r = await client.delete(base + f"/projects/{pid}")
    assert r.status_code == 200, r.text
    assert await db.col("characters").count_documents(
        {"project_id": pid}) == 0
    assert await db.col("agent_tasks").count_documents(
        {"project_id": pid}) == 0


@pytest.mark.anyio
async def test_compliance_resolve_release_path(api):
    client, base, db = api["client"], api["api"], api["db"]
    p = await create_project(api, "合规释放", genre="仙侠",
                             description="简介足够长足够长足够长。")
    pid = p["id"]
    cid = new_id("chap_")
    await db.col("chapters").insert_one({
        "_id": cid, "project_id": pid, "chapter_number": 1, "title": "x",
        "content": "正文", "word_count": 2, "status": "QUARANTINED"})
    comp_id = new_id("comp_")
    await db.col("compliance_checks").insert_one({
        "_id": comp_id, "project_id": pid, "chapter_id": cid,
        "chapter_number": 1,
        "passed": False, "quarantined": True, "created_at": now()})
    t, _ = await enqueue_task(db, pid, "write_chapter", {"chapter_number": 1})
    await db.col("agent_tasks").update_one({"_id": t["_id"]},
                                           {"$set": {"status": "QUARANTINED"}})
    out = data(await client.post(
        base + f"/compliance-checks/{comp_id}/resolve",
        json={"action": "release_requires_rewrite", "resolution": "改写后重产"}))
    assert out["resolution"]["action"] == "release_requires_rewrite"
    ch = await db.col("chapters").find_one({"_id": cid})
    task = await db.col("agent_tasks").find_one({"_id": t["_id"]})
    assert ch["status"] == "FAILED" and task["status"] == "FAILED"
    r = await client.post(base + f"/compliance-checks/{comp_id}/resolve",
                          json={"action": "直接发布", "resolution": "x"})
    assert r.status_code == 400


@pytest.mark.anyio
async def test_cancel_pending_chapter_tail_and_settings_clamp(api):
    client, base, db = api["client"], api["api"], api["db"]
    p = await create_project(api, "取消收尾", genre="仙侠",
                             description="简介足够长足够长足够长。")
    pid = p["id"]
    cid = new_id("chap_")
    await db.col("chapters").insert_one({
        "_id": cid, "project_id": pid, "chapter_number": 1, "title": "x",
        "content": "", "word_count": 0, "status": "PENDING"})
    t, _ = await enqueue_task(db, pid, "write_chapter", {"chapter_number": 1})
    data(await client.post(base + f"/tasks/{t['_id']}/cancel"))
    ch = await db.col("chapters").find_one({"_id": cid})
    assert ch["status"] == "FAILED"
    # 设置脏类型钳制：不打崩生产链
    await db.col("settings").update_one(
        {"_id": "global"},
        {"$set": {"values.max_rework_rounds": "很多",
                  "values.word_count_min": -5,
                  "values.word_count_max": 10,
                  "values.auto_continue_enabled": "yes"}},
        upsert=True)
    s = await db.get_settings()
    assert isinstance(s["max_rework_rounds"], int)
    assert s["word_count_min"] >= 100 and s["word_count_max"] >= s["word_count_min"]
    assert s.get("auto_continue_enabled", True) in (True, False)


@pytest.mark.anyio
async def test_backup_manifest_restore_and_retention(api, tmp_path, monkeypatch):
    from app import db as dbmod
    db = api["db"]
    monkeypatch.setattr(config, "BACKUP_DIR", tmp_path)
    await db.col("projects").insert_one({
        "_id": "proj_backup", "name": "备份项目",
        "oid": ObjectId("64b64c2f4f1a2b3c4d5e6f70"),
        "when": datetime(2026, 1, 2, 3, 4, 5, tzinfo=timezone.utc)})
    await db.col("model_configs").insert_one({
        "_id": "m_backup", "name": "模型", "api_key_enc": "gAAAAABsecret"})
    await db.db["unknown_collection_xyz"].insert_one(
        {"_id": "u1", "v": 1})
    out = await dbmod.backup_database(db, keep=2)
    path = Path(out["file"])
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    payload = json.loads(path.read_text(encoding="utf-8"))
    assert payload["format"] == "novel_factory_backup_v2"
    # 白名单：未知集合不进备份内容，仅在 manifest 列名留痕
    assert "unknown_collection_xyz" not in payload["collections"]
    assert "unknown_collection_xyz" not in payload["manifest"]["collections"]
    assert "unknown_collection_xyz" in \
        payload["manifest"]["excluded_unknown_collections"]
    assert payload["manifest"]["collections"]["projects"]["count"] >= 1
    assert payload["manifest"]["collections"]["projects"]["sha256"]
    assert "gAAAAABsecret" not in path.read_text(encoding="utf-8")
    # 篡改哈希拒绝恢复
    payload["collections"]["projects"][0]["name"] = "被篡改"
    tampered = tmp_path / "tampered.json"
    tampered.write_text(json.dumps(payload, ensure_ascii=False),
                        encoding="utf-8")
    with pytest.raises(ValueError, match="哈希"):
        await dbmod.restore_database(db, tampered)
    # 正式恢复：整库替换，BSON 类型无损
    await db.col("projects").delete_one({"_id": "proj_backup"})
    res = await dbmod.restore_database(db, path)
    assert res["collections"] >= 1
    doc = await db.col("projects").find_one({"_id": "proj_backup"})
    assert doc and isinstance(doc["oid"], ObjectId)
    # 保留 N 份
    for _ in range(3):
        await dbmod.backup_database(db, keep=2)
    files = [f for f in tmp_path.glob("novel_factory_*.json")]
    assert len(files) <= 2


@pytest.mark.anyio
async def test_chunked_body_limit(api):
    client, base = api["client"], api["api"]

    async def gen():
        for _ in range(18):
            yield b"x" * (1024 * 1024)
    r = await client.post(base + "/projects", content=gen(),
                          headers={"Content-Type": "application/json"})
    assert r.status_code == 413


@pytest.mark.anyio
async def test_auto_continue_reserve_owner_token(api):
    db = api["db"]
    p = await planned_project(api, "自动续写令牌")
    await db.col("projects").update_one(
        {"_id": p["id"]}, {"$set": {"auto_continue": True,
                                    "auto_continue_limit": 5}})
    await produce_and_wait(api, p["id"], chapter_number=1)
    proj = await db.col("projects").find_one({"_id": p["id"]})
    if proj.get("auto_continue_reserved_for"):
        assert proj.get("auto_continue_reserve_token")


def test_select_best_candidate_ordering():
    from app.production import select_best_candidate
    cands = [
        {"version_number": 1, "total": 92, "critical_count": 2},
        {"version_number": 2, "total": 70, "critical_count": 0},
        {"version_number": 3, "total": 80, "critical_count": 0},
        {"version_number": 4, "total": 80, "critical_count": 1},
    ]
    # critical 最少优先，其次分数最高
    assert select_best_candidate(cands)["version_number"] == 3
    assert select_best_candidate([]) is None
