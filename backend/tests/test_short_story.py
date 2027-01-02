"""番茄短故事回归：档位决策/五段大纲/严格审核88分门禁/贴线润色/淘汰/试读节点/
多指标选优/投稿包与复盘回填/候选转入/与长篇数据隔离/全流程状态机。"""
from __future__ import annotations

import pytest

from app import checks, short_story as ss
from app.production import (enqueue_task, select_best_candidate,
                            validate_task_payload)
from app.utils import count_cjk_words, now
from helpers import data, run_worker
from mock_llm import STATE, _short_segment_text

pytestmark = pytest.mark.anyio

DIMS = ["plot_advance", "character", "language", "scene_detail",
        "readability", "coherence"]


def _scores(v):
    return {k: v for k in DIMS}


def _outline(target=8000):
    outline, _ = ss.normalize_outline(
        [{"name": n, "target_words": int(target * p),
          "unlock_point": "录音揭晓身份" if i == 1 else "",
          "reversal": "账本反转" if i == 3 else "",
          "hook": "离婚困境" if i == 0 else "",
          "summary": f"第{i + 1}段概要"}
         for i, (n, p) in enumerate(zip(ss.SEGMENT_NAMES,
                                        ss.SEGMENT_PROPORTIONS))],
        target, premise="被逼离婚后反击", genre="女性成长")
    return outline


def _text(target=8000):
    outline = _outline(target)
    return "\n\n".join(
        _short_segment_text(i, seg["target_words"])
        for i, seg in enumerate(outline))


# ---------- 纯函数：档位/大纲/检查/门禁/试读/选优 ----------
def test_word_tier_boundaries():
    assert ss.word_tier(5999)["tier"] == "below_signing"
    assert ss.word_tier(5999)["can_submit"] is False
    assert ss.word_tier(6000)["tier"] == "signable_below_incentive"
    assert ss.word_tier(7999)["can_submit"] is True
    assert ss.word_tier(8000, "ultra_short")["matches_target"] is True
    assert ss.word_tier(24900)["tier"] == "ultra_short"
    assert ss.word_tier(24950)["tier"] == "between_tiers"
    assert ss.word_tier(25000, "mid_short")["matches_target"] is True
    assert ss.word_tier(80000)["tier"] == "mid_short"
    assert ss.word_tier(80001)["tier"] == "over_limit"
    mismatch = ss.word_tier(30000, "ultra_short")
    assert mismatch["matches_target"] is False
    assert any("首次投稿" in w for w in mismatch["warnings"])
    # 6000字只是一般签约申请条件，不保证签约
    assert any("不保证签约" in w for w in ss.word_tier(6500)["warnings"])


def test_outline_five_segments_word_sum_and_unlock():
    outline, corrections = ss.normalize_outline(
        [{"name": "随便", "target_words": 5000, "summary": "只有一段"}],
        12000, premise="梗概", genre="年代言情")
    assert len(outline) == 5
    assert [s["name"] for s in outline] == ss.SEGMENT_NAMES
    assert sum(s["target_words"] for s in outline) == 12000
    assert ss.validate_outline(outline, 12000) == []
    # 言情模板情绪兑现段占比高于默认，脑洞反转段占比更高
    romance = ss.genre_proportions("年代言情")
    brainhole = ss.genre_proportions("都市脑洞")
    assert romance[4] > ss.SEGMENT_PROPORTIONS[4]
    assert brainhole[3] > ss.SEGMENT_PROPORTIONS[3]
    assert sum(romance[:2]) == pytest.approx(0.30)


def test_short_story_checks_hook_and_unlock():
    flat = "清晨的阳光洒在窗台上，她慢慢睁开眼睛。\n\n" * 200
    issues = checks.short_story_checks(flat, _outline(), 8000)
    kinds = {(i["type"], i["severity"]) for i in issues}
    assert ("开篇钩子", "major") in kinds
    assert ("解锁点", "major") in kinds
    good = _text()
    assert checks.short_story_checks(good, _outline(), 8000) == []
    # 大纲解锁点晚于30%被检出
    late = _outline()
    late[1]["unlock_point"] = ""
    late[3]["unlock_point"] = "太晚的解锁"
    issues = checks.short_story_checks(good, late, 8000)
    assert any(i["type"] == "解锁点" and i["severity"] == "major"
               for i in issues)


def test_submission_gate_88_line():
    outline, text = _outline(), _text()
    # 89.9/88分达标进投稿包（原90线卡模型分数上限，已降88）
    for v in (89.9, 88):
        m = ss.compute_quality_metrics(
            text, outline, _scores(v), [], target_tier="ultra_short",
            target_words=8000)
        assert m["review_total"] == v and m["passed"] is True, m
        assert m["pass_score"] == 88
    # 87分贴线区：不直接淘汰，标记贴线润色
    m87 = ss.compute_quality_metrics(
        text, outline, _scores(87), [], target_tier="ultra_short",
        target_words=8000)
    assert m87["passed"] is False
    assert ss.is_near_line_polish(m87) is True
    # 84分低于贴线区，不走贴线润色
    m84 = ss.compute_quality_metrics(
        text, outline, _scores(84), [], target_tier="ultra_short",
        target_words=8000)
    assert ss.is_near_line_polish(m84) is False
    # 达标分但关键维度（反转）低于下限80仍不进
    scores = _scores(98)
    scores["plot_advance"] = 50
    m_dim = ss.compute_quality_metrics(
        text, outline, scores, [], target_tier="ultra_short",
        target_words=8000)
    assert m_dim["review_total"] == 90
    assert m_dim["dimensions"]["reversal"] < 80
    assert m_dim["passed"] is False
    assert any(r["code"] == "dimension_floor_reversal"
               for r in m_dim["elimination_reasons"])
    # 达标分但连续性major（有证据）不进
    m_cont = ss.compute_quality_metrics(
        text, outline, _scores(92), [],
        all_issues=[{"type": "时间线矛盾", "category": "continuity",
                     "severity": "major", "evidence": "第9天",
                     "evidence_verified": True}],
        target_tier="ultra_short", target_words=8000)
    assert m_cont["passed"] is False
    assert any(r["code"] == "continuity_major"
               for r in m_cont["elimination_reasons"])
    # 证据不足（evidence_verified=false）的major不淘汰（防误杀）
    m_unverified = ss.compute_quality_metrics(
        text, outline, _scores(92), [],
        all_issues=[{"type": "时间线矛盾", "category": "continuity",
                     "severity": "major", "evidence": "编造证据",
                     "evidence_verified": False}],
        violations=[{"type": "合规", "severity": "major",
                     "evidence": "编造证据", "evidence_verified": False}],
        target_tier="ultra_short", target_words=8000)
    assert m_unverified["passed"] is True, m_unverified
    # 门禁纯函数边界
    gate = ss.evaluate_submission_gate(
        {"score": 89.9, "review_total": 89.9,
         "dimensions": {k: 90 for k in ss.KEY_DIMENSIONS},
         "elimination_reasons": []})
    assert gate["passed"] is True and gate["pass_score"] == 88
    gate87 = ss.evaluate_submission_gate(
        {"score": 87, "review_total": 87,
         "dimensions": {k: 90 for k in ss.KEY_DIMENSIONS},
         "elimination_reasons": []})
    assert gate87["passed"] is False


def test_trial_reading_node_constraints():
    text = _text()
    node = ss.compute_trial_reading_node(text, _outline())
    assert node is not None
    assert node["percent"] > 30
    assert node["paragraph_index"] < node["paragraph_total"]
    assert 0 < node["word_offset"] < count_cjk_words(text)
    assert node["excerpt"] and node["reason"]
    assert ss.compute_trial_reading_node("太短。\n\n只有两段。") is None


def test_select_best_multi_metric():
    cands = [
        {"version_number": 1, "total": 95, "selection_score": 88,
         "critical_count": 0, "continuity_major_count": 0},
        {"version_number": 2, "total": 91, "selection_score": 93,
         "critical_count": 0, "continuity_major_count": 0},
        {"version_number": 3, "total": 99, "selection_score": 99,
         "critical_count": 1, "continuity_major_count": 0},
    ]
    best = select_best_candidate(cands)
    assert best["version_number"] == 2  # 多指标选优分优先于总分


def test_task_payload_validation():
    assert validate_task_payload("write_short_story",
                                 {"story_id": "story_x"}) == \
        {"story_id": "story_x"}
    with pytest.raises(ValueError):
        validate_task_payload("write_short_story", {})


# ---------- API + 全流程 ----------
async def _create(api, **kwargs):
    payload = {"title": "被逼离婚后，我拿回了整个家", "genre": "女性成长",
               "synopsis": "林晚被逼离婚时亮出录音与遗嘱。",
               "premise": "林晚被逼签离婚协议，靠录音和遗嘱反击夺回家产。",
               **kwargs}
    return data(await api["client"].post(
        api["api"] + "/short-stories", json=payload))


async def test_create_defaults_ultra_short_and_tier_validation(api):
    story = await _create(api)
    assert story["target_tier"] == "ultra_short"  # 档位决策默认超短优先
    assert story["target_words"] == 12000
    assert story["status"] == "draft" and story["stage"] == "tier_decision"
    assert story["word_tier"]["tier"] == "below_signing"
    bad = await api["client"].post(api["api"] + "/short-stories", json={
        "title": "错档", "target_tier": "ultra_short", "target_words": 30000})
    assert bad.status_code == 400
    mid = await _create(api, title="中短篇", target_words=30000)
    assert mid["target_tier"] == "mid_short"


