"""备份/隔离/前端轮询 P1 回归：集合白名单+完整性校验、恢复期写隔离
中间件 409、备份 block_writes、恢复保留 api_key_enc、索引预检前置、
长篇原创性补短故事候选、前端轮询守卫、文档数字口径。"""
from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path

import pytest
from bson import json_util

from app import config
from app import db as dbmod
from app.checks import short_story_originality
from app.db import (BACKUP_COLLECTIONS, COLLECTIONS, acquire_maintenance,
                    backup_database, release_maintenance, restore_database)
from app.utils import now, shingle_hashes

ROOT = Path(__file__).resolve().parents[2]


def _rewrite_manifest(payload: dict, path: Path) -> Path:
    """按篡改后的内容重算 manifest（模拟结构自洽但内容非法的备份）。"""
    total = 0
    for name, docs in payload["collections"].items():
        h = hashlib.sha256()
        for doc in docs:
            h.update(json_util.dumps(doc, ensure_ascii=False).encode("utf-8"))
            h.update(b"\n")
        payload["manifest"]["collections"][name] = {
            "count": len(docs), "sha256": h.hexdigest()}
        total += len(docs)
    payload["manifest"]["documents"] = total
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    return path


async def _backup_payload(api, tmp_path, monkeypatch):
    monkeypatch.setattr(config, "BACKUP_DIR", tmp_path)
    out = await backup_database(api["db"], keep=5)
    path = Path(out["file"])
    return out, path, json.loads(path.read_text(encoding="utf-8"))


@pytest.mark.anyio
async def test_backup_whitelist_block_writes_and_no_transient_docs(
        api, tmp_path, monkeypatch):
    db = api["db"]
    await db.db["unknown_collection_xyz"].insert_one({"_id": "u1", "v": 1})
    await db.db["__rollback_projects"].insert_one({"_id": "r1"})
    await db.col("system_settings").insert_one(
        {"_id": "__restore_journal__", "collections": [], "phase": "swapping"})
    captured = []
    orig = dbmod._Maintenance

    class Capturing(orig):
        def __init__(self, database, kind, block_writes=False):
            captured.append((kind, block_writes))
            super().__init__(database, kind, block_writes=block_writes)

    monkeypatch.setattr(dbmod, "_Maintenance", Capturing)
    out, path, payload = await _backup_payload(api, tmp_path, monkeypatch)
    assert captured == [("backup", True)]  # 备份期间写隔离
    assert set(payload["collections"]) == set(BACKUP_COLLECTIONS)
    assert set(payload["manifest"]["collections"]) == set(BACKUP_COLLECTIONS)
    assert "unknown_collection_xyz" in \
        payload["manifest"]["excluded_unknown_collections"]
    assert "__rollback_projects" in \
        payload["manifest"]["excluded_unknown_collections"]
    setting_ids = {d["_id"] for d in payload["collections"]["system_settings"]}
    assert "__maintenance_lock__" not in setting_ids
    assert "__restore_journal__" not in setting_ids
    assert all("api_key_enc" not in d
               for d in payload["collections"]["model_configs"])
    # 清理本测试造的未知/残留集合，避免污染后续测试的集合清单
    await db.db.drop_collection("unknown_collection_xyz")
    await db.db.drop_collection("__rollback_projects")
    await db.col("system_settings").delete_one(
        {"_id": "__restore_journal__"})
    assert payload["manifest"]["documents"] == sum(
        len(v) for v in payload["collections"].values())
    assert out["collections"] == len(COLLECTIONS) == 42


