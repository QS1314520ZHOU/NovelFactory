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
                           "decision": "accept"}})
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


def test_changed_ui_entry_prominent():
    vue = (ROOT / "frontend/src/views/Publishing.vue").read_text(
        encoding="utf-8")
    for needle in ("润色改动章清单", "导出改动章发布包", "只导出未替换章",
                   "复制润色正文", "已替换", "detemplate/changed",
                   "mark-replaced"):
        assert needle in vue, needle