async def test_full_flow_ready_package_and_review_metrics(api):
    story = await _create(api, target_words=8000)
    sid = story["id"]
    gen = data(await api["client"].post(
        api["api"] + f"/short-stories/{sid}/generate"))
    assert gen["task"]["task_type"] == "write_short_story"
    assert gen["task"]["payload"] == {"story_id": sid}
    assert gen["task"]["project_id"] == sid
    # 同故事重复生成防重复（活跃任务返回旧任务）
    gen2 = data(await api["client"].post(
        api["api"] + f"/short-stories/{sid}/generate"))
    assert gen2["created"] is False
    assert gen2["task"]["id"] == gen["task"]["id"]
    await run_worker(api)
    detail = data(await api["client"].get(
        api["api"] + f"/short-stories/{sid}"))
    assert detail["status"] == "ready", detail
    assert detail["stage"] == "submission_package"
    assert detail["actual_words"] >= 8000
    assert detail["word_tier"]["matches_target"] is True
    assert len(detail["outline"]) == 5
    assert sum(s["target_words"] for s in detail["outline"]) == 8000
    assert detail["setting_card"]["characters"]
    assert detail["versions"] and detail["reviews"]
    quality = detail["submission_quality"]
    assert quality["pass_score"] == 88 and quality["passed"] is True
    assert set(quality["dimensions"]) == {
        "hook", "unlock", "conflict", "reversal", "ending",
        "continuity", "water", "typo", "compliance", "tier"}
    pkg = data(await api["client"].get(
        api["api"] + f"/short-stories/{sid}/submission-package"))
    assert pkg["pass_score"] == 88
    assert pkg["titles"] and pkg["copy_text"].startswith("第1章 ")
    assert pkg["chapters"] and pkg["chapter_directory"] == pkg["chapters"]
    assert all(c["heading"].startswith(f"第{c['number']}章 ")
               for c in pkg["chapters"])
    assert pkg["publish_words"] == pkg["actual_words"]
    assert pkg["body_words"] + pkg["chapter_heading_words"] == \
        pkg["publish_words"]
    assert "\n\n" in pkg["copy_text"]
    assert pkg["trial_reading_node"]["percent"] > 30
    assert pkg["trial_reading_node"]["paragraph_index"] < \
        pkg["trial_reading_node"]["paragraph_total"]
    assert pkg["review_metrics"] == pkg["metrics"]
    assert pkg["review_metrics"]["reads"] is None
    assert any("2027-01-31" in w and "完成签约" in w
               for w in pkg["warnings"])
    # 与长篇数据隔离：不建 project/chapter
    db = api["db"]
    assert await db.col("projects").count_documents({}) == 0
    assert await db.col("chapters").count_documents({}) == 0
    assert await db.col("short_story_versions").count_documents(
        {"story_id": sid}) >= 1
    # 投稿回填 + 数据复盘 metrics
    sub = data(await api["client"].post(
        api["api"] + f"/short-stories/{sid}/submission-status",
        json={"submission_status": "submitted", "note": "作家助手投稿"}))
    assert sub["submission_status"] == "submitted"
    assert sub["stage"] == "submitted"
    signed = data(await api["client"].post(
        api["api"] + f"/short-stories/{sid}/submission-status",
        json={"submission_status": "signed",
              "metrics": {"reads": 12000, "signed": True, "income": 850.5}}))
    assert signed["submission_metrics"]["reads"] == 12000
    assert signed["metrics"]["income"] == 850.5
    assert signed["stage"] == "data_review"
    pkg2 = data(await api["client"].get(
        api["api"] + f"/short-stories/{sid}/submission-package"))
    assert pkg2["review_metrics"]["signed"] is True
    assert pkg2["metrics"]["reads"] == 12000


async def test_below_line_rework_then_eliminated(api):
    # 审查总分84（低于贴线区86）：自动返工，耗尽淘汰，不进 ready
    for _ in range(6):
        STATE.quality_queue.append(
            {"scores": _scores(84), "issues": [], "summary": "差四分"})
    story = await _create(api, title="差四分", target_words=8000)
    sid = story["id"]
    data(await api["client"].post(api["api"] + f"/short-stories/{sid}/generate"))
    await run_worker(api)
    detail = data(await api["client"].get(
        api["api"] + f"/short-stories/{sid}"))
    assert detail["status"] == "eliminated", detail["status"]
    assert detail["stage"] == "eliminated"
    assert detail["elimination"]["pass_score"] == 88
    assert detail["elimination"]["reasons"]
    assert detail["submission_quality"]["passed"] is False
    # auto_selected 落库含连续性计数（与 critical_count 对齐）
    assert "continuity_major_count" in detail["auto_selected"]
    assert len(detail["versions"]) >= 2  # 返工产生新版本后才淘汰
    pkg = data(await api["client"].get(
        api["api"] + f"/short-stories/{sid}/submission-package"))
    assert any("淘汰" in w for w in pkg["warnings"])
    bad = await api["client"].post(
        api["api"] + f"/short-stories/{sid}/submission-status",
        json={"submission_status": "submitted"})
    assert bad.status_code == 400


async def test_word_count_blocks_submission_status(api):
    story = await _create(api, title="未生成", target_words=8000)
    bad = await api["client"].post(
        api["api"] + f"/short-stories/{story['id']}/submission-status",
        json={"submission_status": "submitted"})
    assert bad.status_code == 400
    assert "6000" in bad.json()["detail"]


async def test_topic_candidate_transfer(api):
    db = api["db"]
    await db.col("topic_candidates").insert_one({
        "_id": "topic_test1", "batch_id": "batch1", "project_id": None,
        "title": "年代文：重生后我改嫁了", "genre": "年代言情",
        "premise": "女主重生回到订婚前，改嫁糙汉过好日子。",
        "core_conflict": "前世渣男与今生选择", "hook": "订婚宴上退婚",
        "protagonist": "女主", "originality_notes": "原创",
        "target_audience": "女性读者", "status": "shortlisted",
        "created_at": now(), "updated_at": now()})
    story = data(await api["client"].post(api["api"] + "/short-stories",
                                          json={"topic_candidate_id":
                                                "topic_test1"}))
    assert story["title"] == "年代文：重生后我改嫁了"
    assert story["genre"] == "年代言情"
    assert story["target_tier"] == "ultra_short"
    cand = await db.col("topic_candidates").find_one({"_id": "topic_test1"})
    assert cand["status"] == "shortlisted"  # 不改候选状态
    assert cand["short_story_id"] == story["id"]  # 标记已转短故事


async def test_list_update_delete_and_checkpoint_resume(api):
    story = await _create(api, title="可编辑", target_words=8000)
    sid = story["id"]
    upd = data(await api["client"].put(
        api["api"] + f"/short-stories/{sid}",
        json={"synopsis": "新简介", "tags": ["女性成长", "反击"]}))
    assert upd["synopsis"] == "新简介" and upd["tags"] == ["女性成长", "反击"]
    listing = data(await api["client"].get(
        api["api"] + "/short-stories", params={"search": "可编辑"}))
    assert listing["total"] == 1
    assert "content" not in listing["items"][0]
    # checkpoint 断点：预置大纲+前两段，生成时不重复生成已完成段
    db = api["db"]
    outline = _outline(8000)
    segments = {str(i): _short_segment_text(i, outline[i]["target_words"])
                for i in range(2)}
    await db.col("short_stories").update_one({"_id": sid}, {"$set": {
        "outline": outline,
        "setting_card": {"characters": [], "world": "",
                         "core_conflict": "冲突", "ending_reversal": "反转",
                         "theme": ""},
        "generation_segments": segments,
        "generation_key": ss._generation_key(
            {**story, "target_words": 8000}, outline)}})
    data(await api["client"].post(api["api"] + f"/short-stories/{sid}/generate"))
    await run_worker(api)
    detail = data(await api["client"].get(
        api["api"] + f"/short-stories/{sid}"))
    assert detail["status"] == "ready"
    assert segments["0"][:40] in detail["content"]
    segment_calls = [p for p in STATE.prompts
                     if p["marker"] == "short_story_segment"]
    assert len(segment_calls) == 3  # 只生成剩余3段
    # 删除级联版本与任务
    removed = data(await api["client"].delete(
        api["api"] + f"/short-stories/{sid}"))
    assert removed["removed"].get("short_story_versions", 0) >= 1
    gone = await api["client"].get(api["api"] + f"/short-stories/{sid}")
    assert gone.status_code == 404


async def test_enqueue_dedup_same_story(api):
    t1, c1 = await enqueue_task(api["db"], "story_dup", "write_short_story",
                                {"story_id": "story_dup"})
    t2, c2 = await enqueue_task(api["db"], "story_dup", "write_short_story",
                                {"story_id": "story_dup"})
    assert c1 is True and c2 is False and t1["_id"] == t2["_id"]


