"""统一 LLM Provider（OpenAI 兼容 / Anthropic 原生）：主备切换、重试、超时、预算、用量与成本日志、能力探测。"""
from __future__ import annotations

import asyncio
import json
import logging
import math
import random
import re
import time
from typing import Any

import httpx

from urllib.parse import urlparse

from .db import Database
from .netguard import is_loopback_host, validate_model_base_url
from .security import decrypt_secret, redact
from .utils import cost_match, iso, money, new_id, now, parse_json_loose

logger = logging.getLogger("novelfactory.llm")

DEFAULT_GLOBAL_COST_LIMIT = 100.0


def effective_global_cost_limit(settings: dict) -> float:
    """全局费用上限：未配/存量0/非法值一律按默认100元生效，
    不再有「0=不限制」；要放宽须显式填更大正数。"""
    try:
        v = float((settings or {}).get("global_cost_limit") or 0)
    except (TypeError, ValueError):
        v = 0.0
    return v if math.isfinite(v) and v > 0 else DEFAULT_GLOBAL_COST_LIMIT


def model_priced(cfg: dict) -> bool:
    return bool(float(cfg.get("input_cost_per_1k") or 0)
                or float(cfg.get("output_cost_per_1k") or 0))


class LLMError(Exception):
    """模型调用失败。usage 为响应中能拿到的真实用量（拿不到为 None，落账时估算）。"""

    def __init__(self, message: str = "", *, usage: dict | None = None,
                 status_code: int | None = None):
        super().__init__(message)
        self.usage = usage
        self.status_code = status_code


class BudgetExceeded(LLMError):
    pass


class LLMJsonError(LLMError):
    pass


class CallLimitExceeded(LLMError):
    """单任务 LLM 调用次数达到 max_llm_calls_per_task 上限。"""


def _client_kwargs(base_url: str, timeout: float) -> dict:
    # 回环地址（本机 Ollama/mock）不走环境代理，避免 NO_PROXY 配置异常时本地调用全挂
    host = urlparse(base_url or "").hostname or ""
    return {"timeout": timeout, "trust_env": not is_loopback_host(host)}


def _finish_reason(raw: Any) -> str | None:
    if not isinstance(raw, dict):
        return None
    choices = raw.get("choices") or []
    if choices and isinstance(choices[0], dict):
        fr = choices[0].get("finish_reason")
    else:
        fr = raw.get("stop_reason")
    # Anthropic 截断值 max_tokens 归一化为 length，续写/截断判定统一
    return "length" if fr == "max_tokens" else fr


def _api_key(cfg: dict) -> str:
    return decrypt_secret(cfg.get("api_key_enc", ""))


THINKING_MODES = ("auto", "disabled", "enabled")


def thinking_body(cfg: dict, model: str) -> dict | None:
    """按模型配置决定 OpenAI 兼容请求是否下发 thinking 参数。

    thinking_mode 三档（模型管理页可配）：
    - auto（默认）：mimo-* 默认关闭思考（MiMo v2.6 默认开思考，思考 token 计入
      max_tokens，长文易被耗尽额度返回空内容）；其他模型不发该参数，保持网关默认。
    - disabled：显式下发 {"type": "disabled"}（非 mimo 模型也发）。
    - enabled：显式下发 {"type": "enabled"}（而不是不发参数），这样「开启思考」是
      可观测、可复现的显式行为，不依赖各网关默认值是否恰好为开；若网关不支持该
      参数返回 400，_do_request 会自动去掉 thinking 在同一模型重试一次。
    兼容旧配置：无 thinking_mode（或为 auto）且 enable_thinking=true 时视为 enabled；
    显式 disabled/enabled 优先于旧字段。Anthropic 原生路径不调用本函数、不发 thinking。
    """
    mode = cfg.get("thinking_mode")
    if mode not in THINKING_MODES:
        mode = "auto"
    if mode == "auto" and cfg.get("enable_thinking"):
        mode = "enabled"
    if mode == "disabled":
        return {"type": "disabled"}
    if mode == "enabled":
        return {"type": "enabled"}
    if (model or "").lower().startswith("mimo-"):
        return {"type": "disabled"}
    return None


def _usage_from_payload(data: Any) -> dict | None:
    """从响应体提取真实 usage（OpenAI 兼容 / Anthropic 两种形态）；无有效值返回 None。"""
    if not isinstance(data, dict):
        return None
    u = data.get("usage")
    if not isinstance(u, dict):
        # 部分网关把 usage 放在 error 对象里
        err = data.get("error")
        u = err.get("usage") if isinstance(err, dict) else None
    if not isinstance(u, dict):
        return None
    def _n(v) -> int:
        if v is None or isinstance(v, bool):
            return 0
        try:
            f = float(v)
        except (TypeError, ValueError):
            return 0
        import math as _m
        return int(f) if _m.isfinite(f) and f > 0 else 0
    prompt = _n(u.get("prompt_tokens", u.get("input_tokens"))) \
        + _n(u.get("cache_creation_input_tokens")) \
        + _n(u.get("cache_read_input_tokens"))
    completion = _n(u.get("completion_tokens", u.get("output_tokens")))
    if prompt <= 0 and completion <= 0:
        return None
    return {"prompt_tokens": prompt, "completion_tokens": completion}


