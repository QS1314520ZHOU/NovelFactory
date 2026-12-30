"""错别字漏检修复回归测试。

背景：第1章质量审查 88-90 分放行，番茄后台智能纠错抓到
「折成方胜」（应为方形）等 2 处；正文还用直引号。
全部在 novel_factory_test + mock 上。
"""
from __future__ import annotations

import pytest

from app.checks import apply_typo_fixes, check_typos, parse_typo_fix, quality_heuristics
from app.production import apply_typo_correction
from app.utils import format_publish_text, normalize_quotes, new_id, now

SETTINGS = {"word_count_min": 10, "word_count_max": 6000,
            "word_count_tolerance_ratio": 1.15}


def test_fangsheng_caught_by_deterministic_check():
    text = "他把涂改单据重新压回账册底层，又将燕小满抄来的纸条折成方胜，塞进贴身的内袋。"
    issues = check_typos(text)
    assert len(issues) == 1
    it = issues[0]
    assert it["type"] == "错别字" and it["category"] == "typo"
    assert it["severity"] == "minor"
    assert it["original"] == "折成方胜" and it["replacement"] == "折成方形"
    assert it["suggestion"] == "「折成方胜」→「折成方形」"
    # 也进质量确定性检查（喂校对修正/返工）
    h = quality_heuristics(text, word_count_min=10, word_count_max=6000)
    assert any(i.get("category") == "typo" for i in h["issues"])


def test_common_typos_and_de_patterns():
    text = "他迫不急待地跑的快，慢慢的走进账房，心里莫明其妙地发慌，的的了半天。"
    originals = {i["original"]: i["replacement"] for i in check_typos(text)}
    assert originals["迫不急待"] == "迫不及待"
    assert originals["跑的快"] == "跑得快"
    assert originals["慢慢的走"] == "慢慢地走"
    assert originals["莫明其妙"] == "莫名其妙"
    assert originals["的的"] == "的"


def test_normal_text_no_false_positive():
    text = ("“下班了。”林知遥站起身，拍了拍屁股上的灰。"
            "他慢慢地走出账房，跑得快也追不上谷满仓的脚步。"
            "方胜是外门弟子，折成方形的纸条塞进口袋，原形毕露的谎言被拆穿。")
    assert check_typos(text) == []


def test_apply_typo_fixes_unique_only():
    text = "纸条折成方胜，他再接再励地算账。"
    issues = check_typos(text)
    new, applied, skipped = apply_typo_fixes(text, issues)
    assert new == "纸条折成方形，他再接再厉地算账。"
    assert len(applied) == 2 and skipped == []

    # 不唯一：同一错处出现两次不自动改
    dup = "他迫不急待，又迫不急待。"
    new2, applied2, skipped2 = apply_typo_fixes(dup, check_typos(dup)[:1])
    assert new2 == dup and applied2 == []
    assert skipped2 and "不唯一" in skipped2[0]["reason"]

    # 解析失败不自动改
    bad = [{"type": "错别字", "category": "typo", "severity": "minor",
            "evidence": "某处有错别字", "suggestion": "请检查错别字"}]
    assert parse_typo_fix(bad[0]) is None
    new3, applied3, skipped3 = apply_typo_fixes(text, bad)
    assert new3 == text and applied3 == [] and skipped3


def test_llm_typo_issue_suggestion_format_parsed():
    issue = {"type": "错别字", "category": "typo", "severity": "minor",
             "evidence": "折成方胜，塞进内袋",
             "suggestion": "「折成方胜」→「折成方形」"}
    assert parse_typo_fix(issue) == ("折成方胜", "折成方形")
    # 整句改写式替换（长度差过大）拒绝自动改
    rewrite = {"type": "错别字", "category": "typo",
               "original": "他走了", "replacement": "他迈着沉重的步伐缓缓离开了这间阴暗潮湿的账房"}
    assert parse_typo_fix(rewrite) is None