def test_review_entry_legacy_nested_derives_scores_and_reasons():
    # 存量记录只有嵌套 quality/metrics（Qin 截图两轮）：推导顶层字段
    legacy = {
        "round": 1, "passed": False, "created_at": now(),
        "quality": {"total": 89.0, "passed": False, "summary": "差一点",
                    "continuity_major_count": 1,
                    "issues": [{"type": "时间线矛盾", "severity": "major",
                                "evidence": "午后与深夜倒流",
                                "evidence_verified": True,
                                "suggestion": "承接上一章时段"}]},
        "originality": {"passed": True, "issues": []},
        "compliance": {"passed": True, "violations": []},
        "metrics": {"score": 87.5, "submission_score": 87.5,
                    "review_total": 89.0, "pass_score": 90.0,
                    "dimensions": {"hook": 72.0, "unlock": 85.0,
                                   "conflict": 88.0, "reversal": 91.0,
                                   "ending": 93.0},
                    "elimination_reasons": [
                        {"code": "score_below_line",
                         "label": "投稿质量分 87.5 低于投稿线 90.0"}]},
    }
    out = ss.normalize_review_entry(legacy)
    assert out["total_score"] == 89.0 and out["submission_score"] == 87.5
    assert out["pass_score"] == 90.0 and out["dimensions"]["hook"] == 72.0
    assert out["issues"] and out["summary"] == "差一点"
    reasons = "；".join(out["failure_reasons"])
    assert "投稿质量分" in reasons and "严格审核总分 89" in reasons
    assert "开篇钩子" in reasons and "72" in reasons
    assert "连续性" in reasons
    # 接口序列化同样补齐（存量两轮拉新版可见原因）
    detail = ss.serialize_story(
        {"_id": "s1", "title": "旧稿", "status": "revising",
         "reviews": [legacy]}, detail=True)
    review = detail["reviews"][0]
    assert review["total_score"] == 89.0 and review["failure_reasons"]
    # 未通过但无任何嵌套信息：原因也非空
    bare = ss.normalize_review_entry({"round": 2, "passed": False})
    assert bare["failure_reasons"]
    # 通过轮次不编造失败原因
    ok = ss.normalize_review_entry({"passed": True, "quality": {"total": 95}})
    assert ok["failure_reasons"] == [] and ok["total_score"] == 95.0


def test_review_display_frontend_static():
    from pathlib import Path
    vue = (Path(__file__).resolve().parents[2]
           / "frontend/src/views/ShortStories.vue").read_text("utf-8")
    for token in ("严格审核总分", "投稿质量分", "未通过原因",
                  "failureReasons", "dimensions", "低于下限"):
        assert token in vue
    assert "本轮未记录问题清单" not in vue


# ---------- 超长修复：段预算/累计上限/超档拦截/调用预估/标签 ----------
def test_hard_budget_helpers_and_label_consistency():
    # 目标超短12000：硬上限13800，实际51685仍显示超短·超档，不改中短
    assert ss.hard_word_cap(12000, "ultra_short") == 13800
    cap249 = ss.hard_word_cap(24900, "ultra_short")
    assert cap249 < 24900  # 预留章节标题行字数，加标题不超档
    assert cap249 + ss.chapter_heading_allowance(24900) == 24900
    assert ss.segment_hard_max(1200) == 1380
    wt = ss.word_tier(51685, "ultra_short", 12000)
    assert wt["display_label"] == "超短" and wt["badge_label"] == "超短·超档"
    assert wt["over_tier"] is True and wt["actual_label"] == "中短"
    pkg = ss.build_submission_package(
        {"title": "诡案档案", "target_tier": "ultra_short",
         "target_words": 12000}, "正文。" * 20000)
    assert pkg["tier_key"] == "ultra_short"
    assert pkg["actual_tier_key"] != "ultra_short"
    issue = ss.over_tier_issue(51685, 12000, "ultra_short")
    assert issue["severity"] == "major" and issue["type"] == "超档"
    assert "51685" in issue["evidence"] and "13800" in issue["evidence"]
    assert ss.over_tier_issue(13000, 12000, "ultra_short") is None
    # 截断保证不超预算且保留句号收束
    long_text = "\n\n".join("她推开门，看见桌上的档案袋。" * 40 for _ in range(10))
    out, truncated = ss.truncate_to_word_budget(long_text, 1000)
    assert truncated and count_cjk_words(out) <= 1000
    assert out[-1] in "。！？…」”"


def test_call_budget_estimation():
    est = ss.estimate_call_budget(12000, "ultra_short", 3, 60)
    assert est["feasible"] and est["estimated_calls"] == 33
    assert est["effective_rework_rounds"] == 3 and not est["adjusted"]
    # 上限偏低先调返工轮次；太低则不可行（生成前提示，不烧到上限）
    low = ss.estimate_call_budget(12000, "ultra_short", 3, 20)
    assert low["adjusted"] and low["effective_rework_rounds"] < 3
    assert low["estimated_calls"] <= 20 and low["feasible"]
    tiny = ss.estimate_call_budget(12000, "ultra_short", 3, 5)
    assert tiny["feasible"] is False
    # 审查分片每路最多3片
    assert ss.review_chunk_count(51685) == 3
    assert ss.review_chunk_count(12000) == 1


async def test_segment_hard_budget_compresses_overlong(api, monkeypatch):
    calls = []

    async def fake_call_llm(db, **kw):
        calls.append(kw)
        user = kw["messages"][1]["content"]
        if "压缩重写" in user:
            return {"content": _short_segment_text(0, 1200),
                    "model": "mock", "usage": {}}
        return {"content": _short_segment_text(0, 6000),
                "model": "mock", "usage": {}}

    monkeypatch.setattr(ss, "call_llm", fake_call_llm)
    text, _ = await ss._call_plain_segment(
        api["db"], marker="short_story_segment", task_type="short_story",
        system="sys", user="第1段/共5段，本段目标字数：1200字",
        story_id="s1", task_id=None, target_words=1200, segment_index=0)
    assert count_cjk_words(text) <= ss.segment_hard_max(1200)
    assert len(calls) == 2  # 超段只压缩该段一次，不整篇重写
    assert calls[0]["max_tokens"] < 8192  # 输出上限随段目标缩放


async def test_legacy_overlong_compressed_before_review(api):
    # 存量超长稿（目标12000实际远超硬上限）：审查前先压缩，不对超长稿审查
    created = data(await api["client"].post(
        api["api"] + "/short-stories",
        json={"title": "诡案档案", "genre": "悬疑",
              "premise": "档案室夜里多出一份不存在的卷宗",
              "target_tier": "ultra_short", "target_words": 12000}))
    sid = created["id"]
    outline = _outline(12000)
    huge = "\n\n".join(_short_segment_text(i, 9000) for i in range(5))
    assert count_cjk_words(huge) > ss.hard_word_cap(12000, "ultra_short") * 2
    db = api["db"]
    await db.col("short_stories").update_one({"_id": sid}, {"$set": {
        "outline": outline, "content": huge,
        "actual_words": count_cjk_words(huge), "status": "failed",
        "current_version_number": 1,
        "setting_card": {"characters": [], "world": "",
                         "core_conflict": "冲突", "ending_reversal": "反转",
                         "theme": ""}}})
    task, _ = await enqueue_task(db, sid, "write_short_story",
                                 {"story_id": sid})
    await db.col("agent_tasks").update_one({"_id": task["_id"]}, {"$set": {
        "checkpoint": {"stage": "review", "outline": outline,
                       "current_content": huge,
                       "current_version_number": 1, "round": 0,
                       "rework_count": 0}}})
    await run_worker(api)
    detail = data(await api["client"].get(api["api"] + f"/short-stories/{sid}"))
    assert detail["actual_words"] <= ss.hard_word_cap(12000, "ultra_short")
    assert detail["word_tier"]["display_label"] == "超短"
    logs = await db.col("task_logs").find(
        {"task_id": task["_id"]}).to_list(100)
    assert any("超档拦截" in str(x.get("reason") or "") for x in logs)
    # 审查提示里不再出现超长稿（审查分片不被超长稿烧掉）
    review_prompts = [p for p in STATE.prompts
                      if p["marker"] in ("short_story_quality_review",
                                         "short_story_originality_review",
                                         "short_story_compliance_review")]
    assert review_prompts
    assert all(len(p.get("user") or "") < 30000 for p in review_prompts)


async def test_call_budget_infeasible_fails_before_generation(api):
    await api["db"].set_setting("max_llm_calls_per_task", 5)
    created = data(await api["client"].post(
        api["api"] + "/short-stories",
        json={"title": "预算不足", "genre": "悬疑", "premise": "x",
              "target_tier": "ultra_short", "target_words": 12000}))
    sid = created["id"]
    data(await api["client"].post(api["api"] + f"/short-stories/{sid}/generate"))
    await run_worker(api)
    detail = data(await api["client"].get(api["api"] + f"/short-stories/{sid}"))
    assert detail["status"] == "failed"
    assert "单任务模型调用上限" in (detail.get("error") or "")
    assert "max_llm_calls_per_task" not in (detail.get("error") or "")
    assert not [p for p in STATE.prompts
                if p["marker"] == "short_story_segment"]


async def test_retry_opens_new_call_budget_window(api):
    from app.llm import _reserve_call
    db = api["db"]
    task, _ = await enqueue_task(db, "story_retry", "write_short_story",
                                 {"story_id": "story_retry"})
    await db.col("agent_tasks").update_one(
        {"_id": task["_id"]}, {"$set": {"status": "FAILED"}})
    for i in range(60):
        await db.col("model_usage").insert_one(
            {"task_id": task["_id"], "call_id": f"call_old_{i}",
             "created_at": now()})
    assert await _reserve_call(task["_id"], 60, db) is False
    data(await api["client"].post(
        api["api"] + f"/tasks/{task['_id']}/retry"))
    fresh = await db.col("agent_tasks").find_one({"_id": task["_id"]})
    assert fresh.get("call_budget_started_at")
    # 历史用量保留，但新窗口内可继续调用（从断点恢复）
    assert await db.col("model_usage").count_documents(
        {"task_id": task["_id"]}) == 60
    assert await _reserve_call(task["_id"], 60, db) is True


