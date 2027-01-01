"""润色改动章清单/导出/复制/已替换标记回归（Qin 问哪些改过怎么重传）。"""
import io
import json
import zipfile
from pathlib import Path

import pytest

from app import detemplate
from helpers import data

pytestmark = pytest.mark.anyio
ROOT = Path(__file__).resolve().parents[2]


async def _seed(api):
    db = api["db"]
    pid = "proj_changed"
    await db.col("projects").insert_one(
        {"_id": pid, "name": "报销宗门", "genre": "玄幻",
         "description": "x" * 30, "status": "active"})
    for i in (1, 2, 3):
        cid = f"ch{i}"
        polished = i in (1, 2)
        await db.col("chapters").insert_one({
            "_id": cid, "project_id": pid, "chapter_number": i,
            "title": f"账房第{i}事", "status": "PUBLISHED" if i == 1 else "ARCHIVED",
            "content": f"润色后正文{i}。\n\n第二段{i}。" if polished else "原稿。",
            "version_count": 3 if polished else 1,
            "platform_replace_pending": i == 1})
        await db.col("chapter_versions").insert_one({
            "_id": f"ver_{cid}_1", "chapter_id": cid, "project_id": pid,
            "chapter_number": i, "version_number": 1,
            "title": f"账房第{i}事", "content": "原稿。", "source": "draft"})
        if polished:
            # _add_version 把 extra 合并到顶层，effect/ai_risk 在顶层
            await db.col("chapter_versions").insert_one({
                "_id": f"ver_{cid}_3", "chapter_id": cid, "project_id": pid,
                "chapter_number": i, "version_number": 3,
                "title": f"账房第{i}事",
                "content": f"润色后正文{i}。\n\n第二段{i}。",
                "source": "detemplate_polish",
                "ai_risk_before": 45.0, "ai_risk_after": 20.0,
                "effect": {"before_composite": 60.0,
                           "after_composite": 72.0,
                           # 第四轮：正式采用须 major 语义解决，
                           # 仅 signal_removed 不标明显改善/不导出
                           "decision": "accepted",
                           "problem_states": [{
                               "category": "套话堆叠",
                               "severity": "major",
                               "status": "semantically_resolved"}]}})
    return pid


async def test_changed_list_export_copy_and_mark(api):
    db = api["db"]
    pid = await _seed(api)
    report = await detemplate.changed_chapters(db, pid)
    assert report["total_changed"] == 2
    assert [r["chapter_number"] for r in report["chapters"]] == [1, 2]
    r1 = report["chapters"][0]
    assert r1["version_number"] == 3 and r1["is_current"]
    assert r1["needs_platform_replace"] and not r1["replaced"]
    assert r1["effect"]["after_composite"] == 72.0
    assert report["needs_replace_count"] == 1
    assert report["replaced_count"] == 0

    # 单章复制正文：标题行+段间空行，无模型名
    text = await detemplate.chapter_polish_publish_text(db, "ch1")
    assert "润色后正文1" in text["publish_text"]
    assert "\n\n" in text["publish_text"]
    assert "Flash" not in text["publish_text"]

    # 导出仅改动章包：按章号 txt + 清单 + manifest
    blob, fname = await detemplate.export_changed_package(db, pid)
    assert fname.endswith(".zip")
    zf = zipfile.ZipFile(io.BytesIO(blob))
    names = zf.namelist()
    assert any(n.startswith("chapters/chapter_0001") for n in names)
    assert any(n.startswith("chapters/chapter_0002") for n in names)
    assert not any("0003" in n for n in names)
    assert "改动清单.md" in names and "manifest.json" in names
    manifest = json.loads(zf.read("manifest.json"))
    assert manifest["total_changed"] == 2
    assert "第1章" in zf.read("改动清单.md").decode()

    # 勾选已替换 → 进度更新，只导出未替换剩 1 章
    marked = await detemplate.mark_chapter_replaced(db, "ch1", True)
    assert marked["replaced_count"] == 1
    assert marked["chapter"]["replaced"] is True
    assert marked["needs_replace_count"] == 0
    blob2, _ = await detemplate.export_changed_package(
        db, pid, only_unreplaced=True)
    names2 = zipfile.ZipFile(io.BytesIO(blob2)).namelist()
    assert any("chapter_0002" in n for n in names2)
    assert not any("chapter_0001" in n for n in names2)
    # 取消勾选恢复待替换
    unmarked = await detemplate.mark_chapter_replaced(db, "ch1", False)
    assert unmarked["replaced_count"] == 0
    assert unmarked["chapter"]["needs_platform_replace"] is True

    # 接口层
    client, base = api["client"], api["api"]
    got = data(await client.get(
        base + f"/publishing/projects/{pid}/detemplate/changed"))
    assert got["total_changed"] == 2
    resp = await client.get(
        base + f"/publishing/projects/{pid}/detemplate/changed/download")
    assert resp.status_code == 200
    assert resp.headers["content-type"].startswith("application/zip")
    copied = data(await client.get(
        base + "/publishing/chapters/ch2/detemplate/publish-text"))
    assert "润色后正文2" in copied["publish_text"]
    marked2 = data(await client.post(
        base + "/publishing/chapters/ch2/detemplate/mark-replaced",
        json={"replaced": True}))
    assert marked2["replaced_count"] == 1