@pytest.mark.anyio
async def test_passed_chapter_typo_correction_new_version(api):
    db = api["db"]
    pid, chapter_id = new_id("proj_"), new_id("chap_")
    text = "他将纸条折成方胜，塞进贴身的内袋，做完这些才发觉后背湿透。"
    await db.col("chapters").insert_one({
        "_id": chapter_id, "project_id": pid, "chapter_number": 1, "title": "账房夜话",
        "content": text, "word_count": len(text), "status": "REVIEWING",
        "current_version_number": 3, "created_at": now(), "updated_at": now()})
    issues = check_typos(text)
    res = await apply_typo_correction(
        db, chapter_id=chapter_id, project_id=pid, chapter_number=1,
        version_number=3, title="账房夜话", text=text, issues=issues,
        task_id="task_typo_test", settings=SETTINGS, det_issues=issues)
    assert res["version_number"] == 4 and len(res["applied"]) == 1
    assert "折成方形" in res["content"] and "方胜" not in res["content"]
    # 只改该处，其余不变
    assert res["content"].replace("折成方形", "折成方胜") == text
    ver = await db.col("chapter_versions").find_one(
        {"chapter_id": chapter_id, "version_number": 4})
    assert ver and ver["source"] == "typo_correction"
    assert ver["typo_corrections"][0]["original"] == "折成方胜"
    ch = await db.col("chapters").find_one({"_id": chapter_id})
    assert ch["content"] == res["content"] and ch["version_count"] == 4
    # 幂等重入：同输入再跑不产生 v5
    res2 = await apply_typo_correction(
        db, chapter_id=chapter_id, project_id=pid, chapter_number=1,
        version_number=3, title="账房夜话", text=text, issues=issues,
        task_id="task_typo_test", settings=SETTINGS, det_issues=issues)
    assert res2["version_number"] == 4
    assert await db.col("chapter_versions").count_documents(
        {"chapter_id": chapter_id}) == 1


@pytest.mark.anyio
async def test_non_unique_typo_not_auto_corrected(api):
    db = api["db"]
    pid, chapter_id = new_id("proj_"), new_id("chap_")
    text = "他迫不急待地起身，又迫不急待地坐下。"
    await db.col("chapters").insert_one({
        "_id": chapter_id, "project_id": pid, "chapter_number": 1, "title": "账房夜话",
        "content": text, "status": "REVIEWING", "created_at": now(), "updated_at": now()})
    res = await apply_typo_correction(
        db, chapter_id=chapter_id, project_id=pid, chapter_number=1,
        version_number=1, title="账房夜话", text=text,
        issues=check_typos(text)[:1], task_id="task_typo_test",
        settings=SETTINGS, det_issues=[])
    assert res["applied"] == [] and res["version_number"] == 1
    assert res["unresolved"] and "不唯一" in res["unresolved"][0]["reason"]
    assert await db.col("chapter_versions").count_documents(
        {"chapter_id": chapter_id}) == 0


def test_straight_quotes_to_chinese():
    assert normalize_quotes('"下班了。"林知遥站起身。') == "“下班了。”林知遥站起身。"
    # 嵌套对白单引号
    assert normalize_quotes('"他说\'翻不得\'，那就是有得翻。"') == \
        "“他说‘翻不得’，那就是有得翻。”"
    # 不成对不乱转
    assert normalize_quotes('"只有半句') == '"只有半句'
    # 英文撇号不动
    assert normalize_quotes("他说 don't 这样。") == "他说 don't 这样。"
    # 已是中文引号不变
    assert normalize_quotes("“下班了。”") == "“下班了。”"
    # 发布文本走规范化（存量已归档正文复制时自动转）
    out = format_publish_text("外门账房的第一笔账", '"下班了。"他站起身。\n他走到门口。', 1)
    assert "“下班了。”他站起身。\n\n他走到门口。" in out
