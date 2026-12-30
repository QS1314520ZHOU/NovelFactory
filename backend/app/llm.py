"""统一 LLM Provider（OpenAI 兼容 / Anthropic 原生）：主备切换、重试、超时、预算、用量与成本日志、能力探测。"""
from __future__ import annotations

import asyncio
import json
import time
from typing import Any

import httpx

from .db import Database
from .security import decrypt_secret, redact
from .utils import iso, money, new_id, now, parse_json_loose


class LLMError(Exception):
    pass


class BudgetExceeded(LLMError):
    pass


class LLMJsonError(LLMError):
    pass


def _finish_reason(raw: Any) -> str | None:
    if not isinstance(raw, dict):
        return None
    choices = raw.get("choices") or []
    if choices and isinstance(choices[0], dict):
        return choices[0].get("finish_reason")
    return raw.get("stop_reason")


def _api_key(cfg: dict) -> str:
    return decrypt_secret(cfg.get("api_key_enc", ""))


def _cost(cfg: dict, prompt_tokens: int, completion_tokens: int) -> float:
    return money(prompt_tokens / 1000 * float(cfg.get("input_cost_per_1k", 0) or 0)
                 + completion_tokens / 1000 * float(cfg.get("output_cost_per_1k", 0) or 0))


async def resolve_chain(db: Database, task_type: str, project_id: str | None = None,
                        model_id: str | None = None) -> list[dict]:
    """按任务分配 -> 项目覆盖 -> 主模型 -> 备用模型顺序生成模型链。"""
    settings = await db.get_settings()
    configs = [c async for c in db.col("model_configs").find({"enabled": True})]
    # 只保留有密钥的模型
    usable = []
    for c in configs:
        try:
            c["_plain_key"] = _api_key(c)
        except Exception:
            continue
        if c["_plain_key"]:
            usable.append(c)
    by_id = {c["_id"]: c for c in usable}
    chosen: list[dict] = []
    ids: list[str] = []
    candidates = []
    if model_id:
        candidates.append(model_id)
    if project_id:
        proj = await db.col("projects").find_one({"_id": project_id}, {"model_overrides": 1})
        if proj and proj.get("model_overrides", {}).get(task_type):
            candidates.append(proj["model_overrides"][task_type])
    assign = (settings.get("model_assignments") or {}).get(task_type)
    if assign:
        candidates.append(assign)
    default_id = settings.get("default_model_id")
    if default_id:
        candidates.append(default_id)
    for cid in candidates:
        if cid in by_id and cid not in ids:
            ids.append(cid)
            chosen.append(by_id[cid])
    # 其余可用模型按优先级补足为备用链（主模型在前）
    rest = [c for c in usable if c["_id"] not in ids]
    rest.sort(key=lambda c: (0 if c.get("is_default") else 1, int(c.get("priority", 100))))
    chain = chosen + rest
    if not chain:
        raise LLMError("没有可用的模型配置：请先在“模型管理”中添加并启用带 API Key 的模型")
    return chain


async def _check_budget(db: Database, project_id: str | None) -> None:
    settings = await db.get_settings()
    global_limit = float(settings.get("global_cost_limit") or 0)
    if global_limit > 0:
        agg = await db.col("model_usage").aggregate([
            {"$match": {"success": True}},
            {"$group": {"_id": None, "cost": {"$sum": "$cost"}}}]).to_list(1)
        spent = agg[0]["cost"] if agg else 0.0
        if spent >= global_limit:
            raise BudgetExceeded(f"已达到全局费用上限（已花费 {spent:.4f} / 上限 {global_limit}）")
    if project_id:
        proj = await db.col("projects").find_one({"_id": project_id}, {"cost_limit": 1})
        limit = float((proj or {}).get("cost_limit") or 0)
        if limit > 0:
            agg = await db.col("model_usage").aggregate([
                {"$match": {"project_id": project_id, "success": True}},
                {"$group": {"_id": None, "cost": {"$sum": "$cost"}}}]).to_list(1)
            spent = agg[0]["cost"] if agg else 0.0
            if spent >= limit:
                raise BudgetExceeded(f"项目已达到费用上限（已花费 {spent:.4f} / 上限 {limit}）")