@pytest.mark.anyio
async def test_restore_integrity_rejections(api, tmp_path, monkeypatch):
    db = api["db"]
    await db.col("projects").insert_one(
        {"_id": "proj_keep", "name": "正式项目", "status": "writing"})
    _out, _path, payload = await _backup_payload(api, tmp_path, monkeypatch)

    def clone():
        return json.loads(json.dumps(payload, ensure_ascii=False))

    cases = []
    p = clone()  # 白名单外集合（manifest 自洽也拒绝）
    p["collections"]["system_evil"] = [{"_id": "x"}]
    cases.append(("extra", _rewrite_manifest(p, tmp_path / "extra.json"),
                  "白名单外"))
    p = clone()  # 缺业务集合
    del p["collections"]["chapters"]
    del p["manifest"]["collections"]["chapters"]
    p["manifest"]["documents"] = sum(
        len(v) for v in p["collections"].values())
    (tmp_path / "missing.json").write_text(
        json.dumps(p, ensure_ascii=False), encoding="utf-8")
    cases.append(("missing", tmp_path / "missing.json", "缺少业务集合"))
    p = clone()  # manifest 与 collections 不对齐
    p["manifest"]["collections"]["ghost"] = {"count": 0, "sha256": "0" * 64}
    (tmp_path / "ghost.json").write_text(
        json.dumps(p, ensure_ascii=False), encoding="utf-8")
    cases.append(("ghost", tmp_path / "ghost.json", "不一致"))
    p = clone()  # 总文档数不一致
    p["manifest"]["documents"] += 1
    (tmp_path / "total.json").write_text(
        json.dumps(p, ensure_ascii=False), encoding="utf-8")
    cases.append(("total", tmp_path / "total.json", "总文档数"))
    p = clone()  # 重复 _id（manifest 自洽）
    p["collections"]["projects"].append(
        {"_id": "proj_keep", "name": "另一项目"})
    cases.append(("dup", _rewrite_manifest(p, tmp_path / "dup.json"),
                  "重复 _id"))
    p = clone()  # 无 _id 文档
    p["collections"]["projects"].append({"name": "无主键"})
    cases.append(("noid", _rewrite_manifest(p, tmp_path / "noid.json"),
                  "无 _id"))
    for _name, path, match in cases:
        with pytest.raises(ValueError, match=match):
            await restore_database(db, path)
    doc = await db.col("projects").find_one({"_id": "proj_keep"})
    assert doc and doc["name"] == "正式项目"  # 校验失败不触碰现库


@pytest.mark.anyio
async def test_restore_preserves_api_key_enc(api, tmp_path, monkeypatch):
    db = api["db"]
    await db.col("model_configs").insert_one({
        "_id": "m_keep", "name": "保留密钥模型", "api_key_enc": "enc-current"})
    _out, path, payload = await _backup_payload(api, tmp_path, monkeypatch)
    # 备份文件混入伪造密钥也剔除，恢复保留现库密钥而非文件里的
    for doc in payload["collections"]["model_configs"]:
        if doc["_id"] == "m_keep":
            doc["api_key_enc"] = "enc-planted"
            doc["name"] = "备份里的名字"
    _rewrite_manifest(payload, path)
    await db.col("model_configs").update_one(
        {"_id": "m_keep"}, {"$set": {"name": "现库改名"}})
    res = await restore_database(db, path)
    doc = await db.col("model_configs").find_one({"_id": "m_keep"})
    assert doc["name"] == "备份里的名字"
    assert doc["api_key_enc"] == "enc-current"
    assert res["preserved_api_keys"] >= 1


@pytest.mark.anyio
async def test_restore_index_precheck_before_swap(api, tmp_path, monkeypatch):
    db = api["db"]
    await db.col("projects").insert_one(
        {"_id": "proj_keep", "name": "正式项目", "status": "writing"})
    _out, path, payload = await _backup_payload(api, tmp_path, monkeypatch)
    # 备份数据违反 projects.name 唯一索引：索引预检应在换名前中止
    payload["collections"]["projects"].append(
        {"_id": "proj_dup", "name": "正式项目", "status": "writing"})
    _rewrite_manifest(payload, path)
    with pytest.raises(ValueError, match="索引预检"):
        await restore_database(db, path)
    doc = await db.col("projects").find_one({"_id": "proj_keep"})
    assert doc and doc["name"] == "正式项目"
    assert await db.col("projects").count_documents(
        {"name": "正式项目"}) == 1
    names = await db.db.list_collection_names()
    assert not [n for n in names if n.startswith("__restore_")]
    assert not [n for n in names if n.startswith("__rollback_")]


@pytest.mark.anyio
async def test_maintenance_middleware_write_isolation_409(api):
    db, client, base = api["db"], api["client"], api["api"]
    owner = await acquire_maintenance(db, "restore", block_writes=True)
    try:
        r = await client.post(base + "/projects", json={"name": "维护期项目"})
        assert r.status_code == 409
        assert "维护" in r.json()["detail"]
        r = await client.get(base + "/projects")
        assert r.status_code == 200  # 读放行
        r = await client.get(base + "/projects/whatever/export")
        assert r.status_code == 409  # 副作用 GET 同样隔离
    finally:
        await release_maintenance(db, owner)
    r = await client.post(base + "/projects", json={"name": "维护期项目"})
    assert r.status_code < 400