def test_tier_badge_frontend_static():
    from pathlib import Path
    vue = (Path(__file__).resolve().parents[2]
           / "frontend/src/views/ShortStories.vue").read_text("utf-8")
    assert "超档" in vue and "targetLabel" in vue
    assert "words <= 80000" not in vue  # 不再按实际字数改档位标签


# ---------- 章节目录 ----------
def test_chapter_directory_format_and_stock_backfill():
    import re as _re
    outline = _outline(12000)
    for seg, title in zip(outline, ["离婚协议", "录音响起", "遗嘱真相",
                                    "当庭对峙", "拿回一切"]):
        seg["chapter_title"] = title
    story = {"title": "被逼离婚后", "target_tier": "ultra_short",
             "target_words": 12000, "outline": outline,
             "status": "ready", "genre": "女性成长"}
    text = _text(12000)
    pkg = ss.build_submission_package(story, text)
    heads = _re.findall(r"^第(\d+)章 (.+)$", pkg["copy_text"], _re.M)
    assert len(heads) == len(pkg["chapters"]) >= 5
    assert [int(n) for n, _ in heads] == list(range(1, len(heads) + 1))
    assert heads[0][1] == "离婚协议"
    assert not any(w in pkg["copy_text"] for w in
                   ("钩子段", "矛盾升级", "秘密揭露", "冲突爆发", "情绪兑现"))
    assert "\n\n" in pkg["copy_text"]
    # 存量稿无大纲章标题：自动补标题，不重跑生成
    legacy = dict(story)
    legacy["outline"] = [{k: v for k, v in seg.items()
                          if k != "chapter_title"} for seg in outline]
    pkg2 = ss.build_submission_package(legacy, text)
    assert len(pkg2["chapters"]) >= 5
    assert pkg2["copy_text"].startswith("第1章 ")
    # 已有章节标题保留划分并统一阿拉伯数字格式
    headed = "第一章 开局\n\n" + "她推开门。\n\n" * 300 + \
        "第二章 反转\n\n" + "真相揭晓。\n\n" * 300
    d = ss.build_chapter_directory({"title": "x"}, headed)
    assert [c["heading"] for c in d["chapters"]] == ["第1章 开局", "第2章 反转"]


def test_chapter_titles_counted_in_tier_and_trial_node():
    # 正文贴超短上限：含标题总字数超档须被档位判定发现（不静默超档）
    outline = _outline(24900)
    story = {"title": "贴档", "target_tier": "ultra_short",
             "target_words": 24900, "outline": outline, "status": "ready"}
    body = "\n\n".join("她看着账本，心里有了答案。" * 20
                         for _ in range(95))  # 约24700字
    pkg = ss.build_submission_package(story, body)
    assert pkg["publish_words"] == pkg["body_words"] + \
        pkg["chapter_heading_words"]
    assert pkg["actual_words"] == pkg["publish_words"]
    assert "计入投稿" in pkg["word_count_note"]
    # 生成硬上限预留标题字数：按上限写满加标题仍不超档
    cap = ss.hard_word_cap(24900, "ultra_short")
    assert cap + ss.chapter_heading_allowance(24900) <= 24900
    # 试读节点以含标题文本计算：比例>30%、不在标题行结束
    node = pkg["trial_reading_node"]
    assert node and node["percent"] > 30
    assert not node["excerpt"].startswith("第")
    assert node["word_offset"] < pkg["publish_words"]


def test_chapter_directory_frontend_static():
    from pathlib import Path
    vue = (Path(__file__).resolve().parents[2]
           / "frontend/src/views/ShortStories.vue").read_text("utf-8")
    for token in ("章节目录", "chapterDirectory", "自动划分章节目录"):
        assert token in vue


async def test_near_line_polish_reaches_line(api):
    # 87分贴线：返工耗尽后自动多润色一轮，润色后达标进投稿包
    for _ in range(4):
        STATE.quality_queue.append(
            {"scores": _scores(87), "issues": [], "summary": "贴线"})
    STATE.quality_queue.append(
        {"scores": _scores(92), "issues": [], "summary": "润色达标"})
    story = await _create(api, title="贴线润色", target_words=8000)
    sid = story["id"]
    data(await api["client"].post(api["api"] + f"/short-stories/{sid}/generate"))
    await run_worker(api)
    detail = data(await api["client"].get(api["api"] + f"/short-stories/{sid}"))
    assert detail["status"] == "ready", detail["status"]
    assert detail["submission_quality"]["pass_score"] == 88
    assert len(detail["reviews"]) >= 5  # 含贴线润色后复审


async def test_near_line_polish_still_below_eliminated(api):
    # 87分贴线润色后仍87：淘汰留痕，不进投稿包
    for _ in range(8):
        STATE.quality_queue.append(
            {"scores": _scores(87), "issues": [], "summary": "贴线未达"})
    story = await _create(api, title="贴线未达", target_words=8000)
    sid = story["id"]
    data(await api["client"].post(api["api"] + f"/short-stories/{sid}/generate"))
    await run_worker(api)
    detail = data(await api["client"].get(api["api"] + f"/short-stories/{sid}"))
    assert detail["status"] == "eliminated", detail["status"]
    assert detail["elimination"]["pass_score"] == 88
    assert len(detail["reviews"]) >= 5  # 润色一轮后才淘汰


# ---------- 存量淘汰稿复核恢复（投稿线90→88） ----------
def _eliminated_doc(sid, *, score=89.9, review_total=89.9, dims=None,
                    reasons=None, pass_score=90.0, content=None):
    """构造旧投稿线下被淘汰的存量稿（分数/维度/原因均已落库）。"""
    text = content if content is not None else _text()
    dimensions = {k: 90.0 for k in
                  ("hook", "unlock", "conflict", "reversal", "ending",
                   "continuity", "water", "typo", "compliance", "tier")}
    dimensions.update(dims or {})
    if reasons is None:
        reasons = [
            {"code": "score_below_line", "dimension": "score",
             "label": f"投稿质量分 {score} 低于投稿线 {pass_score}",
             "severity": "major", "evidence": f"score={score}"},
            {"code": "review_total_below_line", "dimension": "score",
             "label": f"严格审核总分 {review_total} 低于投稿线 {pass_score}",
             "severity": "major", "evidence": f"review_total={review_total}"}]
    metrics = {"score": score, "submission_score": score,
               "review_total": review_total, "pass_score": pass_score,
               "submission_line": pass_score, "dimension_floor": 80.0,
               "dimensions": dimensions, "elimination_reasons": reasons,
               "passed": False, "passed_submission_line": False}
    return {
        "_id": sid, "title": "诡案档案存量稿", "subtitle": "",
        "synopsis": "简介", "premise": "梗概", "genre": "悬疑推理",
        "target_tier": "ultra_short", "target_words": 8000,
        "actual_words": count_cjk_words(text), "status": "eliminated",
        "stage": "eliminated", "submission_status": "not_submitted",
        "submission_note": "", "submission_history": [],
        "submission_metrics": None, "tags": ["悬疑"],
        "outline": _outline(), "setting_card": None,
        "title_candidates": [], "content": text,
        "current_version_id": None, "current_version_number": 1,
        "version_count": 1,
        "reviews": [{"round": 4, "passed": False, "metrics": metrics}],
        "submission_quality": metrics, "submission_package": None,
        "auto_selected": {"version_number": 1, "total": review_total,
                          "metrics": metrics, "critical_count": 0,
                          "continuity_major_count": 0,
                          "risk_flags": [f"质量分 {score} 未达标自动放行"],
                          "reason": "返工上限多指标自动选优"},
        "risk_flags": [f"质量分 {score} 未达标自动放行"],
        "elimination": {"reasons": reasons, "score": score,
                        "review_total": review_total,
                        "pass_score": pass_score, "dimension_floor": 80.0,
                        "dimensions": dimensions, "version_number": 1,
                        "at": now(), "note": "返工耗尽仍未达投稿线，淘汰"},
        "typo_corrections": [], "typo_unresolved": [],
        "active_task_id": None, "error": None, "ready_at": now(),
        "submitted_at": None, "submitted_version_number": None,
        "generation_segments": {}, "generation_key": None,
        "progress": {"stage": "eliminated", "percent": 100},
        "created_at": now(), "updated_at": now(),
    }