async def _do_request(cfg: dict, api_key: str, messages: list[dict], *, temperature: float,
                      max_tokens: int, json_mode: bool, tools: list[dict] | None,
                      timeout: float) -> tuple[str, dict, dict]:
    provider = cfg.get("provider_type", "openai_compatible")
    base = (cfg.get("base_url") or "").rstrip("/")
    model = cfg.get("model_name") or ""
    supports_json = bool((cfg.get("capabilities") or {}).get("supports_json_mode"))
    headers = {"Content-Type": "application/json"}
    async with httpx.AsyncClient(timeout=timeout) as client:
        if provider == "anthropic":
            system_parts = [m["content"] for m in messages if m.get("role") == "system"]
            conv = [{"role": m["role"], "content": m["content"]} for m in messages if m.get("role") != "system"]
            body = {"model": model, "max_tokens": max_tokens, "temperature": temperature,
                    "messages": conv, "system": "\n".join(system_parts)}
            if tools:
                body["tools"] = [{"name": t["function"]["name"], "description": t["function"].get("description", ""),
                                  "input_schema": t["function"].get("parameters", {"type": "object"})} for t in tools]
            headers.update({"x-api-key": api_key, "anthropic-version": "2023-06-01"})
            url = base + "/v1/messages" if not base.endswith("/v1") else base + "/messages"
            r = await client.post(url, json=body, headers=headers)
            if r.status_code >= 400:
                raise LLMError(f"HTTP {r.status_code}: {redact(r.text[:300], [api_key])}")
            data = r.json()
            content = "".join(b.get("text", "") for b in data.get("content", []) if b.get("type") == "text")
            u = data.get("usage", {})
            usage = {"prompt_tokens": int(u.get("input_tokens", 0)), "completion_tokens": int(u.get("output_tokens", 0))}
            return content, usage, data
        # OpenAI 兼容（OpenAI / Qwen / MiMo / 其他）
        body: dict[str, Any] = {"model": model, "messages": messages, "temperature": temperature,
                                "max_tokens": max_tokens}
        if json_mode and supports_json:
            body["response_format"] = {"type": "json_object"}
        if tools:
            body["tools"] = tools
            body["tool_choice"] = "auto"
        headers["Authorization"] = f"Bearer {api_key}"
        url = base + "/chat/completions"
        r = await client.post(url, json=body, headers=headers)
        if r.status_code >= 400:
            raise LLMError(f"HTTP {r.status_code}: {redact(r.text[:300], [api_key])}")
        data = r.json()
        choices = data.get("choices") or []
        if not choices:
            raise LLMError("响应中没有 choices")
        msg = choices[0].get("message") or {}
        content = msg.get("content")
        if isinstance(content, list):
            content = "".join(p.get("text", "") for p in content if isinstance(p, dict))
        if content is None and msg.get("tool_calls"):
            content = json.dumps({"tool_calls": msg["tool_calls"]}, ensure_ascii=False)
        u = data.get("usage") or {}
        usage = {"prompt_tokens": int(u.get("prompt_tokens", 0)), "completion_tokens": int(u.get("completion_tokens", 0))}
        return content or "", usage, data


async def _log_usage(db: Database, *, call_id: str, project_id: str | None, task_id: str | None,
                     agent: str, task_type: str, cfg: dict, success: bool, prompt_tokens: int,
                     completion_tokens: int, latency_ms: int, error: str | None = None,
                     fallback_from: str | None = None, attempt: int = 1) -> dict:
    cost = _cost(cfg, prompt_tokens, completion_tokens) if success else 0.0
    rec = {
        "_id": call_id, "call_id": call_id, "project_id": project_id, "task_id": task_id,
        "agent": agent, "task_type": task_type, "model_config_id": cfg.get("_id"),
        "model_name": cfg.get("model_name"), "model_display_name": cfg.get("name"),
        "provider_type": cfg.get("provider_type", "openai_compatible"),
        "success": success, "prompt_tokens": prompt_tokens, "completion_tokens": completion_tokens,
        "total_tokens": prompt_tokens + completion_tokens, "cost": cost, "latency_ms": latency_ms,
        "error": redact(error or "") or None, "fallback_from": fallback_from, "attempt": attempt,
        "created_at": now(),
    }
    await db.col("model_usage").insert_one(rec)
    return rec


