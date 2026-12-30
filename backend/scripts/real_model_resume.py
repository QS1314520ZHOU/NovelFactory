"""真实模型端到端验证 · 断点恢复脚本。

针对 real_model_e2e.py 中因审查模型输出被 3000 Token 上限截断而 FAILED 的第 1 章任务：
  1. 通过 API 人工重试（保留 checkpoint，从 review 阶段断点继续，不重复场景计划/草稿调用）；
  2. 等待任务完成并收集章节、审查、原创性、合规、发布包、导出与成本证据；
  3. 将结果合并写入 docs/evidence/real_model_e2e.json（不包含任何密钥）。

用法：python scripts/real_model_resume.py [--project-id proj_xxx] [--task-id task_xxx] [--timeout 2400]
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parent))
from real_model_e2e import EVIDENCE_PATH, TERMINAL, _brief_task, _data, _wait_task  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--api", default="http://127.0.0.1:8010/api")
    parser.add_argument("--project-id", default="proj_28377dcbe72e41ddb021350c89a24e20")
    parser.add_argument("--task-id", default="task_81411ebc46644f128acc0f001612954c")
    parser.add_argument("--timeout", type=int, default=2400)
    args = parser.parse_args()
    api = args.api.rstrip("/")
    evidence = json.loads(EVIDENCE_PATH.read_text(encoding="utf-8"))
    prev_task = evidence.pop("chapter_task", None)
    if prev_task:
        evidence.setdefault("previous_chapter_tasks", []).append(prev_task)

    headers = {"X-NovelFactory-Client": "real-model-script"}
    if os.environ.get("NF_API_TOKEN"):
        headers["X-API-Token"] = os.environ["NF_API_TOKEN"]
    with httpx.Client(timeout=60, headers=headers) as client:
        health = _data(client.get(f"{api}/health"))
        evidence["health_resume"] = health
        print("health:", health["status"], health["worker"])
        models = _data(client.get(f"{api}/models"))
        evidence["model_timeouts"] = [{"id": m["id"], "name": m["name"], "model_name": m["model_name"],
                                       "timeout_seconds": m.get("timeout_seconds"),
                                       "max_output_tokens": m.get("max_output_tokens")} for m in models["items"]]

        task_before = _data(client.get(f"{api}/tasks/{args.task_id}"))
        print("before retry:", task_before["status"], "checkpoint:", (task_before.get("checkpoint") or {}).get("stage"))
        if task_before["status"] == "FAILED":
            _data(client.post(f"{api}/tasks/{args.task_id}/retry"))
            print("retry requested (checkpoint preserved)")
        task = _wait_task(client, api, args.task_id, args.timeout, "chapter-1-resume")
        evidence["chapter_task"] = _brief_task(task)
        evidence["chapter_task"]["resume_count"] = task.get("resume_count")
        print("resume task:", task["status"], "error:", task.get("error"))

        pid = args.project_id
        chapters = _data(client.get(f"{api}/chapters", params={"project_id": pid, "page_size": 50}))
        evidence["chapters"] = [{"id": c["id"], "chapter_number": c["chapter_number"], "title": c.get("title"),
                                 "status": c.get("status"), "word_count": c.get("word_count"),
                                 "version_count": c.get("version_count")} for c in chapters["items"]]
        if chapters["items"]:
            ch = _data(client.get(f"{api}/chapters/{chapters['items'][0]['id']}"))
            evidence["chapter_1"] = {
                "id": ch["id"], "title": ch.get("title"), "status": ch.get("status"),
                "publish_status": ch.get("publish_status"), "word_count": ch.get("word_count"),
                "version_count": ch.get("version_count"), "summary": ch.get("summary"),
                "content_head": (ch.get("content") or "")[:280],
                "archive_path": ch.get("archive_path"),
                "reviews": [{"score": r.get("total"), "passed": r.get("passed"), "round": r.get("round"),
                             "scores": r.get("scores"), "issue_counts": r.get("issue_counts"),
                             "summary": r.get("summary")}
                            for r in ch.get("reviews", [])],
                "originality": [{"passed": o.get("passed"), "risk_level": o.get("risk_level"),
                                 "internal_max": (o.get("internal_similarity") or {}).get("max_score"),
                                 "cross_max": (o.get("cross_similarity") or {}).get("max_score"),
                                 "issues": len(o.get("issues") or [])}
                                for o in ch.get("originality_checks", [])],
                "compliance": [{"passed": c_.get("passed"), "risk_level": c_.get("risk_level"),
                                "violations": len(c_.get("violations") or [])}
                               for c_ in ch.get("compliance_checks", [])],
            }
            print("chapter 1:", ch.get("status"), "words:", ch.get("word_count"),
                  "versions:", ch.get("version_count"), "reviews:", evidence["chapter_1"]["reviews"])

        # 发布包（仅生成，不自动发布）
        try:
            job = _data(client.post(f"{api}/publishing/prepare", json={"project_id": pid}))
            pkg = _data(client.get(f"{api}/publishing/jobs/{job['id']}/package"))
            evidence["publish_job"] = {"id": job["id"], "status": job.get("status"), "job_type": job.get("job_type"),
                                       "package_path": job.get("package_path")}
            evidence["publish_package"] = {"files": pkg.get("files"), "checks": pkg.get("checks"),
                                           "manifest": pkg.get("manifest"), "note": pkg.get("note")}
            records = _data(client.get(f"{api}/publishing/records", params={"project_id": pid}))
            evidence["publish_records"] = [{"id": r["id"], "status": r.get("status"),
                                            "chapter_title": r.get("chapter_title")} for r in records["items"]]
            # 自动发布保护：尝试自动发布应被拒绝（409）
            if evidence["publish_records"]:
                rec_id = evidence["publish_records"][0]["id"]
                r = client.post(f"{api}/publishing/records/{rec_id}/attempt-auto")
                evidence["auto_publish_attempt"] = {"http_status": r.status_code,
                                                    "body": r.json() if r.headers.get("content-type", "").startswith("application/json") else r.text[:300]}
                print("auto publish attempt:", r.status_code)
            print("publish job:", job["id"], job.get("status"), "records:",
                  [r["status"] for r in evidence["publish_records"]])
        except Exception as e:  # noqa: BLE001
            evidence["publish_error"] = str(e)[:400]
            print("publish prepare skipped/error:", str(e)[:300])

        export = _data(client.get(f"{api}/projects/{pid}/export"))
        evidence["export"] = {k: export.get(k) for k in ("dir", "zip_path", "manifest", "files")}
        print("export zip:", export.get("zip_path"))

        overview = _data(client.get(f"{api}/projects/{pid}/overview"))
        evidence["overview"] = {k: overview.get(k) for k in ("status", "chapter_count", "total_words", "counts",
                                                              "cost", "quality") if k in overview}
        costs = _data(client.get(f"{api}/costs/summary", params={"project_id": pid, "days": 30}))
        evidence["costs"] = {"totals": costs.get("totals"), "by_model": costs.get("by_model"),
                             "behaviour": "真实模型配置单价为 0（未填写官方计费单价），Token 已真实统计，金额按配置单价计算"}
        print("overview cost:", evidence["overview"].get("cost"))

        ch_status = (evidence.get("chapter_1") or {}).get("status")
        evidence["finished_at"] = datetime.now(timezone.utc).isoformat()
        evidence["result"] = "ok" if ch_status in ("ARCHIVED", "PUBLISH_PENDING", "PUBLISHED") else (ch_status or task["status"])
        evidence["recovery_note"] = (
            "真实模型执行中暴露并修复的问题：① 质量审查 max_tokens=3000 不足 → 审查类 max_tokens 上调、空内容即切换备用模型、"
            "解析失败自适应提升上限；② 第 1 轮质量审查 78.7 分未通过后，返工（chapter_revise）在 max_tokens=6000 下两个模型均返回空内容"
            "（finish_reason=length）→ 返工/草稿 max_tokens 提升至 8192，并通过任务模型分配把 chapter_draft/chapter_revise 指定给更快的 Pro 模型；"
            "③ 两份真实模型 timeout_seconds 调整为 240。每次均通过 POST /tasks/{id}/retry 保留检查点从失败阶段继续，"
            "未重复已完成的 scene_plan/draft/审查阶段。")
        EVIDENCE_PATH.write_text(json.dumps(evidence, ensure_ascii=False, indent=2), encoding="utf-8")
        print("evidence saved:", EVIDENCE_PATH)
        print("RESULT:", evidence["result"])
    return 0 if evidence["result"] == "ok" else 4


if __name__ == "__main__":
    sys.exit(main())