def test_reevaluate_eliminated_pure_gate():
    # 89.9 存量稿按88线复核通过（旧90线分数类原因剔除重判）
    verdict = ss.reevaluate_eliminated_story(_eliminated_doc("story_a"))
    assert verdict is not None
    assert verdict["metrics"]["passed"] is True
    assert verdict["metrics"]["pass_score"] == 88
    assert verdict["metrics"]["elimination_reasons"] == []
    assert verdict["recovery"]["previous_pass_score"] == 90
    assert "复核达标" in verdict["recovery"]["note"]
    assert verdict["risk_flags"] == []  # 旧线未达标标记清除
    # 硬伤即使分数>=88 仍不恢复：关键维度<80 / critical / 连续性 /
    # 合规 / 原创 / 未知原因 code（fail-closed）
    hard_cases = [
        _eliminated_doc("s1", score=92, review_total=92,
                        dims={"reversal": 79.0}),
        _eliminated_doc("s2", score=92, review_total=92, reasons=[
            {"code": "critical_issue", "dimension": "continuity",
             "label": "存在 critical 问题", "severity": "major",
             "evidence": "x"}]),
        _eliminated_doc("s3", score=92, review_total=92, reasons=[
            {"code": "continuity_major", "dimension": "continuity",
             "label": "连续性 major", "severity": "major", "evidence": "x"}]),
        _eliminated_doc("s4", score=92, review_total=92, reasons=[
            {"code": "compliance_redline", "dimension": "compliance",
             "label": "合规红线", "severity": "major", "evidence": "x"}]),
        _eliminated_doc("s5", score=92, review_total=92, reasons=[
            {"code": "originality_failed", "dimension": "water",
             "label": "原创性未通过", "severity": "major", "evidence": ""}]),
        _eliminated_doc("s6", score=92, review_total=92, reasons=[
            {"code": "some_unknown_code", "dimension": "score",
             "label": "未知淘汰原因", "severity": "major", "evidence": ""}]),
    ]
    for doc in hard_cases:
        assert ss.reevaluate_eliminated_story(doc) is None, doc["_id"]
    # 分数<88 不恢复（投稿质量分或严格审核总分任一未达线）
    assert ss.reevaluate_eliminated_story(
        _eliminated_doc("s7", score=87.9, review_total=92)) is None
    assert ss.reevaluate_eliminated_story(
        _eliminated_doc("s8", score=92, review_total=87.9)) is None
    # 数据缺失不编造不恢复：无关键维度 / 无分数 / 无正文 / 版本对不上
    no_dims = _eliminated_doc("s9")
    no_dims["submission_quality"]["dimensions"] = {}
    no_dims["elimination"]["dimensions"] = {}
    assert ss.reevaluate_eliminated_story(no_dims) is None
    no_score = _eliminated_doc("s10")
    no_score["submission_quality"] = None
    no_score["elimination"] = None
    no_score["auto_selected"]["metrics"] = None
    no_score["auto_selected"]["total"] = None
    no_score["reviews"] = []
    assert ss.reevaluate_eliminated_story(no_score) is None
    assert ss.reevaluate_eliminated_story(
        _eliminated_doc("s11", content="")) is None
    stale = _eliminated_doc("s12")
    stale["current_version_number"] = 2
    assert ss.reevaluate_eliminated_story(stale) is None
    # 字数不落档（正文过短）不恢复
    assert ss.reevaluate_eliminated_story(
        _eliminated_doc("s13", content="短。\n\n" * 50)) is None
    # 非 eliminated 不处理
    ready = _eliminated_doc("s14")
    ready["status"] = "ready"
    assert ss.reevaluate_eliminated_story(ready) is None


async def test_eliminated_899_recovers_ready_and_submittable(api):
    db = api["db"]
    await db.col("short_stories").insert_one(_eliminated_doc("story_899"))
    # 详情读取惰性复核：89.9 按88线恢复 ready，不重跑生成
    detail = data(await api["client"].get(
        api["api"] + "/short-stories/story_899"))
    assert detail["status"] == "ready", detail["status"]
    assert detail["stage"] == "submission_package"
    assert detail["elimination"] is None
    recovery = detail["elimination_recovery"]
    assert recovery["previous_pass_score"] == 90
    assert recovery["pass_score"] == 88 and recovery["score"] == 89.9
    assert "复核" in recovery["note"]
    assert recovery["previous_elimination"]["pass_score"] == 90
    quality = detail["submission_quality"]
    assert quality["passed"] is True and quality["pass_score"] == 88
    assert quality["elimination_reasons"] == []
    assert len(detail["reviews"]) == 1  # 审查历史保留
    assert detail["risk_flags"] == []
    # 投稿包可用且带复核恢复说明
    pkg = data(await api["client"].get(
        api["api"] + "/short-stories/story_899/submission-package"))
    assert pkg["status"] == "ready" and pkg["pass_score"] == 88
    assert any("复核恢复" in w for w in pkg["warnings"])
    checks_map = {c["key"]: c["passed"] for c in pkg["checklist"]}
    assert checks_map["ready"] is True
    assert checks_map["quality_score"] is True
    # 可标已投稿（此前 eliminated 被拒）
    sub = data(await api["client"].post(
        api["api"] + "/short-stories/story_899/submission-status",
        json={"submission_status": "submitted", "note": "复核恢复后投稿"}))
    assert sub["submission_status"] == "submitted"
    # 重复复核幂等：状态与留痕时间不变
    again = data(await api["client"].get(
        api["api"] + "/short-stories/story_899"))
    assert again["status"] == "ready"
    assert again["elimination_recovery"]["recovered_at"] == \
        recovery["recovered_at"]
    doc = await db.col("short_stories").find_one({"_id": "story_899"})
    out = await ss.recover_eliminated_story(db, doc)
    assert out["status"] == "ready"
    assert await ss.recover_eliminated_stories(db) == 0


async def test_eliminated_recovery_via_submission_status_and_scan(api):
    db = api["db"]
    # 未读详情、直接标已投稿：接口先复核恢复再放行
    await db.col("short_stories").insert_one(_eliminated_doc("story_direct"))
    sub = data(await api["client"].post(
        api["api"] + "/short-stories/story_direct/submission-status",
        json={"submission_status": "submitted"}))
    assert sub["status"] == "ready"
    assert sub["submission_status"] == "submitted"
    # 启动扫描：只恢复达标的，硬伤/低分保持淘汰；重复扫描幂等
    await db.col("short_stories").insert_many([
        _eliminated_doc("story_scan_ok"),
        _eliminated_doc("story_scan_hard", score=95, review_total=95,
                        dims={"hook": 70.0}),
        _eliminated_doc("story_scan_low", score=86, review_total=86),
    ])
    assert await ss.recover_eliminated_stories(db) == 1
    assert await ss.recover_eliminated_stories(db) == 0
    for sid, expected in (("story_scan_ok", "ready"),
                          ("story_scan_hard", "eliminated"),
                          ("story_scan_low", "eliminated")):
        doc = await db.col("short_stories").find_one({"_id": sid})
        assert doc["status"] == expected, sid
    # 列表读取同样惰性恢复并显示恢复标记
    await db.col("short_stories").insert_one(_eliminated_doc("story_list"))
    listed = data(await api["client"].get(api["api"] + "/short-stories"))
    row = next(i for i in listed["items"] if i["id"] == "story_list")
    assert row["status"] == "ready"
    assert row["elimination_recovery"]["pass_score"] == 88


async def test_eliminated_hard_or_low_stays_eliminated(api):
    db = api["db"]
    await db.col("short_stories").insert_many([
        _eliminated_doc("story_hard_dim", score=92, review_total=92,
                        dims={"ending": 75.0}),
        _eliminated_doc("story_hard_critical", score=92, review_total=92,
                        reasons=[{"code": "critical_issue",
                                  "dimension": "continuity",
                                  "label": "存在 critical 问题",
                                  "severity": "major", "evidence": "x"}]),
        _eliminated_doc("story_low", score=87.5, review_total=87.5),
    ])
    for sid in ("story_hard_dim", "story_hard_critical", "story_low"):
        detail = data(await api["client"].get(
            api["api"] + f"/short-stories/{sid}"))
        assert detail["status"] == "eliminated", sid
        assert detail["elimination"] is not None
        assert not detail.get("elimination_recovery")
        bad = await api["client"].post(
            api["api"] + f"/short-stories/{sid}/submission-status",
            json={"submission_status": "submitted"})
        assert bad.status_code == 400, sid


async def test_eliminated_882_no_hard_recovers_with_no_red_reason(api):
    # 88.2 达标无硬伤：状态残留自动复核恢复，不再显示淘汰
    db = api["db"]
    await db.col("short_stories").insert_one(
        _eliminated_doc("story_882_ok", score=88.2, review_total=88.2))
    detail = data(await api["client"].get(
        api["api"] + "/short-stories/story_882_ok"))
    assert detail["status"] == "ready"
    assert detail["elimination_diagnosis"] == []
    assert detail["elimination_reason"] == ""
    assert detail["elimination_recovery"]["pass_score"] == 88


async def test_eliminated_882_with_hard_shows_specific_reason(api):
    # 88.2 达标但关键维度<80：保持淘汰且原因具体到维度与分数
    db = api["db"]
    await db.col("short_stories").insert_one(
        _eliminated_doc("story_882_hard", score=88.2, review_total=88.2,
                        dims={"hook": 72.0}))
    detail = data(await api["client"].get(
        api["api"] + "/short-stories/story_882_hard"))
    assert detail["status"] == "eliminated"
    assert detail["elimination_diagnosis"]
    assert "开篇钩子" in detail["elimination_reason"]
    assert "72" in detail["elimination_reason"]
    assert "80" in detail["elimination_reason"]
    # 投稿包警告同样带具体原因，不只写已淘汰
    warnings = detail["submission_package"]["warnings"]
    assert any("开篇钩子" in w for w in warnings)
    # 纯函数：88.2 达标但严格审核总分未达线也给具体原因
    doc = _eliminated_doc("story_882_review_low", score=88.2,
                          review_total=87.5)
    diag = ss.elimination_diagnosis(doc)
    assert any("严格审核总分87.5" in d for d in diag)