_TEXT = ("林晚推开祠堂的木门，月光落在供桌的账本上，"
         "她数着去年冬天欠下的三笔人情债，决定天亮前把话说清。") * 6


@pytest.mark.anyio
async def test_long_form_originality_includes_short_stories(api):
    db = api["db"]
    await db.col("short_stories").insert_one({
        "_id": "story_copy", "title": "祠堂账本", "content": _TEXT,
        "shingle_hashes": shingle_hashes(_TEXT), "created_at": now()})
    await db.col("short_stories").insert_one({
        "_id": "story_nohash", "title": "无哈希存量", "content": _TEXT,
        "created_at": now()})
    res = await short_story_originality(db, _TEXT, threshold=0.55)
    assert res["max_score"] >= 0.55
    types = {i["type"] for i in res["issues"]}
    assert "短故事相似" in types
    assert all(i["severity"] == "major" for i in res["issues"])
    assert {d["source_type"] for d in res["compare_docs"]} == {"short_story"}
    # 排除自身时不自比（无哈希存量仍会被检出，证明回退现算生效）
    res2 = await short_story_originality(
        db, _TEXT, threshold=0.55, exclude_story_id="story_copy")
    assert any(d["story_id"] == "story_nohash" for d in res2["compare_docs"])


@pytest.mark.anyio
async def test_originality_agent_returns_short_story_issue(api):
    from app.agents import originality_review_agent
    db = api["db"]
    await db.col("short_stories").insert_one({
        "_id": "story_agent", "title": "祠堂账本", "content": _TEXT,
        "shingle_hashes": shingle_hashes(_TEXT), "created_at": now()})
    ctx = {"project_id": "proj_long", "project_name": "长篇",
           "chapter_number": 1, "characters": [], "bible": {},
           "chapter_plan": {}}
    res = await originality_review_agent(
        db, ctx, _TEXT, task_id=None, round_no=1, version_number=1,
        compare_docs=[])
    assert any(i["type"] in ("短故事相似", "短故事局部相似")
               and i["severity"] == "major" for i in res["issues"])
    assert res["short_story_similarity"]["max_score"] >= 0.55


def test_frontend_polling_guards():
    pub = (ROOT / "frontend/src/views/Publishing.vue").read_text(
        encoding="utf-8")
    assert "loadDetemplateLatest({ silent: true })" in pub
    assert "DETEMPLATE_POLL_MAX_FAILURES" in pub
    assert "detemplateInFlight" in pub and "detemplateSeq" in pub
    assert "clearDetemplateState" in pub
    assert "onPrecheckProjectChange" in pub
    # 切项目清状态：watch 内调用 clearDetemplateState
    watch = pub[pub.index("watch(\n  () => store.currentProjectId"):]
    assert "clearDetemplateState()" in watch[:800]
    tasks = (ROOT / "frontend/src/views/Tasks.vue").read_text(encoding="utf-8")
    assert "if (silent && loadInFlight) return" in tasks
    assert "seq !== loadSeq" in tasks
    detail = (ROOT / "frontend/src/views/ProjectDetail.vue").read_text(
        encoding="utf-8")
    assert "pollInFlight" in detail
    assert "pid !== projectId.value" in detail
    assert "{ silent: true }" in detail


def test_docs_numbers_aligned():
    from app.main import app
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    doc02 = (ROOT / "docs/02-架构与数据库设计.md").read_text(encoding="utf-8")
    doc03 = (ROOT / "docs/03-API接口清单.md").read_text(encoding="utf-8")
    doc05 = (ROOT / "docs/05-部署运维手册.md").read_text(encoding="utf-8")
    n_col = len(COLLECTIONS)
    n_pages = len(list((ROOT / "frontend/src/views").glob("*.vue")))
    ops = sum(len(v) for v in app.openapi()["paths"].values())
    assert f"{n_col} 个集合" in readme and f"{n_col} 个集合" in doc02
    assert f"{n_pages} 个中文前端页面" in readme
    assert f"{n_pages} 个页面" in doc05
    assert f"共 {ops} 个接口" in doc03
    listed = set(re.findall(
        r"\| (GET|POST|PUT|DELETE|PATCH) \| `([^`]+)`", doc03))
    actual = {(m.upper(), p) for p, o in app.openapi()["paths"].items()
              for m in o}
    assert listed == actual
    assert "/api/system/backups/restore" in doc05
    for stale in ("20 个中文前端页面", "34 个集合", "113 个接口",
                  "126 个接口", "31 个集合"):
        assert stale not in readme + doc02 + doc03 + doc05