def estimate_prompt_tokens(prompt_chars: int) -> int:
    """失败且拿不到真实 usage 时的提示 token 估算。

    与调用前预算预估保持同一口径：中文约 1 字/token 以上，按字符数 1:1 估
    （偏保守的上界，避免失败调用成本被低估）。completion 无已知部分时估 0。
    """
    return max(0, int(prompt_chars or 0))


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
            # 每次组链都做 DNS 校验，防存量配置/域名解析漂移到内网
            await asyncio.to_thread(validate_model_base_url, c.get("base_url") or "",
                                    resolve_dns=True)
            c["_plain_key"] = _api_key(c)
        except Exception as e:
            logger.warning("model %s skipped in chain: %s", c.get("name"), redact(str(e))[:200])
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


async def _spent(db: Database, match: dict) -> float:
    agg = await db.col("model_usage").aggregate([
        {"$match": cost_match(match)},
        {"$group": {"_id": None, "cost": {"$sum": "$cost"}}}]).to_list(1)
    return float(agg[0]["cost"]) if agg else 0.0


async def _reserved(db: Database, match: dict) -> float:
    from datetime import timedelta as _td
    q = {"expires_at": {"$gt": now()}}
    q.update(match)
    agg = await db.col("budget_reservations").aggregate([
        {"$match": q},
        {"$group": {"_id": None, "cost": {"$sum": "$amount"}}}]).to_list(1)
    return float(agg[0]["cost"]) if agg else 0.0


async def _budget_mutex(db: Database):
    """跨进程预算检查互斥（CAS锁文档+过期）：只串行化
    「查已花+预留」临界区，不串行化模型调用本身。"""
    from datetime import timedelta as _td
    owner = new_id("budgetlock_")
    for _ in range(100):
        res = await db.col("system_settings").find_one_and_update(
            {"_id": "budget_reservation_lock",
             "$or": [{"owner": None}, {"owner": {"$exists": False}},
                     {"expires_at": {"$lt": now()}}]},
            {"$set": {"owner": owner,
                      "expires_at": now() + _td(seconds=30)}},
            upsert=False)
        if res is not None:
            return owner
        exists = await db.col("system_settings").find_one(
            {"_id": "budget_reservation_lock"}, {"_id": 1})
        if exists is None:
            try:
                await db.col("system_settings").insert_one(
                    {"_id": "budget_reservation_lock", "owner": owner,
                     "expires_at": now() + _td(seconds=30)})
                return owner
            except Exception:
                pass
        await asyncio.sleep(0.05)
    raise BudgetExceeded("费用预算检查繁忙，请稍后重试")


async def _release_budget_mutex(db: Database, owner: str) -> None:
    await db.col("system_settings").update_one(
        {"_id": "budget_reservation_lock", "owner": owner},
        {"$set": {"owner": None, "expires_at": now()}})


async def reserve_budget(db: Database, project_id: str | None,
                         estimate_cost: float,
                         ttl_seconds: float = 900) -> str | None:
    """调用前原子预留预估费用：已花+在途预留+本次预估超上限即拒绝，
    并发下不超支。预估为0（单价未配）时不预留、成本记未知。"""
    if not estimate_cost or estimate_cost <= 0:
        return None
    from datetime import timedelta as _td
    settings = await db.get_settings()
    global_limit = effective_global_cost_limit(settings)
    proj_limit = 0.0
    if project_id:
        proj = await db.col("projects").find_one(
            {"_id": project_id}, {"cost_limit": 1})
        proj_limit = float((proj or {}).get("cost_limit") or 0)
    owner = await _budget_mutex(db)
    try:
        spent = await _spent(db, {})
        reserved = await _reserved(db, {})
        if spent + reserved + estimate_cost > global_limit:
            raise BudgetExceeded(
                f"已达到全局费用上限（已花费 {spent:.4f} + 在途预留 "
                f"{reserved:.4f} + 本次预估 {estimate_cost:.4f} / "
                f"上限 {global_limit:g} 元；可在系统配置调高全局费用上限）")
        if project_id and proj_limit > 0:
            p_spent = await _spent(db, {"project_id": project_id})
            p_res = await _reserved(db, {"project_id": project_id})
            if p_spent + p_res + estimate_cost > proj_limit:
                raise BudgetExceeded(
                    f"项目已达到费用上限（已花费 {p_spent:.4f} + 在途预留 "
                    f"{p_res:.4f} + 本次预估 {estimate_cost:.4f} / "
                    f"上限 {proj_limit:g} 元）")
        rid = new_id("budget_")
        await db.col("budget_reservations").insert_one(
            {"_id": rid, "project_id": project_id,
             "amount": float(estimate_cost),
             "expires_at": now() + _td(seconds=max(60, ttl_seconds)),
             "created_at": now()})
        return rid
    finally:
        await _release_budget_mutex(db, owner)


async def release_budget(db: Database, reservation_id: str | None) -> None:
    if reservation_id:
        await db.col("budget_reservations").delete_one(
            {"_id": reservation_id})


async def _check_budget(db: Database, project_id: str | None,
                        estimate_cost: float = 0.0) -> None:
    """兼容旧调用（probe等）：走同一预留校验后立即释放。"""
    rid = await reserve_budget(db, project_id, estimate_cost)
    await release_budget(db, rid)

