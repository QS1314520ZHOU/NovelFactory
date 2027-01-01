"""真实模型端到端验证脚本（需先启动后端服务）。

流程：健康检查 -> 默认模型能力探测 -> 新建项目 -> 自动策划（总编/世界观/人物/剧情/章节计划）
      -> 生产第 1 章（场景计划/正文/质量/原创性/合规/记忆/发布准备）-> 生成发布包 -> 导出项目
      -> 将关键证据写入 docs/evidence/real_model_e2e.json（不包含任何密钥）。

用法：
    python scripts/real_model_e2e.py [--api http://127.0.0.1:8010/api] [--timeout 1500]
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parents[2]
EVIDENCE_PATH = ROOT / "docs" / "evidence" / "real_model_e2e.json"
TERMINAL = {"APPROVED", "ARCHIVED", "PUBLISH_PENDING", "PUBLISHED", "FAILED", "QUARANTINED"}


def _data(resp: httpx.Response):
    try:
        body = resp.json()
    except Exception:
        raise RuntimeError(f"HTTP {resp.status_code}: {resp.text[:300]}")
    if resp.status_code >= 400 or not body.get("success"):
        raise RuntimeError(f"HTTP {resp.status_code}: {body}")
    return body["data"]


def _wait_task(client: httpx.Client, api: str, task_id: str, timeout: int, label: str) -> dict:
    started = time.time()
    last = None
    while time.time() - started < timeout:
        task = _data(client.get(f"{api}/tasks/{task_id}", timeout=30))
        stage = (task.get("checkpoint") or {}).get("stage")
        key = (task.get("status"), stage)
        if key != last:
            elapsed = int(time.time() - started)
            print(f"  [{label}] {elapsed:4d}s status={task.get('status')} stage={stage} "
                  f"progress={task.get('progress')} rework={task.get('rework_count')}", flush=True)
            last = key
        if task.get("status") in TERMINAL:
            return task
        time.sleep(4)
    raise TimeoutError(f"{label} 任务超时（{timeout}s），task_id={task_id}")


def _brief_task(task: dict) -> dict:
    return {
        "id": task["id"], "task_type": task.get("task_type"), "status": task.get("status"),
        "attempts": task.get("attempts"), "rework_count": task.get("rework_count"),
        "error": task.get("error"), "checkpoint_stage": (task.get("checkpoint") or {}).get("stage"),
        "logs": [{"from": l.get("from_status"), "to": l.get("to_status"), "reason": l.get("reason"),
                  "at": l.get("created_at")} for l in task.get("logs", [])],
        "llm_calls": len(task.get("llm_calls", [])),
        "runs": [{"agent": r.get("agent"), "status": r.get("status"), "model": r.get("model_name"),
                  "prompt_tokens": r.get("prompt_tokens"), "completion_tokens": r.get("completion_tokens"),
                  "latency_ms": r.get("latency_ms")} for r in task.get("runs", [])],
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--api", default="http://127.0.0.1:8010/api")
    parser.add_argument("--timeout", type=int, default=1500)
    parser.add_argument("--name", default="")
    parser.add_argument("--confirm-real-model-cost", action="store_true",
                        help="确认将调用真实模型并产生费用；不加此开关直接退出（防 CI/误跑）")
    args = parser.parse_args()
    if not args.confirm_real_model_cost:
        print("未加 --confirm-real-model-cost：本脚本会调用真实模型产生费用，已退出，未发起任何请求。")
        return 2
    api = args.api.rstrip("/")
    started_at = datetime.now(timezone.utc)
    project_name = args.name or f"真实模型端到端验证-{started_at.strftime('%Y%m%d-%H%M%S')}"
    evidence: dict = {"started_at": started_at.isoformat(), "api": api, "project_name": project_name}

    headers = {"X-NovelFactory-Client": "real-model-script"}
    if os.environ.get("NF_API_TOKEN"):
        headers["X-API-Token"] = os.environ["NF_API_TOKEN"]
    with httpx.Client(timeout=60, headers=headers) as client:
        health = _data(client.get(f"{api}/health"))
        evidence["health"] = health
        print("health:", health["status"], "db:", health["db"])

        models = _data(client.get(f"{api}/models"))
        default_id = models["default_model_id"]
        default_model = next(m for m in models["items"] if m["id"] == default_id)
        evidence["default_model"] = {
            "id": default_model["id"], "name": default_model["name"], "model_name": default_model["model_name"],
            "provider_type": default_model["provider_type"], "has_api_key": default_model["has_api_key"],
            "api_key_mask": default_model["api_key_mask"],
        }
        print("probing default model:", default_model["name"])
        probe = _data(client.post(f"{api}/models/{default_id}/probe", timeout=120))
        evidence["probe"] = probe
        print("probe:", {k: probe.get(k) for k in ("reachable", "basic_ok", "supports_json_mode",
                                                   "supports_tool_calls", "supports_streaming", "latency_ms")})
        if not probe.get("reachable"):
            evidence["error"] = "默认模型不可达，终止"
            EVIDENCE_PATH.parent.mkdir(parents=True, exist_ok=True)
            EVIDENCE_PATH.write_text(json.dumps(evidence, ensure_ascii=False, indent=2), encoding="utf-8")
            return 2

        project = _data(client.post(f"{api}/projects", json={
            "name": project_name, "genre": "悬疑脑洞",
            "description": "古镇旧井、三十年前商队失踪名册与一名回乡查案青年的悬疑故事",
            "target_audience": "18-35 岁悬疑推理读者",
            "style_guide": "冷峻克制，短句为主，以动作与细节推进，避免空洞抒情",
            "target_chapters": 12,
        }))
        pid = project["id"]
        evidence["project_id"] = pid
        print("project:", pid, project_name)

        # ---- 自动策划 ----
        plan_resp = _data(client.post(f"{api}/projects/{pid}/auto-plan"))
        plan_task_id = plan_resp["task"]["id"]
        print("auto-plan task:", plan_task_id)
        plan_task = _wait_task(client, api, plan_task_id, args.timeout, "auto-plan")
        evidence["plan_task"] = _brief_task(plan_task)
        project_after_plan = _data(client.get(f"{api}/projects/{pid}"))
        evidence["project_status_after_plan"] = project_after_plan.get("status")
        if plan_task["status"] in ("FAILED", "QUARANTINED"):
            evidence["error"] = f"自动策划失败：{plan_task.get('error')}"
            EVIDENCE_PATH.parent.mkdir(parents=True, exist_ok=True)
            EVIDENCE_PATH.write_text(json.dumps(evidence, ensure_ascii=False, indent=2), encoding="utf-8")
            print("auto-plan failed:", plan_task.get("error"))
            return 3

        # ---- 生产第 1 章 ----
        prod_resp = _data(client.post(f"{api}/projects/{pid}/produce", json={"chapter_number": 1, "count": 1}))
        chapter_task_id = prod_resp["tasks"][0]["id"]
        print("write_chapter task:", chapter_task_id)
        chapter_task = _wait_task(client, api, chapter_task_id, args.timeout, "chapter-1")
        evidence["chapter_task"] = _brief_task(chapter_task)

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
                             "issue_counts": r.get("issue_counts"), "summary": r.get("summary")}
                            for r in ch.get("reviews", [])],
                "originality": [{"passed": o.get("passed"), "risk_level": o.get("risk_level"),
                                 "internal_max": (o.get("internal_similarity") or {}).get("max_score"),
                                 "cross_max": (o.get("cross_similarity") or {}).get("max_score")}
                                for o in ch.get("originality_checks", [])],
                "compliance": [{"passed": c_.get("passed"), "risk_level": c_.get("risk_level"),
                                "violations": len(c_.get("violations") or [])}
                               for c_ in ch.get("compliance_checks", [])],
            }
            print("chapter 1:", evidence["chapter_1"]["status"], "words:", evidence["chapter_1"]["word_count"],
                  "versions:", evidence["chapter_1"]["version_count"])

        # ---- 发布包（仅生成，不自动发布） ----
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
            print("publish job:", job["id"], job.get("status"), "records:",
                  [r["status"] for r in evidence["publish_records"]])
        except Exception as e:  # noqa: BLE001
            evidence["publish_error"] = str(e)[:400]
            print("publish prepare skipped/error:", str(e)[:300])

        # ---- 导出项目 ----
        export = _data(client.get(f"{api}/projects/{pid}/export"))
        evidence["export"] = {k: export.get(k) for k in ("dir", "zip_path", "manifest")}
        print("export zip:", export.get("zip_path"))

        # ---- 项目概览与成本 ----
        overview = _data(client.get(f"{api}/projects/{pid}/overview"))
        evidence["overview"] = {k: overview.get(k) for k in ("status", "chapter_count", "total_words", "counts",
                                                              "cost", "quality") if k in overview}
        costs = _data(client.get(f"{api}/costs/summary", params={"project_id": pid, "days": 30}))
        evidence["costs"] = {"totals": costs.get("totals"), "by_model": costs.get("by_model"),
                             "behaviour": "真实模型配置单价为 0（未填写官方计费单价），Token 已真实统计，金额按配置单价计算"}
        print("overview cost:", evidence["overview"].get("cost"))
        evidence["finished_at"] = datetime.now(timezone.utc).isoformat()
        evidence["result"] = "ok" if chapter_task.get("status") not in ("FAILED", "QUARANTINED") else chapter_task.get("status")
        EVIDENCE_PATH.parent.mkdir(parents=True, exist_ok=True)
        EVIDENCE_PATH.write_text(json.dumps(evidence, ensure_ascii=False, indent=2), encoding="utf-8")
        print("evidence saved:", EVIDENCE_PATH)
        print("RESULT:", evidence["result"])
    return 0


if __name__ == "__main__":
    sys.exit(main())