async def call_llm(db: Database, *, task_type: str, agent: str, messages: list[dict],
                   project_id: str | None = None, task_id: str | None = None,
                   json_mode: bool = False, temperature: float | None = None,
                   max_tokens: int | None = None, model_id: str | None = None,
                   max_models: int = 3, tools: list[dict] | None = None) -> dict:
    """调用模型并自动重试/切换备用模型。返回 content 与调用元数据。"""
    settings = await db.get_settings()
    await _check_budget(db, project_id)
    if temperature is None:
        temperature = float(settings.get("default_temperature", 0.8))
    if max_tokens is None:
        max_tokens = int(settings.get("default_max_tokens", 4096))
    chain = await resolve_chain(db, task_type, project_id, model_id)
    chain = chain[:max(1, max_models)]
    errors: list[str] = []
    fallback_from: str | None = None
    for cfg in chain:
        api_key = cfg["_plain_key"]
        max_retries = int(cfg.get("max_retries", 1) or 0)
        timeout = float(cfg.get("timeout_seconds", 90) or 90)
        model_max = int(cfg.get("max_output_tokens") or 0)
        use_max_tokens = min(int(max_tokens), model_max) if model_max > 0 else int(max_tokens)
        for attempt in range(max_retries + 1):
            call_id = new_id("call_")
            started = time.perf_counter()
            try:
                content, usage, raw = await asyncio.wait_for(
                    _do_request(cfg, api_key, messages, temperature=temperature, max_tokens=use_max_tokens,
                                json_mode=json_mode, tools=tools, timeout=timeout),
                    timeout=timeout + 5)
                fr = _finish_reason(raw)
                if not (content or "").strip() and not tools:
                    raise LLMError(f"模型返回空内容（finish_reason={fr}，可能达到最大输出长度）")
                latency = int((time.perf_counter() - started) * 1000)
                rec = await _log_usage(db, call_id=call_id, project_id=project_id, task_id=task_id,
                                       agent=agent, task_type=task_type, cfg=cfg, success=True,
                                       prompt_tokens=usage["prompt_tokens"], completion_tokens=usage["completion_tokens"],
                                       latency_ms=latency, fallback_from=fallback_from, attempt=attempt + 1)
                return {"content": content, "call_id": call_id, "model_config_id": cfg["_id"],
                        "model_name": cfg.get("model_name"), "model_display_name": cfg.get("name"),
                        "usage": usage, "cost": rec["cost"], "latency_ms": latency,
                        "fallback_from": fallback_from, "attempts": attempt + 1, "finish_reason": fr}
            except asyncio.TimeoutError:
                err = f"调用超时（>{timeout}s）"
                await _log_usage(db, call_id=call_id, project_id=project_id, task_id=task_id, agent=agent,
                                 task_type=task_type, cfg=cfg, success=False, prompt_tokens=0, completion_tokens=0,
                                 latency_ms=int((time.perf_counter() - started) * 1000), error=err,
                                 fallback_from=fallback_from, attempt=attempt + 1)
                errors.append(f"{cfg.get('name')}: {err}")
            except Exception as e:  # noqa: BLE001
                err = redact(str(e), [api_key])[:300]
                await _log_usage(db, call_id=call_id, project_id=project_id, task_id=task_id, agent=agent,
                                 task_type=task_type, cfg=cfg, success=False, prompt_tokens=0, completion_tokens=0,
                                 latency_ms=int((time.perf_counter() - started) * 1000), error=err,
                                 fallback_from=fallback_from, attempt=attempt + 1)
                errors.append(f"{cfg.get('name')}: {err}")
                # 鉴权/参数类错误与空内容（疑似输出长度耗尽）无需重试同一模型，直接切换备用模型
                if "HTTP 401" in err or "HTTP 403" in err or "HTTP 404" in err or "HTTP 400" in err or "空内容" in err:
                    break
            await asyncio.sleep(0.05 * (attempt + 1))
        fallback_from = cfg["_id"]
        await db.log("model_fallback", f"模型 {cfg.get('name')} 调用失败，切换备用模型", level="WARNING",
                     project_id=project_id, failed_model=cfg.get("name"), task_type=task_type)
    raise LLMError("所有模型均调用失败: " + " | ".join(errors[-4:]))