MAX_LLM_RESPONSE_BYTES = 16 * 1024 * 1024


async def _post_capped(client: httpx.AsyncClient, url: str, body: dict,
                       headers: dict, cap: int = MAX_LLM_RESPONSE_BYTES):
    """流式读取响应体并设上限，防异常网关返回超大 body 撑爆内存。

    返回 (status_code, headers, text)。超限抛 LLMError。
    """
    async with client.stream("POST", url, json=body, headers=headers) as r:
        chunks: list[bytes] = []
        total = 0
        async for chunk in r.aiter_bytes():
            total += len(chunk)
            if total > cap:
                raise LLMError(f"模型响应体过大（超过 {cap // (1024 * 1024)}MB 上限），已中止读取",
                               status_code=r.status_code)
            chunks.append(chunk)
        return r.status_code, r.headers, b"".join(chunks).decode("utf-8", "replace")


def _json_or_none(text: str):
    try:
        return json.loads(text)
    except Exception:
        return None


async def _do_request(cfg: dict, api_key: str, messages: list[dict], *, temperature: float,
                      max_tokens: int, json_mode: bool, tools: list[dict] | None,
                      timeout: float) -> tuple[str, dict, dict]:
    validate_model_base_url(cfg.get("base_url") or "")
    provider = cfg.get("provider_type", "openai_compatible")
    base = (cfg.get("base_url") or "").rstrip("/")
    model = cfg.get("model_name") or ""
    supports_json = bool((cfg.get("capabilities") or {}).get("supports_json_mode"))
    headers = {"Content-Type": "application/json"}
    async with httpx.AsyncClient(**_client_kwargs(base, timeout)) as client:
        if provider == "anthropic":
            system_parts = [m["content"] for m in messages if m.get("role") == "system"]
            conv = [{"role": m["role"], "content": m["content"]} for m in messages if m.get("role") != "system"]
            body = {"model": model, "max_tokens": max_tokens,
                    "temperature": min(1.0, max(0.0, temperature)),
                    "messages": conv, "system": "\n".join(system_parts)}
            if tools:
                body["tools"] = [{"name": t["function"]["name"], "description": t["function"].get("description", ""),
                                  "input_schema": t["function"].get("parameters", {"type": "object"})} for t in tools]
            headers.update({"x-api-key": api_key, "anthropic-version": "2023-06-01"})
            url = base + "/v1/messages" if not base.endswith("/v1") else base + "/messages"
            status, resp_headers, resp_text = await _post_capped(client, url, body, headers)
            if status >= 400:
                ra = resp_headers.get("retry-after")
                err_usage = _usage_from_payload(_json_or_none(resp_text))
                raise LLMError(f"HTTP {status}: {redact(resp_text[:300], [api_key])}"
                               + (f" retry_after={ra}" if ra else ""),
                               usage=err_usage, status_code=status)
            data = _json_or_none(resp_text)
            if not isinstance(data, dict):
                raise LLMError("模型响应不是合法 JSON 对象")
            _blocks = data.get("content") if isinstance(data.get("content"), list) else []
            content = "".join(str(b.get("text") or "") for b in _blocks
                              if isinstance(b, dict) and b.get("type") == "text")
            tool_uses = [b for b in _blocks if isinstance(b, dict) and b.get("type") == "tool_use"]
            if not content and tool_uses:
                content = json.dumps({"tool_calls": tool_uses}, ensure_ascii=False)
            usage = _usage_from_payload(data) or {"prompt_tokens": 0, "completion_tokens": 0}
            return content, usage, data
        # OpenAI 兼容（OpenAI / Qwen / MiMo / 其他）
        body: dict[str, Any] = {"model": model, "messages": messages, "temperature": temperature,
                                "max_tokens": max_tokens}
        # thinking 按模型配置 thinking_mode 下发（auto/disabled/enabled，见 thinking_body）
        tb = thinking_body(cfg, model)
        if tb is not None:
            body["thinking"] = tb
        # reasoning_effort 可选：vLLM 类网关（如 Adaption）用 "none" 关闭思考，
        # 否则思考 token 会占满 max_tokens 导致正文为空（finish_reason=length）
        effort = cfg.get("reasoning_effort")
        if effort:
            body["reasoning_effort"] = effort
        if json_mode and supports_json:
            body["response_format"] = {"type": "json_object"}
        if tools:
            body["tools"] = tools
            body["tool_choice"] = "auto"
        headers["Authorization"] = f"Bearer {api_key}"
        url = base + "/chat/completions"
        status, resp_headers, resp_text = await _post_capped(client, url, body, headers)
        thinking_downgraded = False
        _optional_params = [k for k in ("thinking", "reasoning_effort") if k in body]
        if status == 400 and _optional_params and re.search(
                r"(?i)thinking|reasoning_effort|unknown (?:parameter|field|argument)|"
                r"unrecognized|unexpected (?:parameter|field)|invalid (?:parameter|argument)",
                resp_text):
            # 仅当 400 明确与 thinking/reasoning_effort/未知参数相关时，去掉可选
            # 思考参数在同一模型重试一次并标记降级（不消耗整条主备链、不无限
            # 重试）；其他 400（内容审核/上下文超限等）不盲目去参重试。
            logger.warning("model %s rejected optional params %s (HTTP 400), retrying once without them",
                           model, _optional_params)
            body = {k: v for k, v in body.items() if k not in ("thinking", "reasoning_effort")}
            status, resp_headers, resp_text = await _post_capped(client, url, body, headers)
            thinking_downgraded = True
        if status >= 400:
            ra = resp_headers.get("retry-after")
            err_usage = _usage_from_payload(_json_or_none(resp_text))
            raise LLMError(f"HTTP {status}: {redact(resp_text[:300], [api_key])}"
                           + (f" retry_after={ra}" if ra else ""),
                           usage=err_usage, status_code=status)
        data = _json_or_none(resp_text)
        if not isinstance(data, dict):
            raise LLMError("模型响应不是合法 JSON 对象")
        if thinking_downgraded:
            data["_thinking_downgraded"] = True
        choices = data.get("choices") or []
        if not choices:
            raise LLMError("响应中没有 choices", usage=_usage_from_payload(data))
        msg = choices[0].get("message") if isinstance(choices[0], dict) else {}
        msg = msg if isinstance(msg, dict) else {}
        content = msg.get("content")
        if isinstance(content, list):
            content = "".join(p.get("text", "") for p in content if isinstance(p, dict))
        if content is None and msg.get("tool_calls"):
            content = json.dumps({"tool_calls": msg["tool_calls"]}, ensure_ascii=False)
        usage = _usage_from_payload(data) or {"prompt_tokens": 0, "completion_tokens": 0}
        return content or "", usage, data