def test_grade_polish_effect_thresholds():
    g = detemplate.grade_polish_effect
    # 实证样本：AI味几乎没变=无变化，22.6→27.6=变差
    assert g(26.9, 26.6, None)["effect_grade"] == "unchanged"
    assert g(25.0, 25.0, None)["effect_grade"] == "unchanged"
    assert g(22.6, 27.6, None)["effect_grade"] == "worse"
    assert g(30.0, 25.0, None)["effect_grade"] == "improved"
    assert g(None, None, None)["effect_grade"] == "unknown"
    # 有复审综合分时以综合分为准
    eff = {"before_composite": 60.0, "after_composite": 61.0}
    assert g(45.0, 20.0, eff)["effect_grade"] == "unchanged"
    eff2 = {"before_composite": 60.0, "after_composite": 57.0}
    assert g(20.0, 21.0, eff2)["effect_grade"] == "worse"


async def _seed_grades(api):
    db = api["db"]
    pid = "proj_grades"
    await db.col("projects").insert_one(
        {"_id": pid, "name": "分级书", "genre": "玄幻",
         "description": "x" * 30, "status": "active"})
    # (章号, AI味前, AI味后) None=无效果数据
    cases = [(60, 30.0, 25.0), (61, 27.9, 27.9), (62, 22.6, 27.6),
             (63, None, None)]
    for num, before, after in cases:
        cid = f"g{num}"
        await db.col("chapters").insert_one({
            "_id": cid, "project_id": pid, "chapter_number": num,
            "title": f"第{num}事", "status": "PUBLISHED",
            "content": f"润色正文{num}。", "version_count": 5,
            "platform_replace_pending": True})
        await db.col("chapter_versions").insert_one({
            "_id": f"ver_{cid}_4", "chapter_id": cid, "project_id": pid,
            "chapter_number": num, "version_number": 4,
            "title": f"第{num}事", "content": f"原版正文{num}。",
            "source": "draft"})
        await db.col("chapter_versions").insert_one({
            "_id": f"ver_{cid}_5", "chapter_id": cid, "project_id": pid,
            "chapter_number": num, "version_number": 5,
            "title": f"第{num}事", "content": f"润色正文{num}。",
            "source": "detemplate_polish", "source_version": 4,
            "ai_risk_before": before, "ai_risk_after": after})
    return pid


async def test_changed_grade_filter_and_rollback(api):
    db = api["db"]
    pid = await _seed_grades(api)
    report = await detemplate.changed_chapters(db, pid)
    grades = {r["chapter_number"]: r["effect_grade"]
              for r in report["chapters"]}
    assert grades == {60: "improved", 61: "unchanged",
                      62: "worse", 63: "unknown"}
    assert report["grade_counts"] == {"improved": 1, "unchanged": 1,
                                      "worse": 1, "unknown": 1}
    assert report["exportable_count"] == 1
    worse = next(r for r in report["chapters"]
                 if r["chapter_number"] == 62)
    assert worse["effect_grade_label"] == "变差"
    assert worse["original_version"] == 4
    assert worse["can_rollback_original"] is True
    assert worse["export_recommended"] is False

    # 默认只导出明显改善章
    blob, _ = await detemplate.export_changed_package(db, pid)
    names = zipfile.ZipFile(io.BytesIO(blob)).namelist()
    assert any("chapter_0060" in n for n in names)
    assert not any("chapter_0061" in n for n in names)
    assert not any("chapter_0062" in n for n in names)
    # 勾选包含无变化：无变化+未知进包，变差仍不进
    blob2, _ = await detemplate.export_changed_package(
        db, pid, include_unchanged=True)
    zf2 = zipfile.ZipFile(io.BytesIO(blob2))
    names2 = zf2.namelist()
    assert any("chapter_0061" in n for n in names2)
    assert any("chapter_0063" in n for n in names2)
    assert not any("chapter_0062" in n for n in names2)
    manifest = json.loads(zf2.read("manifest.json"))
    assert manifest["include_unchanged"] is True
    assert manifest["grade_counts"]["worse"] == 1
    assert "变差 1 章" in zf2.read("改动清单.md").decode()

    # 接口：include_unchanged 参数 + 变差章一键回滚原版
    client, base = api["client"], api["api"]
    resp = await client.get(
        base + f"/publishing/projects/{pid}/detemplate/changed/download"
               "?include_unchanged=true")
    assert resp.status_code == 200
    rolled = data(await client.post(
        base + "/publishing/chapters/g62/detemplate/rollback-original",
        json={}))
    assert rolled["original_version"] == 4
    chapter = await db.col("chapters").find_one({"_id": "g62"})
    assert chapter["content"] == "原版正文62。"
    assert chapter["version_count"] == 4
    report2 = await detemplate.changed_chapters(db, pid)
    row62 = next(r for r in report2["chapters"]
                 if r["chapter_number"] == 62)
    assert row62["rolled_back"] is True
    assert row62["can_rollback_original"] is False
    assert row62["needs_platform_replace"] is False
    # 重复回滚明确报错，不静默
    again = await client.post(
        base + "/publishing/chapters/g62/detemplate/rollback-original",
        json={})
    assert again.status_code == 400


def test_changed_ui_entry_prominent():
    vue = (ROOT / "frontend/src/views/Publishing.vue").read_text(
        encoding="utf-8")
    for needle in ("润色改动章清单", "导出明显改善章发布包",
                   "只导出未替换的明显改善章", "导出时包含无变化章",
                   "明显改善", "无变化", "变差", "建议不替换",
                   "一键回滚原版", "rollback-original",
                   "include_unchanged", "复制润色正文", "已替换",
                   "detemplate/changed", "mark-replaced"):
        assert needle in vue, needle
