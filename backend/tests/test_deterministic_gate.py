"""真实诊断 P0/P1 确定性门禁回归（第41章英文整句起因）。"""
from __future__ import annotations

import pytest

from app import checks, overseas, toutiao
from app.publishing import publish_precheck

pytestmark = pytest.mark.anyio

ENGLISH_OPENING = ("The auditor opened the old ledger and found the "
                   "missing invoice hidden on the first page.")


def _types(issues):
    return [(i["type"], i["severity"]) for i in issues]


def test_english_sentence_major_brand_terms_ok():
    assert ("英文混入", "major") in _types(
        checks.check_foreign_language(ENGLISH_OPENING + "他愣住了。"))
    assert checks.check_foreign_language(
        "他是CEO，盯着KPI报表和OKR目标，一句话没说。") == []
    para = " ".join(["word"] * 40) + "。"
    assert ("英文混入", "major") in _types(
        checks.check_foreign_language(para))


def test_title_repeated_and_finance_pileup():
    assert ("首行重复标题", "major") in _types(
        checks.check_title_repeated_in_body(
            "断剑维修局的杀猪盘\n\n正文开始，账本摊在桌上。",
            "断剑维修局的杀猪盘"))
    assert checks.check_title_repeated_in_body(
        "账本摊在桌上。", "断剑维修局的杀猪盘") == []
    assert ("标题金融词扎堆", "major") in _types(
        checks.check_title_finance_pileup("报销发票审计预算全乱了"))
    assert checks.check_title_finance_pileup("报销单里的杀猪盘") == []


def test_amount_scale():
    issues = checks.check_amount_scale("一碗面三万元，他付了钱。")
    assert ("金额尺度异常", "major") in _types(issues)
    issues = checks.check_amount_scale(
        "欠款三千元。后来他说欠款变成了三千万元。")
    hard = [i for i in issues if i["severity"] == "major"]
    assert hard and hard[0]["needs_semantic_review"] is True
    assert checks.check_amount_scale(
        "定金三千元，尾款三十万元，合同写得清清楚楚。") == []
    assert ("金额尺度异常", "major") in _types(
        checks.check_amount_scale("这笔报销三万万元，财务都看傻了。"))
    assert checks.check_amount_scale("他月薪三万元，房租五千元。") == []


def test_dialogue_overload():
    body = "\n\n".join(
        f"“这是第{i}句对白，我们继续聊下去不要停。”" for i in range(60))
    assert ("对白过载", "major") in _types(
        checks.check_dialogue_overload(body))
    normal = "\n\n".join(
        ["他推开仓库门，灰尘扑面而来，账本就压在木箱底下。"] * 40)
    assert checks.check_dialogue_overload(normal) == []


def test_arrested_resurrection():
    ctx = {"characters": [{"name": "赵强", "condition": "已被捕羁押"}],
           "facts": []}
    issues = checks.detect_contradictions(
        "赵强笑道：“这点小事难不倒我。”他大步走进办公室。", ctx)
    assert any(i["severity"] == "major" for i in issues)
    assert checks.detect_contradictions(
        "看守所审讯室里，赵强说道：“我什么都不知道。”", ctx) == []
    assert checks.detect_contradictions(
        "赵强获释后走出大门。赵强笑道：“我回来了。”", ctx) == []
    ctx2 = {"characters": [{"name": "赵强", "condition": "正常"}],
            "facts": []}
    assert checks.detect_contradictions(
        "警方当场逮捕赵强，押上警车。次日赵强笑道：“账本藏好了。”",
        ctx2)
    assert checks.detect_contradictions(
        "赵强笑道：“先吃饭。”后来警方逮捕赵强。", ctx2) == []
    ctx3 = {"characters": [{"name": "赵强", "condition": "正常"}],
            "facts": ["赵强已被警方逮捕羁押"]}
    assert checks.detect_contradictions(
        "赵强走进仓库，拿起账本。", ctx3)


def test_duplicate_event_groups():
    chs = [{"_id": str(i), "chapter_number": i, "title": f"标题{i}",
            "content": f"正文{i}" * 200,
            "key_events": ["赵强在仓库设局骗取报销款"]}
           for i in (14, 56, 57)]
    groups = checks.duplicate_event_groups(chs)
    assert groups and groups[0]["hard"] is True
    assert groups[0]["chapters"] == [14, 56, 57]
    adjacent = [dict(c) for c in chs[:2]]
    adjacent[0]["chapter_number"], adjacent[1]["chapter_number"] = 14, 15
    groups = checks.duplicate_event_groups(adjacent)
    assert groups and groups[0]["hard"] is False
    assert groups[0]["needs_semantic_review"] is True


def test_quality_heuristics_includes_gate_with_title():
    body = "标题甲\n\n" + ENGLISH_OPENING + "\n\n" + "他翻开账本。" * 300
    heur = checks.quality_heuristics(body, word_count_min=100,
                                     title="标题甲")
    types = _types(heur["issues"])
    assert ("英文混入", "major") in types
    assert ("首行重复标题", "major") in types


def test_toutiao_and_overseas_gates():
    pkg = toutiao.clean_package(
        {"titles": ["某地出台新政策"], "body": ENGLISH_OPENING})
    assert pkg["copy_body"] == "" and pkg["gate_blocked_reasons"]
    work = {"trope_key": "billionaire_contract_marriage", "platform": "kdp",
            "outline": {}, "chapters": [
                {"number": 1, "title": "Chapter One",
                 "text": "Chapter One\n\nShe walked in.",
                 "word_count": 5, "compliance": {"passed": True}},
                {"number": 2, "title": "Chapter Two",
                 "text": "他走进房间，看着她。",
                 "word_count": 5, "compliance": {"passed": True}}]}
    pkg = overseas.build_publish_package(work)
    assert pkg["blocked_chapters"] == [1, 2]
    assert pkg["manuscript"] == ""


async def test_publish_precheck_hard_blocks_english(api):
    db = api["db"]
    pid = "proj_gate"
    await db.col("projects").insert_one(
        {"_id": pid, "name": "门禁测试书", "genre": "都市",
         "description": "测试"})
    body = ENGLISH_OPENING + "\n\n" + "他翻开账本，逐页核对。" * 250
    await db.col("chapters").insert_one({
        "_id": "ch_gate_41", "project_id": pid, "chapter_number": 41,
        "title": "账本里的猫腻", "content": body, "status": "ARCHIVED",
        "version_count": 1})
    report = await publish_precheck(db, pid)
    assert report["hard_passed"] is False
    gate = next(i for i in report["items"]
                if i["key"] == "deterministic_gate")
    assert gate["ok"] is False and "英文混入" in gate["detail"]
    assert report["deterministic_gate_errors"]