async def _log_usage(db: Database, *, call_id: str, project_id: str | None, task_id: str | None,
                     agent: str, task_type: str, cfg: dict, success: bool, prompt_tokens: int,
                     completion_tokens: int, latency_ms: int, error: str | None = None,
                     fallback_from: str | None = None, attempt: int = 1,
                     estimated: bool = False, cancelled: bool = False,
                     thinking_downgraded: bool = False,
                     fallback_from_name: str | None = None) -> dict:
    cost = _cost(cfg, prompt_tokens, completion_tokens)
    _tb = thinking_body(cfg, cfg.get("model_name") or "")
    rec = {
        "_id": call_id, "call_id": call_id, "project_id": project_id, "task_id": task_id,
        "agent": agent, "task_type": task_type, "model_config_id": cfg.get("_id"),
        "model_name": cfg.get("model_name"), "model_display_name": cfg.get("name"),
        "provider_type": cfg.get("provider_type", "openai_compatible"),
        "success": success, "prompt_tokens": prompt_tokens, "completion_tokens": completion_tokens,
        "total_tokens": prompt_tokens + completion_tokens, "cost": cost, "latency_ms": latency_ms,
        # estimated=true 表示失败调用拿不到真实 usage、token 为估算值（成本页如实标注「估算」）
        "estimated": bool(estimated),
        # 单价未配：cost=0 不是免费，是成本未知，汇总须明示
        "cost_unknown": not model_priced(cfg),
        "cancelled": bool(cancelled),
        "thinking_downgraded": bool(thinking_downgraded),
        "error": redact(error or "") or None, "fallback_from": fallback_from,
        "fallback_from_name": fallback_from_name,
        "is_fallback": bool(fallback_from),
        "thinking_mode": (_tb or {}).get("type") if _tb else None,
        "reasoning_effort": cfg.get("reasoning_effort"),
        "attempt": attempt,
        "created_at": now(),
    }
    await db.col("model_usage").insert_one(rec)
    return rec


async def _log_usage_safe(db: Database, **kw) -> dict:
    """落账失败只告警，不误触发模型重试/切换（避免重复计费）。"""
    try:
        return await _log_usage(db, **kw)
    except Exception:
        logger.exception("log model usage failed")
        cfg = kw.get("cfg") or {}
        return {"cost": _cost(cfg, kw.get("prompt_tokens", 0), kw.get("completion_tokens", 0))}


_call_reservations: dict[str, dict] = {}


async def _reserve_call(task_id: str | None, limit: int, db: Database) -> bool:
    """DB 原子预留一次调用额度（跨进程）：agent_tasks 计数器条件递增。

    计数按预算窗口（call_budget_started_at）隔离；首次预留以窗口内
    已落账用量为基数初始化（CAS，防并发初始化互相覆盖）。预留成功后
    即使落账失败也保守计数不退还（防落账失败绕过上限重复烧钱）。
    任务文档不存在（外部调用）时回退进程内预留。
    """
    if not task_id or limit <= 0:
        return True
    task_doc = await db.col("agent_tasks").find_one(
        {"_id": task_id},
        {"call_budget_started_at": 1, "llm_call_count": 1,
         "llm_call_count_window": 1})
    if task_doc is None:
        for stale in [k for k, v in _call_reservations.items()
                      if k != task_id and v["inflight"] == 0
                      and not v["lock"].locked()]:
            _call_reservations.pop(stale, None)
        slot = _call_reservations.setdefault(
            task_id, {"lock": asyncio.Lock(), "inflight": 0})
        async with slot["lock"]:
            used = await db.col("model_usage").count_documents(
                {"task_id": task_id})
            if used + slot["inflight"] >= limit:
                return False
            slot["inflight"] += 1
            return True
    window_dt = task_doc.get("call_budget_started_at")
    window = iso(window_dt) if window_dt else "none"
    if task_doc.get("llm_call_count_window") != window:
        query: dict = {"task_id": task_id}
        if window_dt:
            query["created_at"] = {"$gte": window_dt}
        base = await db.col("model_usage").count_documents(query)
        # CAS 初始化：仅当窗口标记仍是读到的旧值才写入基数
        old_window = task_doc.get("llm_call_count_window")
        init_q: dict = {"_id": task_id}
        init_q["llm_call_count_window"] = old_window if old_window is not None \
            else {"$exists": False}
        await db.col("agent_tasks").update_one(
            init_q, {"$set": {"llm_call_count": base,
                              "llm_call_count_window": window}})
    from pymongo import ReturnDocument as _RD
    reserved = await db.col("agent_tasks").find_one_and_update(
        {"_id": task_id, "llm_call_count_window": window,
         "llm_call_count": {"$lt": limit}},
        {"$inc": {"llm_call_count": 1}}, return_document=_RD.AFTER)
    return reserved is not None