# ---------- 存量自愈扩围：数据源并集/字符串原因/版本正文/状态不一致 ----------
def test_reevaluate_metrics_union_sources():
    # metrics 只在 auto_selected：其余来源全空仍可复核恢复
    only_auto = _eliminated_doc("u1", score=89.8, review_total=89.8)
    only_auto["submission_quality"] = None
    only_auto["elimination"] = None
    only_auto["reviews"] = []
    assert ss.reevaluate_eliminated_story(only_auto) is not None
    # metrics 只在与当前版本匹配的 review
    only_review = _eliminated_doc("u2", score=89.8, review_total=89.8)
    metrics = only_review["submission_quality"]
    only_review["submission_quality"] = None
    only_review["elimination"] = None
    only_review["auto_selected"] = None
    only_review["reviews"] = [
        {"round": 4, "version_number": 1, "passed": False,
         "metrics": metrics}]
    assert ss.reevaluate_eliminated_story(only_review) is not None
    # review 版本未知取最新一条
    only_review["reviews"] = [
        {"round": 3, "passed": False,
         "metrics": {**metrics, "score": 80.0, "submission_score": 80.0,
                     "review_total": 80.0}},
        {"round": 4, "passed": False, "submission_quality": metrics}]
    assert ss.reevaluate_eliminated_story(only_review) is not None
    # review 版本与当前版本明确不一致且无其他来源：不恢复
    only_review["reviews"] = [
        {"round": 4, "version_number": 2, "passed": False,
         "metrics": metrics}]
    assert ss.reevaluate_eliminated_story(only_review) is None
    # 多源取低保守：任一来源分数<88 不恢复
    low_elsewhere = _eliminated_doc("u3", score=89.8, review_total=89.8)
    low_elsewhere["reviews"] = [
        {"round": 4, "version_number": 1, "passed": False,
         "metrics": {**low_elsewhere["submission_quality"],
                     "review_total": 87.0}}]
    assert ss.reevaluate_eliminated_story(low_elsewhere) is None


def test_reevaluate_string_reasons_and_risk_flags():
    # 字符串分数类原因识别剔除重判：89.8 按88线恢复
    doc = _eliminated_doc("str1", score=89.8, review_total=89.8)
    doc["submission_quality"]["elimination_reasons"] = [
        "投稿质量分 89.8 低于投稿线 90"]
    doc["elimination"]["reasons"] = ["严格审核总分 89.8 低于投稿线 90"]
    assert ss.reevaluate_eliminated_story(doc) is not None
    # 字符串硬伤关键词保留阻断
    hard = _eliminated_doc("str2", score=92, review_total=92)
    hard["submission_quality"]["elimination_reasons"] = ["合规红线未通过"]
    hard["elimination"]["reasons"] = ["合规红线未通过"]
    assert ss.reevaluate_eliminated_story(hard) is None
    assert "合规" in ss.serialize_story(hard)["blocking_reason"]
    # 字符串未知原因保留 fail-closed
    unknown = _eliminated_doc("str3", score=92, review_total=92)
    unknown["submission_quality"]["elimination_reasons"] = ["说不清的原因"]
    unknown["elimination"]["reasons"] = ["说不清的原因"]
    assert ss.reevaluate_eliminated_story(unknown) is None
    # 确定性原因按现正文重算不再命中则剔除
    det = _eliminated_doc("str4", score=89.8, review_total=89.8, reasons=[
        {"code": "hook_missing", "dimension": "hook",
         "label": "开篇钩子确定性检查未通过", "severity": "major",
         "evidence": "旧稿"}])
    assert ss.reevaluate_eliminated_story(det) is not None
    # 现正文仍命中确定性检查则保留阻断（开篇纯铺陈无钩子信号）
    plain_opening = "清晨的街道很安静，行人慢慢走着，店铺陆续开门。" * 20
    det_hit = _eliminated_doc(
        "str5", score=89.8, review_total=89.8, reasons=[
            {"code": "hook_missing", "dimension": "hook",
             "label": "开篇钩子确定性检查未通过", "severity": "major",
             "evidence": "x"}],
        content=plain_opening + "\n\n" + _text())
    assert ss.reevaluate_eliminated_story(det_hit) is None
    # risk_flags 合规标记：合规证据任一来源存在即阻断，不因结构化
    # 原因齐全就当残留清除（合规永不自动放行；旧行为已改）
    residual = _eliminated_doc("str6", score=89.8, review_total=89.8)
    residual["risk_flags"] = ["合规未通过（平台红线）：阻断投稿包"]
    assert ss.reevaluate_eliminated_story(residual) is None
    assert ss.serialize_story(residual)["compliance_blocked"] is True
    assert ss.build_submission_package(residual)["copy_text"] == ""
    # 无结构化原因时 risk_flags 硬伤仍阻断
    no_structured = _eliminated_doc("str7", score=89.8, review_total=89.8,
                                    reasons=[])
    no_structured["risk_flags"] = ["合规未通过（平台红线）：阻断投稿包"]
    assert ss.reevaluate_eliminated_story(no_structured) is None


async def test_content_only_in_version_recovers(api):
    # content 为空、正文只在 short_story_versions：详情复核恢复并回填
    db = api["db"]
    text = _text()
    doc = _eliminated_doc("story_ver_only", score=89.8, review_total=89.8,
                          content="")
    doc["current_version_id"] = "sver_1"
    await db.col("short_stories").insert_one(doc)
    await db.col("short_story_versions").insert_one({
        "_id": "sver_1", "story_id": "story_ver_only",
        "version_number": 1, "title": doc["title"], "content": text,
        "source": "revision", "created_at": now()})
    detail = data(await api["client"].get(
        api["api"] + "/short-stories/story_ver_only"))
    assert detail["status"] == "ready"
    assert detail["content"] == text
    stored = await db.col("short_stories").find_one(
        {"_id": "story_ver_only"})
    assert stored["content"] == text
    assert stored["actual_words"] == count_cjk_words(text)


async def test_failed_gate_passed_recovers_and_diagnosis(api):
    db = api["db"]
    doc = _eliminated_doc("story_failed_ok", score=89.8, review_total=89.8)
    doc["status"] = "failed"
    doc["stage"] = "failed"
    doc["error"] = "模型服务超时"
    # 诊断区分生成失败与淘汰：首条写生成失败+error
    diag = ss.elimination_diagnosis(doc)
    assert diag[0] == "生成失败：模型服务超时"
    await db.col("short_stories").insert_one(doc)
    detail = data(await api["client"].get(
        api["api"] + "/short-stories/story_failed_ok"))
    assert detail["status"] == "ready"
    assert detail["error"] is None
    assert detail["elimination_recovery"]["previous_status"] == "failed"
    assert "生成失败" in detail["elimination_recovery"]["note"]
    assert detail["gate_passed"] is True
    assert detail["blocking_reasons"] == []
    assert detail["review_total"] == 89.8
    assert detail["can_rework"] is False
    # failed 低分保持失败，诊断另列分数阻断原因
    low = _eliminated_doc("story_failed_low", score=85.5, review_total=85.5)
    low["status"] = "failed"
    low["stage"] = "failed"
    low["error"] = "返工后仍未达标"
    await db.col("short_stories").insert_one(low)
    detail = data(await api["client"].get(
        api["api"] + "/short-stories/story_failed_low"))
    assert detail["status"] == "failed"
    assert detail["elimination_diagnosis"][0].startswith("生成失败")
    assert "85.5" in detail["blocking_reason"]
    assert detail["can_rework"] is True


async def test_ready_elimination_residual_cleared_and_scan(api):
    db = api["db"]
    ready = _eliminated_doc("story_ready_residual", score=89.8,
                            review_total=89.8)
    ready["status"] = "ready"
    ready["stage"] = "submission_package"
    await db.col("short_stories").insert_one(ready)
    detail = data(await api["client"].get(
        api["api"] + "/short-stories/story_ready_residual"))
    assert detail["status"] == "ready"
    assert detail["elimination"] is None
    # 启动扫描覆盖三类：eliminated/failed 恢复 + ready 残留清除
    elim = _eliminated_doc("story_scan_elim", score=89.8, review_total=89.8)
    failed = _eliminated_doc("story_scan_failed", score=89.8,
                             review_total=89.8)
    failed["status"] = "failed"
    failed["stage"] = "failed"
    failed["error"] = "中断"
    ready2 = _eliminated_doc("story_scan_ready", score=89.8,
                             review_total=89.8)
    ready2["status"] = "ready"
    ready2["stage"] = "submission_package"
    await db.col("short_stories").insert_many([elim, failed, ready2])
    assert await ss.recover_eliminated_stories(db) == 3
    assert await ss.recover_eliminated_stories(db) == 0
    for sid in ("story_scan_elim", "story_scan_failed", "story_scan_ready"):
        stored = await db.col("short_stories").find_one({"_id": sid})
        assert stored["status"] == "ready", sid
        assert stored["elimination"] is None, sid