async def call_json(db: Database, *, task_type: str, agent: str, system: str, user: str,
                    project_id: str | None = None, task_id: str | None = None,
                    temperature: float | None = None, max_tokens: int | None = None,
                    model_id: str | None = None, expect: type | None = None,
                    max_parse_retries: int = 1, tools: list[dict] | None = None) -> dict:
    """要求模型输出 JSON 并解析。解析失败时在同一模型链上重试（附带修复提示）。"""
    messages = [{"role": "system", "content": system}, {"role": "user", "content": user}]
    last_err: Exception | None = None
    cur_max = max_tokens
    for i in range(max_parse_retries + 1):
        res = await call_llm(db, task_type=task_type, agent=agent, messages=messages, project_id=project_id,
                             task_id=task_id, json_mode=True, temperature=temperature,
                             max_tokens=cur_max, model_id=model_id, tools=tools)
        try:
            parsed = parse_json_loose(res["content"])
            if expect is not None and not isinstance(parsed, expect):
                raise ValueError(f"JSON 顶层类型应为 {expect.__name__}")
            res["parsed"] = parsed
            return res
        except Exception as e:  # noqa: BLE001
            last_err = e
            err_s = str(e)
            fr = res.get("finish_reason")
            truncated = fr == "length" or "不完整" in err_s or "空内容" in err_s
            safe_err = redact(err_s, [])[:120]
            await db.log("model", f"模型输出 JSON 解析失败（第{i + 1}次，finish_reason={fr}）：{safe_err}",
                         level="WARNING", project_id=project_id, task_id=task_id, task_type=task_type,
                         model_name=res.get("model_name"), output_head=redact((res.get("content") or "")[:160], []))
            if truncated:
                # 输出长度耗尽：提高 max_tokens 上限，并要求精简证据文字，避免继续生成被截断
                base = int(cur_max or 4096)
                cur_max = min(8192, max(base + 2000, int(base * 1.5)))
                messages = messages + [{"role": "user", "content": (
                    "上一次输出未完整返回（达到最大输出长度或内容为空）。请精简每条 evidence/suggestion/summary 的文字，"
                    "确保只输出一个完整、合法、闭合的 JSON 对象，不要任何解释或代码围栏。")}]
            else:
                messages = messages + [
                    {"role": "assistant", "content": (res.get("content") or "")[:2000]},
                    {"role": "user", "content": f"上面的输出不是合法 JSON（{e}）。请只输出修正后的合法 JSON，不要任何解释或代码围栏。"},
                ]
    raise LLMJsonError(f"模型输出无法解析为 JSON: {last_err}")