def _release_call(task_id: str | None) -> None:
    # DB 预留不退还（保守计数：落账失败/取消都已可能产生费用）；
    # 仅回退路径的进程内 inflight 需要释放。
    if task_id and task_id in _call_reservations:
        slot = _call_reservations[task_id]
        slot["inflight"] = max(0, slot["inflight"] - 1)


async def _claim_probe_slot(db: Database, cfg: dict, kind: str,
                            interval_seconds: float) -> bool:
    """probe/health 限流：同模型同类检测最小间隔，DB CAS 跨进程生效。"""
    from datetime import timedelta as _td
    field = f"{kind}_claimed_at"
    cutoff = now() - _td(seconds=interval_seconds)
    res = await db.col("model_configs").find_one_and_update(
        {"_id": cfg.get("_id"),
         "$or": [{field: None}, {field: {"$exists": False}},
                 {field: {"$lt": cutoff}}]},
        {"$set": {field: now()}})
    if res is not None:
        return True
    # 模型文档不存在（临时 cfg）时不阻断
    exists = await db.col("model_configs").find_one(
        {"_id": cfg.get("_id")}, {"_id": 1})
    return exists is None


async def call_llm(db: Database, *, task_type: str, agent: str, messages: list[dict],
                   project_id: str | None = None, task_id: str | None = None,
                   json_mode: bool = False, temperature: float | None = None,
                   max_tokens: int | None = None, model_id: str | None = None,
                   max_models: int = 3, tools: list[dict] | None = None,
                   call_limit_override: int | None = None) -> dict:
    """调用模型并自动重试/切换备用模型。返回 content 与调用元数据。"""
    settings = await db.get_settings()
    if temperature is None:
        temperature = float(settings.get("default_temperature", 0.8))
    if max_tokens is None:
        max_tokens = int(settings.get("default_max_tokens", 4096))
    chain = await resolve_chain(db, task_type, project_id, model_id)
    chain = chain[:max(1, max_models)]
    # 本次费用预估：提示字符/2 近似 token + max_tokens 输出上限，按首选模型单价
    prompt_chars = sum(len(str(m.get("content") or "")) for m in messages)
    if tools:
        prompt_chars += len(json.dumps(tools, ensure_ascii=False))
    # 中文约 1 字/token 以上，按 chars/1 估；取链上最贵模型（软上限，见文档）
    estimate = max((_cost(c, prompt_chars, int(max_tokens)) for c in chain), default=0.0)
    # 单任务调用上限（含失败尝试）：按 model_usage 已记录次数计数
    call_limit = int(call_limit_override) if call_limit_override else int(settings.get("max_llm_calls_per_task") or 0)
    errors: list[str] = []
    fallback_from: str | None = None
    fallback_from_name: str | None = None
    for cfg in chain:
        api_key = cfg["_plain_key"]
        max_retries = int(cfg.get("max_retries", 1) or 0)
        # 存量模型配置自带 timeout_seconds 不受影响；缺失时默认 300s（真实模型单次 80-245s）
        timeout = float(cfg.get("timeout_seconds", 300) or 300)
        model_max = int(cfg.get("max_output_tokens") or 0)
        use_max_tokens = min(int(max_tokens), model_max) if model_max > 0 else int(max_tokens)
        for attempt in range(max_retries + 1):
            # 预算每 attempt 原子预留：并发不超支；落账后释放预留
            reservation_id = await reserve_budget(
                db, project_id,
                _cost(cfg, prompt_chars, use_max_tokens),
                ttl_seconds=timeout + 120)
            if not await _reserve_call(task_id, call_limit, db):
                await release_budget(db, reservation_id)
                raise CallLimitExceeded(
                    f"单任务模型调用已达上限 {call_limit} 次，已保留已生成版本与进度；"
                    "请在系统配置调高「单任务模型调用上限」后重试，"
                    "将从断点继续，不会从头重烧")
            call_id = new_id("call_")
            started = time.perf_counter()
            try:
                content, usage, raw = await asyncio.wait_for(
                    _do_request(cfg, api_key, messages, temperature=temperature, max_tokens=use_max_tokens,
                                json_mode=json_mode, tools=tools, timeout=timeout),
                    timeout=timeout + 5)
                fr = _finish_reason(raw)
                if not (content or "").strip() and not tools:
                    # 空内容也可能已真实消耗 token（如思考耗尽额度）：带上真实 usage 落账
                    raise LLMError(f"模型返回空内容（finish_reason={fr}，可能达到最大输出长度）",
                                   usage=_usage_from_payload(raw) or (
                                       usage if (usage.get("prompt_tokens") or usage.get("completion_tokens")) else None))
                latency = int((time.perf_counter() - started) * 1000)
                rec = await _log_usage_safe(db, call_id=call_id, project_id=project_id, task_id=task_id,
                                       agent=agent, task_type=task_type, cfg=cfg, success=True,
                                       prompt_tokens=usage["prompt_tokens"], completion_tokens=usage["completion_tokens"],
                                       latency_ms=latency, fallback_from=fallback_from, fallback_from_name=fallback_from_name, attempt=attempt + 1,
                                       thinking_downgraded=bool(isinstance(raw, dict) and raw.get("_thinking_downgraded")))
                _tb2 = thinking_body(cfg, cfg.get("model_name") or "")
                return {"content": content, "call_id": call_id, "model_config_id": cfg["_id"],
                        "model_name": cfg.get("model_name"), "model_display_name": cfg.get("name"),
                        "provider_type": cfg.get("provider_type", "openai_compatible"),
                        "usage": usage, "cost": rec["cost"], "latency_ms": latency,
                        "fallback_from": fallback_from, "fallback_from_name": fallback_from_name,
                        "is_fallback": bool(fallback_from),
                        "thinking_mode": (_tb2 or {}).get("type") if _tb2 else None,
                        "reasoning_effort": cfg.get("reasoning_effort"),
                        "called_at": rec.get("created_at"),
                        "attempts": attempt + 1, "finish_reason": fr,
                        "thinking_downgraded": bool(isinstance(raw, dict) and raw.get("_thinking_downgraded"))}
            except asyncio.CancelledError:
                # 任务被取消（停机/超时强杀）：调用可能已产生费用，落 estimated 账
                # 并标注 cancelled；shield 保护落账不被取消打断，然后 re-raise。
                log_task = asyncio.create_task(_log_usage_safe(
                    db, call_id=call_id, project_id=project_id, task_id=task_id, agent=agent,
                    task_type=task_type, cfg=cfg, success=False,
                    prompt_tokens=estimate_prompt_tokens(prompt_chars), completion_tokens=0,
                    latency_ms=int((time.perf_counter() - started) * 1000),
                    error="调用被取消（cancelled）", fallback_from=fallback_from, fallback_from_name=fallback_from_name,
                    attempt=attempt + 1, estimated=True, cancelled=True))
                while not log_task.done():
                    try:
                        await asyncio.shield(log_task)
                    except asyncio.CancelledError:
                        continue
                raise
            except asyncio.TimeoutError:
                err = f"调用超时（>{timeout}s）"
                # 超时拿不到响应 usage：按提示字符数估算 prompt token，completion 估 0
                await _log_usage_safe(db, call_id=call_id, project_id=project_id, task_id=task_id, agent=agent,
                                 task_type=task_type, cfg=cfg, success=False,
                                 prompt_tokens=estimate_prompt_tokens(prompt_chars), completion_tokens=0,
                                 latency_ms=int((time.perf_counter() - started) * 1000), error=err,
                                 fallback_from=fallback_from, fallback_from_name=fallback_from_name, attempt=attempt + 1, estimated=True)
                errors.append(f"{cfg.get('name')}: {err}")
            except Exception as e:  # noqa: BLE001
                err = redact(str(e), [api_key])[:300] or f"{type(e).__name__}（无错误信息）"
                # 失败落账：响应带真实 usage 就记真实值（estimated=false）；
                # 拿不到按提示字符数估算 prompt、completion 估 0（estimated=true）
                real_usage = getattr(e, "usage", None)
                if real_usage:
                    fail_prompt = int(real_usage.get("prompt_tokens", 0))
                    fail_completion = int(real_usage.get("completion_tokens", 0))
                    fail_estimated = False
                else:
                    fail_prompt = estimate_prompt_tokens(prompt_chars)
                    fail_completion = 0
                    fail_estimated = True
                await _log_usage_safe(db, call_id=call_id, project_id=project_id, task_id=task_id, agent=agent,
                                 task_type=task_type, cfg=cfg, success=False,
                                 prompt_tokens=fail_prompt, completion_tokens=fail_completion,
                                 latency_ms=int((time.perf_counter() - started) * 1000), error=err,
                                 fallback_from=fallback_from, fallback_from_name=fallback_from_name, attempt=attempt + 1,
                                 estimated=fail_estimated)
                errors.append(f"{cfg.get('name')}: {err}")
                # 鉴权/参数类错误与空内容（疑似输出长度耗尽）无需重试同一模型，直接切换备用模型
                if getattr(e, "status_code", None) in (400, 401, 403, 404) or "空内容" in err:
                    break
            finally:
                _release_call(task_id)
                await release_budget(db, reservation_id)
            if attempt < max_retries:
                m = re.search(r"retry_after=(\d+(?:\.\d+)?)", " ".join(errors[-1:]))
                delay = min(60.0, float(m.group(1))) if m else min(2.0, 0.3 * (2 ** attempt))
                await asyncio.sleep(delay + random.uniform(0, 0.2))
        fallback_from = cfg["_id"]
        fallback_from_name = cfg.get("model_name") or cfg.get("name")
        await db.log("model_fallback", f"模型 {cfg.get('name')} 调用失败，切换备用模型", level="WARNING",
                     project_id=project_id, failed_model=cfg.get("name"), task_type=task_type)
    raise LLMError("所有模型均调用失败: " + " | ".join(errors[-4:]))