async def test_898_blocking_reason_specific_and_list(api):
    # 89.8 显示达标仍淘汰：严格审核总分<88 或关键维度<80 时不恢复，
    # blocking_reason 具体到项，列表同样非空且不带正文
    db = api["db"]
    await db.col("short_stories").insert_many([
        _eliminated_doc("story_898_review", score=89.8, review_total=87.5),
        _eliminated_doc("story_898_dim", score=89.8, review_total=89.8,
                        dims={"hook": 72.0}),
        _eliminated_doc("story_855", score=85.5, review_total=85.5),
    ])
    detail = data(await api["client"].get(
        api["api"] + "/short-stories/story_898_review"))
    assert detail["status"] == "eliminated"
    assert detail["gate_passed"] is False
    assert detail["review_total"] == 87.5
    assert "严格审核总分87.5" in detail["blocking_reason"]
    assert detail["can_rework"] is True
    detail = data(await api["client"].get(
        api["api"] + "/short-stories/story_898_dim"))
    assert detail["status"] == "eliminated"
    assert detail["gate_passed"] is False
    assert "开篇钩子" in detail["blocking_reason"]
    assert "72" in detail["blocking_reason"]
    listed = data(await api["client"].get(api["api"] + "/short-stories"))
    rows = {i["id"]: i for i in listed["items"]}
    for sid in ("story_898_review", "story_898_dim", "story_855"):
        assert rows[sid]["status"] == "eliminated", sid
        assert rows[sid]["blocking_reason"], sid
        assert rows[sid]["blocking_reasons"], sid
        assert rows[sid]["can_rework"] is True, sid
        assert "content" not in rows[sid], sid
    assert "85.5" in rows["story_855"]["blocking_reason"]


async def test_rework_preserves_outline_content_and_pending(api):
    db = api["db"]
    doc = _eliminated_doc("story_rework", score=85.5, review_total=85.5)
    doc["reviews"] = [{
        "round": 4, "version_number": 1, "passed": False,
        "metrics": doc["submission_quality"],
        "quality": {"scores": _scores(85), "total": 85.5,
                    "passed": False,
                    "issues": [{"type": "冲突", "severity": "major",
                                "evidence": "中段冲突停滞",
                                "suggestion": "提前摊牌"}],
                    "continuity_major_count": 0}}]
    await db.col("short_stories").insert_one(doc)
    out = data(await api["client"].post(
        api["api"] + "/short-stories/story_rework/rework"))
    assert out["created"] is True
    assert out["story"]["status"] == "queued"
    assert out["story"]["stage"] == "revising"
    task = await db.col("agent_tasks").find_one({"_id": out["task"]["id"]})
    checkpoint = task["checkpoint"]
    assert checkpoint["stage"] == "revising"
    assert checkpoint["current_content"] == doc["content"]
    assert checkpoint["outline"] == doc["outline"]
    assert checkpoint["rework_count"] == 0
    assert checkpoint["round"] == 4  # 历史最大轮次
    pending = checkpoint["pending_issues"]
    assert pending[0]["type"] == "投稿质量"
    assert "85.5" in pending[0]["evidence"]
    assert "低于投稿线" in pending[0]["evidence"]
    assert any(i["evidence"] == "中段冲突停滞" for i in pending)
    candidate = checkpoint["review_candidates"][0]
    assert candidate["version_number"] == 1
    assert candidate["metrics"]["score"] == 85.5
    assert candidate["continuity_major_count"] == 0
    assert candidate["critical_count"] == 0
    stored = await db.col("short_stories").find_one({"_id": "story_rework"})
    assert stored["outline"] == doc["outline"]  # 不清大纲
    assert stored["content"] == doc["content"]  # 保留正文
    assert stored["elimination"] is None
    assert stored["error"] is None
    # 活跃任务防重复：再次返工返回同一任务不新建
    again = data(await api["client"].post(
        api["api"] + "/short-stories/story_rework/rework"))
    assert again["created"] is False
    assert again["task"]["id"] == out["task"]["id"]


async def test_rework_failed_version_content_and_no_content_400(api):
    db = api["db"]
    # failed 且正文只在版本：返工取版本正文入队并回填
    text = _text()
    doc = _eliminated_doc("story_rework_ver", score=80.3, review_total=80.3,
                          content="")
    doc["status"] = "failed"
    doc["stage"] = "failed"
    doc["error"] = "生成中断"
    doc["current_version_id"] = "sver_rw"
    await db.col("short_stories").insert_one(doc)
    await db.col("short_story_versions").insert_one({
        "_id": "sver_rw", "story_id": "story_rework_ver",
        "version_number": 1, "title": doc["title"], "content": text,
        "source": "revision", "created_at": now()})
    out = data(await api["client"].post(
        api["api"] + "/short-stories/story_rework_ver/rework"))
    assert out["created"] is True
    task = await db.col("agent_tasks").find_one({"_id": out["task"]["id"]})
    assert task["checkpoint"]["current_content"] == text
    assert task["checkpoint"]["outline"] == doc["outline"]
    stored = await db.col("short_stories").find_one(
        {"_id": "story_rework_ver"})
    assert stored["content"] == text
    assert stored["error"] is None
    # 无正文返工 400 人话提示先生成
    empty = _eliminated_doc("story_rework_empty", score=73.4,
                            review_total=73.4, content="")
    empty["actual_words"] = 0
    await db.col("short_stories").insert_one(empty)
    bad = await api["client"].post(
        api["api"] + "/short-stories/story_rework_empty/rework")
    assert bad.status_code == 400
    assert "正文" in bad.json()["detail"]
    assert "生成" in bad.json()["detail"]
    # 非 eliminated/failed 不可返工
    ready = _eliminated_doc("story_rework_ready", score=92, review_total=92)
    ready["status"] = "ready"
    ready["elimination"] = None
    await db.col("short_stories").insert_one(ready)
    bad = await api["client"].post(
        api["api"] + "/short-stories/story_rework_ready/rework")
    assert bad.status_code == 400


async def test_rework_end_to_end_ready_preserves_outline(api):
    # 一键返工真跑：revising 保留大纲返工正文，复审达标 ready，
    # 不从头生成大纲、产生新版本、审查轮次续历史最大轮次
    db = api["db"]
    doc = _eliminated_doc("story_rework_e2e", score=85.5, review_total=85.5)
    await db.col("short_stories").insert_one(doc)
    out = data(await api["client"].post(
        api["api"] + "/short-stories/story_rework_e2e/rework"))
    assert out["created"] is True
    await run_worker(api)
    detail = data(await api["client"].get(
        api["api"] + "/short-stories/story_rework_e2e"))
    assert detail["status"] == "ready", detail["status"]
    assert detail["outline"] == doc["outline"]
    assert len(detail["versions"]) >= 2
    assert max(r["round"] for r in detail["reviews"]) > 4
    assert detail["gate_passed"] is True


async def test_create_short_story_blocks_hotspot_candidates(api):
    """热点候选硬拦 400 人话；小说市场候选与手动正常题材放行。"""
    db, client, base = api["db"], api["client"], api["api"]
    from app.utils import new_id
    hotspot_cands = [
        {"source": "头条热点", "toutiao_type": "micro_opinion",
         "title": "【微头条观点】小米SU7"},
        {"source": "头条热点", "toutiao_type": "short_story_material",
         "title": "【短故事素材】金正恩"},
        {"source": "热点资讯", "title": "某热点事件"},
        {"source": "市场研究", "title": "【资讯解读】某事件"},
        {"source": "市场研究", "title": "普通标题",
         "evidence": {"event_title": "某热点事件"}},
    ]
    for spec in hotspot_cands:
        cid = new_id("topic_")
        await db.col("topic_candidates").insert_one({
            "_id": cid, "genre": "科技", "premise": "热点梗概",
            "status": "candidate", "created_at": now(), "updated_at": now(),
            **spec})
        r = await client.post(base + "/short-stories",
                              json={"topic_candidate_id": cid})
        assert r.status_code == 400, (spec, r.text)
        assert "新闻热点请到头条模块写微头条/文章" in r.json()["detail"]
        assert "短故事只收小说题材选题" in r.json()["detail"]
    # 手动标题带热点前缀也拦
    r = await client.post(base + "/short-stories",
                          json={"title": "【短故事素材】小米SU7",
                                "premise": "手动误建"})
    assert r.status_code == 400
    assert "头条模块" in r.json()["detail"]
    assert await db.col("short_stories").count_documents({}) == 0
    # 小说市场候选放行
    cid = new_id("topic_")
    await db.col("topic_candidates").insert_one({
        "_id": cid, "title": "账房弟子翻盘记", "genre": "玄幻",
        "premise": "主角靠账本翻盘", "source": "市场研究",
        "scores": {"expandability": 40}, "status": "candidate",
        "created_at": now(), "updated_at": now()})
    r = await client.post(base + "/short-stories",
                          json={"topic_candidate_id": cid})
    assert r.status_code == 200, r.text
    assert data(r)["title"] == "账房弟子翻盘记"
    # 手动无候选正常小说题材放行
    r = await client.post(base + "/short-stories",
                          json={"title": "被逼离婚后反击", "genre": "女性成长",
                                "premise": "女主靠自己翻盘"})
    assert r.status_code == 200, r.text


# ---------- 复核残留缺陷回归：合规并集/回填门禁/热点续产/自愈 fail-closed ----------
def _ready_doc(sid, **kw):
    doc = _eliminated_doc(sid, **kw)
    doc["status"] = "ready"
    doc["stage"] = "submission_package"
    doc["elimination"] = None
    return doc