async def probe_model(db: Database, cfg: dict) -> dict:
    """实际能力检测：连通性 / JSON 模式 / 工具调用 / 流式，不假定所有模型一致。"""
    api_key = _api_key(cfg)
    result: dict[str, Any] = {"supports_json_mode": False, "supports_tool_calls": False,
                              "supports_streaming": False, "reachable": False, "latency_ms": None, "error": None}
    started = time.perf_counter()
    try:
        content, usage, _ = await _do_request(
            cfg, api_key, [{"role": "user", "content": "请只回复：OK"}],
            temperature=0, max_tokens=32, json_mode=False, tools=None, timeout=30)
        result["reachable"] = True
        result["latency_ms"] = int((time.perf_counter() - started) * 1000)
        # 部分推理模型在极少 token 下可能只输出思考内容；只要能拿到非空回复即视为基本对话可用
        result["basic_ok"] = bool((content or "").strip())
    except Exception as e:  # noqa: BLE001
        result["error"] = redact(str(e), [api_key])[:300]
        await db.col("model_configs").update_one({"_id": cfg["_id"]}, {"$set": {
            "health_status": "unhealthy", "health_checked_at": now(), "health_error": result["error"],
            "capabilities": {**(cfg.get("capabilities") or {}), "checked_at": iso(now()), "reachable": False}}})
        return result

    # JSON 模式
    try:
        if cfg.get("provider_type") == "anthropic":
            prompt = '请只输出合法 JSON：{"ok": true}'
            c2, _, _ = await _do_request(cfg, api_key, [{"role": "user", "content": prompt}],
                                        temperature=0, max_tokens=30, json_mode=False, tools=None, timeout=30)
            parsed = parse_json_loose(c2)
        else:
            # 直接带 response_format 探测
            probe_cfg = dict(cfg)
            probe_cfg["capabilities"] = {**(cfg.get("capabilities") or {}), "supports_json_mode": True}
            c2, _, _ = await _do_request(probe_cfg, api_key,
                                        [{"role": "user", "content": '请输出 JSON：{"ok": true}'}],
                                        temperature=0, max_tokens=30, json_mode=True, tools=None, timeout=30)
            parsed = parse_json_loose(c2)
        result["supports_json_mode"] = isinstance(parsed, dict) and bool(parsed.get("ok"))
    except Exception:  # noqa: BLE001
        result["supports_json_mode"] = False

    # 工具调用
    try:
        if cfg.get("provider_type") != "anthropic":
            tools = [{"type": "function", "function": {"name": "ping", "description": "连通性测试工具",
                      "parameters": {"type": "object", "properties": {"x": {"type": "string"}}, "required": ["x"]}}}]
            _, _, raw = await _do_request(cfg, api_key,
                                          [{"role": "user", "content": "必须调用 ping 工具，参数 x 设为 1。"}],
                                          temperature=0, max_tokens=60, json_mode=False, tools=tools, timeout=30)
            msg = ((raw.get("choices") or [{}])[0]).get("message") or {}
            result["supports_tool_calls"] = bool(msg.get("tool_calls"))
    except Exception:  # noqa: BLE001
        result["supports_tool_calls"] = False

    # 流式（简单探测 SSE）
    try:
        if cfg.get("provider_type") != "anthropic":
            base = (cfg.get("base_url") or "").rstrip("/")
            body = {"model": cfg.get("model_name"), "messages": [{"role": "user", "content": "数到3"}],
                    "max_tokens": 10, "stream": True}
            async with httpx.AsyncClient(timeout=20) as client:
                async with client.stream("POST", base + "/chat/completions", json=body,
                                         headers={"Authorization": f"Bearer {api_key}"}) as r:
                    if r.status_code < 400:
                        first = ""
                        async for chunk in r.aiter_text():
                            first += chunk
                            if "data:" in first:
                                break
                        result["supports_streaming"] = "data:" in first
    except Exception:  # noqa: BLE001
        result["supports_streaming"] = False

    caps = {**(cfg.get("capabilities") or {}), "reachable": True, "basic_ok": result.get("basic_ok", False),
            "supports_json_mode": result["supports_json_mode"], "supports_tool_calls": result["supports_tool_calls"],
            "supports_streaming": result["supports_streaming"], "checked_at": iso(now()),
            "latency_ms": result["latency_ms"]}
    await db.col("model_configs").update_one({"_id": cfg["_id"]}, {"$set": {
        "capabilities": caps, "health_status": "healthy", "health_checked_at": now(), "health_error": None,
        "updated_at": now()}})
    result["capabilities"] = caps
    return result


async def health_check(db: Database, cfg: dict) -> dict:
    """轻量健康检查：优先 /models，失败则做一次最小对话。"""
    api_key = _api_key(cfg)
    base = (cfg.get("base_url") or "").rstrip("/")
    ok = False
    err = None
    try:
        async with httpx.AsyncClient(timeout=15) as client:
            if cfg.get("provider_type") == "anthropic":
                r = await client.post(base + "/v1/messages", headers={"x-api-key": api_key, "anthropic-version": "2023-06-01"},
                                      json={"model": cfg.get("model_name"), "max_tokens": 4,
                                            "messages": [{"role": "user", "content": "hi"}]})
            else:
                r = await client.get(base + "/models", headers={"Authorization": f"Bearer {api_key}"})
            ok = r.status_code < 400
            if not ok:
                err = f"HTTP {r.status_code}: {redact(r.text[:200], [api_key])}"
    except Exception as e:  # noqa: BLE001
        err = redact(str(e), [api_key])[:200]
    await db.col("model_configs").update_one({"_id": cfg["_id"]}, {"$set": {
        "health_status": "healthy" if ok else "unhealthy", "health_checked_at": now(),
        "health_error": None if ok else err, "updated_at": now()}})
    return {"healthy": ok, "error": err, "checked_at": iso(now())}