async def call_json(db: Database, *, task_type: str, agent: str, system: str, user: str,
                    project_id: str | None = None, task_id: str | None = None,
                    temperature: float | None = None, max_tokens: int | None = None,
                    model_id: str | None = None, expect: type | None = dict,
                    max_parse_retries: int = 1, tools: list[dict] | None = None,
                    call_limit_override: int | None = None) -> dict:
    """要求模型输出 JSON 并解析。解析失败时在同一模型链上重试（附带修复提示）。

    call_limit_override 透传 call_llm：批量任务（如去模板化整批润色）
    的整批调用预算必须覆盖 JSON 复审调用，否则复审会被单任务默认
    上限（如 60 次）截断，整批跑不完。
    """
    messages = [{"role": "system", "content": system}, {"role": "user", "content": user}]
    last_err: Exception | None = None
    cur_max = max_tokens
    for i in range(max_parse_retries + 1):
        res = await call_llm(db, task_type=task_type, agent=agent, messages=messages, project_id=project_id,
                             task_id=task_id, json_mode=True, temperature=temperature,
                             max_tokens=cur_max, model_id=model_id, tools=tools,
                             call_limit_override=call_limit_override)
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
    try:
        await asyncio.to_thread(validate_model_base_url, cfg.get("base_url") or "",
                                resolve_dns=True)
    except Exception as e:
        return {"supports_json_mode": False, "supports_tool_calls": False,
                "supports_streaming": False, "reachable": False, "latency_ms": None,
                "error": f"base_url 校验失败：{e}"}
    result: dict[str, Any] = {"supports_json_mode": False, "supports_tool_calls": False,
                              "supports_streaming": False, "reachable": False, "latency_ms": None, "error": None}
    try:
        # probe 含基础/JSON/工具/流式至多 4 次真实调用，按总量预估预算
        await _check_budget(db, None, estimate_cost=_cost(cfg, 800, 800))
    except BudgetExceeded as e:
        result["error"] = f"费用预算已达上限，探测未执行：{e}"
        return result
    if not await _claim_probe_slot(db, cfg, "probe", 30):
        result["error"] = "模型探测过于频繁（同模型 30 秒内只允许一次），请稍后再试"
        result["rate_limited"] = True
        return result
    started = time.perf_counter()
    try:
        content, usage, _ = await _do_request(
            cfg, api_key, [{"role": "user", "content": "请只回复：OK"}],
            temperature=0, max_tokens=32, json_mode=False, tools=None, timeout=30)
        await _log_usage_safe(db, call_id=new_id("call_"), project_id=None, task_id=None,
                              agent="probe", task_type="probe", cfg=cfg, success=True,
                              prompt_tokens=usage.get("prompt_tokens", 0),
                              completion_tokens=usage.get("completion_tokens", 0),
                              latency_ms=int((time.perf_counter() - started) * 1000))
        result["reachable"] = True
        result["latency_ms"] = int((time.perf_counter() - started) * 1000)
        # 部分推理模型在极少 token 下可能只输出思考内容；只要能拿到非空回复即视为基本对话可用
        result["basic_ok"] = bool((content or "").strip())
    except Exception as e:  # noqa: BLE001
        result["error"] = redact(str(e), [api_key])[:300]
        await _log_usage_safe(db, call_id=new_id("call_"), project_id=None, task_id=None,
                              agent="probe", task_type="probe", cfg=cfg, success=False,
                              prompt_tokens=estimate_prompt_tokens(10), completion_tokens=0,
                              latency_ms=int((time.perf_counter() - started) * 1000),
                              error=result["error"], estimated=True)
        await db.col("model_configs").update_one({"_id": cfg["_id"]}, {"$set": {
            "health_status": "unhealthy", "health_checked_at": now(), "health_error": result["error"],
            "capabilities": {**(cfg.get("capabilities") or {}), "checked_at": iso(now()), "reachable": False}}})
        return result

    # JSON 模式
    try:
        if cfg.get("provider_type") == "anthropic":
            prompt = '请只输出合法 JSON：{"ok": true}'
            c2, _u2, _ = await _do_request(cfg, api_key, [{"role": "user", "content": prompt}],
                                        temperature=0, max_tokens=30, json_mode=False, tools=None, timeout=30)
            parsed = parse_json_loose(c2)
        else:
            # 直接带 response_format 探测
            probe_cfg = dict(cfg)
            probe_cfg["capabilities"] = {**(cfg.get("capabilities") or {}), "supports_json_mode": True}
            c2, _u2, _ = await _do_request(probe_cfg, api_key,
                                        [{"role": "user", "content": '请输出 JSON：{"ok": true}'}],
                                        temperature=0, max_tokens=30, json_mode=True, tools=None, timeout=30)
            parsed = parse_json_loose(c2)
        result["supports_json_mode"] = isinstance(parsed, dict) and bool(parsed.get("ok"))
        await _log_usage_safe(db, call_id=new_id("call_"), project_id=None, task_id=None,
                              agent="probe", task_type="probe", cfg=cfg, success=True,
                              prompt_tokens=_u2.get("prompt_tokens", 0),
                              completion_tokens=_u2.get("completion_tokens", 0), latency_ms=0)
    except Exception:  # noqa: BLE001
        result["supports_json_mode"] = False

    # 工具调用
    try:
        if cfg.get("provider_type") != "anthropic":
            tools = [{"type": "function", "function": {"name": "ping", "description": "连通性测试工具",
                      "parameters": {"type": "object", "properties": {"x": {"type": "string"}}, "required": ["x"]}}}]
            _, _u3, raw = await _do_request(cfg, api_key,
                                          [{"role": "user", "content": "必须调用 ping 工具，参数 x 设为 1。"}],
                                          temperature=0, max_tokens=60, json_mode=False, tools=tools, timeout=30)
            msg = ((raw.get("choices") or [{}])[0]).get("message") or {}
            result["supports_tool_calls"] = bool(msg.get("tool_calls"))
            await _log_usage_safe(db, call_id=new_id("call_"), project_id=None, task_id=None,
                                  agent="probe", task_type="probe", cfg=cfg, success=True,
                                  prompt_tokens=_u3.get("prompt_tokens", 0),
                                  completion_tokens=_u3.get("completion_tokens", 0), latency_ms=0)
    except Exception:  # noqa: BLE001
        result["supports_tool_calls"] = False

    # 流式（简单探测 SSE）
    try:
        if cfg.get("provider_type") != "anthropic":
            base = (cfg.get("base_url") or "").rstrip("/")
            body = {"model": cfg.get("model_name"), "messages": [{"role": "user", "content": "数到3"}],
                    "max_tokens": 10, "stream": True}
            async with httpx.AsyncClient(**_client_kwargs(base, 20)) as client:
                async with client.stream("POST", base + "/chat/completions", json=body,
                                         headers={"Authorization": f"Bearer {api_key}"}) as r:
                    if r.status_code < 400:
                        first = ""
                        async for chunk in r.aiter_text():
                            first += chunk
                            if "data:" in first or len(first) > 1024 * 1024:
                                break
                        result["supports_streaming"] = "data:" in first
                        await _log_usage_safe(
                            db, call_id=new_id("call_"), project_id=None, task_id=None,
                            agent="probe", task_type="probe", cfg=cfg, success=True,
                            prompt_tokens=estimate_prompt_tokens(10), completion_tokens=0,
                            latency_ms=0, estimated=True)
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
        await _check_budget(db, None, estimate_cost=_cost(cfg, 50, 50))
    except BudgetExceeded as e:
        return {"healthy": False, "error": f"费用预算已达上限，健康检查未执行：{e}",
                "checked_at": iso(now())}
    if not await _claim_probe_slot(db, cfg, "health", 10):
        return {"healthy": False, "rate_limited": True,
                "error": "健康检查过于频繁（同模型 10 秒内只允许一次），请稍后再试",
                "checked_at": iso(now())}
    try:
        await asyncio.to_thread(validate_model_base_url, cfg.get("base_url") or "",
                                resolve_dns=True)
        async with httpx.AsyncClient(**_client_kwargs(base, 15)) as client:
            if cfg.get("provider_type") == "anthropic":
                url = base + "/messages" if base.endswith("/v1") else base + "/v1/messages"
                status, _h, text = await _post_capped(
                    client, url,
                    {"model": cfg.get("model_name"), "max_tokens": 4,
                     "messages": [{"role": "user", "content": "hi"}]},
                    {"x-api-key": api_key, "anthropic-version": "2023-06-01"},
                    cap=1024 * 1024)
                usage = _usage_from_payload(_json_or_none(text)) or {}
                await _log_usage_safe(
                    db, call_id=new_id("call_"), project_id=None, task_id=None,
                    agent="health_check", task_type="health_check", cfg=cfg,
                    success=status < 400,
                    prompt_tokens=usage.get("prompt_tokens", 0),
                    completion_tokens=usage.get("completion_tokens", 0), latency_ms=0,
                    estimated=not bool(usage))
            else:
                async with client.stream("GET", base + "/models",
                                         headers={"Authorization": f"Bearer {api_key}"}) as r:
                    status = r.status_code
                    text = ""
                    async for chunk in r.aiter_text():
                        text += chunk
                        if len(text) > 1024 * 1024:
                            break
                # /models 不产生 token 用量，仍落一条 0 用量记录标注健康检查
                await _log_usage_safe(
                    db, call_id=new_id("call_"), project_id=None, task_id=None,
                    agent="health_check", task_type="health_check", cfg=cfg,
                    success=status < 400, prompt_tokens=0, completion_tokens=0,
                    latency_ms=0)
            ok = status < 400
            if not ok:
                err = f"HTTP {status}: {redact(text[:200], [api_key])}"
    except Exception as e:  # noqa: BLE001
        err = redact(str(e), [api_key])[:200]
    await db.col("model_configs").update_one({"_id": cfg["_id"]}, {"$set": {
        "health_status": "healthy" if ok else "unhealthy", "health_checked_at": now(),
        "health_error": None if ok else err, "updated_at": now()}})
    return {"healthy": ok, "error": err, "checked_at": iso(now())}