def test_compliance_union_sources_block_package():
    # 审查合规路未通过（其余来源干净）：投稿包阻断、清单认门禁
    doc = _ready_doc("comp_review", score=92, review_total=92, reasons=[])
    doc["submission_quality"]["passed"] = True
    doc["reviews"] = [{"round": 1, "version_number": 1, "passed": False,
                       "compliance": {"passed": False},
                       "metrics": doc["submission_quality"]}]
    pkg = ss.build_submission_package(doc)
    assert pkg["compliance_blocked"] is True
    assert pkg["copy_text"] == ""
    checks_map = {c["key"]: c["passed"] for c in pkg["checklist"]}
    assert checks_map["compliance"] is False
    assert checks_map["ready"] is False
    assert checks_map["quality_score"] is False
    detail = ss.serialize_story(doc, detail=True)
    assert detail["gate_passed"] is False
    assert detail["compliance_blocked"] is True
    assert detail["status_label"] != "可投稿"
    # 选优记录合规未通过
    doc2 = _ready_doc("comp_auto", score=92, review_total=92, reasons=[])
    doc2["submission_quality"]["passed"] = True
    doc2["auto_selected"]["compliance_passed"] = False
    assert ss.build_submission_package(doc2)["compliance_blocked"] is True
    assert ss.build_submission_package(doc2)["copy_text"] == ""
    # 指标记录合规结论未通过
    doc3 = _ready_doc("comp_metrics", score=92, review_total=92, reasons=[])
    doc3["submission_quality"]["passed"] = True
    doc3["submission_quality"]["compliance_passed"] = False
    assert ss.build_submission_package(doc3)["copy_text"] == ""


def test_elimination_string_list_and_merged_hard_priority():
    # elimination 为字符串含合规：解析并阻断恢复
    doc = _eliminated_doc("elim_str", score=92, review_total=92, reasons=[])
    doc["submission_quality"]["passed"] = True
    doc["elimination"] = "合规未通过，须改稿复审"
    assert ss.reevaluate_eliminated_story(doc) is None
    assert "合规" in ss.serialize_story(doc)["blocking_reason"]
    # elimination 为列表、合并字符串硬伤优先于分数类
    doc2 = _eliminated_doc("elim_list", score=92, review_total=92,
                           reasons=[])
    doc2["submission_quality"]["passed"] = True
    doc2["elimination"] = ["投稿质量分 92 低于投稿线 90；合规未通过"]
    assert ss.reevaluate_eliminated_story(doc2) is None
    # dict 原因 code 分数类但 label 写明合规：按硬伤保留
    doc3 = _eliminated_doc("elim_dict", score=92, review_total=92, reasons=[
        {"code": "score_below_line", "dimension": "score",
         "label": "投稿质量分 92 低于投稿线 90，合规未通过",
         "severity": "major", "evidence": ""}])
    assert ss.reevaluate_eliminated_story(doc3) is None
    # elimination 字符串只有分数类：按现行线重判可恢复
    doc4 = _eliminated_doc("elim_score", score=89.8, review_total=89.8)
    doc4["elimination"] = "投稿质量分 89.8 低于投稿线 90"
    assert ss.reevaluate_eliminated_story(doc4) is not None


def test_passed_false_no_reasons_fail_closed():
    # 审查结论未通过且无任何原因：无法确认无硬伤，不自动恢复
    doc = _eliminated_doc("passed_false", score=92, review_total=92,
                          reasons=[])
    assert doc["submission_quality"]["passed"] is False
    assert ss.reevaluate_eliminated_story(doc) is None
    assert "未保存具体原因" in ss.serialize_story(doc)["blocking_reason"]


def test_serialize_uses_config_pass_score():
    doc = _ready_doc("cfg_line", score=89.8, review_total=89.8)
    detail = ss.serialize_story(doc, pass_score=90)
    assert detail["pass_score"] == 90
    assert detail["gate_passed"] is False
    assert detail["status_label"] == "已生成待复核"
    assert "90" in detail["blocking_reason"]
    pkg = ss.build_submission_package(doc, pass_score=90)
    assert pkg["pass_score"] == 90
    assert pkg["gate_passed"] is False


async def test_submission_status_requires_gate(api):
    db, client, base = api["db"], api["client"], api["api"]
    ready_bad = _ready_doc("sub_ready_bad", score=92, review_total=92,
                           dims={"hook": 72.0})
    # 失败且门禁未过（关键维度硬伤，不会被自愈恢复）
    failed = _eliminated_doc("sub_failed", score=92, review_total=92,
                             dims={"hook": 72.0})
    failed["status"] = "failed"
    failed["stage"] = "failed"
    draft = _ready_doc("sub_draft", score=92, review_total=92, reasons=[])
    draft["status"] = "draft"
    draft["stage"] = "tier_decision"
    ready_ok = _ready_doc("sub_ready_ok", score=92, review_total=92)
    await db.col("short_stories").insert_many(
        [ready_bad, failed, draft, ready_ok])
    for sid in ("sub_ready_bad", "sub_failed", "sub_draft"):
        for target in ("submitted", "signed"):
            r = await client.post(
                base + f"/short-stories/{sid}/submission-status",
                json={"submission_status": target})
            assert r.status_code == 400, (sid, target, r.text)
            assert "不可标已投稿/已签约" in r.json()["detail"]
            assert "submission_status" not in r.json()["detail"]
    r = await client.post(
        base + "/short-stories/sub_ready_ok/submission-status",
        json={"submission_status": "submitted"})
    assert r.status_code == 200, r.text
    assert data(r)["submission_status"] == "submitted"


async def test_hotspot_miscreated_no_continue(api):
    db, client, base = api["db"], api["client"], api["api"]
    await db.col("topic_candidates").insert_one({
        "_id": "cand_hot", "title": "某热点事件", "genre": "科技",
        "premise": "热点梗概", "source": "头条热点",
        "toutiao_type": "micro_opinion", "status": "candidate",
        "short_story_id": "story_hot_cand",
        "created_at": now(), "updated_at": now()})
    story = _eliminated_doc("story_hot_cand", score=80, review_total=80)
    story["topic_candidate_id"] = "cand_hot"
    story["title"] = "看起来像小说的标题"
    prefix = _eliminated_doc("story_hot_prefix", score=80, review_total=80)
    prefix["title"] = "【微头条观点】某热点"
    await db.col("short_stories").insert_many([story, prefix])
    for sid in ("story_hot_cand", "story_hot_prefix"):
        for action in ("generate", "rework"):
            r = await client.post(base + f"/short-stories/{sid}/{action}")
            assert r.status_code == 400, (sid, action, r.text)
            assert "迁移到头条" in r.json()["detail"]
        r = await client.post(base + "/tasks", json={
            "project_id": sid, "task_type": "write_short_story",
            "payload": {"story_id": sid}})
        assert r.status_code == 400, (sid, r.text)
        assert "迁移到头条" in r.json()["detail"]
    # 改标题带热点前缀同样拦
    r = await client.put(base + "/short-stories/story_hot_cand",
                         json={"title": "【资讯解读】某热点"})
    assert r.status_code == 400
    assert "头条模块" in r.json()["detail"]
    # 列表/详情标记误建且不可返工
    listed = data(await client.get(base + "/short-stories"))
    rows = {i["id"]: i for i in listed["items"]}
    for sid in ("story_hot_cand", "story_hot_prefix"):
        assert rows[sid]["is_hotspot_miscreated"] is True
        assert rows[sid]["can_rework"] is False
    detail = data(await client.get(base + "/short-stories/story_hot_cand"))
    assert detail["is_hotspot_miscreated"] is True
    assert detail["can_rework"] is False


async def test_cleanup_archive_releases_and_migrate_version_body(api):
    db, client, base = api["db"], api["client"], api["api"]
    text = _text()
    for key in ("mig", "arc"):
        await db.col("topic_candidates").insert_one({
            "_id": f"cand_{key}", "title": f"热点{key}", "genre": "科技",
            "premise": "热点梗概", "source": "头条热点",
            "toutiao_type": "news_analysis", "status": "candidate",
            "short_story_id": f"story_{key}",
            "created_at": now(), "updated_at": now()})
        await db.col("short_stories").insert_one({
            "_id": f"story_{key}", "title": f"【资讯解读】热点{key}",
            "status": "eliminated", "submission_status": "not_submitted",
            "topic_candidate_id": f"cand_{key}", "content": "",
            "synopsis": "梗概不应冒充正文", "premise": "梗概不应冒充正文",
            "genre": "科技", "current_version_id": f"sver_{key}",
            "current_version_number": 1,
            "created_at": now(), "updated_at": now()})
    await db.col("short_story_versions").insert_one({
        "_id": "sver_mig", "story_id": "story_mig", "version_number": 1,
        "title": "热点mig", "content": text, "source": "revision",
        "created_at": now()})
    r = await client.post(base + "/short-stories/auto-created-toutiao/cleanup",
                          json={"story_ids": ["story_mig"],
                                "action": "migrate_toutiao",
                                "confirm": True})
    assert data(r)["done"] == ["story_mig"]
    work = await db.col("toutiao_works").find_one(
        {"migrated_from_story_id": "story_mig"})
    assert work["package"]["body"] == text[:6000]
    cand = await db.col("topic_candidates").find_one({"_id": "cand_mig"})
    assert "short_story_id" not in cand
    assert cand["routed_to"] == "toutiao"
    # 归档同样解候选关联
    r = await client.post(base + "/short-stories/auto-created-toutiao/cleanup",
                          json={"story_ids": ["story_arc"],
                                "action": "archive", "confirm": True})
    assert data(r)["done"] == ["story_arc"]
    cand = await db.col("topic_candidates").find_one({"_id": "cand_arc"})
    assert "short_story_id" not in cand
    assert cand["routed_to"] == "toutiao"
